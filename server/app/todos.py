"""待办和提醒。

- 有日期 + 时间 + remind 的待办会在设备上响铃；只有日期的显示在“今天 / 明天”里，不响铃。
- 重复（每天 / 工作日 / 每周 / 每月 / 每年）：完成一次就推到下一次；错过且没人确认的，
  超过 60 分钟（稍后提醒的从稍后的时间算）也自动推到下一次，不会越积越多。这 60 分钟里设备每隔几分钟再响一次
  （alarm_repeat_minutes，见 alarms.py），一共最多响 alarm_max_rings（默认 3）次，还没人确认就先不响了。
  自动推过去以后再说“做完了”，算刚过去的那一次，不会把下一次也跳过（见 complete）。
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Literal

from pydantic import BaseModel, Field

from . import clock, db
from .inventory import ApplyResult

REPEATS = {"none": "", "daily": "每天", "workdays": "工作日", "weekly": "每周", "monthly": "每月", "yearly": "每年"}
MISSED_GRACE = timedelta(minutes=60)


class TodoOp(BaseModel):
    """一条待办 / 提醒改动。"""

    action: Literal["add", "update", "complete", "delete"] = Field(
        description="add=新建；update=改已有待办；complete=标记完成（重复待办会推到下一次）；delete=删除")
    todo_id: int | None = Field(default=None, description="update/complete/delete 时填已有待办的 id")
    title: str = Field(description="待办内容，简短，例如“起床”“买牛奶”“给妈妈打电话”")
    due_date: str | None = Field(default=None, description="日期 YYYY-MM-DD；没说日期就 null")
    due_time: str | None = Field(default=None, description="时间 HH:MM（24 小时制）；没说时间就 null")
    remind: bool = Field(default=False, description="到点要不要响铃提醒；“提醒我…”或说了具体时间的一般为 true")
    repeat: Literal["none", "daily", "workdays", "weekly", "monthly", "yearly"] = Field(
        default="none", description="重复规则；“每天/每周一/工作日/每月/每年”")
    note: str | None = Field(
        default=None,
        description="用户额外说的细节（地点、要带的东西、联系人等）；不要复述原话、不要写你怎么理解或估算的时间，没有就 null")


@dataclass
class Todo:
    id: int
    title: str
    note: str | None
    due_date: str | None
    due_time: str | None
    remind: bool
    repeat: str
    done: bool
    snooze_until: str | None
    last_done: str | None = None   # 重复待办：最近完成的那一次的日期
    created_at: str | None = None

    @classmethod
    def from_row(cls, r: Any) -> "Todo":
        keys = r.keys()
        return cls(id=r["id"], title=r["title"], note=r["note"], due_date=r["due_date"],
                   due_time=r["due_time"], remind=bool(r["remind"]), repeat=r["repeat"] or "none",
                   done=bool(r["done"]), snooze_until=r["snooze_until"],
                   last_done=r["last_done"] if "last_done" in keys else None,
                   created_at=r["created_at"] if "created_at" in keys else None)

    def snoozed_dt(self) -> datetime | None:
        if not self.snooze_until:
            return None
        try:
            s = datetime.fromisoformat(self.snooze_until)
        except ValueError:
            return None
        return s if s.tzinfo is not None else s.replace(tzinfo=clock.tz())

    def due_dt(self) -> datetime | None:
        return clock.parse_local(self.due_date, self.due_time)

    def alarm_dt(self) -> datetime | None:
        if not self.remind or self.done or not self.due_time:
            return None
        due = self.due_dt()
        snoozed = self.snoozed_dt()
        if snoozed is not None and (due is None or snoozed > due):
            return snoozed
        return due

    def overdue(self, now: datetime | None = None) -> bool:
        now = now or clock.now()
        if self.done or not self.due_date:
            return False
        if self.due_time:
            due = self.due_dt()
            return due is not None and due < now
        return date.fromisoformat(self.due_date) < now.date()

    def due_text(self, on: date | None = None) -> str:
        """“今天 07:00”“明天”“每天 22:00”“12月3日”。"""
        if not self.due_date:
            return REPEATS.get(self.repeat, "")
        d = date.fromisoformat(self.due_date)
        t = ""
        if self.due_time:
            dt = self.due_dt()
            t = clock.fmt_hm(dt) if dt else self.due_time
        if self.repeat != "none":
            if self.repeat == "weekly":
                prefix = "每" + clock.weekday_cn(d)
            elif self.repeat == "monthly":
                prefix = f"每月{d.day}日"
            elif self.repeat == "yearly":
                prefix = f"每年{d.month}月{d.day}日"
            else:
                prefix = REPEATS[self.repeat]
            return f"{prefix} {t}".strip()
        return f"{clock.relative_day(d, on)} {t}".strip()

    def to_prompt(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "date": self.due_date, "time": self.due_time,
                "remind": self.remind, "repeat": self.repeat, "note": self.note}


# ---------------------------------------------------------------- recurrence

def next_date(d: date, repeat: str) -> date:
    if repeat == "daily":
        return d + timedelta(days=1)
    if repeat == "workdays":
        n = d + timedelta(days=1)
        while n.weekday() >= 5:
            n += timedelta(days=1)
        return n
    if repeat == "weekly":
        return d + timedelta(days=7)
    if repeat == "monthly":
        y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
        return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))
    if repeat == "yearly":
        y = d.year + 1
        return date(y, d.month, min(d.day, calendar.monthrange(y, d.month)[1]))
    return d


def prev_date(d: date, repeat: str) -> date:
    """next_date 反过来：上一次是哪天（每月 31 号这种被截短过的，按截短后的算，够用）。"""
    if repeat == "daily":
        return d - timedelta(days=1)
    if repeat == "workdays":
        p = d - timedelta(days=1)
        while p.weekday() >= 5:
            p -= timedelta(days=1)
        return p
    if repeat == "weekly":
        return d - timedelta(days=7)
    if repeat == "monthly":
        y, m = (d.year - 1, 12) if d.month == 1 else (d.year, d.month - 1)
        return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))
    if repeat == "yearly":
        y = d.year - 1
        return date(y, d.month, min(d.day, calendar.monthrange(y, d.month)[1]))
    return d


def _roll_forward(t: Todo, now: datetime) -> str | None:
    """重复待办错过太久就推到下一次；返回新的日期（没变返回 None）。"""
    if t.repeat == "none" or not t.due_date or t.done:
        return None
    d = date.fromisoformat(t.due_date)
    changed = False
    snoozed = t.snoozed_dt()
    for _ in range(4000):
        due = clock.parse_local(d.isoformat(), t.due_time)
        if due is None:
            return None
        if not changed and snoozed is not None and snoozed > due:
            due = snoozed  # 稍后提醒了：从稍后的时间算，不然连按几次“稍后”提醒就被推没了
        limit = due + MISSED_GRACE if t.due_time else datetime.combine(
            d + timedelta(days=1), datetime.min.time(), tzinfo=clock.tz())
        if limit > now:
            break
        d = next_date(d, t.repeat)
        changed = True
    return d.isoformat() if changed else None


def roll_repeating() -> None:
    now = clock.now()
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM todos WHERE deleted = 0 AND done = 0 AND repeat != 'none'").fetchall()
        for r in rows:
            new = _roll_forward(Todo.from_row(r), now)
            if new:
                conn.execute("UPDATE todos SET due_date = ?, snooze_until = NULL, updated_at = ? WHERE id = ?",
                             (new, db.now_iso(), r["id"]))


# ---------------------------------------------------------------- queries

def _sort_key(t: Todo, now: datetime) -> tuple:
    due = t.due_dt()
    if due is None and t.due_date is None:
        return (3, "", t.id)
    if t.overdue(now):
        return (0, due.isoformat() if due else t.due_date, t.id)
    return (1, (due.isoformat() if due else (t.due_date + "T23:59")), t.id)


def list_open() -> list[Todo]:
    roll_repeating()
    now = clock.now()
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM todos WHERE deleted = 0 AND done = 0").fetchall()
    return sorted((Todo.from_row(r) for r in rows), key=lambda t: _sort_key(t, now))


def list_done(limit: int = 20) -> list[Todo]:
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM todos WHERE deleted = 0 AND done = 1 ORDER BY done_at DESC LIMIT ?",
                            (limit,)).fetchall()
    return [Todo.from_row(r) for r in rows]


def get(todo_id: int) -> Todo | None:
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM todos WHERE id = ? AND deleted = 0", (todo_id,)).fetchone()
    return Todo.from_row(r) if r else None


def today_items(on: date | None = None) -> list[Todo]:
    """首页“今天”：今天到期的、过期未完成的。"""
    on = on or clock.today()
    out = []
    for t in list_open():
        if t.due_date and date.fromisoformat(t.due_date) <= on:
            out.append(t)
    return out


@dataclass
class PlanEntry:
    todo: Todo
    day: date
    overdue: bool = False  # 以前就该做、还没完成的（放在今天里）
    done: bool = False     # 重复待办今天已经做过的那一次

    def at(self) -> datetime | None:
        return clock.parse_local(self.day.isoformat(), self.todo.due_time) if self.todo.due_time else None


def agenda(start: date | None = None, days: int = 7) -> dict[date, list[PlanEntry]]:
    """工作计划页：从 start 起 days 天，每天有哪些事。重复待办展开成每一次；过期没做完的放进第一天。
    重复待办过了点会自动推到下一次（或者做完了），刚过去的那一次如果在 start 当天，也照样列出来（做完的标 done）。
    每天里有时间的按时间排在前面，没时间的（全天）排在后面。"""
    start = start or clock.today()
    end = start + timedelta(days=days)
    out: dict[date, list[PlanEntry]] = {start + timedelta(days=i): [] for i in range(days)}
    for t in list_open():
        if not t.due_date:
            continue
        try:
            d = date.fromisoformat(t.due_date)
        except ValueError:
            continue
        if t.repeat == "none":
            if d < start:
                out[start].append(PlanEntry(t, start, overdue=True))
            elif d < end:
                out[d].append(PlanEntry(t, d))
            continue
        prev = prev_date(d, t.repeat)
        created = (t.created_at or "")[:10]
        if prev == start and prev < d and (not created or created <= prev.isoformat()):
            out[start].append(PlanEntry(t, prev, done=t.last_done == prev.isoformat()))
        for _ in range(400):  # 展开到 end 为止；防止坏数据死循环
            if d >= end:
                break
            if d >= start:
                out[d].append(PlanEntry(t, d))
            nd = next_date(d, t.repeat)
            if nd <= d:
                break
            d = nd
    for entries in out.values():
        entries.sort(key=lambda e: (not e.overdue, e.todo.due_time is None, e.todo.due_time or "", e.todo.id))
    return out


# ---------------------------------------------------------------- changes

def _valid_date(s: str | None) -> str | None:
    if not s:
        return None
    try:
        return date.fromisoformat(s.strip()[:10]).isoformat()
    except ValueError:
        return None


def _valid_time(s: str | None) -> str | None:
    if not s:
        return None
    try:
        hh, mm = (int(x) for x in s.strip()[:5].split(":"))
        if 0 <= hh < 24 and 0 <= mm < 60:
            return f"{hh:02d}:{mm:02d}"
    except ValueError:
        pass
    return None


def _occurs_at(t: Todo, d: date) -> datetime:
    return clock.parse_local(d.isoformat(), t.due_time) or datetime.combine(d, datetime.min.time(), tzinfo=clock.tz())


def _which_occurrence(t: Todo, now: datetime, occurrence: date | None) -> date | None:
    """这次“完成”算哪一次：due_date（下一次）还是刚过去、被自动推走但还没完成的上一次。都不是返回 None。

    例：每天 22:00 吃维生素，23:32 说“今天的吃过了”——22:30 时已经自动推到明天，
    这时算今天那次，明天的照常提醒（以前会直接推到后天，明天就不响了）。"""
    due = date.fromisoformat(t.due_date or "")
    last = date.fromisoformat(t.last_done) if t.last_done else None
    if occurrence is not None:  # 设备响铃时按的“完成”：提醒 id 里带着是哪一次
        if occurrence >= due:
            return due
        return occurrence if last is None or last < occurrence else None
    candidates: list[tuple[float, date]] = []
    if due <= now.date():  # 今天的（还没到点也算，提前做完）
        candidates.append((abs((now - _occurs_at(t, due)).total_seconds()), due))
    prev = prev_date(due, t.repeat)
    created = date.fromisoformat(t.created_at[:10]) if t.created_at else None
    if prev < due and (created is None or prev >= created) and (last is None or last < prev):
        at = _occurs_at(t, prev)
        if at <= now:
            candidates.append(((now - at).total_seconds(), prev))
    return min(candidates)[1] if candidates else None  # 两个都像：算离现在近的那次


def complete(todo_id: int, occurrence: date | None = None) -> str | None:
    """完成一次；重复的推到下一次（同一次说两遍不会再往后推）。返回描述。"""
    roll_repeating()
    t = get(todo_id)
    if t is None:
        return None
    stamp = db.now_iso()
    with db.connect() as conn:
        if t.repeat != "none" and t.due_date:
            due = date.fromisoformat(t.due_date)
            which = _which_occurrence(t, clock.now(), occurrence)
            if which is None:
                return f"✓ {t.title}（这次已经记过了，下次 {due.month}月{due.day}日）"
            if which < due:
                conn.execute("UPDATE todos SET last_done = ?, updated_at = ? WHERE id = ?",
                             (which.isoformat(), stamp, todo_id))
                return f"✓ {t.title}（{which.month}月{which.day}日那次；下次 {due.month}月{due.day}日照常提醒）"
            nd = next_date(due, t.repeat)
            conn.execute("UPDATE todos SET due_date = ?, last_done = ?, snooze_until = NULL, updated_at = ? "
                         "WHERE id = ?", (nd.isoformat(), due.isoformat(), stamp, todo_id))
            return f"✓ {t.title}（下次 {nd.month}月{nd.day}日）"
        conn.execute("UPDATE todos SET done = 1, done_at = ?, snooze_until = NULL, updated_at = ? WHERE id = ?",
                     (stamp, stamp, todo_id))
    return f"✓ {t.title}"


def snooze(todo_id: int, minutes: int) -> None:
    until = (clock.now() + timedelta(minutes=minutes)).replace(second=0, microsecond=0)
    with db.connect() as conn:
        conn.execute("UPDATE todos SET snooze_until = ?, updated_at = ? WHERE id = ?",
                     (until.isoformat(), db.now_iso(), todo_id))


def delete(todo_id: int) -> None:
    with db.connect() as conn:
        conn.execute("UPDATE todos SET deleted = 1, updated_at = ? WHERE id = ?", (db.now_iso(), todo_id))


def add(title: str, due_date: str | None = None, due_time: str | None = None, remind: bool = False,
        repeat: str = "none", note: str | None = None) -> int:
    stamp = db.now_iso()
    due_date = _valid_date(due_date)
    due_time = _valid_time(due_time)
    if due_time and not due_date:
        # 只说了时间：今天这个点还没过就是今天，过了就是明天
        now = clock.now()
        hh, mm = (int(x) for x in due_time.split(":"))
        d = now.date() if (hh, mm) > (now.hour, now.minute) else now.date() + timedelta(days=1)
        due_date = d.isoformat()
    repeat = repeat if repeat in REPEATS else "none"
    if repeat != "none" and not due_date:
        due_date = clock.today().isoformat()
    with db.connect() as conn:
        cur = conn.execute(
            """INSERT INTO todos(title, note, due_date, due_time, remind, repeat, created_at, updated_at)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
            (title.strip()[:60], note, due_date, due_time, int(bool(remind and due_time)), repeat, stamp, stamp))
        return int(cur.lastrowid)


