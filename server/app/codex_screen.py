"""墨水屏的 Codex 页：像素终端（执行、批准、完成、中断和空闲）加上各会话的状态列表。

终端在 SPRITE_RECT 里有几帧动画：页面本身画的是第 0 帧，帧头 X-Anim 告诉设备区域、帧数和间隔，
设备从 /api/device/anim 取全部帧，醒着时循环局刷这一小块（见固件 FridgeApp::AnimTick）。
"""

from __future__ import annotations

import hashlib
import time

from PIL import Image, ImageDraw

from . import clock
from .codex_watch import DONE, IDLE, INTERRUPTED, WAITING, WORKING, Session, Summary
from .render import (BLACK, FOOTER_Y, HEADER_H, W, WHITE, DeviceStatus, draw_footer, draw_header, ellipsize,
                     font, text_w, wrap)

SPRITE_RECT = (8, HEADER_H + 6, 128, 112)   # x、宽是 8 的倍数（设备按字节局刷）
ANIM = {WORKING: (3, 1300), WAITING: (2, 1400), DONE: (2, 1800)}
MOOD_TEXT = {WORKING: "执行中", WAITING: "等待批准", DONE: "已完成",
             INTERRUPTED: "已中断", IDLE: "空闲", "none": "暂无会话"}


def _terminal(mood: str, frame: int) -> Image.Image:
    """原生 1 位像素画。用粗线、实色和大留白，避免墨水屏局刷时细线闪烁。"""
    img = Image.new("1", SPRITE_RECT[2:], WHITE)
    d = ImageDraw.Draw(img)
    d.fontmode = "1"
    lift = 4 if mood == DONE and frame else 0
    y = 19 - lift
    # 终端外壳、提手和背光屏
    d.line((57, y, 57, y - 7, 71, y - 7, 71, y), fill=BLACK, width=4)
    d.rounded_rectangle((14, y, 113, y + 63), 12, fill=WHITE, outline=BLACK, width=4)
    d.rounded_rectangle((22, y + 8, 105, y + 49), 6, fill=BLACK)
    d.rectangle((28, y + 54, 46, y + 57), fill=BLACK)
    for x in (85, 92, 99):
        d.rectangle((x, y + 54, x + 2, y + 57), fill=BLACK)
    # 脚架和键盘
    for x in (31, 84):
        d.rectangle((x, y + 63, x + 12, y + 68), fill=BLACK)
    d.polygon([(23, 89), (104, 89), (112, 103), (15, 103)], fill=BLACK)
    for row in (93, 98):
        for x in range(26, 101, 8):
            d.rectangle((x, row, x + 4, row + 1), fill=WHITE)
    if mood == WORKING:
        # 命令提示符、逐段输入的字符和光标。左右机械手交替落键。
        d.line([(32, y + 18), (44, y + 29), (32, y + 40)], fill=WHITE, width=5)
        for k in range(frame):
            x = 53 + 13 * k
            d.rectangle((x, y + 22, x + 8, y + 32), fill=WHITE)
        d.rectangle((53 + 13 * frame, y + 36, 65 + 13 * frame, y + 39), fill=WHITE)
        for i, (x, dx) in enumerate(((9, 1), (118, -1))):
            tip = 94 if i == frame % 2 else 85
            d.line([(x + 5 * dx, 64), (x, 64), (x, 80), (x + 22 * dx, tip)], fill=BLACK, width=5)
            cx = x + 22 * dx
            d.ellipse((cx - 6, tip - 6, cx + 6, tip + 6), fill=WHITE, outline=BLACK, width=3)
    elif mood == WAITING:
        d.line([(52, y + 22), (52, y + 17), (72, y + 17), (72, y + 27),
                (63, y + 31), (63, y + 34)], fill=WHITE, width=5)
        d.rectangle((61, y + 38, 65, y + 42), fill=WHITE)
        for x, dx in ((11, -1), (116, 1)):
            for k in (-1, 0, 1):
                d.line((x, 46 + 10*k, x + dx*(6 + 4*frame), 46 + k*(14 + 3*frame)), fill=BLACK, width=3)
    elif mood == DONE:
        d.line([(44, y + 28), (57, y + 39), (83, y + 16)], fill=WHITE, width=6)
        for x, cy in ((16, 9), (104, 8), (119, 72), (7, 64)):
            r = 4 + 2 * ((x + frame) % 2)
            d.line((x - r, cy, x + r, cy), fill=BLACK, width=3)
            d.line((x, cy - r, x, cy + r), fill=BLACK, width=3)
    elif mood == INTERRUPTED:
        for x in (49, 69):
            d.rectangle((x, y + 17, x + 8, y + 40), fill=WHITE)
    else:
        for x in (37, 76):
            d.rectangle((x, y + 30, x + 14, y + 33), fill=WHITE)
        d.line((90, 3, 102, 3, 90, 13, 102, 13), fill=BLACK, width=3)
    return img


def sprite_frames(mood: str) -> list[Image.Image]:
    return [_terminal(mood, i) for i in range(ANIM.get(mood, (1, 0))[0])]


def web_animation(mood: str) -> bytes:
    """网页复用设备的原始帧和播放间隔。"""
    from io import BytesIO
    frames = sprite_frames(mood)
    buf = BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                   loop=0, duration=ANIM.get(mood, (1, 1000))[1], optimize=False)
    return buf.getvalue()


