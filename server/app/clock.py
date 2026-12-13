"""时间和时区：后端所有“现在几点 / 今天”都按设置的时区算（默认跟随天气地点，再默认 Europe/London）。

设备端用 POSIX TZ 串（从 tzdata 的 TZif 文件末尾读出）自己走时、自动切夏令时。
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from functools import lru_cache
from importlib import resources
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import lunardate

from . import db

DEFAULT_TZ = "Europe/London"
WEEKDAYS = "一二三四五六日"

COMMON_TIMEZONES = [
    "Europe/London", "Europe/Dublin", "Europe/Paris", "Europe/Berlin", "Europe/Madrid", "Europe/Rome",
    "Europe/Moscow", "Asia/Shanghai", "Asia/Hong_Kong", "Asia/Taipei", "Asia/Singapore", "Asia/Tokyo",
    "Asia/Seoul", "Asia/Dubai", "Asia/Kolkata", "Australia/Sydney", "Pacific/Auckland",
    "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "America/Toronto",
    "America/Vancouver", "America/Sao_Paulo", "UTC",
]


def tz_name() -> str:
    name = db.get_setting("timezone").strip() or db.get_setting("weather_tz").strip() or DEFAULT_TZ
    try:
        ZoneInfo(name)
        return name
    except (ZoneInfoNotFoundError, ValueError):
        return DEFAULT_TZ


def tz() -> ZoneInfo:
    return ZoneInfo(tz_name())


_AT: ContextVar[float | None] = ContextVar("clock_at", default=None)


@contextmanager
def at(epoch_s: float) -> Iterator[None]:
    """在这段代码里把“现在”当成 epoch_s：补执行设备离线时说的话，按说话那一刻算日期、计时（见 offline.py）。"""
    token = _AT.set(float(epoch_s))
    try:
        yield
    finally:
        _AT.reset(token)


def epoch() -> float:
    """现在的 epoch 秒（在 at() 里面就是那个时刻）。"""
    t = _AT.get()
    return t if t is not None else time.time()


def now() -> datetime:
    t = _AT.get()
    return datetime.fromtimestamp(t, tz()) if t is not None else datetime.now(tz())


def today() -> date:
    return now().date()


def weekday_cn(d: date) -> str:
    return "周" + WEEKDAYS[d.weekday()]


def use_24h() -> bool:
    return db.get_setting("time_format") != "12"


def fmt_hm(dt: datetime | None = None, *, h24: bool | None = None) -> str:
    dt = dt or now()
    if h24 is None:
        h24 = use_24h()
    if h24:
        return f"{dt.hour:02d}:{dt.minute:02d}"
    h = dt.hour % 12 or 12
    return f"{h}:{dt.minute:02d}"


def ampm(dt: datetime) -> str:
    return "上午" if dt.hour < 12 else "下午"


@lru_cache(maxsize=64)
def posix_tz(name: str) -> str:
    """IANA 时区 → POSIX TZ 串（TZif v2+ 文件最后一行），设备端 setenv("TZ") 用。"""
    try:
        parts = name.split("/")
        res = resources.files("tzdata.zoneinfo")
        for p in parts:
            res = res.joinpath(p)
        footer = res.read_bytes().rstrip(b"\n").rsplit(b"\n", 1)[-1].decode("ascii")
        if footer and not footer.startswith("TZif"):
            return footer
    except (FileNotFoundError, ModuleNotFoundError, UnicodeDecodeError, IsADirectoryError):
        pass
    # 兜底：用当前固定偏移（POSIX 的符号和 UTC 偏移相反）
    off = datetime.now(ZoneInfo(name)).utcoffset() or timedelta()
    minutes = int(off.total_seconds() // 60)
    sign = "-" if minutes >= 0 else "+"
    minutes = abs(minutes)
    return f"LOC{sign}{minutes // 60}:{minutes % 60:02d}"


_LUNAR_MONTHS = ["正", "二", "三", "四", "五", "六", "七", "八", "九", "十", "冬", "腊"]
_LUNAR_DAYS_10 = ["初", "十", "廿", "三"]
_DIGITS = "一二三四五六七八九十"


def lunar_text(d: date) -> str:
    try:
        ld = lunardate.LunarDate.from_solar_date(d.year, d.month, d.day)
    except (ValueError, AttributeError):
        try:
            ld = lunardate.LunarDate.fromSolarDate(d.year, d.month, d.day)
        except ValueError:
            return ""
    leap = getattr(ld, "is_leap_month", None)
    if leap is None:
        leap = ld.isLeapMonth
    month = ("闰" if leap else "") + _LUNAR_MONTHS[ld.month - 1] + "月"
    day = ld.day
    if day == 10:
        dtxt = "初十"
    elif day == 20:
        dtxt = "二十"
    elif day == 30:
        dtxt = "三十"
    else:
        dtxt = _LUNAR_DAYS_10[day // 10] + _DIGITS[day % 10 - 1]
    return f"农历{month}{dtxt}"


def parse_local(date_s: str | None, time_s: str | None) -> datetime | None:
    """'YYYY-MM-DD' + 'HH:MM' → 当前时区的 aware datetime。"""
    if not date_s:
        return None
    try:
        d = date.fromisoformat(date_s[:10])
    except ValueError:
        return None
    hh, mm = 0, 0
    if time_s:
        try:
            hh, mm = (int(x) for x in time_s.strip()[:5].split(":"))
        except ValueError:
            return None
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz())


def relative_day(d: date, on: date | None = None) -> str:
    on = on or today()
    delta = (d - on).days
    names = {-2: "前天", -1: "昨天", 0: "今天", 1: "明天", 2: "后天"}
    if delta in names:
        return names[delta]
    if 0 < delta < 7:
        return weekday_cn(d)
    return f"{d.month}月{d.day}日"
