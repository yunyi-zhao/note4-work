"""微信小程序用的 JSON 接口（/api/app/…）。

小程序只在家里 Wi-Fi 下直连这台电脑：微信允许小程序用 http 访问和手机同一网段的局域网 IP，
不用备案域名、不用 https。配对 = 扫设置页里的二维码（就是手机访问地址 http://<IP>:8780/?t=<令牌>），
小程序记下地址和令牌，之后每个请求带 X-App-Token。电脑 IP 变了，小程序用 mDNS（_note4fridge._tcp）重新找。

和手机网页一样：小程序发的文字指令不能在电脑上开 Claude Code 会话（只有设备语音和本机网页能开）。

  GET    /api/app/hello                      配对检查
  GET    /api/app/overview                   总览：设备、今天、快过期、提醒、天气、最近记录
  POST   /api/app/command        {text}      文字指令（同设备语音，不经过语音识别和朗读）
  POST   /api/app/timer/cancel
  GET    /api/app/todos | POST /api/app/todos | PUT/DELETE /api/app/todos/{id} | POST …/{id}/complete
  GET    /api/app/memos | POST /api/app/memos | PUT/DELETE /api/app/memos/{id}
  GET    /api/app/items | POST /api/app/items | PUT/DELETE /api/app/items/{id} | POST …/{id}/consume
  POST   /api/app/receipts       {photos}    拍小票入库（base64 照片，Claude Sonnet 读，一两分钟）| POST …/{id}/undo
  GET    /api/app/settings | PUT …/settings/ai | …/settings/general | …/settings/pages | …/settings/weather
  DELETE /api/app/settings/key/{name}        清除 API key
  POST   /api/app/settings/test-ai
  GET    /api/app/weather/search?q=
  GET    /api/app/device                     设备状态、无线更新进度、配网热点名和密码、可预览的页面
  POST   /api/app/ota/cancel                 撤回无线推送
  GET    /api/app/screen/{n}.png             设备第 n 屏（也可以是 voice / alarm）
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import time
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import (alarms, claude_launch, clock, db, device_api, inventory, llm, memos, ota, pages, receipts, render,
               research,
               screens, timers, todos, voice, weather)
from .inventory import LOCATIONS, ItemOp, days_text

API_VERSION = 1
EFFORTS = ("low", "medium", "high")
VOICES = {"stella": "海星（女声）", "tide": "暗潮（男声）"}
SOURCES = {"voice": "语音", "web": "网页", "web-text": "文字", "app-text": "小程序", "app": "小程序",
           "alarm": "提醒", "research": "联网", "claude": "Claude", "ota": "更新", "receipt": "小票"}
_DEVICE_ID_RE = re.compile(r"^note4-([0-9a-f]{6})$")


def app_auth(x_app_token: str | None = Header(default=None)) -> None:
    token = db.get_setting("device_token")
    if not x_app_token or not token or not hmac.compare_digest(x_app_token, token):
        raise HTTPException(status_code=401, detail="bad app token")


router = APIRouter(prefix="/api/app", dependencies=[Depends(app_auth)])


# ---------------------------------------------------------------- 小工具

def _opts(d: dict[str, str]) -> list[dict[str, str]]:
    return [{"value": k, "label": v} for k, v in d.items()]


def _mask(v: str) -> str:
    return f"已填写（…{v[-4:]}）" if v else "未填写"


def _device_id() -> str:
    devices = db.list_devices()
    return devices[0]["id"] if devices else "note4"


def _ago(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return "刚刚"
    if s < 3600:
        return f"{s // 60} 分钟前"
    if s < 86400:
        return f"{s // 3600} 小时前"
    return f"{s // 86400} 天前"


def ap_credentials(device_id: str | None) -> dict[str, str] | None:
    """设备配网热点的名字和密码，和固件算法一致：NOTE4-<MAC 后三字节大写>，
    密码 = SHA-256("note4-ap:" + 设备令牌) 的前 10 个十六进制字符。"""
    m = _DEVICE_ID_RE.match(device_id or "")
    token = db.get_setting("device_token")
    if not m or not token:
        return None
    password = hashlib.sha256(f"note4-ap:{token}".encode()).hexdigest()[:10]
    return {"ssid": f"NOTE4-{m.group(1).upper()}", "password": password}


def _device_dict(dev: dict[str, Any] | None) -> dict[str, Any] | None:
    if not dev:
        return None
    try:
        seen = datetime.fromisoformat(dev["last_seen"]).timestamp()
    except (TypeError, ValueError):
        seen = 0.0
    age = time.time() - seen
    sleep_s = device_api.sleep_seconds()
    poll_s = device_api.poll_seconds()
    if age < max(2 * poll_s + 30, 90):
        state, text = "online", "在线"
    elif age < sleep_s + 180:
        state, text = "sleeping", f"睡眠中（每 {max(1, round(sleep_s / 60))} 分钟醒来同步一次）"
    else:
        state, text = "offline", f"{_ago(age)}联系过，之后没动静"
    rssi = dev.get("rssi")
    signal = "" if rssi is None else ("强" if rssi >= -60 else "中" if rssi >= -72 else "弱")
    fw = dev.get("firmware")
    return {
        "id": dev["id"], "state": state, "state_text": text,
        "last_seen": dev.get("last_seen"), "last_seen_text": _ago(age), "ip": dev.get("ip"),
        "battery": dev.get("battery"), "charging": bool(dev.get("charging")),
        "firmware": fw, "firmware_text": ota.pretty(fw) if fw and ota.VERSION_RE.match(fw) else (fw or ""),
        "rssi": rssi, "signal": signal, "ssid": dev.get("ssid"),
    }


def _todo(t: todos.Todo, now: datetime) -> dict[str, Any]:
    return {"id": t.id, "title": t.title, "note": t.note, "due_date": t.due_date, "due_time": t.due_time,
            "remind": t.remind, "repeat": t.repeat, "done": t.done, "due_text": t.due_text(now.date()),
            "overdue": t.overdue(now)}


def _item(it: inventory.Item, warn: int, on: Any) -> dict[str, Any]:
    d = it.to_dict(on)
    left = d["days_left"]
    d.update(days_text=days_text(left) if it.expires_on else "", qty_text=it.qty_text(),
             level="urgent" if left is not None and left <= 1 else "soon" if left is not None and left <= warn else "")
    return d


def _memo(m: memos.Memo) -> dict[str, Any]:
    return {"id": m.id, "title": m.title, "body": m.body, "created_at": m.created_at, "updated_at": m.updated_at}


def _event(e: dict[str, Any]) -> dict[str, Any]:
    detail = e.get("detail") if isinstance(e.get("detail"), dict) else {}
    at = e.get("at") or ""
    return {"id": e.get("id"), "at": at, "at_text": at[5:16].replace("T", " "),
            "source": e.get("source"), "source_text": SOURCES.get(e.get("source"), e.get("source") or ""),
            "transcript": e.get("transcript"), "reply": e.get("reply") or "",
            "changes": detail.get("changes") or []}


def _place(p: weather.Place) -> dict[str, Any]:
    return {"name": p.name, "label": p.label, "lat": p.lat, "lon": p.lon, "tz": p.tz,
            "admin1": p.admin1, "country": p.country}


def _screens() -> list[dict[str, Any]]:
    out = []
    for i, s in enumerate(pages.screen_list()):
        name = pages.PAGE_NAMES.get(s.page, s.page)
        out.append({"index": i, "page": s.page, "label": f"{name} {s.sub + 1}" if s.sub else name})
    return out


def _ok(message: str = "", **extra: Any) -> dict[str, Any]:
    return {"ok": True, "message": message, **extra}


# ---------------------------------------------------------------- 总览

@router.get("/hello")
def hello() -> dict[str, Any]:
    return {"ok": True, "name": "墨水屏助手", "api": API_VERSION, "time": int(time.time()),
            "device_id": _device_id()}


@router.get("/overview")
def overview() -> dict[str, Any]:
    now = clock.now()
    on = now.date()
    warn = db.get_int_setting("warn_days", 3)
    items = inventory.list_items()
    wx = weather.forecast()
    devices = db.list_devices()
    return {
        "now_text": f"{now.month}月{now.day}日 {clock.weekday_cn(on)} {clock.fmt_hm(now)}",
        "keys_ok": _keys_ok(),
        "ai_text": _ai_text(),
        "timer": timers.status_text(),
        "today": [_todo(t, now) for t in todos.today_items(on)],
        "soon": [_item(it, warn, on) for it in inventory.expiring(items, warn, on)],
        "upcoming": [{"id": a.id, "at": a.at, "when": f"{a.local().strftime('%m-%d')} {clock.fmt_hm(a.local())}",
                      "title": a.title, "kind": a.kind} for a in alarms.upcoming(limit=5)],
        "weather": None if wx is None else {
            "place": wx.place, "temp": round(wx.temp), "desc": wx.desc,
            "days": [{"date": d.date, "desc": d.desc, "tmin": round(d.tmin), "tmax": round(d.tmax), "pop": d.pop}
                     for d in wx.days[:3]]},
        "device": _device_dict(devices[0] if devices else None),
        "counts": {"todos": len(todos.list_open()), "items": len(items), "memos": len(memos.list_memos())},
        "events": [_event(e) for e in db.recent_events(15)],
    }


def _keys_ok() -> bool:
    has_ds = bool(db.get_setting("deepseek_api_key"))
    if llm.provider() == "deepseek":
        return has_ds
    return has_ds and bool(db.get_setting("anthropic_api_key"))


def _ai_text() -> str:
    p = llm.provider()
    models = llm.CLAUDE_MODELS if p == "claude" else llm.DEEPSEEK_MODELS
    label = models.get(llm.current_model(p), llm.current_model(p))
    return label.split("（")[0]


class CommandIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)


@router.post("/command")
async def command(body: CommandIn) -> dict[str, Any]:
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="说点什么")
    outcome = await run_in_threadpool(voice.run_text, text, None, None, False)  # False：不能开 Claude Code
    voice.remember_view(_device_id(), outcome.view())
    db.log_event("app-text", outcome.transcript, outcome.reply,
                 {"changes": outcome.changes, "skipped": outcome.skipped, "error": outcome.error,
                  "model": outcome.model, "timings_ms": outcome.timings_ms, "research": outcome.research_id})
    return {"reply": outcome.reply, "changes": outcome.changes, "skipped": outcome.skipped,
            "error": bool(outcome.error), "research": bool(outcome.research_id)}


@router.post("/timer/cancel")
def cancel_timer() -> dict[str, Any]:
    return _ok("已取消计时" if timers.cancel() else "现在没有计时")


# ---------------------------------------------------------------- 待办

class TodoIn(BaseModel):
    title: str = Field(min_length=1, max_length=60)
    due_date: str | None = None
    due_time: str | None = None
    remind: bool = False
    repeat: str = "none"
    note: str | None = Field(default=None, max_length=200)


@router.get("/todos")
def list_todos() -> dict[str, Any]:
    now = clock.now()
    return {"open": [_todo(t, now) for t in todos.list_open()],
            "done": [_todo(t, now) for t in todos.list_done(15)],
            "repeats": [{"value": k, "label": v or "不重复"} for k, v in todos.REPEATS.items()]}


@router.post("/todos")
def add_todo(body: TodoIn) -> dict[str, Any]:
    todo_id = todos.add(body.title, body.due_date or None, body.due_time or None, body.remind, body.repeat,
                        (body.note or "").strip() or None)
    db.log_event("app", None, f"添加待办 {body.title.strip()}")
    return _ok("已添加", id=todo_id)


@router.put("/todos/{todo_id}")
def update_todo(todo_id: int, body: TodoIn) -> dict[str, Any]:
    if todos.get(todo_id) is None:
        raise HTTPException(status_code=404, detail="没有这条待办")
    due_time = todos._valid_time(body.due_time)
    todos.update(todo_id, title=body.title.strip()[:60], due_date=todos._valid_date(body.due_date),
                 due_time=due_time, remind=int(body.remind and bool(due_time)),
                 repeat=body.repeat if body.repeat in todos.REPEATS else "none",
                 note=(body.note or "").strip() or None)
    return _ok("已保存")


@router.post("/todos/{todo_id}/complete")
def complete_todo(todo_id: int) -> dict[str, Any]:
    if todos.get(todo_id) is None:
        raise HTTPException(status_code=404, detail="没有这条待办")
    return _ok(todos.complete(todo_id) or "已完成")


@router.delete("/todos/{todo_id}")
def delete_todo(todo_id: int) -> dict[str, Any]:
    todos.delete(todo_id)
    return _ok("已删除")


# ---------------------------------------------------------------- 备忘录

class MemoIn(BaseModel):
    title: str = Field(default="", max_length=40)
    body: str = Field(min_length=1, max_length=2000)


@router.get("/memos")
def list_memos() -> dict[str, Any]:
    return {"memos": [_memo(m) for m in memos.list_memos()]}


@router.post("/memos")
def add_memo(body: MemoIn) -> dict[str, Any]:
    memo_id = memos.add(body.title or body.body[:12], body.body)
    return _ok("已添加", id=memo_id)


@router.put("/memos/{memo_id}")
def update_memo(memo_id: int, body: MemoIn) -> dict[str, Any]:
    if memos.get(memo_id) is None:
        raise HTTPException(status_code=404, detail="没有这条备忘")
    memos.update(memo_id, body.title or None, body.body)
    return _ok("已保存")


@router.delete("/memos/{memo_id}")
def delete_memo(memo_id: int) -> dict[str, Any]:
    memos.delete(memo_id)
    return _ok("已删除")


# ---------------------------------------------------------------- 冰箱

class ItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    quantity: float | None = Field(default=None, ge=0, le=100000)
    unit: str | None = Field(default=None, max_length=10)
    location: str = "冷藏"
    expires_on: str | None = None
    note: str | None = Field(default=None, max_length=100)


@router.get("/items")
def list_items() -> dict[str, Any]:
    warn = db.get_int_setting("warn_days", 3)
    on = clock.today()
    return {"items": [_item(it, warn, on) for it in inventory.list_items()],
            "locations": list(LOCATIONS), "warn_days": warn}


@router.post("/items")
def add_item(body: ItemIn) -> dict[str, Any]:
    res = inventory.apply_ops([ItemOp(action="add", name=body.name, quantity=body.quantity,
                                      unit=(body.unit or "").strip() or None,
                                      location=body.location if body.location in LOCATIONS else "冷藏",
                                      expires_on=body.expires_on or None, note=(body.note or "").strip() or None)])
    db.log_event("app", None, f"添加 {body.name.strip()}")
    return _ok("；".join(res.changes) or "已添加")


@router.put("/items/{item_id}")
def update_item(item_id: int, body: ItemIn) -> dict[str, Any]:
    if not inventory.update_item(item_id, body.name, body.quantity, body.unit, body.location,
                                 body.expires_on, body.note):
        raise HTTPException(status_code=404, detail="没有这样东西")
    return _ok("已保存")


@router.post("/items/{item_id}/consume")
def consume_item(item_id: int) -> dict[str, Any]:
    item = inventory.get_item(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="没有这样东西")
    inventory.apply_ops([ItemOp(action="remove", item_id=item_id, name=item.name)])
    return _ok(f"{item.name} 已移出")


@router.delete("/items/{item_id}")
def delete_item(item_id: int) -> dict[str, Any]:
    inventory.delete_item(item_id)
    return _ok("已删除")


class ReceiptIn(BaseModel):
    photos: list[str] = Field(min_length=1, max_length=receipts.MAX_PHOTOS)  # base64 的 JPEG / PNG


@router.post("/receipts")
async def upload_receipt(body: ReceiptIn) -> dict[str, Any]:
    """小程序拍小票：Claude Sonnet 读完直接加进库存（一两分钟）。"""
    try:
        datas = [base64.b64decode(p.split(",", 1)[-1], validate=False) for p in body.photos]
    except (ValueError, binascii.Error):
        raise HTTPException(status_code=422, detail="照片数据不对") from None
    try:
        rec = await run_in_threadpool(receipts.process, datas)
    except (receipts.ReceiptError, llm.LLMError) as exc:
        return {"ok": False, "message": str(exc)}
    return {"ok": True, "message": rec.message(), "receipt": rec.to_dict()}


@router.post("/receipts/{receipt_id}/undo")
def undo_receipt(receipt_id: int) -> dict[str, Any]:
    n = receipts.undo(receipt_id)
    if n < 0:
        raise HTTPException(status_code=404, detail="这张小票已经撤销过了")
    return _ok(f"已撤销，删掉了 {n} 样")


# ---------------------------------------------------------------- 设置

@router.get("/settings")
def get_settings() -> dict[str, Any]:
    enabled = pages.enabled_pages()
    place = weather.current_place()
    return {
        "ai": {
            "provider": llm.provider(), "providers": _opts(llm.PROVIDERS),
            "claude_model": llm.current_model("claude"), "claude_models": _opts(llm.CLAUDE_MODELS),
            "deepseek_model": llm.current_model("deepseek"), "deepseek_models": _opts(llm.DEEPSEEK_MODELS),
            "effort": db.get_setting("claude_effort"), "efforts": list(EFFORTS),
            "research_enabled": research.enabled(), "research_effort": db.get_setting("research_effort"),
            "claude_launch_enabled": claude_launch.enabled(),
            "offline_enabled": db.get_setting("offline_enabled") != "0",  # 电脑不在线时设备直连 DeepSeek（offline.py）
            "anthropic_status": _mask(db.get_setting("anthropic_api_key")),
            "deepseek_status": _mask(db.get_setting("deepseek_api_key")),
            "voice": db.get_setting("tts_voice"), "voices": _opts(VOICES),
            "keys_ok": _keys_ok(),
        },
        "weather": {"place": _place(place) if place else None},
        "general": {
            "timezone": db.get_setting("timezone"), "tz_effective": clock.tz_name(),
            "timezones": list(clock.COMMON_TIMEZONES), "time_format": db.get_setting("time_format") or "24",
            **{k: db.get_int_setting(k, 0) for k in ("warn_days", "sleep_seconds", "snooze_minutes", "clock_minutes")},
            "pomodoro_last_break": db.get_setting("pomodoro_last_break") == "1",
        },
        "pages": {"enabled": [{"key": p, "name": pages.PAGE_NAMES[p]} for p in enabled],
                  "disabled": [{"key": p, "name": n} for p, n in pages.PAGE_NAMES.items() if p not in enabled]},
    }


class AiIn(BaseModel):
    provider: str | None = None
    claude_model: str | None = None
    deepseek_model: str | None = None
    effort: str | None = None
    research_enabled: bool | None = None
    research_effort: str | None = None
    claude_launch_enabled: bool | None = None
    offline_enabled: bool | None = None
    voice: str | None = None
    anthropic_api_key: str | None = Field(default=None, max_length=300)
    deepseek_api_key: str | None = Field(default=None, max_length=300)


@router.put("/settings/ai")
def save_ai(body: AiIn) -> dict[str, Any]:
    if body.provider in llm.PROVIDERS:
        db.set_setting("ai_provider", body.provider)
    if body.claude_model in llm.CLAUDE_MODELS:
        db.set_setting("claude_model", body.claude_model)
    if body.deepseek_model in llm.DEEPSEEK_MODELS:
        db.set_setting("deepseek_model", body.deepseek_model)
    if body.effort in EFFORTS:
        db.set_setting("claude_effort", body.effort)
    if body.research_effort in EFFORTS:
        db.set_setting("research_effort", body.research_effort)
    if body.research_enabled is not None:
        db.set_setting("research_enabled", "1" if body.research_enabled else "0")
    if body.claude_launch_enabled is not None:
        db.set_setting("claude_launch_enabled", "1" if body.claude_launch_enabled else "0")
    if body.offline_enabled is not None:
        db.set_setting("offline_enabled", "1" if body.offline_enabled else "0")
    if body.voice in VOICES:
        db.set_setting("tts_voice", body.voice)
    for key in ("anthropic_api_key", "deepseek_api_key"):
        value = (getattr(body, key) or "").strip()
        if value:
            db.set_setting(key, value)
    return _ok("已保存")


class GeneralIn(BaseModel):
    timezone: str | None = None
    time_format: str | None = None
    warn_days: int | None = Field(default=None, ge=0, le=30)
    sleep_seconds: int | None = Field(default=None, ge=300, le=86400)
    snooze_minutes: int | None = Field(default=None, ge=1, le=120)
    clock_minutes: int | None = Field(default=None, ge=0, le=60)
    pomodoro_last_break: bool | None = None


@router.put("/settings/general")
def save_general(body: GeneralIn) -> dict[str, Any]:
    if body.timezone is not None and (body.timezone == "" or body.timezone in clock.COMMON_TIMEZONES):
        db.set_setting("timezone", body.timezone)
    if body.time_format in ("12", "24"):
        db.set_setting("time_format", body.time_format)
    for key in ("warn_days", "sleep_seconds", "snooze_minutes", "clock_minutes"):
        value = getattr(body, key)
        if value is not None:
            db.set_setting(key, str(value))
    if body.pomodoro_last_break is not None:
        db.set_setting("pomodoro_last_break", "1" if body.pomodoro_last_break else "0")
    return _ok("已保存")


class PagesIn(BaseModel):
    pages: list[str]


@router.put("/settings/pages")
def save_pages(body: PagesIn) -> dict[str, Any]:
    order = [p for p in dict.fromkeys(body.pages) if p in pages.PAGE_NAMES]
    if not order:
        raise HTTPException(status_code=422, detail="至少留一页")
    db.set_setting("pages", ",".join(order))
    return _ok("已保存，设备下次同步时换成新的页面顺序")


class PlaceIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    tz: str = Field(default="UTC", max_length=64)
    admin1: str = Field(default="", max_length=80)
    country: str = Field(default="", max_length=80)


@router.get("/weather/search")
def weather_search(q: str = Query(..., min_length=1, max_length=60)) -> dict[str, Any]:
    return {"results": [_place(p) for p in weather.geocode(q.strip())]}


@router.put("/settings/weather")
def save_weather(body: PlaceIn) -> dict[str, Any]:
    place = weather.Place(name=body.name, lat=body.lat, lon=body.lon, tz=body.tz,
                          admin1=body.admin1, country=body.country)
    weather.set_place(place)
    return _ok(f"天气地点已设为 {place.label}")


@router.delete("/settings/key/{name}")
def clear_key(name: str) -> dict[str, Any]:
    if name not in ("anthropic_api_key", "deepseek_api_key"):
        raise HTTPException(status_code=404)
    db.set_setting(name, "")
    return _ok("已清除")


@router.post("/settings/test-ai")
async def test_ai() -> dict[str, Any]:
    try:
        model = await run_in_threadpool(llm.check_connection)
    except llm.LLMError as exc:
        return {"ok": False, "message": f"AI 测试失败：{exc}"}
    return _ok(f"{llm.PROVIDERS[llm.provider()]} 连接正常（作答模型 {model}）")


# ---------------------------------------------------------------- 设备

@router.get("/device")
def device() -> dict[str, Any]:
    devices = db.list_devices()
    dev = devices[0] if devices else None
    st = ota.status(dev, device_api.sleep_seconds())
    cur = ota.current()
    return {
        "device": _device_dict(dev),
        "ota": {"state": st.state, "text": st.text,
                "version": cur["version"] if cur else None,
                "version_text": ota.pretty(cur["version"]) if cur else ""},
        "ap": ap_credentials(dev["id"] if dev else None),
        "screens": _screens(),
        "sleep_seconds": device_api.sleep_seconds(),
        "poll_seconds": device_api.poll_seconds(),
    }


@router.post("/ota/cancel")
def cancel_ota() -> dict[str, Any]:
    if ota.current() is None:
        return _ok("现在没有推送")
    ota.cancel()
    return _ok("已撤回推送，设备不会再装这一版")


@router.get("/screen/{name}.png")
def screen_png(name: str) -> Response:
    device_id = _device_id()
    if name == "alarm":
        img = screens.render_alarm("这是提醒页面的样子", clock.now(), "todo", render.DeviceStatus(battery=80))
        data = render.frame_bytes(img)
    elif name == "voice":
        data, _ = device_api.render_frame(device_id, 0, "voice", None)
    elif name.isdigit():
        data, _ = device_api.render_frame(device_id, int(name), None, None)
    else:
        raise HTTPException(status_code=404)
    return Response(render.frame_png(data), media_type="image/png", headers={"Cache-Control": "no-store"})


# 设置页 / 控制台显示的配对二维码内容（同手机访问地址）
def pairing_url(base_url: str) -> str:
    return f"{base_url}/?t={db.get_setting('device_token')}"


def pairing_svg(base_url: str) -> str:
    import segno
    return segno.make(pairing_url(base_url), error="m").svg_inline(scale=5, border=2)

