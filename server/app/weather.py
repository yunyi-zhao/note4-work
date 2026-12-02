"""天气：Open-Meteo（免费、无需 key、全球任意地点）。

地点在网页设置里搜索选择（例如 Chelmsford, England, United Kingdom），也可以语音说“把天气换成曼彻斯特”。
预报缓存 30 分钟；取不到时用旧缓存。后端运行时有个后台线程在缓存快过期时提前刷新，
所以语音问答基本不用现场等天气接口。

给 AI 的数据包括逐小时预报（今天剩下的和明天），用来回答“几点下雨”“什么时候停”。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from . import clock, db

log = logging.getLogger("fridge.weather")

GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
CACHE_KEY = "weather"
CACHE_S = 30 * 60
REFRESH_AHEAD_S = 5 * 60  # 后台线程在缓存过期前这么久就刷新
HOURS_KEPT = 48

# WMO 天气代码 → (中文描述, 图标)
WMO: dict[int, tuple[str, str]] = {
    0: ("晴", "sun"), 1: ("晴间多云", "partly"), 2: ("多云", "partly"), 3: ("阴", "cloud"),
    45: ("雾", "fog"), 48: ("冻雾", "fog"),
    51: ("小毛毛雨", "drizzle"), 53: ("毛毛雨", "drizzle"), 55: ("大毛毛雨", "drizzle"),
    56: ("冻毛毛雨", "drizzle"), 57: ("冻毛毛雨", "drizzle"),
    61: ("小雨", "rain"), 63: ("中雨", "rain"), 65: ("大雨", "rain"),
    66: ("冻雨", "rain"), 67: ("冻雨", "rain"),
    71: ("小雪", "snow"), 73: ("中雪", "snow"), 75: ("大雪", "snow"), 77: ("雪粒", "snow"),
    80: ("阵雨", "rain"), 81: ("阵雨", "rain"), 82: ("强阵雨", "rain"),
    85: ("阵雪", "snow"), 86: ("强阵雪", "snow"),
    95: ("雷阵雨", "thunder"), 96: ("雷阵雨伴冰雹", "thunder"), 99: ("强雷阵雨伴冰雹", "thunder"),
}


def describe(code: int | None) -> tuple[str, str]:
    return WMO.get(int(code) if code is not None else -1, ("未知", "cloud"))


@dataclass
class Place:
    name: str
    lat: float
    lon: float
    tz: str
    admin1: str = ""
    country: str = ""

    @property
    def label(self) -> str:
        return ", ".join(x for x in (self.name, self.admin1, self.country) if x)


@dataclass
class Day:
    date: str
    code: int
    tmax: float
    tmin: float
    pop: int | None
    desc: str = ""
    icon: str = ""


@dataclass
class Hour:
    time: str          # 当地时间 "YYYY-MM-DDTHH:00"
    code: int
    temp: float
    pop: int | None    # 降水概率 %
    precip: float      # 这一小时降水量 mm


@dataclass
class Weather:
    place: str
    temp: float
    feels: float | None
    humidity: int | None
    wind: float | None
    code: int
    desc: str
    icon: str
    days: list[Day] = field(default_factory=list)
    sunrise: str = ""
    sunset: str = ""
    fetched_at: float = 0.0
    hours: list[Hour] = field(default_factory=list)
    tz: str = ""       # 地点的时区（逐小时时间按它算）


def _get_json(url: str, params: dict[str, Any]) -> dict[str, Any]:
    resp = httpx.get(url, params=params, timeout=10.0)
    resp.raise_for_status()
    return resp.json()


def geocode(query: str, count: int = 8) -> list[Place]:
    query = query.strip()
    if not query:
        return []
    # “Chelmsford, United Kingdom” → 用第一段搜，后面用来过滤国家
    name, _, rest = query.partition(",")
    try:
        data = _get_json(GEO_URL, {"name": name.strip(), "count": count, "language": "en", "format": "json"})
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("geocode failed: %s", exc)
        return []
    places = [Place(name=r.get("name", ""), lat=float(r["latitude"]), lon=float(r["longitude"]),
                    tz=r.get("timezone") or "UTC", admin1=r.get("admin1", ""), country=r.get("country", ""))
              for r in data.get("results") or []]
    hint = rest.strip().lower()
    if hint:
        preferred = [p for p in places if hint in p.country.lower() or hint in p.admin1.lower()]
        places = preferred + [p for p in places if p not in preferred]
    return places


def current_place() -> Place | None:
    try:
        return Place(name=db.get_setting("weather_name"), lat=float(db.get_setting("weather_lat")),
                     lon=float(db.get_setting("weather_lon")), tz=db.get_setting("weather_tz") or "UTC")
    except ValueError:
        return None


def set_place(p: Place) -> None:
    db.set_setting("weather_name", p.name)
    db.set_setting("weather_lat", f"{p.lat:.5f}")
    db.set_setting("weather_lon", f"{p.lon:.5f}")
    db.set_setting("weather_tz", p.tz)
    db.cache_put(CACHE_KEY, 0, "{}")  # 作废旧缓存


def set_place_by_query(query: str) -> Place | None:
    places = geocode(query, count=5)
    if not places:
        return None
    set_place(places[0])
    return places[0]


def forecast(force: bool = False, max_age: float = CACHE_S) -> Weather | None:
    place = current_place()
    if place is None:
        return None
    cached = db.cache_get(CACHE_KEY)
    if cached and not force and time.time() - cached[0] < max_age:
        w = _from_json(cached[1])
        if w and w.place == place.name and w.hours:  # 没有逐小时的是旧版缓存，重新拉
            return w
    try:
        data = _get_json(FORECAST_URL, {
            "latitude": place.lat, "longitude": place.lon, "timezone": "auto", "forecast_days": 4,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                     "sunrise,sunset",
            "hourly": "temperature_2m,precipitation_probability,precipitation,weather_code",
        })
        w = _parse(place.name, data)
        db.cache_put(CACHE_KEY, time.time(), json.dumps(asdict(w), ensure_ascii=False))
        return w
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("forecast failed: %s", exc)
        return _from_json(cached[1]) if cached else None


def _parse(place: str, data: dict[str, Any]) -> Weather:
    cur = data["current"]
    desc, icon = describe(cur.get("weather_code"))
    d = data.get("daily") or {}
    days = []
    for i, ds in enumerate(d.get("time") or []):
        code = int(d["weather_code"][i] or 0)
        dd, di = describe(code)
        pops = d.get("precipitation_probability_max") or []
        days.append(Day(date=ds, code=code, tmax=float(d["temperature_2m_max"][i]),
                        tmin=float(d["temperature_2m_min"][i]),
                        pop=int(pops[i]) if i < len(pops) and pops[i] is not None else None, desc=dd, icon=di))
    sunrise = (d.get("sunrise") or [""])[0][-5:]
    sunset = (d.get("sunset") or [""])[0][-5:]
    return Weather(place=place, temp=float(cur["temperature_2m"]), feels=cur.get("apparent_temperature"),
                   humidity=cur.get("relative_humidity_2m"), wind=cur.get("wind_speed_10m"),
                   code=int(cur.get("weather_code") or 0), desc=desc, icon=icon, days=days,
                   sunrise=sunrise, sunset=sunset, fetched_at=time.time(),
                   hours=_parse_hours(data.get("hourly") or {}, str(cur.get("time") or "")),
                   tz=str(data.get("timezone") or ""))


def _parse_hours(h: dict[str, Any], now_local: str) -> list[Hour]:
    """从当前这个小时开始留 HOURS_KEPT 个小时。now_local 是接口给的当地时间 "YYYY-MM-DDTHH:MM"。"""
    start = now_local[:13]  # "YYYY-MM-DDTHH"
    out: list[Hour] = []
    times = h.get("time") or []

    def at(key: str, i: int) -> Any:
        vals = h.get(key) or []
        return vals[i] if i < len(vals) else None

    for i, t in enumerate(times):
        if start and t[:13] < start:
            continue
        temp = at("temperature_2m", i)
        if temp is None:
            continue
        pop = at("precipitation_probability", i)
        out.append(Hour(time=t, code=int(at("weather_code", i) or 0), temp=float(temp),
                        pop=int(pop) if pop is not None else None, precip=float(at("precipitation", i) or 0.0)))
        if len(out) >= HOURS_KEPT:
            break
    return out


def _from_json(s: str) -> Weather | None:
    try:
        raw = json.loads(s)
        if not raw:
            return None
        raw["days"] = [Day(**x) for x in raw.get("days", [])]
        raw["hours"] = [Hour(**x) for x in raw.get("hours", [])]
        return Weather(**raw)
    except (ValueError, TypeError):
        return None


def summary_for_prompt(w: Weather | None) -> str:
    if w is None:
        return "（没有设置天气地点）"
    parts = [f"{w.place} 现在 {w.temp:.0f}°C {w.desc}"]
    for day in w.days[:4]:
        d = date.fromisoformat(day.date)
        pop = f"，降水概率 {day.pop}%" if day.pop is not None else ""
        parts.append(f"{clock.relative_day(d)} {day.desc} {day.tmin:.0f}–{day.tmax:.0f}°C{pop}")
    text = "；".join(parts)
    hourly = hourly_for_prompt(w)
    return f"{text}\n逐小时（{w.place} 当地时间）：{hourly}" if hourly else text


def next_hours(w: Weather, n: int = 4, now: datetime | None = None) -> list[tuple[datetime, Hour]]:
    """从地点当地现在这个小时起的 n 个小时（缓存最多旧 30 分钟，所以按现在的时间再筛一遍）。"""
    now = now or _local_now(w)
    first = now.replace(minute=0, second=0, microsecond=0)
    out: list[tuple[datetime, Hour]] = []
    for h in w.hours:
        try:
            t = datetime.fromisoformat(h.time)
        except ValueError:
            continue
        if t >= first:
            out.append((t, h))
            if len(out) >= n:
                break
    return out


def is_night(w: Weather, t: datetime) -> bool:
    """t 在日出前或日落后（按今天的日出日落时间算）。整点小时传它的中点（hh:30）。"""
    def minutes(hhmm: str, fallback: int) -> int:
        try:
            return int(hhmm[:2]) * 60 + int(hhmm[3:5])
        except ValueError:
            return fallback

    m = t.hour * 60 + t.minute
    return not minutes(w.sunrise, 6 * 60) <= m <= minutes(w.sunset, 18 * 60)


def icon_at(w: Weather, kind: str, t: datetime) -> str:
    """夜里晴 / 少云换成月亮图标。"""
    if is_night(w, t):
        return {"sun": "moon", "partly": "partly_night"}.get(kind, kind)
    return kind


def local_now(w: Weather) -> datetime:
    """地点当地的现在（不带时区）。"""
    return _local_now(w)


def _local_now(w: Weather) -> datetime:
    try:
        return datetime.now(ZoneInfo(w.tz)).replace(tzinfo=None) if w.tz else clock.now().replace(tzinfo=None)
    except (KeyError, ValueError):
        return clock.now().replace(tzinfo=None)


def _hour_key(t: datetime, h: Hour) -> tuple:
    # 不下雨的小时（晴 / 多云 / 阴，且降水概率 < 30%）不细分，合成一段；其余按天气和降水概率（取整到 10%）分段
    dry = h.code <= 3 and (h.pop or 0) < 30 and h.precip < 0.05
    if dry:
        return (t.date(), "dry")
    return (t.date(), describe(h.code)[0], None if h.pop is None else round(h.pop / 10))


def hourly_for_prompt(w: Weather, now: datetime | None = None) -> str:
    """从现在这个小时到明天结束；同一天里情况相同的连续小时合成一段（见 _hour_key）。"""
    now = now or _local_now(w)
    first = now.replace(minute=0, second=0, microsecond=0)
    last_day = now.date() + timedelta(days=1)
    groups: list[list[tuple[datetime, Hour]]] = []
    for h in w.hours:
        try:
            t = datetime.fromisoformat(h.time)
        except ValueError:
            continue
        if t < first or t.date() > last_day:
            continue
        if groups:
            pt, ph = groups[-1][-1]
            if _hour_key(pt, ph) == _hour_key(t, h) and t - pt == timedelta(hours=1):
                groups[-1].append((t, h))
                continue
        groups.append([(t, h)])

    out = []
    for g in groups:
        t0, t1 = g[0][0], g[-1][0] + timedelta(hours=1)
        hs = [h for _, h in g]
        lo, hi = min(h.temp for h in hs), max(h.temp for h in hs)
        temp = f"{lo:.0f}°C" if round(lo) == round(hi) else f"{lo:.0f}–{hi:.0f}°C"
        pops = [h.pop for h in hs if h.pop is not None]
        pop = f" 降水概率{max(pops)}%" if pops else ""
        rain = sum(h.precip for h in hs)
        mm = f" 共{rain:.1f}mm" if rain >= 0.05 else ""
        end = "24:00" if t1.date() > t0.date() else t1.strftime("%H:%M")
        descs = list(dict.fromkeys(describe(h.code)[0] for h in hs))  # 去重保序，例如“晴、多云”
        out.append(f"{clock.relative_day(t0.date())} {t0:%H:%M}–{end} {'、'.join(descs)} {temp}{pop}{mm}")
    return "；".join(out)


# ---------------------------------------------------------------- 后台刷新

_refresher_started = False


def start_refresher(interval_s: float = 60.0) -> None:
    """后端启动时调用：缓存快过期时在后台刷新，语音问答就不用现场等天气接口。"""
    global _refresher_started
    if _refresher_started:
        return
    _refresher_started = True

    def loop() -> None:
        while True:
            try:
                forecast(max_age=CACHE_S - REFRESH_AHEAD_S)
            except Exception as exc:  # noqa: BLE001 - 后台线程不能死
                log.warning("weather refresh failed: %s", exc)
            time.sleep(interval_s)

    threading.Thread(target=loop, name="weather-refresh", daemon=True).start()
