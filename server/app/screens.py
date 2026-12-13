"""所有墨水屏页面：首页（时钟 + 天气 + 今日安排）、待办、工作计划、冰箱、备忘录、天气、语音结果、提醒响铃。"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from PIL import Image

from . import claude_watch, clock, timers, todos, weather
from .inventory import Item, counts_by_location, days_text, expiring
from .memos import Memo
from .render import (BLACK, CLOCK_RECT, FOOTER_Y, HEADER_H, W, WHITE, DeviceStatus, VoiceView, battery_width,
                     draw_badge, draw_battery, draw_clock, draw_footer, draw_header, draw_loc_tag,
                     draw_weather_icon, ellipsize, font, new_canvas, text_w, wrap)
from .weather import Weather, describe

TODO_ROWS = 8
FRIDGE_ROWS = 8
FRIDGE_HOME_ROWS = 5
MEMO_ROWS = 4
FOOTER_HINT = "按住圆键说话    ▲▼ 翻页"


def _pages(n: int, per: int) -> int:
    return max(1, (n + per - 1) // per)


def is_urgent(days: int | None) -> bool:
    return days is not None and days <= 1


# ---------------------------------------------------------------- 首页

def claude_line(sm: claude_watch.Summary) -> tuple[str, bool] | None:
    """首页（工作版）上的一行 Claude Code 状态；没有会话时 None。第二个值：要不要反白（有会话等你确认）。"""
    if not sm.sessions:
        return None
    parts = []
    if sm.waiting:
        parts.append(f"{sm.waiting} 个等你确认")
    if sm.working:
        parts.append(f"{sm.working} 个在干活")
    if not parts:
        parts.append("都做完了" if sm.done else "空闲")
    names = "、".join(s.project for s in sm.sessions[:3])
    return f"{' · '.join(parts)}（{names}）", bool(sm.waiting)


def render_home(now: datetime, w: Weather | None, todo_list: list[todos.Todo], fridge: list[Item],
                warn_days: int, status: DeviceStatus, claude: claude_watch.Summary | None = None,
                work: bool = False) -> Image.Image:
    """work=True（工作版）：没有冰箱那一行，换成 Claude Code 的状态。"""
    img, draw = new_canvas()
    draw_clock(img, clock.fmt_hm(now))
    if not clock.use_24h():
        draw.text((CLOCK_RECT[0] + CLOCK_RECT[2] - 34, 62), clock.ampm(now), font=font("regular", 16), fill=BLACK)

    # 右上：天气
    if w is not None:
        draw_weather_icon(draw, 252, 10, 50, w.icon)
        draw.text((310, 4), f"{w.temp:.0f}°", font=font("bold", 34), fill=BLACK)
        draw.text((310, 46), ellipsize(draw, w.desc, font("regular", 16), 84), font=font("regular", 16), fill=BLACK)
        if w.days:
            d0 = w.days[0]
            draw.text((310, 66), f"{d0.tmin:.0f}~{d0.tmax:.0f}°", font=font("regular", 16), fill=BLACK)
    else:
        draw.text((256, 34), "未设天气地点", font=font("small", 14), fill=BLACK)

    # 日期行
    d = now.date()
    line = f"{d.month}月{d.day}日 {clock.weekday_cn(d)}  {clock.lunar_text(d)}"
    draw.text((12, 92), line, font=font("regular", 18), fill=BLACK)
    bw = battery_width(status)
    if bw:
        draw_battery(draw, W - 10 - bw, 97, status, BLACK)
    draw.line((10, 122, W - 10, 122), fill=BLACK)

    # 今日安排：计时 → 今天的待办 → 冰箱快过期
    rows: list[tuple[str, str, bool]] = []  # (左侧标签, 内容, 标签反白)
    t = timers.active()
    if t:
        rows.append(("计时", timers.status_text(t), True))
    for td in todo_list:
        label = "过期" if td.overdue() else (clock.fmt_hm(td.due_dt()) if td.due_time and td.due_dt() else "今天")
        rows.append((label, td.title, td.overdue()))
    if work and claude is not None:
        cl = claude_line(claude)
        if cl:
            rows.insert(0, ("Claude", cl[0], cl[1]))
    soon = [] if work else expiring(fridge, warn_days)
    if soon:
        names = "、".join(f"{it.name}{'(' + days_text(it.days_left()) + ')' if is_urgent(it.days_left()) else ''}"
                         for it in soon[:4])
        more = f" 等{len(soon)}样" if len(soon) > 4 else ""
        rows.append(("冰箱", f"{names}{more}快过期", any(is_urgent(it.days_left()) for it in soon)))

    y = 130
    f_label, f_text = font("bold", 16), font("regular", 18)
    if not rows:
        empty = "今天没有安排" if work else "今天没有待办，冰箱里也没有快过期的食物"
        draw.text((14, y + 20), empty, font=font("regular", 16), fill=BLACK)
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
        if t.remind:  # 字体里没有铃铛字形，用小圆点表示到点会响铃
            draw.ellipse((34, cy - 3, 40, cy + 3), fill=BLACK)
        draw.text((46, cy - 12), ellipsize(draw, t.title, f_title, W - 10 - bw - 12 - 46),
                  font=f_title, fill=BLACK)
        y += 28
    if not rows:
        draw.text((24, 90), "没有待办", font=font("bold", 26), fill=BLACK)
        draw.text((24, 138), "按住圆键说：“明天早上七点提醒我起床”", font=font("regular", 18), fill=BLACK)
    draw_footer(draw, "● 会响铃    说“完成…”勾掉    ▲▼ 翻页")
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
            draw.ellipse((20 + lw, cy - 3, 26 + lw, cy + 3), fill=BLACK)  # 到点会响铃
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
    draw_footer(draw, "● 会响铃    说“明天上午写周报”加进计划")
    return img


# ---------------------------------------------------------------- 冰箱

def fridge_pages(n: int) -> int:
    # 第 0 页是快过期概览；有东西时后面跟着完整清单
    return 1 if n == 0 else 1 + _pages(n, FRIDGE_ROWS)


def render_fridge_home(items: list[Item], on: date, warn_days: int, status: DeviceStatus) -> Image.Image:
    img, draw = new_canvas()
    draw_header(draw, "冰箱", status, on=on)
    soon = expiring(items, warn_days, on)
    y = HEADER_H + 6
    if not items:
        draw.text((20, 80), "冰箱是空的", font=font("bold", 28), fill=BLACK)
        draw.text((20, 130), "按住圆键说：“放了两盒牛奶”", font=font("regular", 18), fill=BLACK)
    else:
        title = f"快过期（{warn_days} 天内）" if soon else f"近 {warn_days} 天没有要过期的食物"
        draw.text((12, y), title, font=font("regular", 16), fill=BLACK)
        y += 26
        rows = soon[:FRIDGE_HOME_ROWS] if len(soon) <= FRIDGE_HOME_ROWS else soon[:FRIDGE_HOME_ROWS - 1]
        for it in rows:
            cy = y + 15
            d = it.days_left(on)
            badge_w = draw_badge(draw, W - 12, cy, days_text(d), inverted=is_urgent(d))
            x = 12 + draw_loc_tag(draw, 12, cy, it.location) + 8
            qty = it.qty_text()
            max_name = W - 12 - badge_w - 10 - x - (text_w(draw, qty, font("regular", 16)) + 8 if qty else 0)
            name = ellipsize(draw, it.name, font("bold", 20), max_name)
            draw.text((x, cy - 14), name, font=font("bold", 20), fill=BLACK)
            if qty:
                draw.text((x + text_w(draw, name, font("bold", 20)) + 8, cy - 10), qty,
                          font=font("regular", 16), fill=BLACK)
            y += 32
        if len(soon) > FRIDGE_HOME_ROWS:
            draw.text((12, y + 4), f"还有 {len(soon) - len(rows)} 件快过期，按 ▼ 查看",
                      font=font("regular", 16), fill=BLACK)
            y += 28
        if not soon:
            for it in items[:4]:
                cy = y + 13
                x = 12 + draw_loc_tag(draw, 12, cy, it.location) + 8
                draw.text((x, cy - 11), ellipsize(draw, f"{it.name} {it.qty_text()}", font("regular", 18), 250),
                          font=font("regular", 18), fill=BLACK)
                dt = days_text(it.days_left(on))
                f = font("regular", 16)
                draw.text((W - 12 - text_w(draw, dt, f), cy - 9), dt, font=f, fill=BLACK)
                y += 28
        counts = counts_by_location(items)
        sy = 236
        draw.line((12, sy - 6, W - 12, sy - 6), fill=BLACK)
        summary = "   ".join(f"{k} {v}" for k, v in counts.items() if v or k != "其他")
        draw.text((12, sy), summary, font=font("regular", 18), fill=BLACK)
        total = f"共 {len(items)} 件"
        f = font("bold", 18)
        draw.text((W - 12 - text_w(draw, total, f), sy), total, font=f, fill=BLACK)
    draw_footer(draw, FOOTER_HINT)
    return img


def render_fridge_list(items: list[Item], page: int, on: date, status: DeviceStatus) -> Image.Image:
    img, draw = new_canvas()
    pages = _pages(len(items), FRIDGE_ROWS)
    page = max(0, min(page, pages - 1))
    draw_header(draw, "冰箱库存", status, right_extra=f"{page + 1}/{pages}", on=on)
    rows = items[page * FRIDGE_ROWS:(page + 1) * FRIDGE_ROWS]
    y = HEADER_H + 4
    f_name, f_qty = font("regular", 18), font("small", 16)
    for it in rows:
        cy = y + 14
        d = it.days_left(on)
        dt = days_text(d) + ("*" if it.expiry_estimated and d is not None and not is_urgent(d) else "")
        if is_urgent(d):
            bw = draw_badge(draw, W - 10, cy, dt, inverted=True)
        else:
            f = font("regular", 16)
            bw = text_w(draw, dt, f)
            draw.text((W - 10 - bw, cy - 10), dt, font=f, fill=BLACK)
        x = 10 + draw_loc_tag(draw, 10, cy, it.location) + 8
        qty = it.qty_text()
        qty_w = text_w(draw, qty, f_qty) + 8 if qty else 0
        name = ellipsize(draw, it.name, f_name, W - 10 - bw - 12 - x - qty_w)
        draw.text((x, cy - 12), name, font=f_name, fill=BLACK)
        if qty:
            draw.text((x + text_w(draw, name, f_name) + 8, cy - 8), qty, font=f_qty, fill=BLACK)
        y += 28
    if not rows:
        draw.text((20, 100), "冰箱是空的", font=font("bold", 24), fill=BLACK)
    draw_footer(draw, "▲▼ 翻页    按住圆键说话    *为估算日期")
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
        draw.text((24, 138), "按住圆键说：“记一下，护照在书房抽屉”", font=font("regular", 18), fill=BLACK)
    draw_footer(draw, "问“护照放哪了”可查询    ▲▼ 翻页")
    return img


# ---------------------------------------------------------------- 天气

def render_weather(w: Weather | None, status: DeviceStatus, now: datetime | None = None) -> Image.Image:
    """上面是现在的天气，下面 4 列是现在这个小时和接下来 3 个小时。now 是地点当地时间（测试用），默认按地点时区算。"""
    img, draw = new_canvas()
    draw_header(draw, f"天气 · {w.place}" if w else "天气", status)
    if w is None:
        draw.text((20, 80), "还没设置天气地点", font=font("bold", 26), fill=BLACK)
        draw.text((20, 128), "在网页设置里搜索城市，", font=font("regular", 18), fill=BLACK)
        draw.text((20, 156), "或说：“把天气地点设为伦敦”", font=font("regular", 18), fill=BLACK)
        draw_footer(draw, FOOTER_HINT)
        return img
    now = now or weather.local_now(w)
    draw_weather_icon(draw, 14, 44, 76, weather.icon_at(w, w.icon, now))
    draw.text((104, 38), f"{w.temp:.0f}°C", font=font("bold", 48), fill=BLACK)
    draw.text((106, 100), w.desc, font=font("bold", 22), fill=BLACK)
    details = []
    if w.feels is not None:
        details.append(f"体感 {w.feels:.0f}°")
    if w.humidity is not None:
        details.append(f"湿度 {w.humidity}%")
    if w.wind is not None:
        details.append(f"风 {w.wind:.0f} km/h")
    f16 = font("regular", 16)
    for i, s in enumerate(details):
        draw.text((260, 46 + i * 24), s, font=f16, fill=BLACK)
    draw.line((10, 136, W - 10, 136), fill=BLACK)
    hours = weather.next_hours(w, 4, now)
    if not hours:
        draw.text((20, 170), "逐小时预报还没取到", font=font("regular", 18), fill=BLACK)
    col = (W - 20) // 4
    for i, (t, h) in enumerate(hours):
        x0 = 10 + i * col
        name = "现在" if i == 0 else f"{t:%H}:00"
        draw.text((x0 + (col - text_w(draw, name, font("bold", 18))) // 2, 142), name, font=font("bold", 18), fill=BLACK)
        kind = weather.icon_at(w, describe(h.code)[1], t + timedelta(minutes=30))
        draw_weather_icon(draw, x0 + (col - 44) // 2, 168, 44, kind)
        temp = f"{h.temp:.0f}°"
        draw.text((x0 + (col - text_w(draw, temp, f16)) // 2, 214), temp, font=f16, fill=BLACK)
        if h.pop is not None:
            p = f"雨 {h.pop}%"
            draw.text((x0 + (col - text_w(draw, p, font("small", 14))) // 2, 238), p, font=font("small", 14), fill=BLACK)
        if i:
            draw.line((x0, 142, x0, 256), fill=BLACK)
    sun = f"日出 {w.sunrise}  日落 {w.sunset}" if w.sunrise else ""
    draw_footer(draw, f"{sun}    ▲▼ 翻页" if sun else FOOTER_HINT)
    return img


# ---------------------------------------------------------------- 语音结果

def render_voice(view: VoiceView, status: DeviceStatus) -> Image.Image:
    img, draw = new_canvas()
    research = view.kind == "research"
    draw_header(draw, "联网查询" if research else "语音助手", status)
    y = HEADER_H + 8
    f_said = font("regular", 16)
    if view.transcript:
        for line in wrap(draw, f"你说：{view.transcript}", f_said, W - 24, 2):
            draw.text((12, y), line, font=f_said, fill=BLACK)
            y += 22
        y += 4
        draw.line((12, y, W - 12, y), fill=BLACK)
        y += 8
    f_reply = font("bold", 18 if research else 20)
    line_h = 25 if research else 28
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


# ---------------------------------------------------------------- 提醒响铃

def render_alarm(title: str, at: datetime, kind: str, status: DeviceStatus, ring: int = 0,
                 repeat_minutes: int = 0) -> Image.Image:
    """ring：没人确认、第几次再响（0 = 第一次）；repeat_minutes：不按键的话几分钟后再响（0 = 不再响：
    再响过的最后一次写明“先不响了”）。"""
    img, draw = new_canvas()
    draw.rectangle((0, 0, W - 1, 64), fill=BLACK)
    head = "计时结束" if kind == "timer" else (f"第 {ring + 1} 次提醒" if ring else "提醒")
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
    if kind == "timer":
        hint = "按任意键关闭"
    else:
        hint = "圆键 完成    ▼ 稍后提醒    ▲ 关闭"
        note = (f"不按键确认的话，{repeat_minutes} 分钟后再提醒" if repeat_minutes else
                "这是最后一次，不确认就先不响了（待办还在）" if ring else "")
        if note:
            fn = font("regular", 16)
            draw.text(((W - text_w(draw, note, fn)) // 2, 226), note, font=fn, fill=BLACK)
    draw.line((0, 250, W - 1, 250), fill=BLACK)
    fh = font("bold", 20)
    draw.text(((W - text_w(draw, hint, fh)) // 2, 262), hint, font=fh, fill=BLACK)
    return img
