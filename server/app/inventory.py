"""库存读写和到期计算。语音和网页的改动最终都走 apply_ops，保证同一套校验规则。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Iterable, Literal

from pydantic import BaseModel, Field

from . import clock, db

LOCATIONS = ("冷藏", "冷冻", "其他")


def today() -> date:
    return clock.today()


def weekday_cn(d: date) -> str:
    return clock.weekday_cn(d)


@dataclass
class Item:
    id: int
    name: str
    quantity: float | None
    unit: str | None
    location: str
    added_on: str
    expires_on: str | None
    expiry_estimated: bool
    note: str | None

    @classmethod
    def from_row(cls, row: Any) -> "Item":
        return cls(
            id=row["id"], name=row["name"], quantity=row["quantity"], unit=row["unit"],
            location=row["location"], added_on=row["added_on"], expires_on=row["expires_on"],
            expiry_estimated=bool(row["expiry_estimated"]), note=row["note"],
        )

    def days_left(self, on: date | None = None) -> int | None:
        if not self.expires_on:
            return None
        try:
            exp = date.fromisoformat(self.expires_on)
        except ValueError:
            return None
        return (exp - (on or today())).days

    def qty_text(self) -> str:
        if self.quantity is None:
            return ""
        q = self.quantity
        num = str(int(q)) if float(q).is_integer() else f"{q:g}"
        return f"{num}{self.unit or ''}"

    def to_dict(self, on: date | None = None) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "quantity": self.quantity, "unit": self.unit,
            "location": self.location, "added_on": self.added_on, "expires_on": self.expires_on,
            "expiry_estimated": self.expiry_estimated, "note": self.note,
            "days_left": self.days_left(on),
        }


def days_text(days: int | None) -> str:
    if days is None:
        return "未知"
    if days < 0:
        return f"过期{-days}天"
    if days == 0:
        return "今天到期"
    if days == 1:
        return "明天到期"
    return f"剩{days}天"


def _sort_key(item: Item) -> tuple[int, str, int]:
    d = item.days_left()
    return (0 if d is not None else 1, item.expires_on or "", item.id)


def list_items() -> list[Item]:
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM items WHERE status = 'active'").fetchall()
    return sorted((Item.from_row(r) for r in rows), key=_sort_key)


def get_item(item_id: int) -> Item | None:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM items WHERE id = ? AND status = 'active'", (item_id,)).fetchone()
    return Item.from_row(row) if row else None


def expiring(items: Iterable[Item], warn_days: int, on: date | None = None) -> list[Item]:
    out = []
    for it in items:
        d = it.days_left(on)
        if d is not None and d <= warn_days:
            out.append(it)
    return out


def counts_by_location(items: Iterable[Item]) -> dict[str, int]:
    counts = {loc: 0 for loc in LOCATIONS}
    for it in items:
        counts[it.location if it.location in counts else "其他"] += 1
    return counts


# ---------------------------------------------------------------- operations

class ItemOp(BaseModel):
    """一条库存改动。语音（Claude 结构化输出）和网页表单共用这个格式。"""

    action: Literal["add", "update", "remove"] = Field(
        description="add=新放进冰箱；update=改已有物品（数量、到期日、位置等）；remove=吃完/扔掉/拿走")
    item_id: int | None = Field(
        default=None, description="update/remove 时必须填库存里已有物品的 id；add 时为 null")
    name: str = Field(description="食物名称，简短，例如“牛奶”“鸡蛋”“剩米饭”")
    quantity: float | None = Field(default=None, description="数量；update 时填改后的总数量；不知道就 null")
    unit: str | None = Field(default=None, description="单位，例如 盒、个、袋、斤、瓶；不知道就 null")
    location: Literal["冷藏", "冷冻", "其他"] | None = Field(
        default=None, description="存放位置；add 时没说就按食物常识判断")
    expires_on: str | None = Field(default=None, description="到期日期，格式 YYYY-MM-DD")
    expiry_estimated: bool = Field(
        default=False, description="到期日是你按常识估算的（用户没说具体日期）则为 true")
    note: str | None = Field(default=None, description="其他备注，没有就 null")


@dataclass
class ApplyResult:
    changes: list[str] = field(default_factory=list)  # 给屏幕和网页看的简短描述
    skipped: list[str] = field(default_factory=list)
    created: dict[int, int] = field(default_factory=dict)  # 第几个改动 → 新建（或改了时间）的 id（离线补交对提醒、小票撤销用）


def _valid_date(s: str | None) -> str | None:
    if not s:
        return None
    try:
        return date.fromisoformat(s.strip()[:10]).isoformat()
    except ValueError:
        return None


def _fmt_date(s: str | None, estimated: bool) -> str:
    if not s:
        return ""
    d = date.fromisoformat(s)
    return f"{d.month}月{d.day}日到期" + ("(估)" if estimated else "")


def apply_ops(ops: Iterable[ItemOp]) -> ApplyResult:
    result = ApplyResult()
    stamp = db.now_iso()
    with db.connect() as conn:
        for i, op in enumerate(ops):
            name = (op.name or "").strip()[:40]
            location = op.location if op.location in LOCATIONS else None
            expires = _valid_date(op.expires_on)
            qty = op.quantity if op.quantity is None or op.quantity >= 0 else None
            unit = (op.unit or "").strip()[:8] or None

            if op.action == "add":
                if not name:
                    result.skipped.append("缺少名称的新增")
                    continue
                cur = conn.execute(
                    """INSERT INTO items(name, quantity, unit, location, added_on, expires_on,
                       expiry_estimated, note, status, updated_at)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)""",
                    (name, qty, unit, location or "冷藏", today().isoformat(), expires,
                     int(bool(op.expiry_estimated and expires)), op.note, stamp),
                )
                result.created[i] = int(cur.lastrowid)
                q = f" ×{qty:g}{unit or ''}" if qty is not None else ""
                when = _fmt_date(expires, op.expiry_estimated)
                result.changes.append(f"+ {name}{q}" + (f" · {when}" if when else ""))
                continue

            row = None
            if op.item_id is not None:
                row = conn.execute("SELECT * FROM items WHERE id = ? AND status = 'active'",
                                   (op.item_id,)).fetchone()
            if row is None and name:
                # Claude 没给 id 或给错时，按名称找唯一匹配的在库物品
                rows = conn.execute("SELECT * FROM items WHERE status = 'active' AND name = ?",
                                    (name,)).fetchall()
                row = rows[0] if len(rows) == 1 else None
            if row is None:
                result.skipped.append(f"没找到“{name or op.item_id}”")
                continue
            item = Item.from_row(row)

            if op.action == "remove" or (op.action == "update" and qty is not None and qty <= 0):
                conn.execute("UPDATE items SET status = 'consumed', updated_at = ? WHERE id = ?",
                             (stamp, item.id))
                result.changes.append(f"− {item.name}")
                continue

            new_qty = qty if qty is not None else item.quantity
            new_unit = unit or item.unit
            new_loc = location or item.location
            new_exp = expires or item.expires_on
            new_est = bool(op.expiry_estimated) if expires else item.expiry_estimated
            new_note = op.note if op.note is not None else item.note
            conn.execute(
                """UPDATE items SET quantity = ?, unit = ?, location = ?, expires_on = ?,
                   expiry_estimated = ?, note = ?, updated_at = ? WHERE id = ?""",
                (new_qty, new_unit, new_loc, new_exp, int(new_est), new_note, stamp, item.id),
            )
            parts = []
            if new_qty != item.quantity:
                old = item.qty_text() or "?"
                parts.append(f"{old}→{new_qty:g}{new_unit or ''}")
            if new_loc != item.location:
                parts.append(new_loc)
            if new_exp != item.expires_on:
                parts.append(_fmt_date(new_exp, new_est))
            result.changes.append(f"✎ {item.name}" + (f" {' '.join(parts)}" if parts else ""))
    return result


def update_item(item_id: int, name: str, quantity: float | None, unit: str | None, location: str,
                expires_on: str | None, note: str | None) -> bool:
    """网页 / 小程序里直接改一条（不经过 AI）。改了到期日就不再算“估计的”。没有这条返回 False。"""
    item = get_item(item_id)
    if item is None:
        return False
    expires_on = _valid_date(expires_on) if expires_on else None
    with db.connect() as conn:
        conn.execute(
            """UPDATE items SET name = ?, quantity = ?, unit = ?, location = ?, expires_on = ?,
               expiry_estimated = CASE WHEN ? = COALESCE(expires_on, '') THEN expiry_estimated ELSE 0 END,
               note = ?, updated_at = ? WHERE id = ?""",
            (name.strip()[:40] or item.name, quantity, (unit or "").strip() or None,
             location if location in LOCATIONS else item.location,
             expires_on, expires_on or "", (note or "").strip() or None, db.now_iso(), item_id),
        )
    return True


def delete_item(item_id: int) -> None:
    with db.connect() as conn:
        conn.execute("UPDATE items SET status = 'deleted', updated_at = ? WHERE id = ?",
                     (db.now_iso(), item_id))


def snapshot_for_prompt(items: list[Item]) -> list[dict[str, Any]]:
    on = today()
    return [
        {
            "id": it.id, "name": it.name, "quantity": it.quantity, "unit": it.unit,
            "location": it.location, "expires_on": it.expires_on,
            "expiry_estimated": it.expiry_estimated, "days_left": it.days_left(on),
            "added_on": it.added_on,
        }
        for it in items
    ]


def default_expiry(days: int) -> str:
    return (today() + timedelta(days=days)).isoformat()
