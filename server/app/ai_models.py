"""后端每件要用 AI 的事各自用哪个模型、思考多少（网页设置、桌面控制台、小程序共用这一份）。

设置键是 `<任务>_model` / `<任务>_effort`：
- assistant：语音 / 文字指令的理解（每句话一次）。Claude、DeepSeek 都能选。
- research：联网查询。用的是 Claude 的 web_search 服务端工具，只能选 Claude。
- receipt：读小票照片（看图 + 结构化输出），只能选 Claude。
- receipt_web：拿 Chrome 去超市网站核对。Claude Agent SDK 开 Claude Code 会话，走这台电脑 Claude Code 的
  claude.ai 订阅，只能选 Claude；Claude Code 会话不给“不思考”。
语音识别和朗读固定用 DeepSeek（只有它有），不在这里选。

思考力度（按 2026-12 各家文档）：
- Claude 都是 low / medium / high / xhigh / max。Haiku 5.5 和 Sonnet 5.5 还能“不思考”（Haiku 发
  thinking disabled，Sonnet 5.5 不收 disabled，要发 between_tools，见 llm.claude_params）；Opus 5.5 和
  Fable 5.2 关不掉思考。
- DeepSeek 只有 low / high / max（medium 会被它当成 high）。“不思考”时能强制调用 respond 工具；思考模式下
  不能强制（400），只能让它自己调用（llm._deepseek）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import db

MODELS = {
    "claude-haiku-5-5": "Claude Haiku 5.5（最快最便宜）",
    "claude-sonnet-5-5": "Claude Sonnet 5.5",
    "claude-opus-5-5": "Claude Opus 5.5",
    "claude-fable-5-2": "Claude Fable 5.2（最强，最贵）",
    # deepseek-flash 这个名字跟着 DeepSeek 最新的 Flash 走（价格页 2026-12-14：V4.1-Flash-1214）；
    # deepseek-v4-pro 还是 V4-Pro-0813，价格是 Flash 的 3–4 倍。老名字 deepseek-v4-flash 也由 1214 接，不用列。
    "deepseek-flash": "DeepSeek V4.1 Flash（现在是 12-14 版）",
    "deepseek-v4-pro": "DeepSeek V4 Pro（08-13 版，价格是 Flash 的 3–4 倍）",
}
CLAUDE = tuple(m for m in MODELS if m.startswith("claude-"))

EFFORT_LABELS = {"off": "不思考", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}
_CLAUDE_LEVELS = ("low", "medium", "high", "xhigh", "max")
_EFFORTS = {
    "claude-haiku-5-5": ("off", *_CLAUDE_LEVELS),
    "claude-sonnet-5-5": ("off", *_CLAUDE_LEVELS),
    "claude-opus-5-5": _CLAUDE_LEVELS,
    "claude-fable-5-2": _CLAUDE_LEVELS,
    "deepseek-flash": ("off", "low", "high", "max"),
    "deepseek-v4-pro": ("off", "low", "high", "max"),
}


@dataclass(frozen=True)
class Task:
    label: str
    models: tuple[str, ...]
    model: str   # 默认
    effort: str  # 默认
    hint: str
    allow_off: bool = True


TASKS = {
    "assistant": Task("语音 / 文字指令", tuple(MODELS), "claude-haiku-5-5", "low",
                      "每句话一次。设备说完最多等 60 秒（含语音识别），想得多的模型和力度会超时，日常用“不思考”或 low。"),
    "research": Task("联网查询", CLAUDE, "claude-sonnet-5-5", "low",
                     "要实时信息的问题交给它带联网搜索去查（Claude 的搜索工具，所以只能选 Claude）。后台查，不卡设备。"),
    "receipt": Task("读小票", CLAUDE, "claude-sonnet-5-5", "high",
                    "看小票照片、估保质期（要看图，只能选 Claude）。"),
    "receipt_web": Task("小票网站核对", CLAUDE, "claude-sonnet-5-5", "high",
                        "Claude Code 会话用 Chrome 查超市网站，走这台电脑 Claude Code 的订阅额度，不用 API key。",
                        allow_off=False),
}


def provider(model: str) -> str:
    return "deepseek" if model.startswith("deepseek") else "claude"


def short(model: str) -> str:
    return MODELS.get(model, model).split("（")[0]


def efforts(task: str, model: str) -> tuple[str, ...]:
    levels = _EFFORTS.get(model, _CLAUDE_LEVELS)
    return levels if TASKS[task].allow_off else tuple(e for e in levels if e != "off")


def _legacy_assistant() -> tuple[str, str]:
    """2026-12-14 以前的设置：ai_provider + claude_model / deepseek_model + claude_effort（DeepSeek 一直不思考）。"""
    if db.get_setting("ai_provider") == "deepseek":
        return db.get_setting("deepseek_model").strip() or "deepseek-flash", "off"
    return db.get_setting("claude_model").strip(), db.get_setting("claude_effort").strip()


def choice(task: str) -> tuple[str, str]:
    """(模型, 思考力度)。没设过、或者设的已经不能用了，就用这件事的默认。"""
    t = TASKS[task]
    model = db.get_setting(f"{task}_model").strip()
    effort = db.get_setting(f"{task}_effort").strip()
    if task == "assistant" and not model:
        model, effort = _legacy_assistant()
    if model not in t.models:
        model = t.model
    levels = efforts(task, model)
    if effort not in levels:
        effort = t.effort if t.effort in levels else "low"
    return model, effort


def save(task: str, model: str, effort: str) -> str:
    """存一件事的选择，返回给人看的说明。力度这个模型不支持时换成它支持的（说明里写清楚）。"""
    t = TASKS.get(task)
    if t is None:
        raise ValueError(f"没有这件事：{task}")
    if model not in t.models:
        raise ValueError(f"{t.label}不能用 {MODELS.get(model, model)}")
    note = ""
    levels = efforts(task, model)
    if effort not in levels:
        fixed = t.effort if t.effort in levels else "low"
        note = f"（{short(model)} 不支持“{EFFORT_LABELS.get(effort, effort)}”，改成 {EFFORT_LABELS[fixed]}）"
        effort = fixed
    db.set_setting(f"{task}_model", model)
    db.set_setting(f"{task}_effort", effort)
    return f"{t.label}：{short(model)} · {EFFORT_LABELS[effort]}{note}"


def needs_anthropic_key() -> list[str]:
    """选了 Claude、要 Anthropic API key 的事（网站核对走 Claude Code 登录，不算）。"""
    return [TASKS[k].label for k in ("assistant", "research", "receipt") if provider(choice(k)[0]) == "claude"]


def options() -> list[dict[str, Any]]:
    """给界面用：每件事的可选模型、每个模型的可选力度、现在的选择。"""
    out = []
    for key, t in TASKS.items():
        model, effort = choice(key)
        out.append({
            "key": key, "label": t.label, "hint": t.hint, "model": model, "effort": effort,
            "models": [{"value": m, "label": MODELS[m]} for m in t.models],
            "efforts": {m: [{"value": e, "label": EFFORT_LABELS[e]} for e in efforts(key, m)] for m in t.models},
        })
    return out
