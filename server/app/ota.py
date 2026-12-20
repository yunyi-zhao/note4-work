"""无线更新固件（OTA）。

控制台点“编译并无线推送”→ publish()：把编译好的 .bin 存进 data/firmware/，记下版本、大小、SHA-256。
设备每次请求都带着自己的版本（X-Fw = 编译时写进固件工程 version.txt 的时间戳，如 20261129.193015）；
推送的版本比它新，/api/device/config 里就多一个 "ota"，设备去 /api/device/firmware/{版本} 下载，
校验后写进另一个程序槽、重启。新固件要连上后端才算数，否则设备自动退回旧版本（同一版本最多试 3 次）。

只给比设备上新的版本：用 USB 刷了更新的固件后，之前的推送自然作废，不会被“降级”。

工作版安装包里带着通用固件（bundled_firmware/*.bin）：后端启动时如果它比已推送的新，就自动推送
（publish_bundled），装了新版安装包，设备下次同步就自己更新。
"""

from __future__ import annotations

import hashlib
import os
import re
import struct
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import db

PROJECT_NAME = "note4_fridge"
APP_SLOT_BYTES = 0x400000           # partitions.csv 里 ota_0 / ota_1 各 4 MB
VERSION_RE = re.compile(r"^\d{8}\.\d{6}$")
MIN_BATTERY = 30                    # 和固件一致：不插 USB 时电量低于这个不更新
MAX_TRIES = 3                       # 和固件一致：同一版本最多试几次（下载失败、校验失败、装上后被退回都算）

_IMAGE_MAGIC = 0xE9
_DESC_OFFSET = 32                   # esp_image_header_t (24) + 第一个段头 (8)
_DESC_MAGIC = 0xABCD5432


@dataclass
class Image:
    version: str
    project: str
    built: str                      # 编译日期时间（来自固件里的 __DATE__ __TIME__，仅供参考）
    idf: str
    size: int
    sha256: str


@dataclass
class Status:
    state: str                      # none / waiting / installing / retry / failed / done
    text: str


def firmware_dir() -> Path:
    return db.db_path().parent / "firmware"


def _cstr(data: bytes, start: int, length: int) -> str:
    return data[start:start + length].split(b"\0", 1)[0].decode("ascii", "replace")


def parse(data: bytes) -> Image:
    """读 ESP-IDF 程序镜像开头的 esp_app_desc_t。不是本项目的固件就抛 ValueError。"""
    if len(data) < 256 or data[0] != _IMAGE_MAGIC:
        raise ValueError("不是 ESP32 固件镜像（.bin）")
    if struct.unpack_from("<I", data, _DESC_OFFSET)[0] != _DESC_MAGIC:
        raise ValueError("固件里找不到版本信息（esp_app_desc）")
    base = _DESC_OFFSET + 16        # magic, secure_version, reserv1[2]
    version = _cstr(data, base, 32)
    project = _cstr(data, base + 32, 32)
    built = f"{_cstr(data, base + 80, 16)} {_cstr(data, base + 64, 16)}"
    idf = _cstr(data, base + 96, 32)
    return Image(version, project, built, idf, len(data), hashlib.sha256(data).hexdigest())


def newer(a: str | None, b: str | None) -> bool:
    """版本 a 是否比 b 新。b 不是时间戳格式（旧固件的 "0.1.0"、没写 version.txt 时的 "1"）算最旧。"""
    if not a or not VERSION_RE.match(a):
        return False
    if not b or not VERSION_RE.match(b):
        return True
    return a > b


def pretty(version: str | None) -> str:
    """20261129.193015 → 11-29 19:30"""
    if version and VERSION_RE.match(version):
        return f"{version[4:6]}-{version[6:8]} {version[9:11]}:{version[11:13]}"
    return version or "未知"


def publish(data: bytes) -> Image:
    img = parse(data)
    if img.project != PROJECT_NAME:
        raise ValueError(f"这是 {img.project or '别的工程'} 的固件，不是 {PROJECT_NAME}")
    if not VERSION_RE.match(img.version):
        raise ValueError(f"固件版本 {img.version!r} 不是编译时间戳：请用控制台编译（它会先写 version.txt）")
    if img.size > APP_SLOT_BYTES:
        raise ValueError(f"固件 {img.size} 字节，超过程序槽 {APP_SLOT_BYTES} 字节")
    folder = firmware_dir()
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{img.version}.bin"
    tmp = target.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)
    for old in folder.glob("*.bin"):
        if old != target:
            old.unlink(missing_ok=True)
    for key, value in (("ota_version", img.version), ("ota_size", str(img.size)), ("ota_sha256", img.sha256),
                       ("ota_published_at", str(int(time.time()))), ("ota_downloads", "0"),
                       ("ota_last_download", "0"), ("ota_done", "")):
        db.set_setting(key, value)
    db.log_event("ota", None, f"推送固件 {pretty(img.version)}（{img.size / 1048576:.2f} MB），等设备来取")
    return img


BUNDLE_DIR = db.SERVER_DIR / "bundled_firmware"


