"""FastAPI 入口。

  .\\start.ps1                 # 监听 0.0.0.0:8780，设备和手机都在局域网里访问
  浏览器（本机）：http://127.0.0.1:8780

访问控制：本机（127.0.0.1）直接放行；局域网里的手机第一次需要带 ?t=<设备令牌> 打开
（NFC 里写的是 /nfc?t=…，登录后跳到设备正在显示的那一页，见 nfc.py），之后靠 cookie；设备接口单独校验 X-Device-Token，
微信小程序接口（/api/app/，见 app_api.py）校验 X-App-Token（同一个令牌，扫设置页的二维码配对）。
"""

from __future__ import annotations

import hmac
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import app_api, claude_watch, db, device_api, netinfo, offline, ota, receipt_web, research, weather, web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("fridge")

PORT = int(os.environ.get("FRIDGE_PORT", "8780"))
COOKIE = "fridge_auth"
_LOOPBACK = {"127.0.0.1", "::1"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.apply_profile_env()  # 工作版：FRIDGE_PROFILE=work（安装脚本设的）
    token = db.ensure_device_token()
    try:
        img = ota.publish_bundled()  # 工作版安装包里带的通用固件
        if img:
            log.info("published bundled firmware %s", img.version)
    except (OSError, ValueError) as exc:
        log.warning("bundled firmware not published: %s", exc)
    research.mark_interrupted()  # 上次没查完的联网查询（线程已经没了）
    receipt_web.mark_interrupted()  # 上次没核对完的小票
    if os.environ.get("FRIDGE_NO_MDNS") != "1":
        netinfo.start_mdns(PORT)
    if os.environ.get("FRIDGE_NO_BACKGROUND") != "1":
        weather.start_refresher()  # 天气提前刷新，语音问答不用现场等
        claude_watch.start_checker()  # Claude Code 做完 / 等你确认时给设备发提醒
        offline.font_pack(wait=False)  # 设备离线时用的中文字库：第一次要画一秒左右，提前在后台画好
    log.info("profile: %s, mDNS name: %s.local", db.profile(), netinfo.mdns_host())
    log.info("web (this PC):  http://127.0.0.1:%d", PORT)
    log.info("phone / NFC:    %s/?t=%s", netinfo.base_url(PORT), token)
    yield
    netinfo.stop_mdns()


app = FastAPI(title="NOTE4 墨水屏助手", lifespan=lifespan)


@app.middleware("http")
async def lan_auth(request: Request, call_next):
    path = request.url.path
    if path.startswith(("/api/device/", "/api/app/")):
        return await call_next(request)  # 设备接口由 X-Device-Token、小程序接口由 X-App-Token 校验
    host = request.client.host if request.client else ""
    if host in _LOOPBACK:
        return await call_next(request)
    token = db.get_setting("device_token")
    given = request.query_params.get("t")
    if given and hmac.compare_digest(given, token):
        resp = RedirectResponse(path, status_code=303)
        resp.set_cookie(COOKIE, token, max_age=3600 * 24 * 365, httponly=True, samesite="lax")
        return resp
    cookie = request.cookies.get(COOKIE, "")
    if cookie and hmac.compare_digest(cookie, token):
        return await call_next(request)
    return HTMLResponse(
        "<meta name=viewport content='width=device-width'><p style='font:16px sans-serif;padding:20px'>"
        "请用手机碰一下冰箱上的设备（NFC），或打开电脑上设置页里的“手机访问地址”。</p>",
        status_code=401,
    )


app.include_router(device_api.router)
app.include_router(app_api.router)
app.include_router(web.router)


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}
