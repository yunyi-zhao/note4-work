"""SQLite 存储：库存、事件日志、设备状态和设置（含 API key）。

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
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    quantity REAL,
    unit TEXT,
    location TEXT NOT NULL DEFAULT '冷藏',
    added_on TEXT NOT NULL,
    expires_on TEXT,
    expiry_estimated INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);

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

CREATE TABLE IF NOT EXISTS timers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                 -- countdown / pomodoro
    label TEXT,
    phases TEXT NOT NULL,               -- JSON [{"label":..., "end": epoch 秒, "alarm": 文案}]
    cancelled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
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

CREATE TABLE IF NOT EXISTS claude_sessions (   -- 这台电脑上的 Claude Code 会话（见 claude_watch.py）
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    state TEXT NOT NULL,                -- working / waiting / done / idle
    message TEXT,
    started_at REAL NOT NULL,
    turn_started REAL,                  -- 这一轮开始干活的时刻
    state_since REAL NOT NULL,
    updated_at REAL NOT NULL,           -- 最后一个事件
    notified INTEGER NOT NULL DEFAULT 0, -- 这次“等你确认”已经提醒过
    by_user INTEGER NOT NULL DEFAULT 0   -- 这一轮是你发消息开始的（会话自己醒过来干的做完了不报）
);

CREATE TABLE IF NOT EXISTS notices (   -- 推给设备的提醒：设备取走后显示对应页面、响一声并朗读
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_ts REAL NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS research (   -- 交给 Claude Sonnet 联网查的问题（见 research.py）
    id TEXT PRIMARY KEY,
    device TEXT,                        -- 结果送到哪台设备；网页文字指令为 NULL
    question TEXT NOT NULL,             -- 用户原话
    task TEXT NOT NULL,                 -- 快模型整理的查询任务
    status TEXT NOT NULL,               -- running / done / error
    answer TEXT,
    detail TEXT,                        -- JSON：用时、token、搜索次数
    created_at TEXT NOT NULL,
    finished_at TEXT,
    delivered INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS offline_items (   -- 设备离线时说的话，补交后执行过的（同一条只执行一次，见 offline.py）
    id TEXT PRIMARY KEY,
    device TEXT,
    spoken_at REAL NOT NULL,
    applied_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS offline_alarms (  -- 设备给离线新加的提醒起的 id → 补交后真实的提醒 id
    off_id TEXT PRIMARY KEY,
    alarm_id TEXT NOT NULL,
    at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS receipts (   -- 上传的超市小票（见 receipts.py）
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    store TEXT,
    purchased_on TEXT,                  -- 算保质期用的购买日（小票上没有就是上传那天）
    photos INTEGER NOT NULL,
    model TEXT,
    result TEXT NOT NULL,               -- JSON：Claude 读出来的（放进去的、没放的和原因、拿不准的）
    item_ids TEXT NOT NULL,             -- JSON：加进库存的物品 id，和 result.items 一一对应（撤销用）
    detail TEXT,                        -- JSON：用时、token
    undone_at TEXT,
    web TEXT                            -- JSON：用 Chrome 核对超市网站的进度和结果（见 receipt_web.py）
);
"""