def publish_bundled() -> Image | None:
    """安装包里带的固件比已推送的新就推送；没有带 / 不新 / 坏文件时什么都不做。"""
    newest: tuple[str, bytes] | None = None
    for path in sorted(BUNDLE_DIR.glob("*.bin")) if BUNDLE_DIR.is_dir() else []:
        data = path.read_bytes()
        try:
            img = parse(data)
        except ValueError:
            continue
        if img.project == PROJECT_NAME and VERSION_RE.match(img.version) and (newest is None or img.version > newest[0]):
            newest = (img.version, data)
    if newest is None:
        return None
    published = db.get_setting("ota_version")
    if published and not newer(newest[0], published):
        return None
    return publish(newest[1])


def cancel() -> None:
    for old in firmware_dir().glob("*.bin"):
        old.unlink(missing_ok=True)
    db.set_setting("ota_version", "")


def current() -> dict[str, Any] | None:
    """当前推送的固件；没有推送、或文件不见了返回 None。"""
    version = db.get_setting("ota_version")
    if not version:
        return None
    path = firmware_dir() / f"{version}.bin"
    if not path.is_file():
        return None
    return {
        "version": version,
        "path": path,
        "size": db.get_int_setting("ota_size", path.stat().st_size),
        "sha256": db.get_setting("ota_sha256"),
        "published_at": db.get_int_setting("ota_published_at", 0),
        "downloads": db.get_int_setting("ota_downloads", 0),
        "last_download": db.get_int_setting("ota_last_download", 0),
    }


# 这两个早期移动固件早于签名版。工作版曾共用 project 名，不能只比较版本大小。
MOBILE_FIRMWARE = {"20261214.165106", "20261214.232413", "20261215.004724"}


def mobile_firmware(version: str | None) -> bool:
    """只允许已发布的移动固件接收自动更新。每次发布新固件时登记版本。"""
    return version in MOBILE_FIRMWARE


def offer_for(device_fw: str | None) -> dict[str, Any] | None:
    """放进 /config 的 "ota"：只有推送的版本比设备上的新才给。"""
    cur = current()
    if cur is None or not newer(cur["version"], device_fw):
        return None
    return {"version": cur["version"], "size": cur["size"], "sha256": cur["sha256"],
            "url": f"/api/device/firmware/{cur['version']}"}


def file_for(version: str) -> Path | None:
    cur = current()
    return cur["path"] if cur is not None and cur["version"] == version else None


def note_download(device_id: str, version: str) -> None:
    n = db.get_int_setting("ota_downloads", 0) + 1
    db.set_setting("ota_downloads", str(n))
    db.set_setting("ota_last_download", str(int(time.time())))
    db.log_event("ota", None, f"{device_id} 开始下载固件 {pretty(version)}（第 {n} 次）")


def note_report(device_id: str, device_fw: str | None) -> None:
    """设备报上来的版本已经是推送的版本：记一次“更新成功”。"""
    version = db.get_setting("ota_version")
    if version and device_fw == version and db.get_setting("ota_done") != version:
        db.set_setting("ota_done", version)
        db.log_event("ota", None, f"{device_id} 已更新到固件 {pretty(version)}")


def _parse_iso(value: str | None) -> float:
    try:
        return datetime.fromisoformat(value).timestamp() if value else 0.0
    except ValueError:
        return 0.0


def status(device: dict[str, Any] | None, sleep_seconds: int = 300) -> Status:
    """给控制台看的推送进度。device 是 db.get_device() 的一行（可为 None）。"""
    cur = current()
    if cur is None:
        return Status("none", "")
    ver = pretty(cur["version"])
    fw = (device or {}).get("firmware")
    if device and not newer(cur["version"], fw):
        if fw == cur["version"]:
            return Status("done", f"设备已无线更新到 {ver} 这一版")
        return Status("done", f"设备上的固件（{pretty(fw)}）比推送的 {ver} 还新，这次推送不用装了")
    if device is None:
        return Status("waiting", f"已推送 {ver}，设备还没连上过后端")
    battery, charging = device.get("battery"), bool(device.get("charging"))
    low = battery is not None and 0 <= battery < MIN_BATTERY and not charging
    if cur["downloads"] == 0:
        if low:
            return Status("waiting", f"已推送 {ver}；设备电量 {battery}%，低于 {MIN_BATTERY}% 不更新，插上 USB 后会装")
        minutes = max(1, round(sleep_seconds / 60))
        return Status("waiting", f"已推送 {ver}，等设备下次同步来取（用电池最多 {minutes} 分钟，按一下设备的键马上取）")
    seen_after = _parse_iso(device.get("last_seen")) - cur["last_download"]
    if seen_after < 90:  # 下载、写入、重启、新固件第一次连上后端，大约半分钟到一分钟
        return Status("installing", f"设备正在下载安装 {ver}（约半分钟，装完自动重启）")
    if cur["downloads"] >= MAX_TRIES:
        return Status("failed", f"设备试了 {cur['downloads']} 次还是旧版本，不会再试这一版：下载 / 校验出错，"
                                "或者新固件起不来、连不上后端被自动退回了。插 USB 看串口日志，或者直接用 USB 刷入")
    return Status("retry", f"设备下载过 {ver} 但还是旧版本（下载出错或被自动退回了），下次同步会再试")
