"""墨水屏绘图基础：字体、画布、页眉页脚、标签、天气图标、大号时钟字模、状态条。

设备帧格式（与 zectrix_epd 驱动一致）：逐行、每字节 8 像素、高位在左、1=白 0=黑，共 15000 字节。
文字一律关闭抗锯齿（fontmode "1"），墨水屏没有灰度，抗锯齿出来的灰边会变成毛刺。
"""

from __future__ import annotations

import hashlib
import math
import os
import struct
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import clock

W, H = 400, 300
FRAME_BYTES = W * H // 8
BLACK, WHITE = 0, 1

# 字体：Windows 用微软雅黑 / 宋体（宋体 12–16px 自带点阵，小字最清楚）；Ubuntu 用 Noto Sans CJK（fonts-noto-cjk）
# 或文泉驿。FRIDGE_FONT_DIR 可以指定额外的字体目录（优先）。.ttc 里简体中文那一款的序号写在后面。
FONT_DIRS = [Path(p) for p in (os.environ.get("FRIDGE_FONT_DIR", ""), r"C:\Windows\Fonts",
                               "/usr/share/fonts", "/usr/local/share/fonts",
                               str(Path.home() / ".local/share/fonts"), str(Path.home() / ".fonts")) if p]
_FONT_CANDIDATES: dict[str, list[tuple[str, int]]] = {
    "bold": [("msyhbd.ttc", 0), ("simhei.ttf", 0), ("NotoSansCJK-Bold.ttc", 2), ("NotoSansSC-VF.ttf", 0),
             ("NotoSansCJKsc-Bold.otf", 0), ("wqy-zenhei.ttc", 0), ("wqy-microhei.ttc", 0)],
    "regular": [("msyh.ttc", 0), ("simhei.ttf", 0), ("NotoSansCJK-Regular.ttc", 2), ("NotoSansSC-VF.ttf", 0),
                ("NotoSansCJKsc-Regular.otf", 0), ("wqy-zenhei.ttc", 0), ("wqy-microhei.ttc", 0)],
    "small": [("simsun.ttc", 0), ("msyh.ttc", 0), ("wqy-zenhei.ttc", 0), ("NotoSansCJK-Regular.ttc", 2),
              ("NotoSansSC-VF.ttf", 0), ("NotoSansCJKsc-Regular.otf", 0), ("wqy-microhei.ttc", 0)],
}


@lru_cache(maxsize=None)
def _find_font_file(name: str) -> Path | None:
    for d in FONT_DIRS:
        p = d / name
        if p.is_file():
            return p
    for d in FONT_DIRS:  # Linux 的字体在子目录里（/usr/share/fonts/opentype/noto/…）；Windows 的字体目录是平的
        if d.is_dir() and d != _WINDOWS_FONTS:
            try:
                hit = next(d.rglob(name), None)
            except OSError:
                hit = None
            if hit is not None:
                return hit
    return None


_WINDOWS_FONTS = Path(r"C:\Windows\Fonts")


def font_path(kind: str) -> Path | None:
    """这类字实际用的字体文件（安装检查用）；一个都没有时 None。"""
    return next((p for p in (_find_font_file(n) for n, _ in _FONT_CANDIDATES[kind]) if p), None)


HEADER_H = 34
FOOTER_Y = 270
PATCH_RECT = (0, 236, 400, 64)          # 设备缓存的状态条（正在听 / 思考中）：x, y, w, h
CLOCK_RECT = (8, 0, 232, 88)            # 首页时钟区域，x 和宽度都是 8 的倍数（设备按字节局刷）
CLOCK_FONT_SIZE = 84


@lru_cache(maxsize=64)
def font(kind: str, size: int) -> ImageFont.FreeTypeFont:
    for name, index in _FONT_CANDIDATES[kind]:
        path = _find_font_file(name)
        if path is None:
            continue
        f = ImageFont.truetype(str(path), size, index=index)
        if name.endswith("-VF.ttf") and kind == "bold":
            try:  # 可变字体：粗体要自己选字重
                f.set_variation_by_axes([700])
            except (OSError, ValueError):
                pass
        return f
    return ImageFont.load_default(size)


@dataclass
class DeviceStatus:
    battery: int | None = None
    charging: bool = False


@dataclass
class VoiceView:
    transcript: str = ""
    reply: str = ""
    changes: list[str] = field(default_factory=list)
    error: bool = False
    kind: str = "voice"  # voice / research（联网查询结果：标题不同，回答可以更长）
    link: str = ""       # 联网查询的来源网页：手机碰 NFC 打开它（nfc.py）