# 老数据库补列（CREATE TABLE IF NOT EXISTS 不会给已有的表加列）
MIGRATIONS = (
    "ALTER TABLE devices ADD COLUMN ssid TEXT",
    "ALTER TABLE todos ADD COLUMN last_done TEXT",  # 重复待办最近完成的是哪一次（日期），见 todos.complete
    "ALTER TABLE claude_sessions ADD COLUMN by_user INTEGER NOT NULL DEFAULT 0",  # 见 claude_watch.check
    "ALTER TABLE receipts ADD COLUMN web TEXT",  # 2026-12-13 小票核对超市网站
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
    "anthropic_api_key": "",
    "deepseek_api_key": "",
    "ai_provider": "claude",            # claude / deepseek
    "claude_model": "claude-haiku-5-5",
    "claude_effort": "low",
    "deepseek_model": "deepseek-flash",
    "research_enabled": "1",            # 需要联网的问题交给 Claude Sonnet 5.5（带联网搜索）
    "research_effort": "low",           # Sonnet 的思考力度：low 最快
    "claude_launch_enabled": "1",       # 语音“去 xx 项目里做 …”在这台电脑上开 Claude Code 会话（claude_launch.py）
    "claude_projects_dir": "",          # 能开会话的项目文件夹；留空 = 这个仓库所在的文件夹（My Projects）
    "tts_voice": "stella",
    "receipt_web_check": "1",           # 小票读完后用这台电脑的 Chrome 去超市网站核对存放和保质期（receipt_web.py）
    "offline_enabled": "1",             # 电脑（后端）不在线时设备直连 DeepSeek 继续听说（offline.py）；要把 key 存进设备
    "offline_deepseek_key": "",         # 设备离线时用的 DeepSeek key；留空 = 用上面那个（可以给设备单独开一个限额的）
    "warn_days": "3",
    "sleep_seconds": "900",             # 设备用电池时多久联网同步一次（网页上新加的提醒最多晚这么久才到设备）
    "public_host": "",                  # 设备 / 手机访问用的地址，留空则自动用本机局域网 IP
    "timezone": "",                     # 留空 = 跟随天气地点
    "time_format": "24",                # 24 / 12
    "weather_name": "",
    "weather_lat": "",
    "weather_lon": "",
    "weather_tz": "",
    "pages": "home,claude,todos,fridge,memos,weather",
    "clock_minutes": "1",               # 首页时钟多久走一次（分钟）；0 = 不走时
    "snooze_minutes": "10",
    "alarm_repeat_minutes": "5",        # 提醒没人按键确认：每隔几分钟再响一次；0 = 只响一次
    "alarm_max_rings": "3",             # 没人确认的提醒一共最多响几次（含第一次），之后先不响了（待办留着）
    "pomodoro_last_break": "0",         # 番茄钟最后一轮后是否也休息
    "profile": "home",                  # home = 家里（冰箱那台）；work = 工作版（装在被监控的那台电脑上，见 README）
    "mdns_name": "",                    # 设备按这个名字找后端（.local）；留空 = 家里 note4-fridge，工作版 note4-<电脑名>
}

PROFILES = ("home", "work")
# 工作版和家里版默认值不同的设置（数据库里没存过时用）
WORK_DEFAULTS: dict[str, str] = {
    "pages": "home,claude,plan,todos,memos",
}

SECRET_KEYS = {"anthropic_api_key", "deepseek_api_key", "offline_deepseek_key", "device_token"}


def get_setting(key: str) -> str:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is not None:
        return row["value"]
    if key == "device_token":
        return ensure_device_token()
    if key in WORK_DEFAULTS and profile() == "work":
        return WORK_DEFAULTS[key]
    return DEFAULT_SETTINGS.get(key, "")


def profile() -> str:
    """home（家里冰箱那台）或 work（工作版：工作计划、另一台电脑上的 Claude Code，没有冰箱）。"""
    v = get_setting("profile")
    return v if v in PROFILES else "home"


def apply_profile_env() -> None:
    """安装脚本用环境变量 FRIDGE_PROFILE=work 启动工作版；第一次启动时记进数据库，以后不依赖环境变量。"""
    env = os.environ.get("FRIDGE_PROFILE", "").strip().lower()
    if env in PROFILES and get_setting("profile") != env:
        set_setting("profile", env)


def set_setting(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def ensure_device_token() -> str:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = 'device_token'").fetchone()
        if row is not None and row["value"]:
            return row["value"]
        token = secrets.token_urlsafe(18)
        conn.execute(
            "INSERT INTO settings(key, value) VALUES('device_token', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (token,),
        )
        return token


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
