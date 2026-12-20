"""FastAPI 入口。

  python run_server.py --data <数据文件夹>     # 监听 0.0.0.0:8781，设备和手机都在局域网里访问
  浏览器（本机）：http://127.0.0.1:8781

访问控制（细节见 security.py）：
- 先看 Host（防 DNS 重绑定），再看改东西的请求是不是同源（防 CSRF），这两条对所有请求都管。
- 真的本机连接（127.0.0.1，没经过代理）直接放行；局域网里的手机第一次带 ?t=<手机访问令牌> 打开
  （设置页里的“手机访问地址”），之后靠 cookie。手机访问令牌和设备令牌是两个，设置页里可以换。
- 设备接口单独校验 X-Device-Token。
"""

from __future__ import annotations

import hmac
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from . import claude_watch, db, device_api, fontpack, netinfo, ota, product, security, web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("uvicorn.access").addFilter(security.RedactToken())
log = logging.getLogger("fridge")

PORT = int(os.environ.get("FRIDGE_PORT", str(product.DEFAULT_PORT)))
COOKIE = "note4m_auth"


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.apply_profile_env()  # FRIDGE_PROFILE=work（run_server.py 设的）
    log.info("database: %s", db.db_path())
    db.ensure_device_token()
    db.ensure_web_token()
    try:
        img = ota.publish_bundled()  # 工作版安装包里带的通用固件
        if img:
            log.info("published bundled firmware %s", img.version)
    except (OSError, ValueError) as exc:
        log.warning("bundled firmware not published: %s", exc)
    claude_watch.forget_before_boot()  # 重启过（可能换了系统）：上次开机时的 Claude Code 会话都不在了
    if os.environ.get("FRIDGE_NO_MDNS") != "1":
        netinfo.start_mdns(PORT)
    if os.environ.get("FRIDGE_NO_BACKGROUND") != "1":
        claude_watch.start_checker()  # Claude Code 做完 / 等你确认时给设备发提醒
        fontpack.font_pack(wait=False)  # 设备离线时用的中文字库：第一次要画几秒，提前在后台画好
    log.info("profile: %s, mDNS name: %s.local", db.profile(), netinfo.mdns_host())
    log.info("web (this PC):  http://127.0.0.1:%d", PORT)
    log.info("phone:          see Settings on this PC for the access link")  # 不把令牌写进日志
    yield
    netinfo.stop_mdns()


app = FastAPI(title=product.NAME, lifespan=lifespan)


def _same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


@app.middleware("http")
async def lan_auth(request: Request, call_next):
    if not security.host_allowed(request):  # DNS 重绑定：别人的域名指到了这台电脑
        return PlainTextResponse("unknown host", status_code=400)
    if not security.write_allowed(request):  # 别的网站让浏览器提交过来的
        return PlainTextResponse("cross-site request refused", status_code=403)
    path = request.url.path
    if path.startswith("/api/device/"):
        return await call_next(request)  # 设备接口由 X-Device-Token 校验
    if security.is_loopback(request):
        return await call_next(request)
    token = db.ensure_web_token()
    given = request.query_params.get("t", "")
    if _same(given, token):
        # 只跳回本站的路径（"//evil.com" 这种会被浏览器当成别的网站）
        resp = RedirectResponse(path if path.startswith("/") and not path.startswith("//") else "/", status_code=303)
        # cookie 按主机名区分、不分端口：名字和家用版（fridge_auth）不一样，两个版本在同一台电脑上不会互相顶掉
        resp.set_cookie(COOKIE, token, max_age=3600 * 24 * 365, httponly=True, samesite="lax")
        return resp
    if _same(request.cookies.get(COOKIE, ""), token):
        return await call_next(request)
    return HTMLResponse(
        "<meta name=viewport content='width=device-width'><p style='font:16px sans-serif;padding:20px'>"
        "请在电脑上打开设置页，用里面的“手机访问地址”。</p>",
        status_code=401,
    )


app.include_router(device_api.router)
app.include_router(web.router)


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}
