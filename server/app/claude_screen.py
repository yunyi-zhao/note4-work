"""墨水屏的 Claude 页：一个像素小 Claude（干活 / 等你确认 / 做完了 / 休息）加上各会话的状态列表。

小人在 SPRITE_RECT 里有几帧动画：页面本身画的是第 0 帧，帧头 X-Anim 告诉设备区域、帧数和间隔，
设备从 /api/device/anim 取全部帧，醒着时循环局刷这一小块（见固件 FridgeApp::AnimTick）。
"""

from __future__ import annotations

import hashlib
import time

from PIL import Image, ImageDraw

from . import clock
from .claude_watch import DONE, IDLE, WAITING, WORKING, Session, Summary
from .render import (BLACK, FOOTER_Y, HEADER_H, W, WHITE, DeviceStatus, draw_footer, draw_header, ellipsize,
                     font, text_w, wrap)

SPRITE_RECT = (8, HEADER_H + 6, 128, 112)   # x、宽是 8 的倍数（设备按字节局刷）
CELL = 8
OX, OY = 12, 42                             # 小人（13×8 格）在精灵画布里的位置
ANIM = {WORKING: (3, 1500), WAITING: (2, 1200), DONE: (2, 1000)}   # 帧数、每帧毫秒
MOOD_TEXT = {WORKING: "在干活…", WAITING: "等你确认", DONE: "全部做完！", IDLE: "休息中", "none": "还没有会话"}

# 身体 9×6 格（第 2–10 列，第 0–5 行），四条腿
BODY = {(r, c) for r in range(6) for c in range(2, 11)}
LEGS = {(r, c) for r in (6, 7) for c in (3, 5, 7, 9)}
ARM_SIDE_L, ARM_SIDE_R = {(3, 0), (3, 1)}, {(3, 11), (3, 12)}
ARM_DOWN_L, ARM_DOWN_R = {(4, 0), (4, 1)}, {(4, 11), (4, 12)}
ARM_UP_L, ARM_UP_R = {(3, 1), (2, 0), (1, 0)}, {(3, 11), (2, 12), (1, 12)}
EYES = {
    "open": {(1, 4), (2, 4), (1, 8), (2, 8)},
    "happy": {(2, 3), (1, 4), (2, 5), (2, 7), (1, 8), (2, 9)},
    "closed": {(2, 3), (2, 4), (2, 5), (2, 7), (2, 8), (2, 9)},
}


def _creature(draw: ImageDraw.ImageDraw, arms: set, eyes: str, dy: int = 0) -> None:
    for r, c in BODY | LEGS | arms:
        x, y = OX + c * CELL, OY + r * CELL + dy
        draw.rectangle((x, y, x + CELL - 1, y + CELL - 1), fill=BLACK)
    for r, c in EYES[eyes]:
        x, y = OX + c * CELL, OY + r * CELL + dy
        draw.rectangle((x, y, x + CELL - 1, y + CELL - 1), fill=WHITE)


def _sparkle(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int) -> None:
    draw.line((cx - r, cy, cx + r, cy), fill=BLACK, width=2)
    draw.line((cx, cy - r, cx, cy + r), fill=BLACK, width=2)
    d = max(1, r // 3)
    draw.rectangle((cx - d, cy - d, cx + d, cy + d), fill=BLACK)


def _bubble(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int]) -> None:
    x0, y0, x1, y1 = box
    draw.rounded_rectangle(box, radius=8, outline=BLACK, width=2, fill=WHITE)
    # 小尾巴指向头顶
    draw.polygon([(x0 + 10, y1 - 1), (x0 + 20, y1 - 1), (x0 + 6, y1 + 9)], fill=BLACK)


def sprite_frames(mood: str) -> list[Image.Image]:
    w, h = SPRITE_RECT[2], SPRITE_RECT[3]
    n = ANIM.get(mood, (1, 0))[0]
    frames = []
    for i in range(n):
        img = Image.new("1", (w, h), WHITE)
        d = ImageDraw.Draw(img)
        d.fontmode = "1"
        if mood == WORKING:
            # 两只手轮流敲键盘，头上的想法泡泡里点点一个个冒出来
            arms = ARM_DOWN_L | ARM_SIDE_R if i % 2 == 0 else ARM_SIDE_L | ARM_DOWN_R
            _creature(d, arms, "open", -3 if i == 1 else 0)  # 中间那帧轻轻一跳
            _bubble(d, (66, 4, 124, 30))
            for k in range(i + 1):
                cx = 80 + k * 15
                d.ellipse((cx - 3, 14, cx + 3, 20), fill=BLACK)
        elif mood == WAITING:
            _creature(d, (ARM_UP_L if i == 0 else ARM_SIDE_L) | ARM_SIDE_R, "open")  # 招手
            _bubble(d, (74, 2 + i * 3, 118, 32 + i * 3))
            f = font("bold", 24)
            d.text((96 - text_w(d, "?", f) // 2, 2 + i * 3), "?", font=f, fill=BLACK)
        elif mood == DONE:
            dy = 0 if i == 0 else -6   # 高兴得跳起来
            _creature(d, ARM_UP_L | ARM_UP_R, "happy", dy)
            spots = [(10, 22, 6), (116, 16, 7), (104, 40, 4)] if i == 0 else [(20, 10, 5), (110, 30, 6), (6, 44, 4)]
            for cx, cy, r in spots:
                _sparkle(d, cx, cy, r)
        else:  # 休息 / 没有会话
            _creature(d, ARM_SIDE_L | ARM_SIDE_R, "closed")
            d.text((92, 14), "z", font=font("bold", 16), fill=BLACK)
            d.text((104, 0), "Z", font=font("bold", 22), fill=BLACK)
        frames.append(img)
    return frames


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
    elif s.state == DONE:
        draw.line((x, cy, x + 5, cy + 6, x + 15, cy - 7), fill=BLACK, width=3)
    else:
        draw.ellipse((x, cy - 7, x + 14, cy + 7), outline=BLACK, width=2)


def _status_text(s: Session, now: float) -> str:
    if s.stale:
        return "无响应"
    if s.state == WORKING:
        return _ago(now - (s.turn_started or s.state_since))
    if s.state == WAITING:
        return "等你"
    if s.state == DONE:
        t = _ago(now - s.state_since)
        return "刚做完" if t == "刚刚" else f"{t}前"
    return "空闲"


def render_claude(sm: Summary, status: DeviceStatus) -> Image.Image:
    img = Image.new("1", (W, 300), WHITE)
    draw = ImageDraw.Draw(img)
    draw.fontmode = "1"
    draw_header(draw, "Claude Code", status)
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
        for line in wrap(draw, "这台电脑上的 Claude Code 开始干活后会显示在这里：谁在干活、谁在等你确认、"
                               "是不是都做完了。", f, lx1 - lx0, 8):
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


__all__ = ["SPRITE_RECT", "render_claude", "sprite_frames", "anim_spec", "anim_bytes", "anim_hash", "IDLE"]
