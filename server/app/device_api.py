"""设备接口（墨水屏固件调用）。所有请求都要带 X-Device-Token。

固件是“瘦终端”：画面全部由这里渲染；设备只负责显示、按键、录音放音、本地走时和按时响铃。

  GET  /api/device/config                   开机拿配置（时区、时钟、NFC 网址、睡眠间隔、状态条位置）
  GET  /api/device/frame?screen=N&have=H    第 N 屏（15000 字节 1bpp）；have 与当前画面相同时 304
  GET  /api/device/frame?view=voice         语音结果页
  GET  /api/device/frame?view=alarm&alarm=ID  提醒响铃页
  GET  /api/device/glyphs                   首页大号时钟字模包（设备本地走时用）
  GET  /api/device/patch/{kind}             状态条位图（listening / thinking）
  GET  /api/device/alarms                   接下来 48 小时要响的提醒
  POST /api/device/alarm/ack                {"id":..., "action": "done|snooze|dismiss"}
  GET  /api/device/alarm/{id}/audio         提醒的朗读音频（裸 PCM s16le，16 kHz）
  POST /api/device/voice                    请求体为 16 位 PCM WAV；返回 JSON（回复、音频地址、之后显示第几屏）。
                                            AI 出结果就返回，回复语音在后台合成
  GET  /api/device/audio/{id}               回复语音，裸 PCM s16le，采样率同上传时的 X-Audio-Rate；
                                            还在合成时等它合成完（最多 25 秒），所以设备应先刷屏再来取
  GET  /api/device/task/{id}                联网查询（Sonnet）的进度：{"status": running|done|error, "audio", "screen"}；
                                            done/error 时语音结果页（view=voice）换成查询结果，并记为已送达
  GET  /api/device/task/{id}/audio          查询结果的朗读（16 kHz，后台提前合成，没好就等）
  GET  /api/device/firmware/{version}       无线更新用的固件 .bin（/config 的 "ota" 里给出地址、大小、SHA-256；见 ota.py）
  GET  /api/device/offline/kit              离线包（电脑不在线时设备直连 DeepSeek 要用的 key、提示词、数据快照；见 offline.py）
  GET  /api/device/offline/font             设备自己画中文用的字库（GB2312，16 / 20 px）
  POST /api/device/offline/sync             {"items": [{"id","t","text","result"}]} 补交离线时说的话，返回 {"applied": [id…]}

/voice 的返回里有 "task" 时表示问题交给了联网查询：设备先显示“我查一下”，再每隔 poll_ms 问一次 /task/{id}，
最多等 wait_s 秒；等不到就算了，结果会在下次 /config 的 "result" 里补送。

每个请求都带状态头：X-Device-Id、X-Battery、X-Charging、X-Fw（固件版本 = 编译时间戳）、X-Rssi、
X-Ssid（连着的 Wi-Fi，UTF-8 百分号编码）；
每个响应都带 X-Time（服务器当前 epoch 秒），设备用它校时。
"""

from __future__ import annotations

import hmac
import logging
import time
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import (alarms, audio, claude_screen, claude_watch, clock, db, deepseek, netinfo, nfc, offline, ota, pages,
               render, research, screens, voice)

log = logging.getLogger("fridge.device")
router = APIRouter(prefix="/api/device")

POLL_SECONDS_USB = 300  # 插着 USB（不睡眠）时多久主动同步一次
POLL_SECONDS_ACTIVE = 15  # 有 Claude Code 会话在干活 / 等你时：插着 USB 每 15 秒同步（提醒及时）
SLEEP_SECONDS_ACTIVE = 120  # 同上，用电池时最多睡 2 分钟


def poll_seconds() -> int:
    return POLL_SECONDS_ACTIVE if claude_watch.active() else POLL_SECONDS_USB


def sleep_seconds() -> int:
    s = db.get_int_setting("sleep_seconds", 1800)
    return min(s, SLEEP_SECONDS_ACTIVE) if claude_watch.active() else s
