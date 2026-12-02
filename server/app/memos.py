"""备忘录：语音记下的事情（AI 整理出标题和正文），可以用语音查询、修改、删除。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Literal

from pydantic import BaseModel, Field

from . import db
from .inventory import ApplyResult

PROMPT_LIMIT = 80        # 最多把多少条备忘放进 AI 上下文
PROMPT_BODY_CHARS = 240  # 每条正文最多放多少字


class MemoOp(BaseModel):
    """一条备忘改动。"""

    action: Literal["add", "update", "delete"] = Field(description="add=新记一条；update=修改已有备忘；delete=删除")
    memo_id: int | None = Field(default=None, description="update/delete 时填已有备忘的 id")
    title: str | None = Field(default=None, description="简短标题（10 字以内），add 时必填")
    body: str | None = Field(default=None, description="正文：把用户说的内容整理通顺，保留所有细节（地点、数字、人名）")


@dataclass
class Memo:
    id: int
    title: str
    body: str
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, r: Any) -> "Memo":
        return cls(id=r["id"], title=r["title"], body=r["body"], created_at=r["created_at"],
                   updated_at=r["updated_at"])


def list_memos(limit: int | None = None) -> list[Memo]:
    sql = "SELECT * FROM memos WHERE deleted = 0 ORDER BY updated_at DESC, id DESC"
    args: tuple = ()
    if limit:
        sql += " LIMIT ?"
        args = (limit,)
    with db.connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [Memo.from_row(r) for r in rows]


def get(memo_id: int) -> Memo | None:
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM memos WHERE id = ? AND deleted = 0", (memo_id,)).fetchone()
    return Memo.from_row(r) if r else None


def add(title: str, body: str) -> int:
    stamp = db.now_iso()
    with db.connect() as conn:
        cur = conn.execute("INSERT INTO memos(title, body, created_at, updated_at) VALUES(?, ?, ?, ?)",
                           (title.strip()[:40] or body.strip()[:12], body.strip(), stamp, stamp))
        return int(cur.lastrowid)


def update(memo_id: int, title: str | None, body: str | None) -> None:
    m = get(memo_id)
    if m is None:
        return
    with db.connect() as conn:
        conn.execute("UPDATE memos SET title = ?, body = ?, updated_at = ? WHERE id = ?",
                     ((title or m.title).strip()[:40], (body if body is not None else m.body).strip(),
                      db.now_iso(), memo_id))


def delete(memo_id: int) -> None:
    with db.connect() as conn:
        conn.execute("UPDATE memos SET deleted = 1, updated_at = ? WHERE id = ?", (db.now_iso(), memo_id))


def for_prompt() -> list[dict[str, Any]]:
    return [{"id": m.id, "title": m.title, "body": m.body[:PROMPT_BODY_CHARS],
             "updated": m.updated_at[:16].replace("T", " ")} for m in list_memos(PROMPT_LIMIT)]


def apply_ops(ops: Iterable[MemoOp]) -> ApplyResult:
    result = ApplyResult()
    for op in ops:
        if op.action == "add":
            body = (op.body or "").strip()
            if not body:
                result.skipped.append("内容为空的备忘")
                continue
            add(op.title or body[:12], body)
            result.changes.append(f"+ 备忘 {(op.title or body[:12]).strip()}")
            continue
        m = get(op.memo_id) if op.memo_id is not None else None
        if m is None and op.title:
            ms = [x for x in list_memos() if x.title == op.title.strip()]
            m = ms[0] if len(ms) == 1 else None
        if m is None:
            result.skipped.append(f"没找到备忘“{op.title or op.memo_id}”")
            continue
        if op.action == "delete":
            delete(m.id)
            result.changes.append(f"− 备忘 {m.title}")
        else:
            update(m.id, op.title, op.body)
            result.changes.append(f"✎ 备忘 {(op.title or m.title).strip()}")
    return result
