"""Claude Code 会话监视：这台电脑上的 Claude Code 通过 HTTP 钩子把事件发到 /api/claude/hook，
这里汇总成“谁在干活 / 谁在等你确认 / 都做完了”，墨水屏的 Claude 页显示，需要时给设备发提醒（亮屏显示 Claude 页，不出声）。

钩子在 ~/.claude/settings.json：SessionStart、UserPromptSubmit、PostToolUse、Notification、Stop、SessionEnd
都是后台运行（async）的 curl，把钩子的输入 JSON POST 到 http://127.0.0.1:8781/api/claude/hook?event=…，
失败也返回 0——后端没开时 Claude Code 不报错、不变慢。后台运行意味着事件可能乱序到达，见 LATE_EVENT_S。
只记会话 id、项目文件夹名、状态和时间，不存提示词和工具内容（只看一眼提示词是不是自动发的）。

提醒规则（人在电脑前时不打扰）：
- 有会话“等你确认”超过 WAITING_NOTIFY_AFTER_S 还没处理 → “xx 在等你确认”。
- 所有会话都停下来了，其中有一轮干了至少 DONE_NOTIFY_MIN_WORK_S，且停下后 DONE_SETTLE_S 内没有新一轮
  → “所有 Claude Code 会话都做完了”（只有一个会话时说“xx 做完了”）。
  只算你发消息开始的那一轮（by_user）：会话自己醒过来干的（后台任务做完的 <task-notification>、/loop 定时唤醒、
  没有提交事件就开始的一轮）做完了不报，所以一件事只说一遍“做完了”，直到你再给它发消息。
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

log = logging.getLogger("fridge.claude")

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
        rows = [_row(r) for r in conn.execute("SELECT * FROM claude_sessions").fetchall()]
    if not include_hidden:
        rows = [s for s in rows if s.active or s.stale or now - s.updated_at < HIDE_AFTER_S]
    order = {WAITING: 0, WORKING: 1, DONE: 2, IDLE: 3}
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
        n = conn.execute("DELETE FROM claude_sessions WHERE updated_at < ?", (boot,)).rowcount
    if n:
        log.info("forgot %d Claude Code sessions from before this boot", n)
    return n


# ---------------------------------------------------------------- 钩子事件

def handle(payload: dict[str, Any], event: str | None = None) -> None:
    event = str(payload.get("hook_event_name") or event or "")
    sid = str(payload.get("session_id") or "")[:80]
    if not sid or not event:
        return
    now = time.time()
    with _lock, db.connect() as conn:
        r = conn.execute("SELECT * FROM claude_sessions WHERE id = ?", (sid,)).fetchone()
        if event == "SessionEnd":
            conn.execute("DELETE FROM claude_sessions WHERE id = ?", (sid,))
            return
        if r is None:
            conn.execute("""INSERT INTO claude_sessions(id, project, state, started_at, state_since, updated_at)
                            VALUES(?, ?, ?, ?, ?, ?)""", (sid, project_label(payload.get("cwd")), IDLE, now, now, now))
            r = conn.execute("SELECT * FROM claude_sessions WHERE id = ?", (sid,)).fetchone()
        s = _row(r)
        state, message, turn_started, notified, by_user = s.state, s.message, s.turn_started, s.notified, s.by_user
        if event == "UserPromptSubmit":
            state, message, turn_started, notified = WORKING, None, now, False
            by_user = prompt_from_user(payload.get("prompt"))
        elif event in ("PostToolUse", "PostToolUseFailure"):
            if state == DONE and now - s.state_since < LATE_EVENT_S:
                pass  # 钩子在后台跑，上一轮最后一次工具调用的事件可能比 Stop 晚到：不算新一轮
            elif state == WAITING:  # 刚批准了权限：还是同一轮
                state, message = WORKING, None
                turn_started = turn_started or now
            elif state != WORKING:  # 没有提交事件就开始了新一轮：会话自己醒过来的（或者漏了开头），做完了不报
                state, message, turn_started, by_user = WORKING, None, now, False
        elif event == "Notification":
            # 做完以后过一会儿 Claude Code 会提示“在等你输入”，那不算等你确认
            if state in (WORKING, WAITING):
                if state != WAITING:
                    notified = False
                state = WAITING
                message = str(payload.get("message") or "")[:120] or None
        elif event == "Stop":
            state, message = DONE, None
        elif event == "SessionStart":
            pass  # 只是登记一下（新开 / 恢复 / 清空）
        state_since = now if state != s.state else s.state_since
        conn.execute("""UPDATE claude_sessions SET state = ?, message = ?, turn_started = ?, state_since = ?,
                        updated_at = ?, notified = ?, by_user = ? WHERE id = ?""",
                     (state, message, turn_started, state_since, now, int(notified), int(by_user), sid))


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
                conn.executemany("UPDATE claude_sessions SET notified = 1 WHERE id = ?", [(s.id,) for s in due])
            _notice(text)
            return text
        if any(s.active for s in all_s):
            return None
        last = _kv_get("claude_done_notice")
        finished = [s for s in all_s if s.state == DONE and s.state_since > last]
        long_ones = [s for s in finished if s.by_user and s.turn_started
                     and s.state_since - s.turn_started >= DONE_NOTIFY_MIN_WORK_S]
        if not long_ones or now - max(s.state_since for s in finished) < DONE_SETTLE_S:
            return None
        db.cache_put("claude_done_notice", now, "{}")
        text = (f"{_names(long_ones)[0]} 做完了。" if len(all_s) <= 1
                else "所有 Claude Code 会话都做完了。")
        _notice(text)
        return text


def _names(items: list[Session]) -> list[str]:
    return [s.project for s in items]


def _notice(text: str) -> None:
    nid = "cc-" + secrets.token_hex(5)
    with db.connect() as conn:
        conn.execute("UPDATE notices SET delivered = 1 WHERE delivered = 0")  # 旧的作废，只送最新的
        conn.execute("INSERT INTO notices(id, kind, text, created_at, created_ts) VALUES(?, 'claude', ?, ?, ?)",
                     (nid, text, db.now_iso(), time.time()))
    db.log_event("claude", None, text, {"notice": nid})
    log.info("claude notice %s: %s", nid, text)  # 设备取走后亮屏显示 Claude 页（不出声）


def pending_notice() -> dict[str, Any] | None:
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM notices WHERE delivered = 0 AND created_ts >= ? ORDER BY created_ts DESC "
                         "LIMIT 1", (time.time() - NOTICE_TTL_S,)).fetchone()
    return dict(r) if r else None


def get_notice(nid: str) -> dict[str, Any] | None:
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM notices WHERE id = ?", (nid,)).fetchone()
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
                log.warning("claude check failed: %s", exc)
            time.sleep(interval_s)

    threading.Thread(target=loop, name="claude-watch", daemon=True).start()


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
    elif done:
        mood = DONE
    elif ss:
        mood = IDLE
    else:
        mood = "none"
    return Summary(ss, working, waiting, done, idle, mood)


def debug_dump() -> str:
    return json.dumps([s.__dict__ for s in sessions(include_hidden=True)], ensure_ascii=False, default=str)