DEVICE_AUDIO_RATE = 16_000


def _int(v: str | None) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except ValueError:
        return None


def device_context(
    request: Request,
    x_device_token: str | None = Header(default=None),
    x_device_id: str | None = Header(default=None),
    x_battery: str | None = Header(default=None),
    x_charging: str | None = Header(default=None),
    x_fw: str | None = Header(default=None),
    x_rssi: str | None = Header(default=None),
    x_ssid: str | None = Header(default=None),
) -> str:
    token = db.get_setting("device_token")
    if not x_device_token or not hmac.compare_digest(x_device_token, token):
        raise HTTPException(status_code=401, detail="bad device token")
    device_id = (x_device_id or "note4").strip()[:32]
    ssid = unquote(x_ssid)[:32] if x_ssid else None  # 设备按 UTF-8 百分号编码发
    db.touch_device(device_id, request.client.host if request.client else None,
                    _int(x_battery), _int(x_charging), (x_fw or None), _int(x_rssi), ssid or None)
    return device_id


def status_for(device_id: str) -> render.DeviceStatus:
    dev = db.get_device(device_id) or {}
    return render.DeviceStatus(battery=dev.get("battery"), charging=bool(dev.get("charging")))


def _time_headers() -> dict[str, str]:
    return {"X-Time": str(int(time.time()))}


def render_frame(device_id: str, screen: int, view: str | None, alarm_id: str | None, ring: int = 0
                 ) -> tuple[bytes, dict[str, str]]:
    st = status_for(device_id)
    if view == "voice":
        v = voice.last_view(device_id) or render.VoiceView(reply="按住圆键说话，比如“明天早上七点提醒我起床”。")
        if v.kind == "claude":  # Claude Code 提醒：显示当前的 Claude 页
            return render.frame_bytes(claude_screen.render_claude(claude_watch.summary(), st)), {"X-View": "voice"}
        return render.frame_bytes(screens.render_voice(v, st)), {"X-View": "voice"}
    if view == "alarm":
        a = alarms.find(alarm_id or "")
        if a is None:
            title, at, kind = "提醒", clock.now(), "todo"
        else:
            title, at, kind = a.title, a.local(), a.kind
        again = 0 if alarms.is_last_ring(ring) else alarms.repeat_minutes()  # 最后一次：不说“几分钟后再提醒”
        return (render.frame_bytes(screens.render_alarm(title, at, kind, st, ring, again)),
                {"X-View": "alarm"})
    r = pages.render_screen(screen, st)
    headers = {"X-View": "screen", "X-Screen": str(r.index), "X-Screens": str(r.total), "X-Page": r.page,
               **r.headers}
    if r.clock_rect:
        headers["X-Clock"] = ",".join(str(v) for v in r.clock_rect)
    return render.frame_bytes(r.image), headers


@router.get("/config")
def config(request: Request, device_id: str = Depends(device_context)) -> JSONResponse:
    port = request.url.port or 8780
    token = db.get_setting("device_token")
    x, y, w, h = render.PATCH_RECT
    glyphs = render.glyph_pack()
    fw = (db.get_device(device_id) or {}).get("firmware")
    ota.note_report(device_id, fw)
    return JSONResponse({
        "nfc_url": f"{netinfo.base_url(port)}/nfc?t={token}",  # 碰一下打开设备正在显示的那一页（app/nfc.py）
        "sleep_seconds": sleep_seconds(),
        "poll_seconds": poll_seconds(),
        "patch_rect": [x, y, w, h],
        "tz": clock.posix_tz(clock.tz_name()),
        "tz_name": clock.tz_name(),
        "clock_24h": clock.use_24h(),
        "clock_minutes": db.get_int_setting("clock_minutes", 1),
        # 待办提醒没人按键确认：每隔这么久再响，最多再响到过点这么久（= (最多次数 - 1) × 间隔，见 alarms.py）
        "alarm_repeat_s": alarms.repeat_minutes() * 60,
        "alarm_repeat_window_s": alarms.repeat_window_s(),
        "glyph_hash": render.frame_hash(glyphs),
        "server_time": int(time.time()),
        # 设备睡着时查好的联网结果 / Claude Code 提醒：去 /task/{id} 取（提醒优先）
        "result": _pending_result(device_id),
        # 控制台推送了比设备上新的固件：{"version", "size", "sha256", "url"}，设备下载后装进另一个程序槽
        "ota": ota.offer_for(fw),
        # 电脑不在线时设备自己干活（offline.py）：离线包版本（null = 没开离线模式，设备删掉存着的）和中文字库版本
        "offline": _offline_version(),
        "font": offline.font_hash(),
    }, headers=_time_headers())