def update(todo_id: int, **fields: Any) -> None:
    allowed = {"title", "note", "due_date", "due_time", "remind", "repeat"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    sets["updated_at"] = db.now_iso()
    sets["snooze_until"] = None
    cols = ", ".join(f"{k} = ?" for k in sets)
    with db.connect() as conn:
        conn.execute(f"UPDATE todos SET {cols} WHERE id = ?", (*sets.values(), todo_id))


def _find(conn_rows: list[Any], op: TodoOp) -> Todo | None:
    for r in conn_rows:
        if op.todo_id is not None and r["id"] == op.todo_id:
            return Todo.from_row(r)
    title = (op.title or "").strip()
    matches = [r for r in conn_rows if r["title"] == title] or [r for r in conn_rows if title and title in r["title"]]
    return Todo.from_row(matches[0]) if len(matches) == 1 else None


def apply_ops(ops: Iterable[TodoOp]) -> ApplyResult:
    result = ApplyResult()
    for i, op in enumerate(ops):
        if op.action == "add":
            title = (op.title or "").strip()
            if not title:
                result.skipped.append("缺少内容的待办")
                continue
            tid = add(title, op.due_date, op.due_time, op.remind, op.repeat, op.note)
            result.created[i] = tid
            t = get(tid)
            when = t.due_text() if t else ""
            bell = " 🔔" if t and t.remind else ""
            result.changes.append(f"+ 待办 {title}" + (f" · {when}" if when else "") + bell)
            continue
        with db.connect() as conn:
            rows = conn.execute("SELECT * FROM todos WHERE deleted = 0 AND done = 0").fetchall()
        t = _find(rows, op)
        if t is None:
            result.skipped.append(f"没找到待办“{op.title or op.todo_id}”")
            continue
        if op.action == "complete":
            result.changes.append(complete(t.id) or f"✓ {t.title}")
        elif op.action == "delete":
            delete(t.id)
            result.changes.append(f"− 待办 {t.title}")
        else:
            fields: dict[str, Any] = {}
            if op.title and op.title.strip() != t.title:
                fields["title"] = op.title.strip()[:60]
            if _valid_date(op.due_date):
                fields["due_date"] = _valid_date(op.due_date)
            if _valid_time(op.due_time):
                fields["due_time"] = _valid_time(op.due_time)
            if op.repeat != "none" or t.repeat != "none":
                fields["repeat"] = op.repeat
            fields["remind"] = int(bool(op.remind and (fields.get("due_time") or t.due_time)))
            if op.note is not None:
                fields["note"] = op.note
            update(t.id, **fields)
            result.created[i] = t.id  # 改了时间的提醒：设备离线时按新时间响过，补交后对得上（offline.py）
            nt = get(t.id)
            result.changes.append(f"✎ 待办 {nt.title if nt else t.title}" + (f" · {nt.due_text()}" if nt else ""))
    return result
