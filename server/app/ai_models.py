"""助手固定使用 DeepSeek V4.1 Flash，按任务设置思考力度。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import db

# 官方 API 通过此名称提供 1214 版，后续可能随服务端升级。
MODEL = "deepseek-flash"
LABEL = "DeepSeek V4.1 Flash（1214）"
EFFORT_LABELS = {"off": "不思考", "low": "low", "high": "high", "max": "max"}


@dataclass(frozen=True)
class Task:
    label: str
    effort: str
    hint: str


TASKS = {
    "assistant": Task("语音 / 文字指令", "low", "设备最多等 60 秒，日常建议选不思考或 low。"),
}


def choice(task: str) -> tuple[str, str]:
    """只读有效的思考力度。旧数据库里的提供方和模型名不参与请求。"""
    default = TASKS[task].effort
    effort = db.get_setting(f"{task}_effort").strip()
    return MODEL, effort if effort in EFFORT_LABELS else default


def save(task: str, model: str, effort: str) -> str:
    """兼容旧客户端提交的模型字段，但不允许切换模型。"""
    if task not in TASKS or model != MODEL:
        raise ValueError("任务或模型不可用")
    t = TASKS[task]
    note = ""
    if effort not in EFFORT_LABELS:
        effort = t.effort
        note = f"（不支持该思考力度，已改成 {EFFORT_LABELS[effort]}）"
    db.set_setting(f"{task}_effort", effort)
    return f"{t.label}：{LABEL} · {EFFORT_LABELS[effort]}{note}"


def options() -> list[dict[str, Any]]:
    """保留原有设置结构，模型列表只有一个元素。"""
    levels = [{"value": v, "label": label} for v, label in EFFORT_LABELS.items()]
    return [
        {"key": key, "label": t.label, "hint": t.hint, "model": MODEL, "effort": choice(key)[1],
         "models": [{"value": MODEL, "label": LABEL}], "efforts": {MODEL: levels}}
        for key, t in TASKS.items()
    ]