def _offline_version() -> dict[str, str] | None:
    v = offline.kit_version()
    return {"v": v} if v else None


@router.get("/offline/kit")
def offline_kit(device_id: str = Depends(device_context)) -> JSONResponse:
    """离线包：DeepSeek key、提示词、数据快照、页面列表（见 offline.py）。没开离线模式时 404。"""
    body = offline.kit()
    if body is None:
        raise HTTPException(status_code=404, detail="offline mode is off")
    db.log_event("device", None, f"离线包已送到设备（{body['v']}）", {"device": device_id})
    return JSONResponse(body, headers=_time_headers())


@router.get("/offline/font")
def offline_font(device_id: str = Depends(device_context)) -> Response:
    data = offline.font_pack()
    return Response(content=data, media_type="application/octet-stream",
                    headers={"X-Font-Hash": render.frame_hash(data), **_time_headers()})


class OfflineSync(BaseModel):
    items: list[offline.OfflineItem] = Field(default_factory=list, max_length=200)


@router.post("/offline/sync")
def offline_sync(body: OfflineSync, device_id: str = Depends(device_context)) -> JSONResponse:
    """设备离线时说的话：按先后补执行。返回执行过的条目 id（设备删掉这些），以及最新的离线包版本。"""
    done = offline.replay(device_id, body.items)
    return JSONResponse({"applied": done, "offline": _offline_version()}, headers=_time_headers())


@router.get("/firmware/{version}")
def firmware(version: str, device_id: str = Depends(device_context)) -> FileResponse:
    path = ota.file_for(version)
    if path is None:
        raise HTTPException(status_code=404, detail="no such firmware")
    ota.note_download(device_id, version)
    return FileResponse(path, media_type="application/octet-stream", headers=_time_headers())


@router.get("/frame")
def frame(
    screen: int = Query(0, ge=0, le=9999),
    view: str | None = Query(None, pattern="^(voice|alarm)$"),
    alarm: str | None = Query(None, max_length=64),
    ring: int = Query(0, ge=0, le=99, description="提醒没人确认、第几次再响（0 = 第一次）"),
    have: str | None = Query(None, max_length=32),
    device_id: str = Depends(device_context),
) -> Response:
    data, extra = render_frame(device_id, screen, view, alarm, ring)
    if view == "alarm" and alarm:
        alarms.note_rang(alarm, ring)  # 响铃时设备来取提醒画面：在“最近记录”里留一条
    shown = voice.last_view(device_id) if view == "voice" else None
    nfc.note_view(device_id, view, extra.get("X-Page"), alarm, shown.link if shown else "")
    h = render.frame_hash(data)
    headers = {
        "X-Frame-Hash": h,
        "X-Sleep-Seconds": str(sleep_seconds()),
        "X-Poll-Seconds": str(poll_seconds()),
        "Cache-Control": "no-store",
        **extra, **_time_headers(),
    }
    if have and have == h:
        return Response(status_code=304, headers=headers)
    db.set_device_frame(device_id, h)
    return Response(content=data, media_type="application/octet-stream", headers=headers)


@router.get("/glyphs")
def glyphs(device_id: str = Depends(device_context)) -> Response:
    data = render.glyph_pack()
    return Response(content=data, media_type="application/octet-stream",
                    headers={"X-Glyph-Hash": render.frame_hash(data), **_time_headers()})


