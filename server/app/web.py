"""网页管理端：总览 / 提醒和待办 / 备忘录 / 设置 / 配对设备，以及设备画面预览。"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from . import (ai_models, alarms, codex_screen, codex_watch, clock, db, deepseek, llm, memos, netinfo, ota, pages, pairing, product, render,
               screens, security, todos, voice)
from .device_api import render_frame

log = logging.getLogger("fridge.web")
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals.update(PAGE_NAMES=pages.PAGE_NAMES, REPEATS=todos.REPEATS)
templates.env.filters["localtime"] = lambda t: datetime.fromtimestamp(float(t), clock.tz()).strftime("%m-%d %H:%M")

OS_LABEL = "Windows" if os.name == "nt" else "Ubuntu"  # 对外地址两个系统各存各的
HOOK_MAX_BYTES = 16 * 1024  # 只接收会话元数据


def _mask(v: str) -> str:
    return f"已填写（…{v[-4:]}）" if v else "未填写"


def _redirect(path: str, msg: str) -> RedirectResponse:
    return RedirectResponse(f"{path}?msg={quote(msg[:300])}", status_code=303)


def _page(request: Request, name: str, tab: str, **ctx) -> HTMLResponse:
    now = clock.now()
    ctx.setdefault("flash", request.query_params.get("msg", ""))
    ctx.update(tab=tab, now_text=f"{now.month}月{now.day}日 {clock.weekday_cn(now.date())} {clock.fmt_hm(now)}",
               keys_ok=deepseek.has_key(), work=True, app_name=product.SHORT_NAME)
    return templates.TemplateResponse(request, name, ctx)


def _device_id() -> str:
    devices = db.list_devices()
    return devices[0]["id"] if devices else "note4"


# ---------------------------------------------------------------- 总览

@router.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    on = clock.today()
    codex = codex_watch.summary()
    return _page(
        request, "index.html", "home", codex=codex, codex_label=codex_screen.MOOD_TEXT[codex.mood],
        today_todos=todos.today_items(on), upcoming=alarms.upcoming(limit=5),
        events=db.recent_events(15), devices=db.list_devices(),
        mobile_firmware=ota.mobile_firmware,
        screen_list=pages.screen_list(), device_id=_device_id(), fmt_hm=clock.fmt_hm,
    )


@router.post("/command")
async def text_command(request: Request, text: str = Form(...)) -> RedirectResponse:
    """网页上打字代替说话：只走 AI，不走语音识别。"""
    outcome = await run_in_threadpool(voice.run_text, text.strip()[:500])
    voice.remember_view(_device_id(), outcome.view())
    db.log_event("web-text", outcome.transcript, outcome.reply,
                 {"changes": outcome.changes, "skipped": outcome.skipped, "error": outcome.error,
                  "model": outcome.model, "timings_ms": outcome.timings_ms})
    msg = outcome.reply + (("　" + "；".join(outcome.changes)) if outcome.changes else "")
    return _redirect("/", msg)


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


# ---------------------------------------------------------------- 设置

@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request) -> HTMLResponse:
    port = request.url.port or product.DEFAULT_PORT
    web_token = db.ensure_web_token()  # 手机访问用的，和设备令牌分开；设备令牌不在网页上显示
    enabled = pages.enabled_pages()
    return _page(
        request, "settings.html", "settings",
        ai_tasks=ai_models.options(),
        os_label=OS_LABEL,
        deepseek_status=_mask(db.get_setting("deepseek_api_key")),
        timezone=db.get_setting("timezone"), tz_effective=clock.tz_name(), timezones=clock.COMMON_TIMEZONES,
        system_tz=clock.system_tz(),
        time_format=db.get_setting("time_format"),
        enabled_pages=enabled, all_pages=[p for p in pages.PAGE_NAMES if p not in enabled],
        s={k: db.get_setting(k) for k in ("sleep_seconds", "snooze_minutes", "alarm_repeat_minutes",
                                          "alarm_max_rings", "clock_minutes")}
          | {"public_host": db.get_os_setting("public_host")},
        detected_ip=netinfo.primary_lan_ip() or "", port=port,
        phone_url=f"{netinfo.base_url(port)}/?t={web_token}", mdns_host=f"{netinfo.mdns_host()}.local",
        data_dir=str(db.db_path().parent),
    )


@router.post("/settings/ai")
async def save_ai(request: Request,
                  deepseek_api_key: str = Form("")) -> RedirectResponse:
    form = await request.form()
    notes = []
    for task in ai_models.TASKS:
        effort = form.get(f"{task}_effort")
        if effort is not None:
            saved = ai_models.save(task, ai_models.MODEL, str(effort))
            if "不支持" in saved:
                notes.append(saved)
    if deepseek_api_key.strip():
        db.set_setting("deepseek_api_key", deepseek_api_key.strip())
    return _redirect("/settings", "已保存" + ("；" + "；".join(notes) if notes else ""))


@router.post("/settings/general")
def save_general(timezone: str = Form(""), time_format: str = Form("24"),
                 sleep_seconds: str = Form("1800"), snooze_minutes: str = Form("10"),
                 alarm_repeat_minutes: str = Form("5"), alarm_max_rings: str = Form("3"),
                 clock_minutes: str = Form("1"),
                 public_host: str = Form(""), pages_order: str = Form("")) -> RedirectResponse:
    if timezone == "" or timezone in clock.COMMON_TIMEZONES:
        db.set_setting("timezone", timezone)
    db.set_setting("time_format", "12" if time_format == "12" else "24")
    for key, val, lo, hi in (("sleep_seconds", sleep_seconds, 300, 86400),
                             ("snooze_minutes", snooze_minutes, 1, 120), ("clock_minutes", clock_minutes, 0, 60),
                             ("alarm_repeat_minutes", alarm_repeat_minutes, 0, 60),
                             ("alarm_max_rings", alarm_max_rings, 1, 12)):
        if val.strip().isdigit() and lo <= int(val) <= hi:
            db.set_setting(key, val.strip())
    db.set_os_setting("public_host", public_host.strip())
    order = [p for p in pages_order.split(",") if p in pages.PAGE_NAMES]
    if order:
        db.set_setting("pages", ",".join(order))
    return _redirect("/settings", "已保存")


@router.post("/settings/rotate-web-token")
def rotate_web_token(request: Request) -> RedirectResponse:
    """换一个手机访问地址：以前发出去的链接、手机上的登录全部作废。只能在这台电脑上点。"""
    _local_only(request)
    db.rotate_web_token()
    return _redirect("/settings", "手机访问地址已经换了，以前的链接和手机上的登录都作废了")


@router.post("/settings/clear/{key}")
def clear_key(key: str) -> RedirectResponse:
    if key == "deepseek_api_key":
        db.set_setting(key, "")
    return _redirect("/settings", "已清除")


@router.post("/settings/test-ai")
async def test_ai() -> RedirectResponse:
    try:
        model = await run_in_threadpool(llm.check_connection)
        msg = f"语音 / 文字指令用的 {ai_models.LABEL} 连接正常（作答模型 {model}）"
    except llm.LLMError as exc:
        msg = f"AI 测试失败：{exc}"
    return _redirect("/settings", msg)


@router.get("/preview/codex.gif")
def codex_animation(mood: str) -> Response:
    if mood not in codex_screen.MOOD_TEXT:
        raise HTTPException(status_code=404)
    return Response(codex_screen.web_animation(mood), media_type="image/gif",
                    headers={"Cache-Control": "private, max-age=60"})


@router.get("/preview/codex-status", response_class=HTMLResponse)
def codex_status(request: Request) -> HTMLResponse:
    summary = codex_watch.summary()
    return templates.TemplateResponse(request, "codex.html",
                                      {"codex": summary, "codex_label": codex_screen.MOOD_TEXT[summary.mood]},
                                      headers={"Cache-Control": "no-store"})


@router.post("/api/codex/hook")
async def codex_hook(request: Request, event: str | None = Query(None)) -> Response:
    """本机命令钩子只上报会话元数据。拒绝浏览器和代理转发。"""
    if (not security.is_loopback(request) or "origin" in request.headers
            or "sec-fetch-site" in request.headers):
        raise HTTPException(status_code=403)
    body = await security.read_capped(request, HOOK_MAX_BYTES)
    try:  # 编码坏了的字节（比如命令行转过码的路径）不要让整条事件作废
        payload = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        payload = {}
    if isinstance(payload, dict):
        await run_in_threadpool(codex_watch.handle, payload, event)
    return Response(status_code=204)


# ---------------------------------------------------------------- 配对设备（USB）

def _local_only(request: Request) -> None:
    """配对要读这台电脑存的 Wi-Fi 密码、往 USB 口写东西：只让这台电脑自己的浏览器用（经过代理转进来的不算）。"""
    if not security.is_loopback(request):
        raise HTTPException(403, "只能在这台电脑上配对设备")


@router.get("/pair", response_class=HTMLResponse)
async def pair_page(request: Request, just: str = "", at: str = "") -> HTMLResponse:
    _local_only(request)
    # 刚配完：设备在重启，别去开它的串口（会拖慢页面），只看它连上来没有
    usb = [] if just else await run_in_threadpool(pairing.scan)
    ssid = "" if just else await run_in_threadpool(pairing.current_wifi)
    return _page(request, "pair.html", "pair", usb=usb, ssid=ssid, just=just, just_at=at,
                 known={d["id"]: d for d in db.list_devices()}, host=netinfo.primary_lan_ip() or "",
                 mdns=netinfo.mdns_host(), port=request.url.port or product.DEFAULT_PORT)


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
        info = await run_in_threadpool(pairing.pair, port, wifi, request.url.port or product.DEFAULT_PORT)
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
