"""AI 提供方抽象：Claude（Anthropic API）或 DeepSeek（它的 Anthropic 兼容接口），对外只有一个
structured()：给 system + 用户内容 + Pydantic 结构，返回校验过的结构化结果。

- Claude：结构化输出（output_format=Pydantic 模型），Haiku 5.5 默认、Sonnet 5.5 可选，
  Sonnet 开启服务端 fallback（Haiku 没有）。
- DeepSeek：兼容接口不支持结构化输出参数，但非思考模式下支持强制调用指定工具；
  所以定义一个 respond 工具，参数结构就是要的结果，tool_choice 指定它，thinking 关闭。
  和语音识别 / 合成共用同一个 DeepSeek key。
"""

from __future__ import annotations

import copy
import functools
import logging
import threading
from typing import Any, TypeVar

import anthropic
import httpx
from pydantic import BaseModel, ValidationError

from . import db

log = logging.getLogger("fridge.llm")
T = TypeVar("T", bound=BaseModel)

PROVIDERS = {"claude": "Claude（Anthropic）", "deepseek": "DeepSeek"}
CLAUDE_MODELS = {
    "claude-haiku-5-5": "Claude Haiku 5.5（默认，最快最便宜）",
    "claude-sonnet-5-5": "Claude Sonnet 5.5（理解更稳）",
}
DEEPSEEK_MODELS = {
    "deepseek-flash": "DeepSeek Flash（默认，快）",
    "deepseek-v4-pro": "DeepSeek V4 Pro（更强）",
}
DEEPSEEK_BASE_URL = "https://api.deepseek.com/anthropic"

_FALLBACK_BETA = "server-side-fallback-2026-07-01"
_FALLBACK_MODELS = ("claude-sonnet-5-5",)  # Claude Haiku 5.5 没有服务端 fallback
_MAX_TOKENS = 16_000


class LLMError(Exception):
    """可以直接展示给用户的错误。"""


def provider() -> str:
    p = db.get_setting("ai_provider").strip()
    return p if p in PROVIDERS else "claude"


def current_model(p: str | None = None) -> str:
    p = p or provider()
    if p == "deepseek":
        m = db.get_setting("deepseek_model").strip()
        return m if m in DEEPSEEK_MODELS else "deepseek-flash"
    m = db.get_setting("claude_model").strip()
    return m if m in CLAUDE_MODELS else "claude-haiku-5-5"


def _fallback_kwargs(model: str) -> dict[str, Any]:
    if model in _FALLBACK_MODELS:
        return {"betas": [_FALLBACK_BETA], "fallbacks": "default"}
    return {}


@functools.lru_cache(maxsize=8)
def _client(api_key: str, base_url: str | None) -> anthropic.Anthropic:
    # SDK 自己会重试连接错误、408/409/429/5xx。
    # 空闲连接多留一会儿（默认 5 秒就断），隔几十秒说下一句时省掉重新握手。
    http = anthropic.DefaultHttpxClient(
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=5, keepalive_expiry=120.0))
    return anthropic.Anthropic(api_key=api_key, base_url=base_url, max_retries=2, http_client=http,
                               timeout=anthropic.Timeout(60.0, connect=10.0))


_usage = threading.local()


def take_usage() -> dict[str, int]:
    """取出（并清空）本线程上一次调用的 token 用量。"""
    u = getattr(_usage, "value", None) or {}
    _usage.value = None
    return u


def _record_usage(message: Any) -> None:
    u = getattr(message, "usage", None)
    if u is not None:
        _usage.value = {"in": int(getattr(u, "input_tokens", 0) or 0),
                        "out": int(getattr(u, "output_tokens", 0) or 0)}


def _require_client(p: str) -> anthropic.Anthropic:
    if p == "deepseek":
        key = db.get_setting("deepseek_api_key").strip()
        if not key:
            raise LLMError("还没有填写 DeepSeek API key，请在网页设置里填写。")
        return _client(key, DEEPSEEK_BASE_URL)
    key = db.get_setting("anthropic_api_key").strip()
    if not key:
        raise LLMError("还没有填写 Anthropic API key，请在网页设置里填写，或把 AI 换成 DeepSeek。")
    return _client(key, None)