@router.get("/patch/{kind}")
def patch(kind: str, device_id: str = Depends(device_context)) -> Response:
    if kind not in ("listening", "thinking"):
        raise HTTPException(status_code=404)
    data = render.patch_bytes(kind)
    x, y, w, h = render.PATCH_RECT
    return Response(content=data, media_type="application/octet-stream",
                    headers={"X-Rect": f"{x},{y},{w},{h}", "X-Patch-Hash": render.frame_hash(data)})


@router.get("/alarms")
def list_alarms(device_id: str = Depends(device_context)) -> JSONResponse:
    # title：电脑不在线时设备自己画提醒页、自己合成朗读用
    items = [{"id": a.id, "at": int(a.at), "kind": a.kind, "title": a.title} for a in alarms.upcoming()]
    return JSONResponse({"now": int(time.time()), "alarms": items}, headers=_time_headers())


@router.post("/alarm/ack")
async def ack_alarm(request: Request, device_id: str = Depends(device_context)) -> JSONResponse:
    body = await request.json()
    aid = str(body.get("id", ""))[:64]
    action = str(body.get("action", "dismiss"))
    text = alarms.ack(aid, action)
    db.log_event("alarm", None, f"{aid} → {action}：{text}")
    return JSONResponse({"ok": True, "text": text}, headers=_time_headers())


_alarm_audio: dict[str, bytes] = {}


@router.get("/alarm/{alarm_id}/audio")
async def alarm_audio(alarm_id: str, device_id: str = Depends(device_context)) -> Response:
    if alarm_id not in _alarm_audio:
        a = alarms.find(alarm_id)
        if a is None:
            raise HTTPException(status_code=404)
        text = a.title if a.kind == "timer" else f"提醒：{a.title}"
        try:
            pcm24 = await run_in_threadpool(deepseek.synthesize, text)
        except deepseek.SpeechError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if len(_alarm_audio) > 20:
            _alarm_audio.clear()
        _alarm_audio[alarm_id] = audio.device_pcm(pcm24, deepseek.TTS_RATE, DEVICE_AUDIO_RATE)
    return Response(content=_alarm_audio[alarm_id], media_type="application/octet-stream")


@router.post("/voice")
async def post_voice(
    request: Request,
    x_audio_rate: str | None = Header(default=None),
    beep: int | None = Query(None, description="设备：开机到开始录音的毫秒数（醒来后第一句才有）"),
    wait: int | None = Query(None, description="设备：松开圆键到开始上传的毫秒数"),
    device_id: str = Depends(device_context),
) -> JSONResponse:
    body = await request.body()
    if len(body) > 8 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="audio too large")
    rate = _int(x_audio_rate) or DEVICE_AUDIO_RATE
    if rate not in (8000, 16000, 22050, 24000, 32000, 44100, 48000):
        rate = DEVICE_AUDIO_RATE
    # 网络请求是阻塞的，放到线程池里跑，别卡住事件循环
    device_ms = {k: v for k, v in (("dev_beep", beep), ("dev_wait", wait)) if v is not None and 0 <= v < 600_000}
    outcome = await run_in_threadpool(voice.handle_voice, body, device_id, rate, True, True, device_ms)
    return JSONResponse({
        "transcript": outcome.transcript,
        "reply": outcome.reply,
        "changes": outcome.changes,
        "error": outcome.error,
        # 语音在后台合成，bytes 为 0；设备取音频时后端会等合成完
        "audio": ({"url": f"/api/device/audio/{outcome.audio_id}", "bytes": outcome.audio_bytes, "rate": rate}
                  if outcome.audio_id else None),
        # 看完结果按任意键回到哪一屏（例如问天气就回到天气页）
        "screen": pages.first_screen_of(outcome.show),
        "timings_ms": outcome.timings_ms,
        "task": ({"id": outcome.research_id, "poll_ms": TASK_POLL_MS, "wait_s": TASK_WAIT_S}
                 if outcome.research_id else None),
    }, headers=_time_headers())


