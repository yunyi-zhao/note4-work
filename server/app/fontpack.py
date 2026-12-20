"""设备自己画中文用的字库：电脑（后端）不在线时，设备翻看缓存的页面、自己画提醒页（标题是中文）要用。

GB2312 + ASCII，16 px 常规和 20 px 粗体，设备只取一次（GET /api/device/offline/font，/config 的 "font" 是版本号）。
画一次要几秒，画好存进数据文件夹；两个系统共用同一份（见 _font_key）。
固件那边还留着“离线时直连 DeepSeek”的代码，这个版本不给离线包（/config 的 "offline" 恒为 null），那部分不会用到。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import struct
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw

from . import db, render

log = logging.getLogger("fridge.fontpack")

FONT_FORMAT = 1
FONT_SIZES = (("regular", 16, 22), ("bold", 20, 28))  # 字体、字号、建议行高
FONT_EXTRA = "℃°·—–…“”‘’€£¥✓×÷→←↑↓▲▼●○■□★☆～•"

_font_lock = threading.Lock()
_font_cache: tuple[str, bytes] | None = None
_font_building = False


def _charset() -> list[int]:
    cps = set(range(0x20, 0x7F))
    for hi in range(0xA1, 0xF8):
        for lo in range(0xA1, 0xFF):
            try:
                ch = bytes([hi, lo]).decode("gb2312")
            except UnicodeDecodeError:
                continue
            cps.add(ord(ch))
    cps |= {ord(c) for c in FONT_EXTRA}
    return sorted(c for c in cps if c <= 0xFFFF)


def _common(ch: str) -> bool:
    return 0x21 <= ord(ch) < 0x7F or 0x4E00 <= ord(ch) <= 0x9FFF or ch in "，。、：；！？“”‘’（）《》…—·"


def _font_key() -> str:
    """字库文件的名字只看格式、字号和字符，不看用的是哪个字体文件：双系统笔记本上 Windows（微软雅黑）和
    Ubuntu（Noto Sans CJK）共用数据文件夹，哪边先画好就都用那一份，换系统时设备不用重新下载 1 MB 字库。"""
    return hashlib.sha1(json.dumps([FONT_FORMAT, FONT_SIZES, FONT_EXTRA]).encode()).hexdigest()[:12]


def _fonts_found() -> bool:
    return all(render.font_path(kind) for kind, _, _ in FONT_SIZES)


def build_font_pack() -> bytes:
    """格式（小端）：
      "NFP1"  u16 字数 n  u8 字号数 m  u8 0
      每个字号 8 字节：u8 行高（像素）u8 每行字节数  u8 建议行距  u8 0  u32 这个字号的数据从哪开始（相对文件头）
      u16 码位[n]（从小到大）
      每个字号：u8 宽度[n]（前进宽度，像素），然后 n 个位图（行高 × 每行字节数，高位在左，1 = 黑）
    竖直方向只留所有字形墨迹的公共范围，所以每个字号的行高是固定的。"""
    cps = _charset()
    chars = [chr(c) for c in cps]
    blocks: list[tuple[int, int, int, bytes]] = []
    for kind, size, line_h in FONT_SIZES:
        f = render.font(kind, size)
        ascent, descent = f.getmetrics()
        full_h = ascent + descent
        imgs = []
        top, bottom, right = full_h, 0, 1
        for ch in chars:
            img = Image.new("1", (size * 2, full_h), 0)
            d = ImageDraw.Draw(img)
            d.fontmode = "1"
            d.text((0, 0), ch, font=f, fill=1)
            box = img.getbbox()
            if box and _common(ch):  # 格子大小按汉字、ASCII 和常用标点定，少数特别高 / 宽的符号裁掉一点
                top, bottom, right = min(top, box[1]), max(bottom, box[3]), max(right, box[2])
            imgs.append(img)
        if bottom <= top:
            top, bottom = 0, full_h
        cell_w = (right + 7) // 8 * 8
        widths = [max(1, min(cell_w, round(f.getlength(ch)))) for ch in chars]
        bitmaps = bytearray()
        for img in imgs:
            bitmaps += img.crop((0, top, cell_w, bottom)).tobytes("raw", "1")
        blocks.append((bottom - top, cell_w // 8, line_h, bytes(widths) + bytes(bitmaps)))
    header_len = 8 + 8 * len(blocks) + 2 * len(cps)
    out = bytearray(b"NFP1" + struct.pack("<HBB", len(cps), len(blocks), 0))
    offset = header_len
    for h, row_bytes, line_h, data in blocks:
        out += struct.pack("<BBBBI", h, row_bytes, line_h, 0, offset)
        offset += len(data)
    out += struct.pack(f"<{len(cps)}H", *cps)
    for *_, data in blocks:
        out += data
    return bytes(out)


def _font_file(k: str) -> Path:
    return db.db_path().parent / f"offline_font_{k}.bin"


def font_pack(wait: bool = True) -> bytes | None:
    """字库（第一次要画几秒，画好存进 data 目录）。wait=False 时还没画好就在后台画，先返回 None。"""
    global _font_cache, _font_building
    k = _font_key()
    if _font_cache and _font_cache[0] == k:
        return _font_cache[1]
    path = _font_file(k)
    if path.is_file():
        _font_cache = (k, path.read_bytes())
        return _font_cache[1]
    if not wait:
        if os.environ.get("FRIDGE_NO_BACKGROUND") == "1":  # 测试里不开后台线程
            return None
        with _font_lock:
            if not _font_building:
                _font_building = True
                threading.Thread(target=_build_in_background, name="offline-font", daemon=True).start()
        return None
    with _font_lock:
        if _font_cache and _font_cache[0] == k:
            return _font_cache[1]
        data = build_font_pack()
        if not _fonts_found():
            log.warning("no CJK font found: the offline font pack is not saved (install fonts-noto-cjk)")
        else:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            except OSError as exc:
                log.warning("could not save the font pack: %s", exc)
        _font_cache = (k, data)
        return data


def _build_in_background() -> None:
    global _font_building
    try:
        t0 = time.monotonic()
        data = font_pack(wait=True)
        log.info("offline font pack ready: %d bytes in %.1f s", len(data or b""), time.monotonic() - t0)
    except Exception:  # noqa: BLE001 - 只是下次再试
        log.exception("building the offline font pack failed")
    finally:
        _font_building = False


def font_hash() -> str | None:
    """/config 里的字库版本；还没画好时 None（在后台画，设备下次同步再取）。"""
    data = font_pack(wait=False)
    return render.frame_hash(data) if data else None
