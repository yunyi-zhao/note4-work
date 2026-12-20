"""局域网地址探测和 mDNS 广播。

设备通过 mDNS 找后端（电脑 IP 变了也能找到）：移动工作助手是 note4m-xxxxxx.local（随机起的、存在共用的数据库里，
Windows 和 Ubuntu 一样；配对时写进设备）。找不到时退回配对时记下的 IP。
只广播私有网段地址，Tailscale（100.64/10）等不广播。
"""

from __future__ import annotations

import ipaddress
import logging
import re
import secrets
import socket
import threading

from . import db, product

log = logging.getLogger("fridge.net")

SERVICE_TYPE = "_note4fridge._tcp.local."

_zc = None
_zc_lock = threading.Lock()


def _is_lan(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr.version == 4 and addr.is_private and not addr.is_loopback and not ip.startswith("169.254.")


def primary_lan_ip() -> str | None:
    """默认路由所在网卡的 IP（不真的发包）。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
        if _is_lan(ip):
            return ip
    except OSError:
        pass
    return next(iter(lan_ips()), None)


def lan_ips() -> list[str]:
    ips: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if _is_lan(ip) and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def public_host() -> str:
    configured = db.get_os_setting("public_host").strip()  # 两个系统各填各的
    return configured or primary_lan_ip() or "127.0.0.1"


def base_url(port: int) -> str:
    return f"http://{public_host()}:{port}"


def mdns_host() -> str:
    """设备按 <这个名字>.local 找后端。设置里可以改。

    移动工作助手：第一次用时随机起一个 note4m-xxxxxx 存进数据库。数据库是 Windows 和 Ubuntu 共用的，
    所以两个系统广播同一个名字（电脑名两边常常不一样），设备配对一次，开哪个系统都找得到。"""
    custom = re.sub(r"[^a-z0-9-]", "", db.get_setting("mdns_name").strip().lower())
    if custom:
        return custom[:63]
    name = f"{product.MDNS_PREFIX}-{secrets.token_hex(3)}"  # 不会是家用版的 note4-fridge
    db.set_setting("mdns_name", name)
    return name


MDNS_RETRIES = 3
MDNS_RETRY_S = 30.0


def start_mdns(port: int, retries: int = MDNS_RETRIES) -> None:
    """广播 <mdns_host()>.local。失败（刚停掉的旧进程还占着名字、网卡还没就绪）就在后台过 30 秒再试，最多 3 次。"""
    global _zc
    ip = primary_lan_ip()
    if not ip:
        log.warning("no LAN IPv4 address found; mDNS not started")
        return
    try:
        from zeroconf import ServiceInfo, Zeroconf
    except ImportError:
        log.warning("zeroconf not installed; mDNS not started")
        return
    with _zc_lock:
        if _zc is not None:
            return
        zc = None
        try:
            zc = Zeroconf(interfaces=[ip])
            info = ServiceInfo(
                SERVICE_TYPE,
                f"NOTE4 {mdns_host()}.{SERVICE_TYPE}",
                addresses=[socket.inet_aton(ip)],
                port=port,
                server=f"{mdns_host()}.local.",
                properties={"path": "/api/device"},
            )
            zc.register_service(info)
            _zc = zc
            log.info("mDNS: %s.local -> %s:%d", mdns_host(), ip, port)
            return
        except Exception as exc:  # noqa: BLE001 - mDNS 失败不影响主功能
            log.warning("mDNS registration failed (%s: %s)%s", type(exc).__name__, exc,
                        f", retrying in {MDNS_RETRY_S:.0f} s" if retries > 0 else "")
            if zc is not None:
                try:
                    zc.close()
                except Exception:  # noqa: BLE001
                    pass
    if retries > 0:
        t = threading.Timer(MDNS_RETRY_S, start_mdns, args=(port, retries - 1))
        t.daemon = True
        t.start()


def stop_mdns() -> None:
    global _zc
    with _zc_lock:
        if _zc is not None:
            try:
                _zc.unregister_all_services()
                _zc.close()
            finally:
                _zc = None
