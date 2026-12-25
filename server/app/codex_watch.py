"""接收本机 Codex 会话事件，按项目显示轮次状态，长任务结束或等待批准时提醒。

不存储提示词、回复或命令。SessionEnd 关闭会话，Interrupt 中断当前轮次。
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Any

from . import db

log = logging.getLogger("fridge.codex")

WORKING, WAITING, DONE, IDLE = "working", "waiting", "done", "idle"
STALE_WORKING_S = 30 * 60      # “干活中”却这么久没有任何事件：多半是窗口直接关了或者卡住了
HIDE_AFTER_S = 6 * 3600        # 做完 / 空闲的会话在屏幕上留多久
WAITING_NOTIFY_AFTER_S = 20
DONE_NOTIFY_MIN_WORK_S = 60
DONE_SETTLE_S = 8
LATE_EVENT_S = 5               # Stop 之后这么短时间内到的工具事件当成迟到的（钩子是后台异步发的）
NOTICE_TTL_S = 30 * 60         # 设备 30 分钟内没取走的提醒就作废
GENERIC_DIRS = {"server", "src", "app", "backend", "frontend", "firmware", "web", "client", "api", "main"}
# 自动开始的一轮的“提示词”：<task-notification>、<<autonomous-loop…>>、<scheduled-task> 之类的标签，或者压缩后的续接说明
AUTO_PROMPT_PREFIXES = ("<", "This session is being continued from a previous conversation")

_lock = threading.Lock()
_closed: dict[str, float] = {}
INTERRUPTED = "interrupted"


@dataclass
class Session:
    id: str
    project: str
    state: str
    message: str | None
    started_at: float
    turn_started: float | None
    state_since: float
    updated_at: float
    notified: bool
    by_user: bool = True   # 这一轮是你发消息开始的（不是会话自己醒过来的）

    @property
    def stale(self) -> bool:
        return self.state in (WORKING, WAITING) and time.time() - self.updated_at > STALE_WORKING_S

    @property
    def active(self) -> bool:
        return self.state in (WORKING, WAITING) and not self.stale


def project_label(cwd: Any) -> str:
    """会话的项目名：工作目录的文件夹名；像 server、src 这种太笼统的带上上一级（fridge/server）。"""
    if not cwd:
        return "?"
    p = PureWindowsPath(str(cwd))
    name = p.name or str(cwd)
    if name.lower() in GENERIC_DIRS and p.parent.name:
        name = f"{p.parent.name}/{name}"
    return name[:60]  # 钩子发来的路径不限长：截短，屏幕上也放不下


def _row(r: Any) -> Session:
    return Session(id=r["id"], project=r["project"], state=r["state"], message=r["message"],
                   started_at=r["started_at"], turn_started=r["turn_started"], state_since=r["state_since"],
                   updated_at=r["updated_at"], notified=bool(r["notified"]), by_user=bool(r["by_user"]))


def prompt_from_user(prompt: Any) -> bool:
    """提交事件的提示词是人打的吗？自动开始的一轮（后台任务做完、/loop 定时唤醒）带的是标签。没有提示词当成人打的。"""
    if not isinstance(prompt, str):
        return True
    return not prompt.lstrip().startswith(AUTO_PROMPT_PREFIXES)


def sessions(include_hidden: bool = False) -> list[Session]:
    now = time.time()
    with db.connect() as conn:
        rows = [_row(r) for r in conn.execute("SELECT * FROM codex_sessions").fetchall()]
    if not include_hidden:
        rows = [s for s in rows if s.active or now - s.updated_at < HIDE_AFTER_S]
    order = {WAITING: 0, WORKING: 1, INTERRUPTED: 2, DONE: 3, IDLE: 4}
    rows.sort(key=lambda s: (1 if s.stale else 0, order.get(s.state, 9), -s.state_since))
    return rows


def active() -> bool:
    return any(s.active for s in sessions())


def boot_time() -> float | None:
    """这次开机的时刻（Unix 时间，含睡眠的时间）。拿不到时 None。"""
    try:
        if os.name == "nt":
            import ctypes

            tick = ctypes.windll.kernel32.GetTickCount64
            tick.restype = ctypes.c_ulonglong
            return time.time() - tick() / 1000.0
        with open("/proc/uptime", encoding="ascii") as f:
            return time.time() - float(f.read().split()[0])
    except (OSError, ValueError, AttributeError, IndexError):
        return None


def forget_before_boot(boot: float | None = None) -> int:
    """后端启动时调用。电脑重启过（双系统笔记本上多半是换了系统）：上次开机时的会话都已经不在了，
    从表里删掉，免得 Ubuntu 里还显示 Windows 那边“在干活”的会话。返回删了几个。"""
    boot = boot_time() if boot is None else boot
    if boot is None:
        return 0
    with _lock, db.connect() as conn:
        n = conn.execute("DELETE FROM codex_sessions WHERE updated_at < ?", (boot,)).rowcount
    if n:
        log.info("forgot %d Codex sessions from before this boot", n)
    return n


# ---------------------------------------------------------------- 钩子事件

def handle(payload: dict[str, Any], event: str | None = None) -> None:
    """同一轮的迟到事件不能覆盖完成或中断，也不能结束下一轮。"""
    from hook_post import EVENTS

    event = str(payload.get("hook_event_name") or event or "")
    sid = str(payload.get("session_id") or "")[:100]
    tid = str(payload.get("turn_id") or "")[:100]
    if not sid or event not in EVENTS or payload.get("agent_id") or payload.get("parent_thread_id"):
        return
    now = time.time()
    project = project_label(payload.get("project") or payload.get("cwd"))[:60]
    with _lock, db.connect() as conn:
        r = conn.execute("SELECT * FROM codex_sessions WHERE id = ?", (sid,)).fetchone()
        if event == "SessionEnd":
            conn.execute("DELETE FROM codex_sessions WHERE id = ?", (sid,))
            # SessionEnd 同步运行，其他后台钩子可能还在路上。
            _closed[sid] = now
            for key in list(_closed):
                if now - _closed[key] > LATE_EVENT_S:
                    del _closed[key]
            return
        if event in ("SessionStart", "UserPromptSubmit"):
            _closed.pop(sid, None)
        elif now - _closed.get(sid, 0) < LATE_EVENT_S:
            return
        if r is None:
            conn.execute("""INSERT INTO codex_sessions(id, project, state, started_at, state_since, updated_at)
                            VALUES(?, ?, ?, ?, ?, ?)""", (sid, project, IDLE, now, now, now))
            r = conn.execute("SELECT * FROM codex_sessions WHERE id = ?", (sid,)).fetchone()
        s = _row(r)
        current = r["turn_id"]
        same_turn = bool(tid and tid == current)
        ended = s.state in (DONE, INTERRUPTED)
        if tid and current and not same_turn and event not in ("UserPromptSubmit", "SessionStart"):
            # 允许后端漏收首条提交后，下一轮从工具事件恢复。
            if not (ended and event in ("PreToolUse", "PermissionRequest") and now - s.state_since > LATE_EVENT_S):
                return
        if ended and same_turn:
            return
        if event == "SessionStart" and s.active:
            return
        state, started, notified, by_user = s.state, s.turn_started, s.notified, s.by_user
        if event == "UserPromptSubmit":
            if not same_turn:
                state, started, notified = WORKING, now, False
            by_user = payload.get("by_user") is not False and prompt_from_user(payload.get("prompt"))
        elif event in ("PreToolUse", "PostToolUse", "PermissionRequest"):
            if ended and not tid and now - s.state_since < LATE_EVENT_S:
                return
            if not s.active:
                started, by_user = now, False
            if event == "PermissionRequest":
                state = WAITING
                if s.state != WAITING:
                    notified = False
            elif event == "PostToolUse" or state != WAITING:
                state = WORKING
        elif event == "Interrupt":
            state, by_user = INTERRUPTED, False
        elif event == "Stop":
            if s.state == INTERRUPTED and not tid:
                return
            state = DONE
        elif event == "SessionStart":
            state, started, by_user, notified = IDLE, None, False, False
            current = ""
        if s.state == WAITING and state != WAITING:
            conn.execute("UPDATE notices SET delivered=1 WHERE kind='codex' AND delivered=0 AND text LIKE '%在等你确认。'")
        state_since = now if state != s.state or (event == "UserPromptSubmit" and not same_turn) else s.state_since
        conn.execute("""UPDATE codex_sessions SET project=?, state=?, message=NULL, turn_started=?,
                        state_since=?, updated_at=?, notified=?, by_user=?, turn_id=? WHERE id=?""",
                     (project if project != "?" else s.project, state, started, state_since, now,
                      int(notified), int(by_user), tid or current, sid))


# ---------------------------------------------------------------- 提醒

def _kv_get(key: str, default: float = 0.0) -> float:
    hit = db.cache_get(key)
    return hit[0] if hit else default


def check(now: float | None = None) -> str | None:
    """看要不要发提醒；发了就返回提醒文字。后台线程每隔几秒调一次。"""
    now = now or time.time()
    with _lock:
        all_s = sessions()
        waiting = [s for s in all_s if s.state == WAITING and not s.stale]
        due = [s for s in waiting if not s.notified and now - s.state_since >= WAITING_NOTIFY_AFTER_S]
        if due:
            names = "、".join(_names(due))
            text = f"{names} 在等你确认。"
            with db.connect() as conn:
                conn.executemany("UPDATE codex_sessions SET notified = 1 WHERE id = ?", [(s.id,) for s in due])
            _notice(text)
            return text
        if any(s.active for s in all_s):
            return None
        last = _kv_get("codex_done_notice")
        finished = [s for s in all_s if s.state == DONE and s.state_since > last]
        long_ones = [s for s in finished if s.by_user and s.turn_started
                     and s.state_since - s.turn_started >= DONE_NOTIFY_MIN_WORK_S]
        if not long_ones or now - max(s.state_since for s in finished) < DONE_SETTLE_S:
            return None
        db.cache_put("codex_done_notice", now, "{}")
        text = (f"{_names(long_ones)[0]} 做完了。" if len(long_ones) == 1 and len(all_s) <= 1
                else "所有 Codex 会话都做完了。")
        if any(s.state == INTERRUPTED or s.stale for s in all_s):
            text = "、".join(_names(long_ones)) + " 做完了。"
        _notice(text)
        return text


def _names(items: list[Session]) -> list[str]:
    return [s.project for s in items]


def _notice(text: str) -> None:
    # 固件通过 cc- 识别会话提醒并在显示后回到状态页。
    nid = "cc-" + secrets.token_hex(5)
    with db.connect() as conn:
        conn.execute("UPDATE notices SET delivered = 1 WHERE delivered = 0")  # 旧的作废，只送最新的
        conn.execute("INSERT INTO notices(id, kind, text, created_at, created_ts) VALUES(?, 'codex', ?, ?, ?)",
                     (nid, text, db.now_iso(), time.time()))
    db.log_event("codex", None, text, {"notice": nid})
    log.info("codex notice %s: %s", nid, text)  # 设备取走后亮屏显示 Codex 页（不出声）


def pending_notice() -> dict[str, Any] | None:
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM notices WHERE kind = 'codex' AND delivered = 0 AND created_ts >= ? ORDER BY created_ts DESC "
                         "LIMIT 1", (time.time() - NOTICE_TTL_S,)).fetchone()
    return dict(r) if r else None


def get_notice(nid: str) -> dict[str, Any] | None:
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM notices WHERE kind = 'codex' AND id = ?", (nid,)).fetchone()
    return dict(r) if r else None


def mark_delivered(nid: str) -> None:
    with db.connect() as conn:
        conn.execute("UPDATE notices SET delivered = 1 WHERE id = ?", (nid,))


_started = False


def start_checker(interval_s: float = 3.0) -> None:
    global _started
    if _started:
        return
    _started = True

    def loop() -> None:
        while True:
            try:
                check()
            except Exception as exc:  # noqa: BLE001 - 后台线程不能死
                log.warning("codex check failed: %s", exc)
            time.sleep(interval_s)

    threading.Thread(target=loop, name="codex-watch", daemon=True).start()


# ---------------------------------------------------------------- 给屏幕用

@dataclass
class Summary:
    sessions: list[Session]
    working: int
    waiting: int
    done: int
    idle: int
    mood: str   # waiting / working / done / idle / none


def summary() -> Summary:
    ss = sessions()
    working = sum(1 for s in ss if s.state == WORKING and not s.stale)
    waiting = sum(1 for s in ss if s.state == WAITING and not s.stale)
    done = sum(1 for s in ss if s.state == DONE)
    idle = len(ss) - working - waiting - done
    if waiting:
        mood = WAITING
    elif working:
        mood = WORKING
    elif any(s.state == INTERRUPTED for s in ss) and not done:
        mood = INTERRUPTED
    elif done:
        mood = DONE
    elif ss:
        mood = IDLE
    else:
        mood = "none"
    return Summary(ss, working, waiting, done, idle, mood)


def status_line() -> str:
    """语音查询只提供项目名和状态。"""
    labels = {WORKING: "在干活", WAITING: "等你确认", DONE: "做完了", IDLE: "空闲", INTERRUPTED: "已中断"}
    ss = sessions()
    if not ss:
        return "Codex：现在没有会话"
    return "Codex 会话：" + "、".join(
        f"{s.project}（{'无响应' if s.stale else labels.get(s.state, s.state)}）" for s in ss[:8])


def debug_dump() -> str:
    return json.dumps([s.__dict__ for s in sessions(include_hidden=True)], ensure_ascii=False, default=str)
