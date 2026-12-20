"""按用户选择把旧工作版的计划、待办和备忘复制到新的移动库。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from . import db, product


def import_work(source: Path, folder: Path) -> tuple[int, int]:
    """只读旧工作库，不复制凭据、设备、固件、聊天记录，也不合并到已有移动库。"""
    if not (folder / product.DATA_MARKER).is_file():
        raise ValueError("请先选择安装时初始化的移动数据文件夹")
    dest = folder / product.DB_NAME
    if dest.exists():
        raise FileExistsError("移动数据库已存在，未导入或覆盖任何数据")
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as old:
        old.execute("BEGIN")
        if old.execute("SELECT value FROM settings WHERE key='profile'").fetchone() != ("work",):
            raise ValueError("来源未标记为工作版，不能导入家用库")
        # 两个版本保留同一套待办 ID 和重复规则。提醒确认记录也跟着复制，避免再次提醒。
        dest.touch(mode=0o600, exist_ok=False)
        try:
            with closing(sqlite3.connect(dest)) as new, new:
                new.executescript(db.SCHEMA)
                counts = []
                for table in ("todos", "memos"):
                    available = {col[1] for col in old.execute(f"PRAGMA table_info({table})")}
                    names = [col[1] for col in new.execute(f"PRAGMA table_info({table})")]
                    if set(names) - available - {"last_done"}:
                        raise ValueError(f"旧工作库的 {table} 表不完整")
                    fields = [key for key in names if key in available]
                    columns = ",".join(fields)
                    binds = ",".join("?" for _ in fields)
                    rows = old.execute(f"SELECT {columns} FROM {table} WHERE deleted=0")
                    result = new.executemany(f"INSERT INTO {table} ({columns}) VALUES ({binds})", rows)
                    counts.append(result.rowcount)
                new.executemany(
                    "INSERT INTO alarm_acks (alarm_id, action, at) VALUES (?, ?, ?)",
                    old.execute("SELECT alarm_id, action, at FROM alarm_acks WHERE alarm_id LIKE 'todo-%'"),
                )
                new.execute("INSERT INTO settings VALUES ('profile', 'work')")
                return counts[0], counts[1]
        except BaseException:
            dest.unlink(missing_ok=True)  # 仅撤销本次独占创建的空库
            raise
