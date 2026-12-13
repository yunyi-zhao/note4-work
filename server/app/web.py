"""网页管理端：总览 / 待办 / 备忘录 / 冰箱 / 设置 / 配对设备，以及设备画面预览。"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from . import (alarms, app_api, audio, claude_launch, claude_watch, clock, db, deepseek, inventory, llm, memos, netinfo,
               nfc, pages, pairing, receipt_web, receipts, render, research, screens, timers, todos, voice, weather)
from .device_api import render_frame
from .inventory import LOCATIONS, ItemOp, days_text

log = logging.getLogger("fridge.web")
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals.update(days_text=days_text, PAGE_NAMES=pages.PAGE_NAMES, REPEATS=todos.REPEATS)
templates.env.filters["localtime"] = lambda t: datetime.fromtimestamp(float(t), clock.tz()).strftime("%m-%d %H:%M")

EFFORTS = ("low", "medium", "high")
VOICES = {"stella": "海星（女声）", "tide": "暗潮（男声）"}


def _mask(v: str) -> str:
    return f"已填写（…{v[-4:]}）" if v else "未填写"


def _redirect(path: str, msg: str) -> RedirectResponse:
    return RedirectResponse(f"{path}?msg={quote(msg[:300])}", status_code=303)


def _page(request: Request, name: str, tab: str, **ctx) -> HTMLResponse:
    now = clock.now()
    ctx.setdefault("flash", request.query_params.get("msg", ""))
    work = db.profile() == "work"
    ctx.update(tab=tab, now_text=f"{now.month}月{now.day}日 {clock.weekday_cn(now.date())} {clock.fmt_hm(now)}",
               keys_ok=_keys_ok(), work=work, app_name="工作助手" if work else "墨水屏助手")
    return templates.TemplateResponse(request, name, ctx)


def _keys_ok() -> bool:
    has_ds = bool(db.get_setting("deepseek_api_key"))
    if llm.provider() == "deepseek":
        return has_ds
    return has_ds and bool(db.get_setting("anthropic_api_key"))


def _float(v: str) -> float | None:
    try:
        return float(v) if v.strip() else None
    except ValueError:
        return None


def _device_id() -> str:
    devices = db.list_devices()
    return devices[0]["id"] if devices else "note4"


# ---------------------------------------------------------------- 总览

@router.get("/nfc")
def nfc_tap() -> RedirectResponse:
    """手机碰 NFC 进来（NFC 里写的是 /nfc?t=令牌）：跳到设备正在显示的那一页。"""
    return RedirectResponse(nfc.target(_device_id()), status_code=303)



@router.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    on = clock.today()
    warn = db.get_int_setting("warn_days", 3)
    items = inventory.list_items()
    return _page(
        request, "index.html", "home",
        today_todos=todos.today_items(on), soon=inventory.expiring(items, warn, on),
        timer=timers.status_text(), upcoming=alarms.upcoming(limit=5),
        wx=weather.forecast(), events=db.recent_events(15), devices=db.list_devices(),
        screen_list=pages.screen_list(), device_id=_device_id(), fmt_hm=clock.fmt_hm,
    )


@router.post("/command")
async def text_command(request: Request, text: str = Form(...)) -> RedirectResponse:
    """网页上打字代替说话：只走 AI，不走语音识别和朗读。

    只有这台电脑上的浏览器能开 Claude Code 会话：手机碰一下 NFC 就能打开网页，不能让谁都能在电脑上开 Claude 干活。"""
    local = (request.client.host if request.client else "") in ("127.0.0.1", "::1")
    outcome = await run_in_threadpool(voice.run_text, text.strip()[:500], None, None, local)
    voice.remember_view(_device_id(), outcome.view())
    db.log_event("web-text", outcome.transcript, outcome.reply,
                 {"changes": outcome.changes, "skipped": outcome.skipped, "error": outcome.error,
                  "model": outcome.model, "timings_ms": outcome.timings_ms, "research": outcome.research_id})
    msg = outcome.reply + (("　" + "；".join(outcome.changes)) if outcome.changes else "")
    if outcome.research_id:
        msg += "　（联网查询的结果稍后出现在下面的记录里，刷新页面查看）"
    return _redirect("/", msg)


@router.post("/timer/cancel")
def cancel_timer() -> RedirectResponse:
    timers.cancel()
    return _redirect("/", "已取消计时")


@router.get("/preview/screen/{index}.png")
def preview_screen(index: int, device: str = Query("note4")) -> Response:
    data, _ = render_frame(device, index, None, None)
    return _png(data)


@router.get("/preview/{view}.png")
def preview_view(view: str, device: str = Query("note4")) -> Response:
    if view == "alarm":
        img = screens.render_alarm("这是提醒页面的样子", clock.now(), "todo", render.DeviceStatus(battery=80))
        return _png(render.frame_bytes(img))
    if view != "voice":
        raise HTTPException(status_code=404)
    data, _ = render_frame(device, 0, "voice", None)
    return _png(data)


def _png(data: bytes) -> Response:
    return Response(render.frame_png(data), media_type="image/png", headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- 待办

@router.get("/todos", response_class=HTMLResponse)
def todos_page(request: Request) -> HTMLResponse:
    return _page(request, "todos.html", "todos", open_todos=todos.list_open(), done_todos=todos.list_done(15))


@router.post("/todos")
def add_todo(title: str = Form(...), due_date: str = Form(""), due_time: str = Form(""),
             remind: str = Form(""), repeat: str = Form("none")) -> RedirectResponse:
    todos.add(title, due_date or None, due_time or None, remind == "1", repeat)
    db.log_event("web", None, f"添加待办 {title}")
    return _redirect("/todos", "已添加")


@router.post("/todos/{todo_id}")
def update_todo(todo_id: int, title: str = Form(...), due_date: str = Form(""), due_time: str = Form(""),
                remind: str = Form(""), repeat: str = Form("none")) -> RedirectResponse:
    if todos.get(todo_id) is None:
        raise HTTPException(status_code=404)
    todos.update(todo_id, title=title.strip()[:60], due_date=due_date or None, due_time=due_time or None,
                 remind=int(remind == "1" and bool(due_time)), repeat=repeat if repeat in todos.REPEATS else "none")
    return _redirect("/todos", "已保存")


@router.post("/todos/{todo_id}/complete")
def complete_todo(todo_id: int) -> RedirectResponse:
    return _redirect("/todos", todos.complete(todo_id) or "已完成")


@router.post("/todos/{todo_id}/delete")
def delete_todo(todo_id: int) -> RedirectResponse:
    todos.delete(todo_id)
    return _redirect("/todos", "已删除")


# ---------------------------------------------------------------- 备忘录

@router.get("/memos", response_class=HTMLResponse)
def memos_page(request: Request) -> HTMLResponse:
    return _page(request, "memos.html", "memos", memo_list=memos.list_memos())


@router.post("/memos")
def add_memo(title: str = Form(""), body: str = Form(...)) -> RedirectResponse:
    memos.add(title or body[:12], body)
    return _redirect("/memos", "已添加")


@router.post("/memos/{memo_id}")
def update_memo(memo_id: int, title: str = Form(""), body: str = Form(...)) -> RedirectResponse:
    memos.update(memo_id, title or None, body)
    return _redirect("/memos", "已保存")


@router.post("/memos/{memo_id}/delete")
def delete_memo(memo_id: int) -> RedirectResponse:
    memos.delete(memo_id)
    return _redirect("/memos", "已删除")


# ---------------------------------------------------------------- 冰箱

@router.get("/fridge", response_class=HTMLResponse)
def fridge_page(request: Request) -> HTMLResponse:
    items = inventory.list_items()
    warn = db.get_int_setting("warn_days", 3)
    on = clock.today()
    rec = receipts.latest()
    return _page(request, "fridge.html", "fridge", items=items, today=on, warn_days=warn, locations=LOCATIONS,
                 soon_ids={it.id for it in inventory.expiring(items, warn, on)},
                 receipt=rec.to_dict() if rec else None,
                 receipt_ready=bool(db.get_setting("anthropic_api_key")))


@router.post("/receipts")
async def upload_receipt(photos: list[UploadFile] = File(...)) -> RedirectResponse:
    """上传小票照片：Claude Sonnet 读完直接加进库存（要一两分钟，浏览器那边一直等着）。"""
    datas = [await f.read() for f in photos[:receipts.MAX_PHOTOS + 1]]
    try:
        rec = await run_in_threadpool(receipts.process, datas)
    except (receipts.ReceiptError, llm.LLMError) as exc:
        return _redirect("/fridge", str(exc))
    return _redirect("/fridge", rec.message())


@router.post("/receipts/{receipt_id}/undo")
def undo_receipt(receipt_id: int) -> RedirectResponse:
    n = receipts.undo(receipt_id)
    return _redirect("/fridge", "这张小票已经撤销过了" if n < 0 else f"已撤销：删掉了这张小票加进来的 {n} 样")


@router.post("/receipts/{receipt_id}/web")
def check_receipt_web(receipt_id: int) -> RedirectResponse:
    """（重新）用 Chrome 到超市网站核对这张小票。"""
    reason = receipt_web.start(receipt_id)
    return _redirect("/fridge", f"没法核对：{reason}" if reason else "开始核对了，几分钟到十几分钟，好了这页会自己刷新")


@router.get("/receipts/{receipt_id}/web")
def receipt_web_status(receipt_id: int) -> dict:
    rec = receipts.get(receipt_id)
    if rec is None:
        raise HTTPException(status_code=404)
    w = rec.web
    return {"status": w.get("status"), "done": w.get("done"), "total": w.get("total")}


@router.post("/items")
def add_item(name: str = Form(...), quantity: str = Form(""), unit: str = Form(""),
             location: str = Form("冷藏"), expires_on: str = Form(""), note: str = Form("")) -> RedirectResponse:
    inventory.apply_ops([ItemOp(action="add", name=name, quantity=_float(quantity), unit=unit or None,
                                location=location if location in LOCATIONS else "冷藏",
                                expires_on=expires_on or None, note=note or None)])
    db.log_event("web", None, f"添加 {name}")
    return _redirect("/fridge", "已添加")


@router.post("/items/{item_id}")
def update_item(item_id: int, name: str = Form(...), quantity: str = Form(""), unit: str = Form(""),
                location: str = Form("冷藏"), expires_on: str = Form(""), note: str = Form("")) -> RedirectResponse:
    if not inventory.update_item(item_id, name, _float(quantity), unit, location, expires_on, note):
        raise HTTPException(status_code=404)
    return _redirect("/fridge", "已保存")


@router.post("/items/{item_id}/consume")
def consume_item(item_id: int) -> RedirectResponse:
    item = inventory.get_item(item_id)
    if item:
        inventory.apply_ops([ItemOp(action="remove", item_id=item_id, name=item.name)])
    return _redirect("/fridge", "已移出")


@router.post("/items/{item_id}/delete")
def delete_item(item_id: int) -> RedirectResponse:
    inventory.delete_item(item_id)
    return _redirect("/fridge", "已删除")


# ---------------------------------------------------------------- 设置

@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, q: str = Query("")) -> HTMLResponse:
    port = request.url.port or 8780
    token = db.get_setting("device_token")
    results = weather.geocode(q) if q.strip() else []
    enabled = pages.enabled_pages()
    return _page(
        request, "settings.html", "settings",
        provider=llm.provider(), providers=llm.PROVIDERS,
        claude_model=llm.current_model("claude"), claude_models=llm.CLAUDE_MODELS,
        deepseek_model=llm.current_model("deepseek"), deepseek_models=llm.DEEPSEEK_MODELS,
        effort=db.get_setting("claude_effort"), efforts=EFFORTS,
        research_enabled=research.enabled(), research_effort=db.get_setting("research_effort"),
        claude_launch_enabled=claude_launch.enabled(), claude_projects_dir=db.get_setting("claude_projects_dir"),
        claude_projects_default=str(claude_launch.projects_dir() or "（工作版要自己填）"),
        claude_exe=claude_launch.claude_exe() or "",
        anthropic_status=_mask(db.get_setting("anthropic_api_key")),
        deepseek_status=_mask(db.get_setting("deepseek_api_key")),
        offline_enabled=db.get_setting("offline_enabled") != "0",
        receipt_web_check=receipt_web.enabled(),
        offline_key_status=_mask(db.get_setting("offline_deepseek_key")),
        voice=db.get_setting("tts_voice"), voices=VOICES,
        place=weather.current_place(), q=q, results=results,
        timezone=db.get_setting("timezone"), tz_effective=clock.tz_name(), timezones=clock.COMMON_TIMEZONES,
        time_format=db.get_setting("time_format"),
        enabled_pages=enabled, all_pages=[p for p in pages.PAGE_NAMES if p not in enabled],
        s={k: db.get_setting(k) for k in ("warn_days", "sleep_seconds", "snooze_minutes", "alarm_repeat_minutes",
                                          "alarm_max_rings",
                                          "clock_minutes",
                                          "pomodoro_last_break", "public_host")},
        detected_ip=netinfo.primary_lan_ip() or "", port=port, token=token,
        phone_url=f"{netinfo.base_url(port)}/?t={token}", mdns_host=f"{netinfo.mdns_host()}.local",
        pair_svg=app_api.pairing_svg(netinfo.base_url(port)),
    )


@router.post("/settings/ai")
def save_ai(ai_provider: str = Form("claude"), claude_model: str = Form(""), deepseek_model: str = Form(""),
            claude_effort: str = Form("low"), anthropic_api_key: str = Form(""),
            deepseek_api_key: str = Form(""), tts_voice: str = Form("stella"),
            research_enabled: str = Form(""), research_effort: str = Form("low"),
            claude_launch_enabled: str = Form(""), claude_projects_dir: str = Form(""),
            offline_enabled: str = Form(""), offline_deepseek_key: str = Form(""),
            receipt_web_check: str = Form("")) -> RedirectResponse:
    folder = claude_projects_dir.strip().strip('"')
    if folder and not Path(folder).expanduser().is_dir():
        return _redirect("/settings", f"项目文件夹不存在：{folder}")
    db.set_setting("claude_projects_dir", folder)
    db.set_setting("claude_launch_enabled", "1" if claude_launch_enabled else "0")
    db.set_setting("research_enabled", "1" if research_enabled else "0")
    db.set_setting("offline_enabled", "1" if offline_enabled else "0")
    db.set_setting("receipt_web_check", "1" if receipt_web_check else "0")
    if offline_deepseek_key.strip():
        db.set_setting("offline_deepseek_key", offline_deepseek_key.strip())
    if research_effort in EFFORTS:
        db.set_setting("research_effort", research_effort)
    if ai_provider in llm.PROVIDERS:
        db.set_setting("ai_provider", ai_provider)
    if claude_model in llm.CLAUDE_MODELS:
        db.set_setting("claude_model", claude_model)
    if deepseek_model in llm.DEEPSEEK_MODELS:
        db.set_setting("deepseek_model", deepseek_model)
    if claude_effort in EFFORTS:
        db.set_setting("claude_effort", claude_effort)
    if anthropic_api_key.strip():
        db.set_setting("anthropic_api_key", anthropic_api_key.strip())
    if deepseek_api_key.strip():
        db.set_setting("deepseek_api_key", deepseek_api_key.strip())
    if tts_voice in VOICES:
        db.set_setting("tts_voice", tts_voice)
    return _redirect("/settings", "已保存")


@router.post("/settings/weather")
def save_weather(name: str = Form(...), lat: str = Form(...), lon: str = Form(...), tz: str = Form("UTC"),
                 admin1: str = Form(""), country: str = Form("")) -> RedirectResponse:
    try:
        place = weather.Place(name=name, lat=float(lat), lon=float(lon), tz=tz, admin1=admin1, country=country)
    except ValueError:
        return _redirect("/settings", "地点数据无效")
    weather.set_place(place)
    return _redirect("/settings", f"天气地点已设为 {place.label}")


@router.post("/settings/general")
def save_general(timezone: str = Form(""), time_format: str = Form("24"), warn_days: str = Form("3"),
                 sleep_seconds: str = Form("1800"), snooze_minutes: str = Form("10"),
                 alarm_repeat_minutes: str = Form("5"), alarm_max_rings: str = Form("3"),
                 clock_minutes: str = Form("1"), pomodoro_last_break: str = Form(""),
                 public_host: str = Form(""), pages_order: str = Form("")) -> RedirectResponse:
    if timezone == "" or timezone in clock.COMMON_TIMEZONES:
        db.set_setting("timezone", timezone)
    db.set_setting("time_format", "12" if time_format == "12" else "24")
    for key, val, lo, hi in (("warn_days", warn_days, 0, 30), ("sleep_seconds", sleep_seconds, 300, 86400),
                             ("snooze_minutes", snooze_minutes, 1, 120), ("clock_minutes", clock_minutes, 0, 60),
                             ("alarm_repeat_minutes", alarm_repeat_minutes, 0, 60),
                             ("alarm_max_rings", alarm_max_rings, 1, 12)):
        if val.strip().isdigit() and lo <= int(val) <= hi:
            db.set_setting(key, val.strip())
    db.set_setting("pomodoro_last_break", "1" if pomodoro_last_break == "1" else "0")
    db.set_setting("public_host", public_host.strip())
    order = [p for p in pages_order.split(",") if p in pages.PAGE_NAMES]
    if order:
        db.set_setting("pages", ",".join(order))
    return _redirect("/settings", "已保存")


@router.post("/settings/clear/{key}")
def clear_key(key: str) -> RedirectResponse:
    if key in ("anthropic_api_key", "deepseek_api_key", "offline_deepseek_key"):
        db.set_setting(key, "")
    return _redirect("/settings", "已清除")


@router.post("/settings/test-ai")
async def test_ai() -> RedirectResponse:
    try:
        model = await run_in_threadpool(llm.check_connection)
        msg = f"{llm.PROVIDERS[llm.provider()]} 连接正常（作答模型 {model}）"
    except llm.LLMError as exc:
        msg = f"AI 测试失败：{exc}"
    return _redirect("/settings", msg)


@router.get("/settings/test-tts.wav")
async def test_tts() -> Response:
    try:
        pcm = await run_in_threadpool(deepseek.synthesize, "你好，我是冰箱上的小助手。")
    except deepseek.SpeechError as exc:
        return Response(str(exc), status_code=502, media_type="text/plain; charset=utf-8")
    return Response(audio.build_wav(pcm, deepseek.TTS_RATE), media_type="audio/wav")


@router.post("/api/claude/hook")
async def claude_hook(request: Request, event: str | None = Query(None)) -> Response:
    """Claude Code 钩子（~/.claude/settings.json 里后台运行的 curl）发来的事件。只收本机的；返回空内容
    （万一以后换成 HTTP 钩子：UserPromptSubmit、SessionStart 的返回内容会被塞进 Claude 的上下文）。"""
    if (request.client.host if request.client else "") not in ("127.0.0.1", "::1"):
        raise HTTPException(status_code=403)
    try:  # 编码坏了的字节（比如命令行转过码的路径）不要让整条事件作废
        payload = json.loads((await request.body()).decode("utf-8", "replace"))
    except ValueError:
        payload = {}
    if isinstance(payload, dict):
        await run_in_threadpool(claude_watch.handle, payload, event)
    return Response(status_code=204)


# ---------------------------------------------------------------- 配对设备（USB）

_LOOPBACK = {"127.0.0.1", "::1"}


def _local_only(request: Request) -> None:
    """配对要读这台电脑存的 Wi-Fi 密码、往 USB 口写东西：只让这台电脑自己的浏览器用。"""
    if (request.client.host if request.client else "") not in _LOOPBACK:
        raise HTTPException(403, "只能在这台电脑上配对设备")


@router.get("/pair", response_class=HTMLResponse)
async def pair_page(request: Request, just: str = "", at: str = "") -> HTMLResponse:
    _local_only(request)
    # 刚配完：设备在重启，别去开它的串口（会拖慢页面），只看它连上来没有
    usb = [] if just else await run_in_threadpool(pairing.scan)
    ssid = "" if just else await run_in_threadpool(pairing.current_wifi)
    return _page(request, "pair.html", "pair", usb=usb, ssid=ssid, just=just, just_at=at,
                 known={d["id"]: d for d in db.list_devices()}, host=netinfo.primary_lan_ip() or "",
                 mdns=netinfo.mdns_host(), port=request.url.port or 8780)


@router.post("/pair")
async def pair_do(request: Request, port: str = Form(...), ssid: str = Form(""),
                  password: str = Form("")) -> RedirectResponse:
    _local_only(request)
    if port not in [p for p, _ in await run_in_threadpool(pairing.list_ports)]:
        return _redirect("/pair", f"{port} 上没有设备了，重新插一下")
    ssid = ssid.strip()
    wifi: list[tuple[str, str]] = []
    try:
        if ssid:
            pw = password or await run_in_threadpool(pairing.saved_wifi_password, ssid)
            if pw:
                wifi.append((ssid, pw))
            elif ssid not in (await run_in_threadpool(pairing.hello, port)).get("wifi", []):
                return _redirect("/pair", f"要填 “{ssid}” 的密码（这台电脑没存它的密码，设备也没连过它）")
        at = datetime.now().isoformat(timespec="seconds")
        info = await run_in_threadpool(pairing.pair, port, wifi, request.url.port or 8780)
    except pairing.PairError as exc:
        return _redirect("/pair", f"配对失败：{exc}")
    dev = info.get("id") or "设备"
    return RedirectResponse(f"/pair?just={quote(dev)}&at={quote(at)}", status_code=303)


@router.post("/pair/unpair")
async def pair_undo(request: Request, port: str = Form(...)) -> RedirectResponse:
    _local_only(request)
    try:
        info = await run_in_threadpool(pairing.unpair, port)
    except pairing.PairError as exc:
        return _redirect("/pair", f"解除配对失败：{exc}")
    return _redirect("/pair", f"{info.get('id') or '设备'} 已解除配对，它会重启并停在“配对”提示页")