def _map_error(exc: BaseException, p: str, model: str) -> LLMError:
    name = PROVIDERS[p].split("（")[0]
    if isinstance(exc, LLMError):
        return exc
    if isinstance(exc, anthropic.AuthenticationError):
        return LLMError(f"{name} API key 无效，请在设置里检查。")
    if isinstance(exc, anthropic.PermissionDeniedError):
        return LLMError(f"这个 {name} key 没有权限使用 {model}。")
    if isinstance(exc, anthropic.NotFoundError):
        return LLMError(f"模型 {model} 不可用，请在设置里换一个。")
    if isinstance(exc, anthropic.RateLimitError):
        return LLMError(f"{name} 请求太频繁，请稍后再试。")
    if isinstance(exc, anthropic.BadRequestError):
        return LLMError(f"{name} 拒绝了请求：{exc.message}")
    if isinstance(exc, anthropic.APIStatusError):
        if exc.status_code == 402:
            return LLMError(f"{name} 账户余额不足。")
        return LLMError(f"{name} 暂时不可用（{exc.status_code}），请稍后再试。")
    if isinstance(exc, anthropic.APITimeoutError):
        return LLMError(f"{name} 响应超时，请再说一次。")
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMError(f"连不上 {name}，请检查电脑网络。")
    return LLMError(f"{name} 调用失败，请再试一次。")


def inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """把 Pydantic 生成的 $defs/$ref 展开成内联结构（工具参数结构更通用）。"""
    schema = copy.deepcopy(schema)
    defs = schema.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                target = copy.deepcopy(defs[ref.split("/")[-1]])
                extra = {k: v for k, v in node.items() if k != "$ref"}
                target.update(extra)
                return walk(target)
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)


def structured(system: str, user: str, schema: type[T]) -> tuple[T, str]:
    """一次结构化调用，返回 (结果, 实际作答的模型)。失败抛 LLMError。"""
    p = provider()
    model = current_model(p)
    client = _require_client(p)
    for attempt in range(2):
        try:
            if p == "deepseek":
                data, answered = _deepseek(client, model, system, user, schema)
            else:
                data, answered = _claude(client, model, system, user, schema)
            return data, answered
        except (ValidationError, ValueError, TypeError) as exc:
            log.warning("structured output invalid (%s, attempt %d): %s", model, attempt + 1, exc)
        except LLMError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一映射成可展示的错误
            log.warning("LLM call failed (%s): %s", model, exc)
            raise _map_error(exc, p, model) from exc
    raise LLMError("AI 返回的结果格式不对，请再说一次。")


def _claude(client: anthropic.Anthropic, model: str, system: str, user: str,
            schema: type[T]) -> tuple[T, str]:
    effort = db.get_setting("claude_effort").strip() or "low"
    message = client.beta.messages.parse(
        model=model, max_tokens=_MAX_TOKENS, system=system,
        messages=[{"role": "user", "content": user}],
        output_format=schema, output_config={"effort": effort},
        **_fallback_kwargs(model),
    )
    _record_usage(message)
    if message.stop_reason == "refusal":
        raise LLMError("Claude 拒绝回答这句话，换个说法试试。")
    if message.stop_reason == "max_tokens":
        raise ValueError("output truncated at max_tokens")
    parsed = getattr(message, "parsed_output", None)
    if parsed is None:
        # 发生服务端 fallback 时答案在最后一个文本块里
        parsed = next((b.parsed_output for b in reversed(message.content)
                       if b.type == "text" and getattr(b, "parsed_output", None) is not None), None)
    if parsed is None:
        raise ValueError("no structured output")
    data = parsed if isinstance(parsed, schema) else schema.model_validate(parsed)
    return data, getattr(message, "model", "") or model


def _deepseek(client: anthropic.Anthropic, model: str, system: str, user: str,
              schema: type[T]) -> tuple[T, str]:
    tool = {
        "name": "respond",
        "description": "把你对用户这句话的处理结果交给系统执行。必须调用这个工具作答。",
        "input_schema": inline_refs(schema.model_json_schema()),
    }
    message = client.messages.create(
        model=model, max_tokens=8000, system=system,
        messages=[{"role": "user", "content": user}],
        tools=[tool], tool_choice={"type": "tool", "name": "respond"},
        thinking={"type": "disabled"},  # 强制调用工具只在非思考模式下可用
    )
    _record_usage(message)
    if message.stop_reason == "refusal":
        raise LLMError("DeepSeek 拒绝回答这句话，换个说法试试。")
    block = next((b for b in message.content if b.type == "tool_use" and b.name == "respond"), None)
    if block is None:
        raise ValueError("DeepSeek did not call the respond tool")
    return schema.model_validate(block.input), getattr(message, "model", "") or model


def check_connection() -> str:
    """设置页的“测试连接”：一次极小的请求，返回作答模型名。"""
    p = provider()
    model = current_model(p)
    client = _require_client(p)
    try:
        if p == "deepseek":
            msg = client.messages.create(model=model, max_tokens=50, thinking={"type": "disabled"},
                                         messages=[{"role": "user", "content": "只回复“好”。"}])
        else:
            msg = client.beta.messages.create(model=model, max_tokens=200, output_config={"effort": "low"},
                                              messages=[{"role": "user", "content": "只回复“好”。"}],
                                              **_fallback_kwargs(model))
    except Exception as exc:  # noqa: BLE001
        raise _map_error(exc, p, model) from exc
    return getattr(msg, "model", "") or model
