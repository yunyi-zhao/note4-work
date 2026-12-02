"""设备的“屏幕序号”到页面的映射。

设备只知道“第 N 屏 / 一共几屏”，用 ▲▼ 循环翻；每个页面有几屏由这里按数据量算出来，
所以后端加页面、改顺序都不用改固件。页面顺序和开关在设置里（pages）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from PIL import Image

from . import claude_screen, claude_watch, clock, db, inventory, memos, screens, todos, weather
from .render import CLOCK_RECT, DeviceStatus

PAGE_NAMES = {"home": "首页", "claude": "Claude Code", "plan": "工作计划", "todos": "待办", "fridge": "冰箱",
              "memos": "备忘录", "weather": "天气"}
STICKY_PAGES = {"claude"}  # 停在这页时设备不自动回首页（放在那里看 Claude 干没干完）


def enabled_pages() -> list[str]:
    raw = [p.strip() for p in db.get_setting("pages").split(",")]
    pages = [p for p in raw if p in PAGE_NAMES]
    seen: list[str] = []
    for p in pages:
        if p not in seen:
            seen.append(p)
    return seen or ["home"]


@dataclass
class Screen:
    page: str
    sub: int


def screen_list() -> list[Screen]:
    out: list[Screen] = []
    for p in enabled_pages():
        if p == "todos":
            n = screens.todo_pages(len(todos.list_open()))
        elif p == "fridge":
            n = screens.fridge_pages(len(inventory.list_items()))
        elif p == "memos":
            n = screens.memo_pages(len(memos.list_memos()))
        else:
            n = 1
        out += [Screen(p, i) for i in range(n)]
    return out


def first_screen_of(page: str | None) -> int:
    if not page:
        return 0
    for i, s in enumerate(screen_list()):
        if s.page == page:
            return i
    return 0


@dataclass
class Rendered:
    image: Image.Image
    index: int
    total: int
    page: str
    clock_rect: tuple[int, int, int, int] | None  # 有本地走时的区域（只有首页）
    headers: dict[str, str] = field(default_factory=dict)  # 额外的帧头（动画、不回首页）


def render_screen(index: int, status: DeviceStatus) -> Rendered:
    lst = screen_list()
    index = index % len(lst) if lst else 0
    s = lst[index]
    warn = db.get_int_setting("warn_days", 3)
    on = clock.today()
    clock_rect = None
    if s.page == "home":
        work = db.profile() == "work"
        img = screens.render_home(clock.now(), weather.forecast(), todos.today_items(on),
                                  [] if work else inventory.list_items(), warn, status,
                                  claude=claude_watch.summary() if work else None, work=work)
        clock_rect = CLOCK_RECT
    elif s.page == "plan":
        img = screens.render_plan(todos.agenda(on, 7), clock.now(), status)
    elif s.page == "todos":
        img = screens.render_todos(todos.list_open(), s.sub, status)
    elif s.page == "fridge":
        items = inventory.list_items()
        img = (screens.render_fridge_home(items, on, warn, status) if s.sub == 0
               else screens.render_fridge_list(items, s.sub - 1, on, status))
    elif s.page == "memos":
        img = screens.render_memos(memos.list_memos(), s.sub, status)
    elif s.page == "claude":
        sm = claude_watch.summary()
        img = claude_screen.render_claude(sm, status)
        extra = {"X-Sticky": "1"}
        spec = claude_screen.anim_spec(sm.mood)
        if spec:
            x, y, w, h = claude_screen.SPRITE_RECT
            extra["X-Anim"] = f"{x},{y},{w},{h},{spec[0]},{spec[1]}"
            extra["X-Anim-Hash"] = claude_screen.anim_hash(sm.mood)
        return Rendered(img, index, len(lst), s.page, None, extra)
    else:
        img = screens.render_weather(weather.forecast(), status)
    return Rendered(img, index, len(lst), s.page, clock_rect)