def new_canvas() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("1", (W, H), WHITE)
    draw = ImageDraw.Draw(img)
    draw.fontmode = "1"
    return img, draw


def frame_png(data: bytes) -> bytes:
    """设备帧（1bpp，W×H）转 PNG，给网页和小程序预览。"""
    import io
    buf = io.BytesIO()
    Image.frombytes("1", (W, H), data).convert("L").save(buf, "PNG")
    return buf.getvalue()


def frame_bytes(img: Image.Image) -> bytes:
    data = img.convert("1").tobytes("raw", "1")
    assert len(data) == FRAME_BYTES
    return data


def frame_hash(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()[:16]


def text_w(draw: ImageDraw.ImageDraw, text: str, f: ImageFont.FreeTypeFont) -> int:
    return int(draw.textlength(text, font=f))


def ellipsize(draw: ImageDraw.ImageDraw, text: str, f: ImageFont.FreeTypeFont, max_w: int) -> str:
    if text_w(draw, text, f) <= max_w:
        return text
    while text and text_w(draw, text + "…", f) > max_w:
        text = text[:-1]
    return text + "…"


def wrap(draw: ImageDraw.ImageDraw, text: str, f: ImageFont.FreeTypeFont, max_w: int,
         max_lines: int) -> list[str]:
    """按字符折行（中文没有空格分词），超出行数时最后一行加省略号。"""
    lines: list[str] = []
    for para in text.replace("\r", "").split("\n"):
        cur = ""
        for ch in para:
            if text_w(draw, cur + ch, f) > max_w and cur:
                lines.append(cur)
                cur = "" if ch == " " else ch
            else:
                cur += ch
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = ellipsize(draw, lines[-1] + "…………", f, max_w)
    return lines


# ---------------------------------------------------------------- pieces

def draw_battery(draw: ImageDraw.ImageDraw, x: int, y: int, status: DeviceStatus, fg: int) -> int:
    """在 (x, y) 画电池百分比和图标，返回占用宽度。"""
    if status.battery is None:
        return 0
    f = font("small", 14)
    label = f"{status.battery}%"
    tw = text_w(draw, label, f)
    draw.text((x, y + 1), label, font=f, fill=fg)
    bx = x + tw + 4
    draw.rectangle((bx, y + 2, bx + 20, y + 12), outline=fg)
    draw.rectangle((bx + 21, y + 5, bx + 22, y + 9), fill=fg)
    fill_w = max(0, min(18, round(18 * status.battery / 100)))
    if fill_w:
        draw.rectangle((bx + 2, y + 4, bx + 1 + fill_w, y + 10), fill=fg)
    if status.charging:
        cx, bg = bx + 10, (WHITE if fg == BLACK else BLACK)
        draw.polygon([(cx + 2, y + 2), (cx - 4, y + 8), (cx, y + 8), (cx - 2, y + 13),
                      (cx + 4, y + 6), (cx, y + 6)], fill=bg, outline=fg)
    return tw + 4 + 23


def battery_width(status: DeviceStatus) -> int:
    if status.battery is None:
        return 0
    img = Image.new("1", (1, 1))
    return text_w(ImageDraw.Draw(img), f"{status.battery}%", font("small", 14)) + 4 + 23


def draw_header(draw: ImageDraw.ImageDraw, title: str, status: DeviceStatus, right_extra: str = "",
                on: date | None = None) -> None:
    on = on or clock.today()
    draw.rectangle((0, 0, W - 1, HEADER_H - 1), fill=BLACK)
    draw.text((10, 4), title, font=font("bold", 20), fill=WHITE)
    f = font("small", 16)
    right = f"{on.month}月{on.day}日 {clock.weekday_cn(on)}"
    if right_extra:
        right = f"{right_extra}  {right}"
    right_edge = W - 10
    bw = battery_width(status)
    if bw:
        draw_battery(draw, right_edge - bw, 10, status, WHITE)
        right_edge -= bw + 12
    draw.text((right_edge - text_w(draw, right, f), 9), right, font=f, fill=WHITE)


def draw_footer(draw: ImageDraw.ImageDraw, text: str) -> None:
    draw.line((0, FOOTER_Y, W - 1, FOOTER_Y), fill=BLACK)
    f = font("small", 14)
    draw.text(((W - text_w(draw, text, f)) // 2, FOOTER_Y + 8), text, font=f, fill=BLACK)


def draw_badge(draw: ImageDraw.ImageDraw, right_x: int, cy: int, text: str, inverted: bool,
               size: int = 16) -> int:
    f = font("bold", size) if inverted else font("regular", size)
    tw = text_w(draw, text, f)
    half = size // 2 + 4
    x0, x1 = right_x - tw - 12, right_x
    if inverted:
        draw.rounded_rectangle((x0, cy - half, x1, cy + half), radius=4, fill=BLACK)
        draw.text((x0 + 6, cy - half + 2), text, font=f, fill=WHITE)
    else:
        draw.rounded_rectangle((x0, cy - half, x1, cy + half), radius=4, outline=BLACK)
        draw.text((x0 + 6, cy - half + 2), text, font=f, fill=BLACK)
    return x1 - x0


def draw_loc_tag(draw: ImageDraw.ImageDraw, x: int, cy: int, location: str) -> int:
    ch = {"冷藏": "藏", "冷冻": "冻"}.get(location, "他")
    f = font("small", 14)
    if location == "冷冻":
        draw.rectangle((x, cy - 9, x + 18, cy + 9), fill=BLACK)
        draw.text((x + 2, cy - 7), ch, font=f, fill=WHITE)
    else:
        draw.rectangle((x, cy - 9, x + 18, cy + 9), outline=BLACK)
        draw.text((x + 2, cy - 7), ch, font=f, fill=BLACK)
    return 18


# ---------------------------------------------------------------- weather icons

def _cloud(draw: ImageDraw.ImageDraw, x: int, y: int, s: int, fill: int = BLACK) -> None:
    """在 (x, y, x+s, y+0.6s) 里画一朵实心云。"""
    h = int(s * 0.6)
    draw.ellipse((x, y + h * 0.35, x + s * 0.45, y + h), fill=fill)
    draw.ellipse((x + s * 0.22, y, x + s * 0.72, y + h * 0.85), fill=fill)
    draw.ellipse((x + s * 0.5, y + h * 0.25, x + s, y + h), fill=fill)
    draw.rectangle((x + s * 0.2, y + h * 0.6, x + s * 0.8, y + h), fill=fill)


def _sun(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float, width: int) -> None:
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=BLACK, width=width)
    for i in range(8):
        a = i * math.pi / 4
        draw.line((cx + math.cos(a) * r * 1.45, cy + math.sin(a) * r * 1.45,
                   cx + math.cos(a) * r * 2.0, cy + math.sin(a) * r * 2.0), fill=BLACK, width=width)


def _moon(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float) -> None:
    """实心月牙：黑圆挖掉右上偏移的白圆。"""
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=BLACK)
    o = r * 0.55
    draw.ellipse((cx - r + o, cy - r - o * 0.4, cx + r + o, cy + r - o * 0.4), fill=WHITE)


def draw_weather_icon(draw: ImageDraw.ImageDraw, x: int, y: int, s: int, kind: str) -> None:
    """在 s×s 的方框里画天气图标（纯黑白矢量形状）。夜里晴 / 少云用 moon / partly_night。"""
    lw = max(2, s // 16) if s >= 32 else 1  # 小图标（逐小时）线细一点，不然雨点糊成一块
    if kind == "sun":
        _sun(draw, x + s / 2, y + s / 2, s * 0.2, lw)
    elif kind == "moon":
        _moon(draw, x + s / 2, y + s / 2, s * 0.34)
    elif kind == "partly_night":
        _moon(draw, x + s * 0.36, y + s * 0.34, s * 0.24)
        cx, cy, cs = x + int(s * 0.25), y + int(s * 0.38), int(s * 0.75)
        _cloud(draw, cx - 2, cy - 2, cs + 4, fill=WHITE)  # 白边把云和月牙分开
        _cloud(draw, cx, cy, cs)
    elif kind == "partly":
        _sun(draw, x + s * 0.35, y + s * 0.35, s * 0.15, lw)
        _cloud(draw, x + int(s * 0.25), y + int(s * 0.38), int(s * 0.75))
    elif kind == "fog":
        for i in range(4):
            yy = y + s * (0.25 + i * 0.17)
            draw.line((x + s * (0.1 + 0.05 * (i % 2)), yy, x + s * (0.9 - 0.05 * (i % 2)), yy),
                      fill=BLACK, width=lw + 1)
    else:
        _cloud(draw, x + int(s * 0.05), y + int(s * 0.08), int(s * 0.9))
        top = y + s * 0.68
        if kind == "rain":
            for i in range(3):
                xx = x + s * (0.28 + i * 0.22)
                draw.line((xx, top, xx - s * 0.08, top + s * 0.26), fill=BLACK, width=lw)
        elif kind == "drizzle":
            for i in range(3):
                xx = x + s * (0.28 + i * 0.22)
                for j in range(2):
                    yy = top + s * (0.06 + j * 0.15)
                    r = max(1, lw // 2 + 1)
                    draw.ellipse((xx - r - j * s * 0.04, yy - r, xx + r - j * s * 0.04, yy + r), fill=BLACK)
        elif kind == "snow":
            for i in range(3):
                cx, cy, r = x + s * (0.28 + i * 0.22), top + s * 0.15, s * 0.07
                for a in (0, math.pi / 3, 2 * math.pi / 3):
                    draw.line((cx - math.cos(a) * r, cy - math.sin(a) * r, cx + math.cos(a) * r,
                               cy + math.sin(a) * r), fill=BLACK, width=max(1, lw - 1))
        elif kind == "thunder":
            bx = x + s * 0.5
            draw.polygon([(bx + s * 0.05, top - s * 0.02), (bx - s * 0.12, top + s * 0.18), (bx, top + s * 0.18),
                          (bx - s * 0.07, top + s * 0.32), (bx + s * 0.14, top + s * 0.1),
                          (bx + s * 0.02, top + s * 0.1)], fill=BLACK)


# ---------------------------------------------------------------- big clock

@lru_cache(maxsize=4)
def clock_glyphs(size: int = CLOCK_FONT_SIZE, height: int = CLOCK_RECT[3]) -> dict[str, Image.Image]:
    """首页大号时钟的字模（数字等宽），后端画首页和设备本地走时用同一套，保证完全一致。"""
    f = font("bold", size)
    probe = ImageDraw.Draw(Image.new("1", (1, 1)))
    digit_w = max(int(math.ceil(probe.textlength(d, font=f))) for d in "0123456789")
    l, t, r, b = f.getbbox("0123456789")
    y_off = (height - (b - t)) // 2 - t
    glyphs: dict[str, Image.Image] = {}
    for ch in "0123456789: ":
        w = digit_w if ch.isdigit() else (int(math.ceil(probe.textlength(ch, font=f))) if ch == ":" else digit_w // 2)
        img = Image.new("1", (w, height), WHITE)
        d = ImageDraw.Draw(img)
        d.fontmode = "1"
        if ch.isdigit():
            cw = probe.textlength(ch, font=f)
            d.text(((w - cw) / 2, y_off), ch, font=f, fill=BLACK)
        elif ch == ":":
            d.text((0, y_off), ch, font=f, fill=BLACK)
        glyphs[ch] = img
    return glyphs


def draw_clock(img: Image.Image, text: str) -> None:
    """把 HH:MM 画进首页时钟区域（左对齐，先清白）。设备端算法与此相同。"""
    x, y, w, h = CLOCK_RECT
    ImageDraw.Draw(img).rectangle((x, y, x + w - 1, y + h - 1), fill=WHITE)
    g = clock_glyphs()
    cx = x
    for ch in text:
        gi = g.get(ch)
        if gi is None:
            continue
        if cx + gi.width > x + w:
            break
        img.paste(gi, (cx, y))
        cx += gi.width


def glyph_pack() -> bytes:
    """设备用的字模包：
    "GLY1" | u8 数量 | u16 高 | u16 x | u16 y | u16 w | u16 h | 每个字模: u8 字符 | u8 宽 | 位图（行优先，每行 ceil(宽/8) 字节，1=白）
    """
    g = clock_glyphs()
    x, y, w, h = CLOCK_RECT
    out = bytearray(b"GLY1")
    out += struct.pack("<BHHHHH", len(g), h, x, y, w, h)
    for ch, img in g.items():
        out += struct.pack("<BB", ord(ch), img.width)
        out += img.tobytes("raw", "1")
    return bytes(out)


# ---------------------------------------------------------------- status patches

def render_patch(kind: str) -> Image.Image:
    """设备缓存的状态条，部分刷新盖在屏幕底部。"""
    _, _, w, h = PATCH_RECT
    img = Image.new("1", (w, h), BLACK)
    draw = ImageDraw.Draw(img)
    draw.fontmode = "1"
    text = {"listening": "● 正在听…  松开按钮发送", "thinking": "思考中，请稍等…"}.get(kind, kind)
    f = font("bold", 24)
    draw.text(((w - text_w(draw, text, f)) // 2, (h - 30) // 2), text, font=f, fill=WHITE)
    return img


def patch_bytes(kind: str) -> bytes:
    return render_patch(kind).tobytes("raw", "1")
