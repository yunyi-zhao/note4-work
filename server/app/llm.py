"""DeepSeek Flash 的 Messages 接口。只向 DeepSeek 发送本地设置的 key。"""

from __future__ import annotations

import copy
import logging
import threading
import time
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel

from . import ai_models, db, deepseek

log = logging.getLogger("fridge.llm")
T = TypeVar("T", bound=BaseModel)
MESSAGES_PATH = "/anthropic/v1/messages"
_http = httpx.Client(limits=httpx.Limits(max_connections=20, max_keepalive_connections=5, keepalive_expiry=120.0))
_usage = threading.local()


class LLMError(Exception):
    """可以直接展示给用户的错误。"""


def take_usage() -> dict[str, int]:
    """取出并清空本线程最近一次结构化调用的用量。"""
    usage = getattr(_usage, "value", None) or {}
    _usage.value = None
    return usage


def usage_of(message: dict[str, Any]) -> dict[str, int]:
    usage = message.get("usage") or {}
    return {"in": int(usage.get("input_tokens") or 0), "out": int(usage.get("output_tokens") or 0)}


def _post(path: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    key = db.get_setting("deepseek_api_key").strip()
    if not key:
        raise LLMError("还没有填写 DeepSeek API key，请在网页设置里填写。")
    headers = {"x-api-key": key}
    for attempt in range(3):
        try:
            response = _http.post(deepseek.BASE_URL + path, headers=headers, json=payload,
                                  timeout=httpx.Timeout(timeout, connect=10.0))
        except httpx.TimeoutException as exc:
            raise LLMError("DeepSeek 响应超时，请稍后再试。") from exc
        except httpx.TransportError as exc:
            if attempt == 2:
                raise LLMError("连不上 DeepSeek，请检查电脑网络。") from exc
        else:
            status = response.status_code
            if status == 200:
                try:
                    data = response.json()
                except ValueError:
                    data = None
                if not isinstance(data, dict):
                    raise LLMError("DeepSeek 返回格式异常，请稍后再试。")
                return data
            if attempt == 2 or (status not in (408, 409, 429) and status < 500):
                errors = {400: "DeepSeek 拒绝了请求，请检查输入。", 401: "DeepSeek API key 无效，请在设置里检查。",
                          402: "DeepSeek 账户余额不足。", 403: "这个 DeepSeek key 没有访问权限。",
                          413: "提交的内容太大，请减少内容再试。", 429: "DeepSeek 请求太频繁，请稍后再试。"}
                raise LLMError(errors.get(status, f"DeepSeek 暂时不可用（{status}），请稍后再试。"))
        time.sleep(0.5 * 2**attempt)
    raise LLMError("DeepSeek 调用失败，请稍后再试。")


def messages(*, effort: str, messages: list[dict[str, Any]], max_tokens: int, timeout: float,
             system: str = "", tools: list[dict[str, Any]] | None = None,
             tool_choice: dict[str, str] | None = None) -> dict[str, Any]:
    """模型由这里指定，调用者只传任务内容和思考力度。"""
    body: dict[str, Any] = {"model": ai_models.MODEL, "messages": messages, "max_tokens": max_tokens}
    if system:
        body["system"] = system
    if tools:
        body["tools"] = tools
    if tool_choice:
        body["tool_choice"] = tool_choice
    if effort == "off":
        body["thinking"] = {"type": "disabled"}
    else:
        body["thinking"] = {"type": "enabled"}
        body["output_config"] = {"effort": effort}
    msg = _post(MESSAGES_PATH, body, timeout)
    if msg.get("stop_reason") == "refusal":
        raise LLMError("DeepSeek 拒绝了这次请求，请调整输入后再试。")
    if not isinstance(msg.get("content"), list) or not all(isinstance(b, dict) for b in msg["content"]):
        raise LLMError("DeepSeek 返回格式异常，请稍后再试。")
    return msg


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
    """用 respond 工具取得并校验结构化结果。思考模式只允许自动选工具。"""
    _usage.value = None
    model, effort = ai_models.choice("assistant")
    tool = {"name": "respond", "description": "必须调用这个工具提交完整的结构化结果。",
            "input_schema": inline_refs(schema.model_json_schema())}
    choice = {"type": "tool", "name": "respond"} if effort == "off" else {"type": "auto"}
    timeout = 240.0 if effort == "max" else 60.0
    limit = 8000 if effort == "off" else 32_000
    for attempt in range(2):
        msg = messages(effort=effort, system=system, messages=[{"role": "user", "content": user}],
                       tools=[tool], tool_choice=choice, max_tokens=limit, timeout=timeout)
        _usage.value = usage_of(msg)
        if msg.get("stop_reason") == "max_tokens":
            continue
        inputs = []
        for b in msg["content"]:
            if b.get("type") == "tool_use" and b.get("name") == "respond" and b.get("input") not in inputs:
                inputs.append(b.get("input"))
        if not inputs:
            continue
        try:
            return _merge_results([schema.model_validate(value) for value in inputs]), model
        except (ValueError, TypeError):
            log.warning("Invalid DeepSeek structured result (attempt %d)", attempt + 1)
    raise LLMError("DeepSeek 返回的结果不完整，请再试一次。")


def _merge_results(results: list[T]) -> T:
    """V4.1-Flash-1214 起 DeepSeek 会并行调用工具，一句话里的几件事可能拆成几次 respond（一模一样的已去掉）。
    合成一个：列表接起来，回复按顺序拼（去重），其他字段取第一个不是空的。"""
    if len(results) == 1:
        return results[0]
    merged: dict[str, Any] = {}
    for name in type(results[0]).model_fields:
        values = [getattr(r, name) for r in results]
        if isinstance(values[0], list):
            merged[name] = [x for v in values for x in v]
        elif name == "reply":
            merged[name] = "".join(dict.fromkeys(v for v in values if v))
        else:
            merged[name] = next((v for v in values if v not in (None, "")), values[0])
    return type(results[0]).model_validate(merged)


def check_connection() -> str:
    """设置页的连接测试也只请求 Flash。"""
    msg = messages(effort="off", max_tokens=50, timeout=30.0,
                   messages=[{"role": "user", "content": "只回复“好”。"}])
    if not any(b.get("type") == "text" and b.get("text") for b in msg["content"]):
        raise LLMError("DeepSeek 没有返回测试结果。")
    return ai_models.MODEL