@router.get("/audio/{audio_id}")
def get_audio(audio_id: str, device_id: str = Depends(device_context)) -> Response:
    data = voice.audio_cache.get(audio_id, wait_s=voice.AUDIO_WAIT_S)  # 还在合成就等着（线程池里阻塞没关系）
    if data is None:
        raise HTTPException(status_code=404)
    return Response(content=data, media_type="application/octet-stream")


# ---------------------------------------------------------------- 联网查询

TASK_POLL_MS = 2000
TASK_WAIT_S = 90


def _pending_result(device_id: str) -> str | None:
    notice = claude_watch.pending_notice()
    if notice:
        return notice["id"]
    pending = research.undelivered_for(device_id)
    return pending.id if pending else None


@router.get("/task/{task_id}")
def task_status(task_id: str, device_id: str = Depends(device_context)) -> JSONResponse:
    if task_id.startswith("cc-"):  # Claude Code 提醒：结果页就是 Claude 页
        notice = claude_watch.get_notice(task_id)
        if notice is None:
            raise HTTPException(status_code=404)
        voice.remember_view(device_id, render.VoiceView(reply=notice["text"], kind="claude"))
        claude_watch.mark_delivered(task_id)
        return JSONResponse({"status": "done", "answer": notice["text"], "screen": _claude_screen(),
                             "audio": {"url": f"/api/device/task/{task_id}/audio", "rate": research.DEVICE_AUDIO_RATE}},
                            headers=_time_headers())
    t = research.get(task_id)
    if t is None:
        raise HTTPException(status_code=404)
    if t.status == "running":
        return JSONResponse({"status": "running"}, headers=_time_headers())
    voice.remember_view(device_id, render.VoiceView(transcript=t.question, reply=t.answer or "",
                                                    error=t.status == "error", kind="research",
                                                    link=t.sources[0]["url"] if t.sources else ""))
    research.mark_delivered(task_id)
    has_audio = bool(t.answer) and deepseek.has_key()
    return JSONResponse({
        "status": t.status,
        "answer": t.answer,
        "audio": {"url": f"/api/device/task/{task_id}/audio", "rate": research.DEVICE_AUDIO_RATE} if has_audio else None,
        "screen": 0,
    }, headers=_time_headers())


@router.get("/task/{task_id}/audio")
def task_audio(task_id: str, device_id: str = Depends(device_context)) -> Response:
    data = research.audio_for(task_id)
    if data is None and task_id.startswith("cc-"):
        data = audio.chime(research.DEVICE_AUDIO_RATE)  # 后端重启过、朗读没了：至少响一声
    if data is None:
        t = research.get(task_id)
        if t is None or not t.answer or not deepseek.has_key():
            raise HTTPException(status_code=404)
        try:  # 后端重启过、缓存没了：现场合成
            data = audio.device_pcm(deepseek.synthesize(t.answer), deepseek.TTS_RATE, research.DEVICE_AUDIO_RATE)
        except deepseek.SpeechError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(content=data, media_type="application/octet-stream")


def _claude_screen() -> int:
    """提醒看完后回到 Claude 页（没开这一页就回首页）。"""
    return pages.first_screen_of("claude") if "claude" in pages.enabled_pages() else 0


@router.get("/anim")
def anim(screen: int = Query(0, ge=0, le=9999), device_id: str = Depends(device_context)) -> Response:
    """第 N 屏的小动画全部帧（每帧 w*h/8 字节，按 X-Anim 给的区域局刷）。目前只有 Claude 页有。"""
    lst = pages.screen_list()
    if not lst or lst[screen % len(lst)].page != "claude":
        raise HTTPException(status_code=404)
    mood = claude_watch.summary().mood
    if not claude_screen.anim_spec(mood):
        raise HTTPException(status_code=404)
    return Response(content=claude_screen.anim_bytes(mood), media_type="application/octet-stream",
                    headers={"X-Anim-Hash": claude_screen.anim_hash(mood)})
