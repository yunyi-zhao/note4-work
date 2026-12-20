"""网页 / 接口的访问检查。仓库是公开的，这里按“别人看得到代码”来防：

- DNS 重绑定：恶意网站把自己的域名解析到 127.0.0.1，再用脚本读我们的页面。所以只认 Host 是 IP、localhost、
  本机的 mDNS 名（note4m-xxxxxx.local）或者设置里填的对外地址的请求（host_allowed）。设备用 IP 访问。
- CSRF：别的网站让浏览器往 127.0.0.1:8781 提交表单（删待办、改 key、往 USB 上的设备写别人的 Wi-Fi）。
  改东西的请求（POST 等）要么是同源的，要么不是浏览器发的（没有 Origin / Sec-Fetch-Site，比如钩子的 curl）。
- “本机就放行”只认真的本机连接：经过反向代理、隧道转发的（带 Forwarded / X-Forwarded-* / Via）不算本机。
  uvicorn 用 proxy_headers=False 启动（run_server.py），request.client 就是真正连进来的那一端。
- 请求体有上限（read_capped），日志里不出现手机访问令牌（RedactToken）。
"""

from __future__ import annotations

import ipaddress
import logging
import re
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from . import db, netinfo

LOOPBACK = {"127.0.0.1", "::1"}
_FORWARD_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip", "via")
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _hostname(host_header: str) -> str:
    """Host 头去掉端口，小写。[::1]:8781 → ::1。"""
    h = host_header.strip().lower()
    if h.startswith("["):
        return h[1:h.find("]")] if "]" in h else ""
    if h.count(":") == 1:
        h = h.split(":", 1)[0]
    return h.rstrip(".")


def host_allowed(request: Request) -> bool:
    host = _hostname(request.headers.get("host", ""))
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True  # 直接用 IP 访问：不可能是 DNS 重绑定
    except ValueError:
        pass
    if host == "localhost" or host == f"{netinfo.mdns_host()}.local":
        return True
    public = _hostname(db.get_os_setting("public_host") or "")
    return bool(public) and host == public


def is_loopback(request: Request) -> bool:
    """真的是这台电脑自己发来的（不是经过本机上的代理 / 隧道转进来的）。"""
    peer = request.client.host if request.client else ""
    if peer not in LOOPBACK:
        return False
    return not any(h in request.headers for h in _FORWARD_HEADERS)


def write_allowed(request: Request) -> bool:
    """改东西的请求：同源的浏览器请求，或者不是浏览器发的。"""
    if request.method in SAFE_METHODS:
        return True
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        return False
    origin = request.headers.get("origin")
    if origin is None:
        return site is None or site in ("same-origin", "none")  # curl / 钩子脚本不带 Origin
    if origin == "null":
        return False
    return urlsplit(origin).netloc.lower() == request.headers.get("host", "").strip().lower()


async def read_capped(request: Request, limit: int) -> bytes:
    """读请求体，超过 limit 字节就 413（先看 Content-Length，分块上传的边读边数）。"""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise HTTPException(status_code=413, detail="request body too large")
        except ValueError:
            raise HTTPException(status_code=400, detail="bad Content-Length") from None
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=413, detail="request body too large")
        chunks.append(chunk)
    return b"".join(chunks)


_TOKEN_QS = re.compile(r"([?&]t=)[^&\s\"]+")


class RedactToken(logging.Filter):
    """uvicorn 的访问日志会记下 GET /?t=<令牌>：换成 ***。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_TOKEN_QS.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        elif isinstance(record.msg, str):
            record.msg = _TOKEN_QS.sub(r"\1***", record.msg)
        return True
