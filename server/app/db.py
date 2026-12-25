"""SQLite 存储：待办、备忘、事件日志、设备状态、Codex 会话和设置（含 API key）。

数据库默认在 server/data/fridge.db，可用环境变量 FRIDGE_DB 改到别处。
每次调用开一个短连接；SQLite 在这个规模下足够快，也避免跨线程共享连接。
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

SERVER_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB = SERVER_DIR / "data" / "fridge.db"

_init_lock = threading.Lock()
_initialized: set[str] = set()

SCHEMA = """

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    source TEXT NOT NULL,
    transcript TEXT,
    reply TEXT,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    last_seen TEXT NOT NULL,
    ip TEXT,
    battery INTEGER,
    charging INTEGER,
    firmware TEXT,
    rssi INTEGER,
    last_frame_hash TEXT,
    ssid TEXT                           -- 设备连着的 Wi-Fi（X-Ssid 头）
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    note TEXT,
    due_date TEXT,                      -- 本地日期 YYYY-MM-DD，没有就是 NULL
    due_time TEXT,                      -- 本地时间 HH:MM，没有就是 NULL
    remind INTEGER NOT NULL DEFAULT 0,  -- 到点响铃
    repeat TEXT NOT NULL DEFAULT 'none',
    done INTEGER NOT NULL DEFAULT 0,
    done_at TEXT,
    snooze_until TEXT,                  -- 稍后提醒：本地 ISO 时间
    last_done TEXT,                     -- 重复待办：最近完成的那一次的日期
    deleted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alarm_acks (
    alarm_id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversation (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,                   -- epoch 秒
    role TEXT NOT NULL,                 -- user / assistant
    text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_cache (
    key TEXT PRIMARY KEY,
    fetched_at REAL NOT NULL,
    data TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS codex_sessions (   -- 这台电脑上的 Codex 会话（见 codex_watch.py）
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    state TEXT NOT NULL,                -- working / waiting / done / idle
    message TEXT,
    started_at REAL NOT NULL,
    turn_started REAL,                  -- 这一轮开始干活的时刻
    state_since REAL NOT NULL,
    updated_at REAL NOT NULL,           -- 最后一个事件
    notified INTEGER NOT NULL DEFAULT 0, -- 这次“等你确认”已经提醒过
    turn_id TEXT NOT NULL DEFAULT '',
    by_user INTEGER NOT NULL DEFAULT 0   -- 这一轮是你发消息开始的（会话自己醒过来干的做完了不报）
);

CREATE TABLE IF NOT EXISTS notices (   -- 推给设备的 Codex 提醒：设备取走后亮屏显示 Codex 页（不出声）
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_ts REAL NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0
);

"""

# 老数据库补列（CREATE TABLE IF NOT EXISTS 不会给已有的表加列）
MIGRATIONS = (
    "ALTER TABLE devices ADD COLUMN ssid TEXT",
    "ALTER TABLE todos ADD COLUMN last_done TEXT",  # 重复待办最近完成的是哪一次（日期），见 todos.complete
)


def db_path() -> Path:
    return Path(os.environ.get("FRIDGE_DB", str(DEFAULT_DB)))


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    path = db_path()
    key = str(path)
    if key not in _initialized:
        with _init_lock:
            if key not in _initialized:
                path.parent.mkdir(parents=True, exist_ok=True)
                with sqlite3.connect(path) as conn:
                    conn.executescript(SCHEMA)
                    for sql in MIGRATIONS:
                        try:
                            conn.execute(sql)
                        except sqlite3.OperationalError:
                            pass  # 已经有这一列
                _initialized.add(key)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------- settings

DEFAULT_SETTINGS: dict[str, str] = {
    "deepseek_api_key": "",
    "sleep_seconds": "900",             # 设备用电池时多久联网同步一次（网页上新加的提醒最多晚这么久才到设备）
    "public_host": "",                  # 设备 / 手机访问用的地址，留空则自动用本机局域网 IP
    "timezone": "",                     # 留空 = 跟随这台电脑的时区
    "time_format": "24",                # 24 / 12
    "pages": "home,codex,plan,todos,memos",
    "clock_minutes": "1",               # 首页时钟多久走一次（分钟）；0 = 不走时
    "snooze_minutes": "10",
    "alarm_repeat_minutes": "5",        # 提醒没人按键确认：每隔几分钟再响一次；0 = 只响一次
    "alarm_max_rings": "3",             # 没人确认的提醒一共最多响几次（含第一次），之后先不响了（待办留着）
    "profile": "work",                  # 这个项目总是 work（db.profile() 固定返回 work）
    "mdns_name": "",                    # 设备按这个名字找后端（.local）；留空 = 第一次用时随机起一个 note4m-xxxxxx
}

PROFILES = ("home", "work")
# 工作版和家里版默认值不同的设置（数据库里没存过时用）
WORK_DEFAULTS: dict[str, str] = {}

# 旧数据库可能还保留早期版本的密钥，继续按敏感数据处理。
SECRET_KEYS = {"anthropic_api_key", "deepseek_api_key", "device_token", "web_token"}


def get_setting(key: str) -> str:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is not None:
        if key == "pages":
            # 沿用旧屏的顺序、隐藏状态，避免升级后丢掉监控页。
            return ",".join("codex" if p.strip() == "claude" else p.strip() for p in row["value"].split(","))
        return row["value"]
    if key == "device_token":
        return ensure_device_token()
    if key == "web_token":
        return ensure_web_token()
    if key in WORK_DEFAULTS and profile() == "work":
        return WORK_DEFAULTS[key]
    return DEFAULT_SETTINGS.get(key, "")


def profile() -> str:
    """这个项目只有工作版：总是 work（从墨水屏助手带过来的 home 已经不用了）。
    以前按设置 / 环境变量来，直接起后端（不经过 run_server.py）时会回落成 home，mDNS 名就成了家用版的
    note4-fridge，会和同一个局域网里的家用版后端撞名。"""
    return "work"


def apply_profile_env() -> None:
    """老接口：profile 现在固定是 work，这里只把它记进数据库（看数据库时一目了然）。"""
    if get_setting("profile") != "work":
        set_setting("profile", "work")


def set_setting(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


# 双系统笔记本：两个系统共用一个数据库，但有的设置是路径 / 地址，Windows 和 Ubuntu 上不一样（对外地址），
# 按系统分开存：<key>@nt / <key>@posix。还没分开存过的（老数据）用不带后缀的那个。
OS_SPECIFIC_KEYS = {"public_host"}


def os_key(key: str, osname: str | None = None) -> str:
    return f"{key}@{osname or os.name}"


def get_os_setting(key: str) -> str:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (os_key(key),)).fetchone()
    return row["value"] if row is not None else get_setting(key)


def set_os_setting(key: str, value: str) -> None:
    set_setting(os_key(key), value)


def _ensure_secret(key: str) -> str:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is not None and row["value"]:
            return row["value"]
        token = secrets.token_urlsafe(18)
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, token),
        )
        return token


def ensure_device_token() -> str:
    """设备的令牌（配对时写进设备，设备每个请求都带）。"""
    return _ensure_secret("device_token")


def ensure_web_token() -> str:
    """手机等局域网里的浏览器打开网页用的令牌（?t= 和 cookie）。和设备令牌分开：设备的令牌在局域网里明文传，
    被人截到了也只能冒充设备，进不了网页（网页能看全部备忘、改设置）。"""
    return _ensure_secret("web_token")


def rotate_web_token() -> str:
    """换一个手机访问令牌：以前的链接和手机上的登录全部作废。"""
    set_setting("web_token", "")
    return ensure_web_token()


def get_int_setting(key: str, default: int) -> int:
    try:
        return int(get_setting(key))
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- events

def log_event(source: str, transcript: str | None, reply: str | None, detail: Any = None) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO events(at, source, transcript, reply, detail) VALUES(?, ?, ?, ?, ?)",
            (now_iso(), source, transcript, reply,
             json.dumps(detail, ensure_ascii=False) if detail is not None else None),
        )


def recent_events(limit: int = 30) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["detail"] = json.loads(d["detail"]) if d["detail"] else None
        except json.JSONDecodeError:
            pass
        out.append(d)
    return out


# ---------------------------------------------------------------- devices

def touch_device(device_id: str, ip: str | None, battery: int | None, charging: int | None,
                 firmware: str | None, rssi: int | None, ssid: str | None = None) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO devices(id, last_seen, ip, battery, charging, firmware, rssi, ssid)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET last_seen = excluded.last_seen, ip = excluded.ip,
                 battery = COALESCE(excluded.battery, devices.battery),
                 charging = COALESCE(excluded.charging, devices.charging),
                 firmware = COALESCE(excluded.firmware, devices.firmware),
                 rssi = COALESCE(excluded.rssi, devices.rssi),
                 ssid = COALESCE(excluded.ssid, devices.ssid)""",
            (device_id, now_iso(), ip, battery, charging, firmware, rssi, ssid),
        )


def set_device_frame(device_id: str, frame_hash: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE devices SET last_frame_hash = ? WHERE id = ?", (frame_hash, device_id))


def get_device(device_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
    return dict(row) if row else None


def list_devices() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM devices ORDER BY last_seen DESC").fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- cache

def cache_get(key: str) -> tuple[float, str] | None:
    with connect() as conn:
        row = conn.execute("SELECT fetched_at, data FROM kv_cache WHERE key = ?", (key,)).fetchone()
    return (row["fetched_at"], row["data"]) if row else None


def cache_put(key: str, fetched_at: float, data: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO kv_cache(key, fetched_at, data) VALUES(?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET fetched_at = excluded.fetched_at, data = excluded.data",
            (key, fetched_at, data),
        )
