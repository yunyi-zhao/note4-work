"""手机碰 NFC：打开设备现在显示的那一页。

设备每次取画面（/api/device/frame，包括 304）都在这里记下它显示的是什么；NFC 里写的是 /nfc?t=令牌，
手机网页登录后 /nfc 按记下的内容跳转：冰箱页 → 冰箱清单，待办页 → 待办，正在响的待办提醒 → 那条待办（高亮），
计时提醒 → 首页的计时，联网查询的结果 → 回答引用的第一个来源网站（research.sources），
其他语音结果 → 首页“最近记录”，天气页 → 首页天气。记不到（设备没连过）就去首页。
"""

from __future__ import annotations

import json
import re
import time

from . import db

KEY = "nfc_view:"  # + 设备 id
PAGE_URLS = {
    "home": "/", "claude": "/", "todos": "/todos", "fridge": "/fridge", "memos": "/memos", "weather": "/#weather",
}
_TODO_ALARM = re.compile(r"^todo-(\d+)-")


def note_view(device_id: str, view: str | None, page: str | None, alarm_id: str | None, link: str = "") -> None:
    if not link.startswith(("https://", "http://")):
        link = ""
    value = {"view": view or "screen", "page": page or "", "alarm": alarm_id or "", "link": link}
    old = current_view(device_id)
    if {k: old.get(k) for k in value} == value:
        return  # 没变就不写库（设备每次同步都会取画面）
    db.set_setting(KEY + device_id, json.dumps({**value, "at": int(time.time())}))


def current_view(device_id: str) -> dict:
    try:
        v = json.loads(db.get_setting(KEY + device_id) or "{}")
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}


def target(device_id: str) -> str:
    v = current_view(device_id)
    view = v.get("view")
    if view == "alarm":
        m = _TODO_ALARM.match(str(v.get("alarm") or ""))
        return f"/todos#todo-{m.group(1)}" if m else "/#today"
    if view == "voice":
        return str(v.get("link") or "") or "/#events"
    return PAGE_URLS.get(str(v.get("page") or ""), "/")