def anim_spec(mood: str) -> tuple[int, int] | None:
    return ANIM.get(mood)


def anim_bytes(mood: str) -> bytes:
    return b"".join(f.tobytes("raw", "1") for f in sprite_frames(mood))


def anim_hash(mood: str) -> str:
    return hashlib.sha1(anim_bytes(mood)).hexdigest()[:12]


def _ago(seconds: float) -> str:
    m = int(seconds // 60)
    if m < 1:
        return "刚刚"
    if m < 60:
        return f"{m} 分钟"
    return f"{m // 60} 小时"


def _icon(draw: ImageDraw.ImageDraw, x: int, cy: int, s: Session) -> None:
    if s.stale:
        draw.ellipse((x, cy - 7, x + 14, cy + 7), outline=BLACK, width=2)
        draw.text((x + 4, cy - 9), "?", font=font("bold", 14), fill=BLACK)
    elif s.state == WORKING:
        draw.ellipse((x, cy - 7, x + 14, cy + 7), fill=BLACK)
    elif s.state == WAITING:
        draw.rounded_rectangle((x - 1, cy - 8, x + 15, cy + 8), radius=3, fill=BLACK)
        draw.text((x + 3, cy - 10), "?", font=font("bold", 16), fill=WHITE)
    elif s.state == INTERRUPTED:
        for dx in (2, 10):
            draw.rectangle((x + dx, cy - 6, x + dx + 3, cy + 6), fill=BLACK)
    elif s.state == DONE:
        draw.line((x, cy, x + 5, cy + 6, x + 15, cy - 7), fill=BLACK, width=3)
    else:
        draw.ellipse((x, cy - 7, x + 14, cy + 7), outline=BLACK, width=2)


def _status_text(s: Session, now: float) -> str:
    if s.stale:
        return "无响应"
    if s.state == INTERRUPTED:
        return "中断"
    if s.state == WORKING:
        return _ago(now - (s.turn_started or s.state_since))
    if s.state == WAITING:
        return "等你"
    if s.state == DONE:
        t = _ago(now - s.state_since)
        return "刚做完" if t == "刚刚" else f"{t}前"
    return "空闲"


def render_codex(sm: Summary, status: DeviceStatus) -> Image.Image:
    img = Image.new("1", (W, 300), WHITE)
    draw = ImageDraw.Draw(img)
    draw.fontmode = "1"
    draw_header(draw, "Codex 会话", status)
    x, y, w, h = SPRITE_RECT
    img.paste(sprite_frames(sm.mood)[0], (x, y))
    mood = MOOD_TEXT.get(sm.mood, "")
    f_mood = font("bold", 22)
    draw.text((x + (w - text_w(draw, mood, f_mood)) // 2, y + h + 6), mood, font=f_mood, fill=BLACK)

    lx0, lx1 = 150, W - 8
    now = time.time()
    if not sm.sessions:
        f = font("regular", 16)
        ty = HEADER_H + 20
        for line in wrap(draw, "在电脑上打开 Codex 并发送消息。若没有状态，请在 Codex 中输入 /hooks，检查 NOTE4 钩子是否已信任。", f, lx1 - lx0, 8):
            draw.text((lx0, ty), line, font=f, fill=BLACK)
            ty += 24
    else:
        f_name, f_time = font("regular", 18), font("small", 14)
        row_h = 30
        top = HEADER_H + 10
        rows = max(1, (FOOTER_Y - 6 - top) // row_h)
        shown = sm.sessions[:rows]
        if len(sm.sessions) > rows:
            shown = sm.sessions[:rows - 1]
        names: dict[str, int] = {}
        for i, s in enumerate(shown):
            cy = top + i * row_h + row_h // 2
            _icon(draw, lx0, cy, s)
            names[s.project] = names.get(s.project, 0) + 1
            label = s.project if names[s.project] == 1 else f"{s.project} #{names[s.project]}"
            t = _status_text(s, now)
            tw = text_w(draw, t, f_time)
            draw.text((lx1 - tw, cy - 8), t, font=f_time, fill=BLACK)
            name = ellipsize(draw, label, f_name, lx1 - tw - 10 - (lx0 + 22))
            bold = s.state == WAITING and not s.stale
            draw.text((lx0 + 22, cy - 12), name, font=font("bold", 18) if bold else f_name, fill=BLACK)
            if i < len(shown) - 1:
                draw.line((lx0 + 22, cy + row_h // 2, lx1, cy + row_h // 2), fill=BLACK)
        if len(shown) < len(sm.sessions):
            cy = top + len(shown) * row_h + row_h // 2
            draw.text((lx0 + 22, cy - 10), f"… 还有 {len(sm.sessions) - len(shown)} 个会话", font=f_time, fill=BLACK)
    parts = []
    if sm.working:
        parts.append(f"{sm.working} 在干活")
    if sm.waiting:
        parts.append(f"{sm.waiting} 等你")
    if sm.done:
        parts.append(f"{sm.done} 做完")
    parts.append(f"更新 {clock.fmt_hm(clock.now())}")
    draw_footer(draw, " · ".join(parts))
    return img


__all__ = ["SPRITE_RECT", "render_codex", "sprite_frames", "anim_spec", "anim_bytes", "anim_hash", "IDLE"]
