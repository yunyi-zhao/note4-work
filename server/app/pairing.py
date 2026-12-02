"""用 USB 线和设备配对（主要给工作版：后端装在要监控的那台电脑上，设备跟着它走）。

设备插在这台电脑上，后端往它的 USB 串口写一行命令（协议见固件 main/pair.h）：
  NOTE4 HELLO        → NOTE4 INFO {"id","fw","paired","name","host","wifi":[已存的 Wi-Fi 名]}
  NOTE4 PAIR {json}  → NOTE4 PAIRED（设备存好后自己重启）
  NOTE4 UNPAIR       → NOTE4 UNPAIRED
写进设备的是：设备令牌（= 配对密钥，设备以后每个请求都带着它）、这台电脑的局域网 IP、mDNS 名
（电脑换了 IP 也能找到）、端口、电脑名，以及 Wi-Fi 名和密码。Wi-Fi 密码只走 USB 线，不经过网络；
网页上没填密码时，用这台电脑自己存的那个 Wi-Fi 的密码（只在后端里转一下，不显示）。

打开串口时先拉低 RTS 再拉低 DTR：ESP32-S3 的 USB 串口在 DTR=0、RTS=1 时会复位芯片，
这样不经过那个状态，不会把设备重启。Linux 打开串口时内核会先把两根线都拉高（不复位），然后照样处理；
万一设备还是重启了，会每隔一会儿重发，等它起来。
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any

from . import db, netinfo

log = logging.getLogger("fridge.pair")

ESPRESSIF_VID = 0x303A
REPLY_RE = re.compile(r"NOTE4 (INFO|PAIRED|UNPAIRED|ERROR)\b ?(.*)")
ERRORS = {
    "bad_json": "设备没看懂配对信息（固件太旧？）",
    "bad_token": "配对密钥不对",
    "no_address": "没有这台电脑的地址",
    "too_long": "电脑名或地址太长",
    "bad_port": "端口不对",
    "bad_wifi": "Wi-Fi 名或密码不对（名字最长 32 字节，密码 8–64 位）",
    "nvs": "设备存储写入失败",
    "restarting": "设备正在重启，过几秒再试",
    "unknown_command": "设备上的固件不支持 USB 配对，要先刷新固件",
}


class PairError(Exception):
    pass


@dataclass
class UsbDevice:
    port: str
    description: str
    info: dict[str, Any] = field(default_factory=dict)  # HELLO 的回答；没问到时为空
    error: str = ""


def list_ports() -> list[tuple[str, str]]:
    """插着的 ESP32-S3（乐鑫 USB 串口）：[(端口, 描述)]。"""
    try:
        from serial.tools import list_ports as lp
    except ImportError:
        return []
    out = []
    for p in lp.comports():
        if p.vid == ESPRESSIF_VID:
            out.append((p.device, p.description or p.device))
    return sorted(out)


def _open(port: str):
    import serial

    s = serial.Serial()
    s.port, s.baudrate, s.timeout, s.write_timeout = port, 115200, 0.2, 2
    s.rts = False  # 先 RTS 再 DTR，见模块说明
    s.dtr = True
    try:
        s.open()
    except serial.SerialException as exc:
        raise PairError(f"打不开 {port}：{_serial_reason(exc)}") from exc
    s.dtr = False
    return s


def _serial_reason(exc: Exception) -> str:
    text = str(exc)
    if "PermissionError" in text or "Access is denied" in text or "拒绝访问" in text:
        return "端口被别的程序占着（串口监视器？），关掉再试"
    if "Permission denied" in text:
        return "没有串口权限（Ubuntu 上要把用户加进 dialout 组：sudo usermod -aG dialout $USER，然后重新登录）"
    return text


def _command(port: str, cmd: str, timeout: float = 8.0) -> tuple[str, str]:
    """发一条命令，等设备回答。返回 (INFO/PAIRED/UNPAIRED/ERROR, 后面的内容)。"""
    s = _open(port)
    try:
        time.sleep(0.2)
        s.reset_input_buffer()
        buf = ""
        deadline = time.monotonic() + timeout
        next_send = 0.0
        while time.monotonic() < deadline:
            if time.monotonic() >= next_send:  # 设备万一因为开串口重启了，起来后还能收到
                s.write(f"\nNOTE4 {cmd}\n".encode())
                next_send = time.monotonic() + 2.5
            buf += s.read(4096).decode("utf-8", errors="replace")
            for line in buf.splitlines():
                m = REPLY_RE.search(line)
                if m and (m.group(1) != "INFO" or line.rstrip().endswith("}")):
                    return m.group(1), m.group(2).strip()
            buf = buf[-8192:]
        raise PairError(f"{port} 上的设备没有回应（固件太旧，或者不是 NOTE4）")
    finally:
        s.close()


def hello(port: str) -> dict[str, Any]:
    kind, rest = _command(port, "HELLO", timeout=6.0)
    if kind == "ERROR":
        raise PairError(ERRORS.get(rest, rest))
    try:
        info = json.loads(rest)
    except ValueError as exc:
        raise PairError("设备回的信息看不懂") from exc
    return info if isinstance(info, dict) else {}


def scan() -> list[UsbDevice]:
    out = []
    for port, desc in list_ports():
        d = UsbDevice(port, desc)
        try:
            d.info = hello(port)
        except PairError as exc:
            d.error = str(exc)
        out.append(d)
    return out


def computer_name() -> str:
    return socket.gethostname()[:40]


def pair_payload(wifi: list[tuple[str, str]], port: int) -> dict[str, Any]:
    host = netinfo.public_host()
    return {"token": db.ensure_device_token(), "host": "" if host == "127.0.0.1" else host, "port": port,
            "mdns": netinfo.mdns_host(), "name": computer_name(),
            "wifi": [{"ssid": s, "pass": p} for s, p in wifi]}


def pair(port: str, wifi: list[tuple[str, str]], server_port: int) -> dict[str, Any]:
    """把这台电脑的地址、配对密钥和 Wi-Fi 写进设备。返回设备 HELLO 的信息（含 id）。"""
    info = hello(port)
    payload = pair_payload(wifi, server_port)
    if not payload["host"] and not payload["mdns"]:
        raise PairError("这台电脑没有局域网地址（没连网？）")
    kind, rest = _command(port, "PAIR " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    if kind != "PAIRED":
        raise PairError(ERRORS.get(rest, rest or "设备拒绝了配对"))
    db.log_event("pair", None, f"和设备 {info.get('id', '?')} 配对（USB，{port}）",
                  {"device": info.get("id"), "port": port, "wifi": [s for s, _ in wifi]})
    log.info("paired %s on %s", info.get("id"), port)
    return info


def unpair(port: str) -> dict[str, Any]:
    info = hello(port)
    kind, rest = _command(port, "UNPAIR")
    if kind != "UNPAIRED":
        raise PairError(ERRORS.get(rest, rest or "设备没有解除配对"))
    return info


# ---------------------------------------------------------------- 这台电脑的 Wi-Fi

def _run(args: list[str]) -> str:
    try:
        r = subprocess.run(args, capture_output=True, timeout=8,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return ""
    for enc in ("utf-8", "gbk", "latin-1"):
        try:
            return r.stdout.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def current_wifi() -> str:
    """这台电脑现在连着的 Wi-Fi 名；连的是网线 / 查不到时为空。"""
    if os.name == "nt":
        for line in _run(["netsh", "wlan", "show", "interfaces"]).splitlines():
            k, _, v = line.partition(":")
            if k.strip() == "SSID" and v.strip():
                return v.strip()
        return ""
    out = _run(["nmcli", "-t", "-f", "active,ssid", "dev", "wifi"])
    for line in out.splitlines():
        if line.startswith("yes:"):
            return line[4:].replace("\\:", ":")
    return _run(["iwgetid", "-r"]).strip()


def saved_wifi_password(ssid: str) -> str | None:
    """这台电脑存的这个 Wi-Fi 的密码（拿不到时 None：没存过、要管理员权限、开放网络）。"""
    if not ssid or any(c in ssid for c in "\"\r\n"):
        return None
    if os.name == "nt":
        out = _run(["netsh", "wlan", "show", "profile", f"name={ssid}", "key=clear"])
        for line in out.splitlines():
            k, _, v = line.partition(":")
            if k.strip() in ("Key Content", "关键内容") and v.strip():
                return v.strip()
        return None
    out = _run(["nmcli", "-s", "-g", "802-11-wireless-security.psk", "connection", "show", "id", ssid]).strip()
    return out or None
