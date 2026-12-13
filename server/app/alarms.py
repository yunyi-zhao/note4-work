"""提醒调度：把“要响铃的待办”和“计时器阶段结束”汇总成设备要响铃的时刻列表。

每个提醒有稳定的 id（同一条重复待办的每一次都不同）。设备响铃后回报 done / snooze / dismiss，
回报过的 id 不会再出现在列表里。

没人按键（60 秒后自己停了）的待办提醒，设备每隔 alarm_repeat_minutes（默认 5）分钟再响一次，一共最多响
alarm_max_rings（默认 3）次；还没人确认就先不响了（待办留着）。按键确认、说“做完了”、在网页 / 小程序里勾掉的不再响。
再响之前设备先同步一次，已经确认掉的就不响了。计时器只响一次。
2026-12-05 以前没有次数限制，一直响到过点 60 分钟（每 5 分钟一次，最多 13 次），用户嫌太烦。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from . import clock, db, timers, todos

# 过了点还留在列表里多久：设备那会儿没电、在重启、连不上网，回来后 60 分钟内照样补响；没人确认的提醒也在这段时间里
# 每隔几分钟再响（以前只留 2 分钟，2026-11-29 22:00 设备正好在装新固件，那次提醒就丢了）。和重复待办自动推到下一次的时间一致。
GRACE_S = int(todos.MISSED_GRACE.total_seconds())


def repeat_minutes() -> int:
    """没确认的提醒每隔几分钟再响；0 = 只响一次。"""
    return max(0, min(60, db.get_int_setting("alarm_repeat_minutes", 5)))


def max_rings() -> int:
    """没确认的待办提醒一共最多响几次（含第一次）。"""
    return max(1, min(12, db.get_int_setting("alarm_max_rings", 3)))


def repeat_window_s() -> int:
    """设备最多再响到过点多久（/config 的 alarm_repeat_window_s）：设备在 过点 + n × 间隔 ≤ 过点 + 这个值 时才再响，
    所以 (最多次数 - 1) × 间隔 正好是最多响这么多次。固件不用改。"""
    return min(GRACE_S, repeat_minutes() * 60 * (max_rings() - 1))


def is_last_ring(ring: int) -> bool:
    """第 ring 次再响（0 = 第一次）之后还会不会再响。"""
    return repeat_minutes() == 0 or ring + 1 >= max_rings()


@dataclass
class Alarm:
    id: str
    at: float      # epoch 秒
    title: str
    kind: str      # todo / timer
    ref_id: int

    def local(self) -> datetime:
        return datetime.fromtimestamp(self.at, clock.tz())


def _acked() -> set[str]:
    with db.connect() as conn:
        return {r["alarm_id"] for r in conn.execute("SELECT alarm_id FROM alarm_acks").fetchall()}


def upcoming(hours: float = 48, limit: int = 8) -> list[Alarm]:
    now = clock.now().timestamp()
    horizon = now + hours * 3600
    acked = _acked()
    out: list[Alarm] = []
    for t in todos.list_open():
        at = t.alarm_dt()
        if at is None:
            continue
        ts = at.timestamp()
        aid = f"todo-{t.id}-{at.strftime('%Y%m%d%H%M')}"
        if now - GRACE_S <= ts <= horizon and aid not in acked:
            out.append(Alarm(aid, ts, t.title, "todo", t.id))
    for tm in timers.recent():
        for i, ph in enumerate(tm.phases):
            aid = f"timer-{tm.id}-{i}"
            if now - GRACE_S <= ph.end <= horizon and aid not in acked:
                out.append(Alarm(aid, ph.end, ph.alarm, "timer", tm.id))
    out.sort(key=lambda a: a.at)
    return out[:limit]


_rang: set[str] = set()


def note_rang(alarm_id: str, ring: int = 0) -> None:
    """设备响铃时会来取提醒画面：记一条“响了”（没人按键、60 秒后自己停的，后端只能从这里知道它响过）。
    ring：第几次再响（0 = 第一次；设备在没人确认时每隔几分钟再响，画面请求里带着 ring=N）。"""
    key = f"{alarm_id}#{ring}"
    if key in _rang:
        return
    if len(_rang) > 500:
        _rang.clear()
    _rang.add(key)
    a = find(alarm_id)
    if a is None:
        return
    when = a.local().strftime("%H:%M")
    if ring:
        last = "；这是最后一次，再不确认就先不响了" if is_last_ring(ring) else ""
        text = f"再次响铃：{a.title}（{when}，第 {ring + 1} 次，前面都没人确认{last}）"
    else:
        late = clock.now().timestamp() - a.at
        text = f"响铃：{a.title}（{when}{f'，晚了 {int(late // 60)} 分钟' if late >= 120 else ''}）"
    db.log_event("alarm", None, text, {"alarm": alarm_id, "ring": ring})


def find(alarm_id: str) -> Alarm | None:
    for a in upcoming(hours=72, limit=50):
        if a.id == alarm_id:
            return a
    return None


def ack(alarm_id: str, action: str) -> str:
    """action: done（完成）/ snooze（稍后提醒）/ dismiss（关掉，不改待办）。返回描述。"""
    if action not in ("done", "snooze", "dismiss"):
        action = "dismiss"
    with db.connect() as conn:
        if alarm_id.startswith("off-"):
            # 设备离线时自己加的提醒（offline.py）：补交那句话时记下了它对应的真实提醒
            row = conn.execute("SELECT alarm_id FROM offline_alarms WHERE off_id = ?", (alarm_id,)).fetchone()
            if row is None:
                return "已关闭"
            alarm_id = row["alarm_id"]
        conn.execute("INSERT OR REPLACE INTO alarm_acks(alarm_id, action, at) VALUES(?, ?, ?)",
                     (alarm_id, action, db.now_iso()))
    parts = alarm_id.split("-")
    if parts[0] != "todo" or len(parts) < 3:
        return "已关闭"
    try:
        todo_id = int(parts[1])
    except ValueError:
        return "已关闭"
    if action == "done":
        try:  # id 里带着是哪一次（稍后提醒的是稍后的时间，日期不会早于那一次）
            occurrence = datetime.strptime(parts[2][:8], "%Y%m%d").date()
        except ValueError:
            occurrence = None
        return todos.complete(todo_id, occurrence) or "已完成"
    if action == "snooze":
        minutes = db.get_int_setting("snooze_minutes", 10)
        todos.snooze(todo_id, minutes)
        return f"{minutes} 分钟后再提醒"
    t = todos.get(todo_id)
    if t and t.repeat == "none":
        # 关掉一次性提醒：保留待办，不再响
        todos.update(todo_id, remind=0)
    return "已关闭"
