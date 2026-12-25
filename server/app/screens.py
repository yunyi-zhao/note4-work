"""所有墨水屏页面：首页（时钟 + Codex 状态 + 今日安排）、Codex（见 codex_screen.py）、工作计划、待办、
备忘录、语音结果、提醒到点。"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from PIL import Image

from . import codex_watch, clock, todos
from .memos import Memo
from .render import (BLACK, CLOCK_RECT, FOOTER_Y, HEADER_H, W, WHITE, DeviceStatus, VoiceView, battery_width,
                     draw_badge, draw_battery, draw_clock, draw_footer, draw_header, ellipsize, font, new_canvas,
                     text_w, wrap)

TODO_ROWS = 8
MEMO_ROWS = 4
FOOTER_HINT = "按住圆键说话    ▲▼ 翻页"


def _pages(n: int, per: int) -> int:
    return max(1, (n + per - 1) // per)


# ---------------------------------------------------------------- 首页

def codex_line(sm: codex_watch.Summary) -> tuple[str, bool] | None:
    """首页“今日安排”里的一行：有会话在等你确认时列出是哪几个（第二个值：要不要反白）；没人等时 None。"""
    waiting = [s for s in sm.sessions if s.state == codex_watch.WAITING and not s.stale]
    if not waiting:
        return None
    names = "、".join(s.project for s in waiting[:3])
    return f"{names} 在等你确认", True


def _codex_block(draw, sm: codex_watch.Summary | None) -> None:
    """首页右上角：Codex 现在怎么样（一眼能看到有没有在等你）。"""
    x, f_lab = 252, font("small", 14)
    draw.text((x, 6), "Codex 会话", font=f_lab, fill=BLACK)
    if sm is None or not sm.sessions:
        draw.text((x, 36), "没有会话", font=font("regular", 20), fill=BLACK)
        return
    if sm.waiting:
        txt, f = f"{sm.waiting} 个等你", font("bold", 22)
        draw.rounded_rectangle((x - 4, 30, x + text_w(draw, txt, f) + 6, 60), radius=5, fill=BLACK)
        draw.text((x + 1, 32), txt, font=f, fill=WHITE)
        sub = f"{sm.working} 个在干活" if sm.working else ""
    elif sm.working:
        draw.text((x, 30), f"{sm.working} 个在干活", font=font("bold", 22), fill=BLACK)
        sub = f"{sm.done} 个做完了" if sm.done else ""
    elif sm.mood == codex_watch.INTERRUPTED:
        draw.text((x, 30), "已中断", font=font("bold", 22), fill=BLACK)
        sub = f"{len(sm.sessions)} 个会话"
    elif sm.done:
        draw.text((x, 30), f"{sm.done} 个完成", font=font("bold", 22), fill=BLACK)
        sub = f"{len(sm.sessions)} 个会话"
    else:
        draw.text((x, 30), "空闲", font=font("bold", 22), fill=BLACK)
        sub = f"{len(sm.sessions)} 个会话"
    if sub:
        draw.text((x, 64), sub, font=font("regular", 16), fill=BLACK)


def render_home(now: datetime, todo_list: list[todos.Todo], status: DeviceStatus,
                codex: codex_watch.Summary | None = None) -> Image.Image:
    img, draw = new_canvas()
    draw_clock(img, clock.fmt_hm(now))
    if not clock.use_24h():
        draw.text((CLOCK_RECT[0] + CLOCK_RECT[2] - 34, 62), clock.ampm(now), font=font("regular", 16), fill=BLACK)
    _codex_block(draw, codex)

    # 日期行
    d = now.date()
    line = f"{d.month}月{d.day}日 {clock.weekday_cn(d)}  {clock.lunar_text(d)}"
    draw.text((12, 92), line, font=font("regular", 18), fill=BLACK)
    bw = battery_width(status)
    if bw:
        draw_battery(draw, W - 10 - bw, 97, status, BLACK)
    draw.line((10, 122, W - 10, 122), fill=BLACK)

    # 今日安排：等你确认的 Codex 会话 → 今天的提醒和待办
    rows: list[tuple[str, str, bool]] = []  # (左侧标签, 内容, 标签反白)
    cl = codex_line(codex) if codex is not None else None
    if cl:
        rows.append(("Codex", cl[0], cl[1]))
    for td in todo_list:
        label = "过期" if td.overdue() else (clock.fmt_hm(td.due_dt()) if td.due_time and td.due_dt() else "今天")
        rows.append((label, td.title, td.overdue()))

    y = 130
    f_label, f_text = font("bold", 16), font("regular", 18)
    if not rows:
        draw.text((14, y + 20), "今天没有安排", font=font("regular", 16), fill=BLACK)
    shown = rows[:5] if len(rows) <= 5 else rows[:4]
    for label, text, inv in shown:
        cy = y + 13
        lw = max(text_w(draw, label, f_label) + 12, 54)
        if inv:
            draw.rounded_rectangle((12, cy - 12, 12 + lw, cy + 12), radius=4, fill=BLACK)
            draw.text((12 + (lw - text_w(draw, label, f_label)) // 2, cy - 10), label, font=f_label, fill=WHITE)
        else:
            draw.rounded_rectangle((12, cy - 12, 12 + lw, cy + 12), radius=4, outline=BLACK)
            draw.text((12 + (lw - text_w(draw, label, f_label)) // 2, cy - 10), label, font=f_label, fill=BLACK)
        draw.text((22 + lw, cy - 12), ellipsize(draw, text, f_text, W - 34 - lw), font=f_text, fill=BLACK)
        y += 27
    if len(rows) > 5:
        draw.text((14, y + 2), f"还有 {len(rows) - 4} 项，按 ▼ 查看", font=font("regular", 16), fill=BLACK)
    draw_footer(draw, FOOTER_HINT)
    return img


# ---------------------------------------------------------------- 待办

def todo_pages(n: int) -> int:
    return _pages(n, TODO_ROWS)


def render_todos(todo_list: list[todos.Todo], page: int, status: DeviceStatus) -> Image.Image:
    img, draw = new_canvas()
    pages = todo_pages(len(todo_list))
    page = max(0, min(page, pages - 1))
    draw_header(draw, f"待办 {len(todo_list)}", status, right_extra=f"{page + 1}/{pages}" if pages > 1 else "")
    rows = todo_list[page * TODO_ROWS:(page + 1) * TODO_ROWS]
    y = HEADER_H + 4
    f_title, f_due = font("regular", 18), font("regular", 16)
    for t in rows:
        cy = y + 14
        draw.rectangle((12, cy - 8, 28, cy + 8), outline=BLACK, width=2)
        due = t.due_text()
        if t.overdue():
            bw = draw_badge(draw, W - 10, cy, "过期 " + due if due else "过期", inverted=True)
        elif due:
            bw = text_w(draw, due, f_due)
            draw.text((W - 10 - bw, cy - 10), due, font=f_due, fill=BLACK)
        else:
            bw = 0
        if t.remind:  # 字体里没有铃铛字形，用小圆点表示到点会提醒（亮屏，不出声）
            draw.ellipse((34, cy - 3, 40, cy + 3), fill=BLACK)
        draw.text((46, cy - 12), ellipsize(draw, t.title, f_title, W - 10 - bw - 12 - 46),
                  font=f_title, fill=BLACK)
        y += 28
    if not rows:
        draw.text((24, 90), "没有待办", font=font("bold", 26), fill=BLACK)
        draw.text((24, 138), "按住圆键说：“明天早上七点提醒我起床”", font=font("regular", 18), fill=BLACK)
    draw_footer(draw, "● 到点提醒    说“完成…”勾掉    ▲▼ 翻页")
    return img


# ---------------------------------------------------------------- 工作计划

PLAN_TODAY_ROWS = 5
PLAN_LATER_ROWS = 4


def _plan_label(e: todos.PlanEntry) -> str:
    if e.overdue:
        return "过期"
    at = e.at()
    return clock.fmt_hm(at) if at else "全天"


def render_plan(days: dict[date, list[todos.PlanEntry]], now: datetime, status: DeviceStatus) -> Image.Image:
    """上半屏：今天按时间排（下一件要做的标签反白）；下半屏：接下来几天每天一行。"""
    img, draw = new_canvas()
    today = now.date()
    draw_header(draw, "工作计划", status)
    entries = days.get(today, [])
    nxt = next((e for e in entries if not e.overdue and not e.done and e.at() is not None and e.at() >= now), None)
    f_label, f_text, f_small = font("bold", 16), font("regular", 18), font("regular", 16)
    y = HEADER_H + 6
    shown = entries if len(entries) <= PLAN_TODAY_ROWS else entries[:PLAN_TODAY_ROWS - 1]
    lw = 58
    for e in shown:
        cy = y + 13
        label = _plan_label(e)
        inv = e is nxt or e.overdue
        if inv:
            draw.rounded_rectangle((12, cy - 12, 12 + lw, cy + 12), radius=4, fill=BLACK)
        else:
            draw.rounded_rectangle((12, cy - 12, 12 + lw, cy + 12), radius=4, outline=BLACK)
        draw.text((12 + (lw - text_w(draw, label, f_label)) // 2, cy - 10), label, font=f_label,
                  fill=WHITE if inv else BLACK)
        if e.todo.remind and e.todo.due_time:
            draw.ellipse((20 + lw, cy - 3, 26 + lw, cy + 3), fill=BLACK)  # 到点会提醒
        title = ("✓ " if e.done else "") + e.todo.title + ("  ← 下一项" if e is nxt else "")
        shown_title = ellipsize(draw, title, f_text, W - 42 - lw)
        draw.text((32 + lw, cy - 12), shown_title, font=f_text, fill=BLACK)
        if e.done:  # 做完的划掉
            draw.line((32 + lw, cy + 1, 32 + lw + text_w(draw, shown_title, f_text), cy + 1), fill=BLACK, width=2)
        y += 27
    if len(entries) > len(shown):
        draw.text((14, y + 1), f"还有 {len(entries) - len(shown)} 项，翻到待办页看全部", font=f_small, fill=BLACK)
        y += 22
    if not entries:
        draw.text((14, y + 10), "今天没有安排", font=font("bold", 22), fill=BLACK)
        draw.text((14, y + 42), "按住圆键说：“今天下午两点和导师开会”", font=f_small, fill=BLACK)
        y += 70

    # 接下来几天：有事的日子每天一行
    sep = max(y + 6, 184)
    later = [(d, es) for d, es in sorted(days.items()) if d > today and es]
    rows_left = max(1, (FOOTER_Y - 4 - sep - 6) // 22)
    draw.line((10, sep, W - 10, sep), fill=BLACK)
    yy = sep + 6
    if not later:
        draw.text((14, yy), "接下来几天没有安排", font=f_small, fill=BLACK)
    for d, es in later[:min(PLAN_LATER_ROWS, rows_left)]:
        head = "明天" if d == today + timedelta(days=1) else clock.weekday_cn(d)
        draw.text((14, yy), f"{head} {d.month}/{d.day}", font=font("bold", 16), fill=BLACK)
        items = " · ".join(e.todo.title + (f" {clock.fmt_hm(e.at())}" if e.at() else "") for e in es)
        draw.text((104, yy), ellipsize(draw, items, f_small, W - 114), font=f_small, fill=BLACK)
        yy += 22
    draw_footer(draw, "● 到点提醒    说“明天上午写周报”加进计划")
    return img


# ---------------------------------------------------------------- 备忘录

def memo_pages(n: int) -> int:
    return _pages(n, MEMO_ROWS)


def render_memos(memo_list: list[Memo], page: int, status: DeviceStatus) -> Image.Image:
    img, draw = new_canvas()
    pages = memo_pages(len(memo_list))
    page = max(0, min(page, pages - 1))
    draw_header(draw, f"备忘录 {len(memo_list)}", status, right_extra=f"{page + 1}/{pages}" if pages > 1 else "")
    rows = memo_list[page * MEMO_ROWS:(page + 1) * MEMO_ROWS]
    y = HEADER_H + 6
    f_t, f_b, f_d = font("bold", 18), font("regular", 16), font("small", 14)
    for m in rows:
        stamp = m.updated_at[:10]
        try:
            ds = clock.relative_day(date.fromisoformat(stamp))
        except ValueError:
            ds = stamp
        dw = text_w(draw, ds, f_d)
        draw.text((W - 12 - dw, y + 4), ds, font=f_d, fill=BLACK)
        draw.text((12, y), ellipsize(draw, m.title, f_t, W - 36 - dw), font=f_t, fill=BLACK)
        body = m.body.replace("\n", " ")
        draw.text((12, y + 26), ellipsize(draw, body, f_b, W - 24), font=f_b, fill=BLACK)
        y += 56
        draw.line((12, y - 6, W - 12, y - 6), fill=BLACK)
    if not rows:
        draw.text((24, 90), "还没有备忘", font=font("bold", 26), fill=BLACK)
        draw.text((24, 138), "按住圆键说：“记一下，测试机密码在抽屉”", font=font("regular", 18), fill=BLACK)
    draw_footer(draw, "按住圆键问“密码放哪了”    ▲▼ 翻页")
    return img


# ---------------------------------------------------------------- 语音结果

def render_voice(view: VoiceView, status: DeviceStatus) -> Image.Image:
    img, draw = new_canvas()
    draw_header(draw, "语音助手", status)
    y = HEADER_H + 8
    f_said = font("regular", 16)
    if view.transcript:
        for line in wrap(draw, f"你说：{view.transcript}", f_said, W - 24, 2):
            draw.text((12, y), line, font=f_said, fill=BLACK)
            y += 22
        y += 4
        draw.line((12, y, W - 12, y), fill=BLACK)
        y += 8
    f_reply = font("bold", 20)
    line_h = 28
    max_reply_lines = 3 if view.changes else max(1, (FOOTER_Y - 4 - y) // line_h)
    for line in wrap(draw, view.reply or "（没有回复）", f_reply, W - 24, max_reply_lines):
        draw.text((12, y), line, font=f_reply, fill=BLACK)
        y += line_h
    if view.changes:
        y += 4
        f_ch = font("regular", 16)
        room = (FOOTER_Y - 4 - y) // 22
        shown = view.changes[:max(0, room)]
        if len(view.changes) > len(shown) and shown:
            shown = shown[:-1] + [f"… 共 {len(view.changes)} 项改动"]
        for ch in shown:
            draw.text((12, y), ellipsize(draw, ch, f_ch, W - 24), font=f_ch, fill=BLACK)
            y += 22
    draw_footer(draw, "按任意键返回    按住圆键继续说")
    return img


# ---------------------------------------------------------------- 提醒到点（设备不出声，只亮屏闪灯）

def render_alarm(title: str, at: datetime, kind: str, status: DeviceStatus, ring: int = 0,
                 repeat_minutes: int = 0) -> Image.Image:
    """ring：没人确认、第几次再提醒（0 = 第一次）；repeat_minutes：不按键的话几分钟后再提醒（0 = 不再提醒：
    再提醒过的最后一次写明“先不提醒了”）。"""
    img, draw = new_canvas()
    draw.rectangle((0, 0, W - 1, 64), fill=BLACK)
    head = f"第 {ring + 1} 次提醒" if ring else "提醒"
    draw.text((14, 10), head, font=font("bold", 34), fill=WHITE)
    t = clock.fmt_hm(at)
    f = font("bold", 34)
    right = W - 14 - text_w(draw, t, f)
    draw.text((right, 10), t, font=f, fill=WHITE)
    bw = battery_width(status)
    if bw:
        draw_battery(draw, right - bw - 16, 26, status, WHITE)
    y = 84
    f_t = font("bold", 32)
    for line in wrap(draw, title, f_t, W - 28, 4):
        draw.text((14, y), line, font=f_t, fill=BLACK)
        y += 44
    hint = "圆键 完成    ▼ 稍后提醒    ▲ 关闭"
    note = (f"不按键确认的话，{repeat_minutes} 分钟后再提醒" if repeat_minutes else
            "这是最后一次，不确认就先不提醒了（待办还在）" if ring else "")
    if note:
        fn = font("regular", 16)
        draw.text(((W - text_w(draw, note, fn)) // 2, 226), note, font=fn, fill=BLACK)
    draw.line((0, 250, W - 1, 250), fill=BLACK)
    fh = font("bold", 20)
    draw.text(((W - text_w(draw, hint, fh)) // 2, 262), hint, font=fh, fill=BLACK)
    return img
