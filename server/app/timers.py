"""倒计时和番茄钟。每个阶段结束时设备响铃（和待办提醒走同一套提醒机制）。
同一时间只保留一个计时，新开的会替换旧的。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from . import clock, db
from .inventory import ApplyResult

MAX_COUNTDOWN_S = 12 * 3600


class TimerOp(BaseModel):
    """倒计时 / 番茄钟操作。"""

    action: Literal["start_countdown", "start_pomodoro", "cancel"] = Field(
        description="start_countdown=倒计时；start_pomodoro=番茄钟；cancel=取消当前计时")
    seconds: int | None = Field(default=None, description="倒计时总秒数，例如 10 分钟=600")
    work_minutes: int | None = Field(default=None, description="番茄钟每轮专注分钟数，没说默认 25")
    break_minutes: int | None = Field(default=None, description="番茄钟休息分钟数，没说默认 5")
    rounds: int | None = Field(default=None, description="番茄钟轮数，没说默认 4")
    label: str | None = Field(default=None, description="用途，例如“煮鸡蛋”“学习”，没有就 null")


@dataclass
class Phase:
    label: str
    end: float       # epoch 秒
    alarm: str       # 结束时提醒文字


@dataclass
class Timer:
    id: int
    kind: str
    label: str | None
    phases: list[Phase]

    def current(self, now: float | None = None) -> tuple[int, Phase] | None:
        now = now or clock.epoch()
        for i, p in enumerate(self.phases):
            if p.end > now:
                return i, p
        return None

    def end(self) -> float:
        return self.phases[-1].end if self.phases else 0.0


def _fmt_duration(seconds: int) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}小时")
    if m:
        parts.append(f"{m}分钟")
    if s and not h:
        parts.append(f"{s}秒")
    return "".join(parts) or "0秒"


def _load(r: Any) -> Timer:
    phases = [Phase(**p) for p in json.loads(r["phases"])]
    return Timer(id=r["id"], kind=r["kind"], label=r["label"], phases=phases)


def active() -> Timer | None:
    now = clock.epoch()
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM timers WHERE cancelled = 0 ORDER BY id DESC LIMIT 5").fetchall()
    for r in rows:
        t = _load(r)
        if t.end() > now:
            return t
    return None


def recent(seconds: float = 3600) -> list[Timer]:
    """最近结束或进行中的计时（用来算还没响的提醒）。"""
    cutoff = clock.epoch() - seconds
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM timers WHERE cancelled = 0 ORDER BY id DESC LIMIT 10").fetchall()
    return [t for t in (_load(r) for r in rows) if t.end() > cutoff]


def _save(kind: str, label: str | None, phases: list[Phase]) -> Timer:
    cancel()
    with db.connect() as conn:
        cur = conn.execute("INSERT INTO timers(kind, label, phases, created_at) VALUES(?, ?, ?, ?)",
                           (kind, label, json.dumps([p.__dict__ for p in phases], ensure_ascii=False),
                            db.now_iso()))
        tid = int(cur.lastrowid)
    return Timer(id=tid, kind=kind, label=label, phases=phases)


def start_countdown(seconds: int, label: str | None = None) -> Timer:
    seconds = max(1, min(int(seconds), MAX_COUNTDOWN_S))
    what = f"{label}的" if label else ""
    return _save("countdown", label, [Phase("倒计时", clock.epoch() + seconds,
                                            f"{what}{_fmt_duration(seconds)}倒计时到了")])


def start_pomodoro(work: int = 25, brk: int = 5, rounds: int = 4, label: str | None = None) -> Timer:
    work = max(1, min(int(work), 180))
    brk = max(1, min(int(brk), 60))
    rounds = max(1, min(int(rounds), 12))
    last_break = db.get_setting("pomodoro_last_break") == "1"
    t = clock.epoch()
    phases: list[Phase] = []
    for i in range(1, rounds + 1):
        t += work * 60
        is_last = i == rounds
        alarm = f"第{i}轮专注结束" + ("，番茄钟完成" if is_last and not last_break else f"，休息{brk}分钟")
        phases.append(Phase(f"专注 {i}/{rounds}", t, alarm))
        if not is_last or last_break:
            t += brk * 60
            phases.append(Phase(f"休息 {i}/{rounds}", t,
                                "休息结束，番茄钟完成" if is_last else f"休息结束，开始第{i + 1}轮专注"))
    return _save("pomodoro", label, phases)


def cancel() -> bool:
    with db.connect() as conn:
        cur = conn.execute("UPDATE timers SET cancelled = 1 WHERE cancelled = 0")
        return cur.rowcount > 0


def status_text(t: Timer | None = None) -> str:
    t = t or active()
    if t is None:
        return ""
    cur = t.current()
    if cur is None:
        return ""
    _, phase = cur
    end = datetime.fromtimestamp(phase.end, clock.tz())
    name = phase.label if t.kind == "pomodoro" else (t.label or "倒计时")
    return f"{name} · {clock.fmt_hm(end)} 结束"


def apply(op: TimerOp | None) -> ApplyResult:
    result = ApplyResult()
    if op is None:
        return result
    if op.action == "cancel":
        result.changes.append("⏹ 已取消计时" if cancel() else "（没有进行中的计时）")
    elif op.action == "start_countdown":
        if not op.seconds or op.seconds <= 0:
            result.skipped.append("倒计时缺少时长")
        else:
            t = start_countdown(op.seconds, op.label)
            result.created[0] = t.id
            result.changes.append(f"⏱ 倒计时 {_fmt_duration(min(op.seconds, MAX_COUNTDOWN_S))} · "
                                  f"{clock.fmt_hm(datetime.fromtimestamp(t.end(), clock.tz()))} 结束")
    else:
        t = start_pomodoro(op.work_minutes or 25, op.break_minutes or 5, op.rounds or 4, op.label)
        result.created[0] = t.id
        result.changes.append(f"🍅 番茄钟 {op.work_minutes or 25}+{op.break_minutes or 5} 分钟 × {op.rounds or 4} 轮")
    return result
