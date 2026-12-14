"""电脑（后端）不在线时设备自己干活要的东西，以及电脑回来后补上离线时说过的话。

平时设备照旧走后端。连不上后端时（电脑关机、睡眠、后端没开），设备直接连 DeepSeek：语音识别 → AI → 朗读，
回复页和提醒页用设备上的中文字库自己画，翻页看缓存的页面（固件 main/offline.cc、main/cloud.cc）。

- 离线包（kit）：DeepSeek key、提示词（加一段离线说明）、respond 工具结构、数据快照（天气、待办、备忘、冰箱、计时）、
  页面列表。/config 的 "offline" 给出版本号，设备上的版本不一样才来取（GET /api/device/offline/kit）。
  设置里关掉离线模式、或者没有 DeepSeek key 时 "offline" 为 null，设备删掉存着的离线包（连同 key）。
  天气每半小时就变，算版本号时按 3 小时一档，免得设备频繁重写 flash。
- 中文字库（font）：GB2312 + ASCII，16 px 常规（你说的话、提示）和 20 px 粗体（回复、提醒标题），设备只取一次。
- 补交（POST /api/device/offline/sync）：设备离线时把识别出的话和 AI 返回的结构化结果存在 flash 里，连上后端后交过来；
  这里按说话的时刻（clock.at）逐条执行，记日志、记对话，和在线时一样。要联网查的，2 小时内说的就补查，结果下次同步送到设备。
  同一条交两次只执行一次（offline_items 表）。设备给离线新加的提醒起的 id 是 off-<条目>-<序号>（计时是 off-<条目>-t<阶段>），
  这里记下它对应的真实提醒 id（offline_alarms 表），设备随后补交的“完成 / 稍后 / 关闭”就能对上（alarms.ack）。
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
from typing import Any

from PIL import Image, ImageDraw
from pydantic import BaseModel, Field, ValidationError

from . import ai_models, assistant, clock, db, deepseek, llm, pages, render, research, todos, weather

log = logging.getLogger("fridge.offline")

KIT_FORMAT = 1
WEATHER_BUCKET_S = 3 * 3600    # 天气变化只按 3 小时一档算进版本号
RESEARCH_MAX_AGE_S = 2 * 3600  # 离线时要联网查的问题：电脑 2 小时内开了就补查，太久就算了
KEEP_DAYS = 30

OFFLINE_NOTE = """

离线模式（这次是墨水屏设备自己直接调用你，电脑那边的后端没开）：
- 上下文里的天气、待办、备忘、冰箱、计时是电脑最后一次在线时的数据（时间见“现在”那一行）；之后离线时说过的话在“最近对话”里。改动照常填，电脑开了以后会按顺序补上。
- 离线时刚加、还没有 id 的待办 / 备忘，要修改、完成、删除时 todo_id / memo_id 留 null，title 写它的标题。
- 要联网才能回答的：照常填 escalate，reply 说电脑现在没开，开了以后帮他查好告诉他。
- 不能开 Claude Code：claude_task 留 null，reply 说电脑没开，开了再说。"""


def key() -> str:
    """设备离线时用的 DeepSeek key：单独填了就用它（可以给设备开一个限额的 key），否则用平时那个。"""
    return db.get_setting("offline_deepseek_key").strip() or db.get_setting("deepseek_api_key").strip()


def enabled() -> bool:
    return db.get_setting("offline_enabled") != "0" and bool(key())


def _host() -> str:
    return deepseek.BASE_URL.split("://", 1)[-1].rstrip("/")


def model() -> str:
    """设备离线时用的 DeepSeek 模型：语音指令选的是 DeepSeek 就用同一个，选的是 Claude 就用 Flash。
    离线一律不思考（才能强制调用 respond，也快）。"""
    m = llm.current_model()
    return m if ai_models.provider(m) == "deepseek" else "deepseek-flash"


def _respond_tool() -> dict[str, Any]:
    return {
        "name": "respond",
        "description": "把你对用户这句话的处理结果交给系统执行。必须调用这个工具作答。",
        "input_schema": llm.inline_refs(assistant.AssistantResult.model_json_schema()),
    }


def _parts() -> dict[str, Any]:
    """离线包里除天气、生成时间以外的部分（版本号按它算）。"""
    lines = [
        f"现在：{{{{NOW}}}}，时区 {clock.tz_name()}（电脑没开；下面的数据是 {{{{SNAPSHOT}}}} 的）",
        "{{WEATHER}}",
        *assistant.data_lines(),
        "开 Claude Code：电脑没开，不能开",
        "{{HISTORY}}",
        "用户说：{{TEXT}}",
    ]
    request = {
        "model": model(),
        "max_tokens": 4000,
        "system": assistant.system_prompt() + OFFLINE_NOTE,
        "messages": [{"role": "user", "content": "\n".join(lines)}],
        "tools": [_respond_tool()],
        "tool_choice": {"type": "tool", "name": "respond"},
        "thinking": {"type": "disabled"},
    }
    return {
        "format": KIT_FORMAT,
        "host": _host(),
        "key": key(),
        "asr": "/v1/tools/asr",
        "tts": "/v1/tools/tts",
        "chat": "/anthropic/v1/messages",
        "voice": db.get_setting("tts_voice") or "stella",
        "request": request,
        "screens": [s.page for s in pages.screen_list()],
        "pomodoro_last_break": db.get_setting("pomodoro_last_break") == "1",
    }


def _version(body: dict[str, Any]) -> str:
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True).replace(body["key"], hashlib.sha256(
        body["key"].encode()).hexdigest())
    bucket = int(time.time() // WEATHER_BUCKET_S)
    return hashlib.sha1(f"{raw}|{bucket}".encode()).hexdigest()[:16]


def kit_version() -> str | None:
    """/config 里告诉设备的离线包版本；没开离线模式时 None（设备会删掉存着的离线包）。"""
    return _version(_parts()) if enabled() else None


def kit() -> dict[str, Any] | None:
    if not enabled():
        return None
    body = _parts()
    version = _version(body)
    snapshot = clock.now()
    w = weather.forecast(max_age=7 * 86400) if weather.current_place() else None  # 有缓存就用，不在这里等网络
    msg = body["request"]["messages"][0]
    msg["content"] = (msg["content"].replace("{{WEATHER}}", assistant.weather_line(w))
                      .replace("{{SNAPSHOT}}", f"{snapshot.month}月{snapshot.day}日 {clock.fmt_hm(snapshot)}"))
    body["v"] = version
    body["made_at"] = int(time.time())
    return body


# ---------------------------------------------------------------- 中文字库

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
    paths = [str(render.font_path(kind) or "default") for kind, _, _ in FONT_SIZES]
    return hashlib.sha1(json.dumps([FONT_FORMAT, FONT_SIZES, FONT_EXTRA, paths]).encode()).hexdigest()[:12]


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


# ---------------------------------------------------------------- 补交离线时说的话

class OfflineItem(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    t: float = Field(description="说这句话的时刻（epoch 秒，设备时钟）")
    text: str = Field(max_length=4000)
    result: dict[str, Any]


def _seen(item_id: str) -> bool:
    with db.connect() as conn:
        return conn.execute("SELECT 1 FROM offline_items WHERE id = ?", (item_id,)).fetchone() is not None


def _mark(item_id: str, device_id: str, spoken_at: float) -> None:
    now = time.time()
    with db.connect() as conn:
        conn.execute("INSERT OR IGNORE INTO offline_items(id, device, spoken_at, applied_at) VALUES(?, ?, ?, ?)",
                     (item_id, device_id, spoken_at, now))
        conn.execute("DELETE FROM offline_items WHERE applied_at < ?", (now - KEEP_DAYS * 86400,))
        conn.execute("DELETE FROM offline_alarms WHERE at < ?", (now - KEEP_DAYS * 86400,))


def _map_alarms(item_id: str, out: assistant.Outcome) -> None:
    pairs: list[tuple[str, str]] = []
    for k, tid in out.todo_ids.items():
        t = todos.get(tid)
        at = t.alarm_dt() if t else None
        if at is not None:
            pairs.append((f"off-{item_id}-{k}", f"todo-{tid}-{at.strftime('%Y%m%d%H%M')}"))
    if out.timer_id is not None:
        pairs += [(f"off-{item_id}-t{i}", f"timer-{out.timer_id}-{i}") for i in range(24)]
    if pairs:
        now = time.time()
        with db.connect() as conn:
            conn.executemany("INSERT OR REPLACE INTO offline_alarms(off_id, alarm_id, at) VALUES(?, ?, ?)",
                             [(a, b, now) for a, b in pairs])


def replay(device_id: str, items: list[OfflineItem]) -> list[str]:
    """按说话的先后执行设备离线时的指令，返回执行过（或者早就执行过）的条目 id。"""
    done: list[str] = []
    now = time.time()
    for it in sorted(items, key=lambda i: i.t):
        if _seen(it.id):
            done.append(it.id)
            continue
        spoken_at = min(it.t, now)  # 设备时钟偏了也别把事情记到将来
        try:
            res = assistant.AssistantResult.model_validate(it.result)
        except ValidationError as exc:
            log.warning("offline item %s: bad result: %s", it.id, exc)
            db.log_event("voice", it.text, "（离线时的结果格式不对，没有执行）",
                         {"offline": True, "device": device_id, "error": True})
            _mark(it.id, device_id, spoken_at)
            done.append(it.id)
            continue
        with clock.at(spoken_at):
            out = assistant.execute(res, it.text, allow_claude=False)
        _map_alarms(it.id, out)
        research_id = None
        if out.escalate:
            why_not = research.available()
            if now - spoken_at > RESEARCH_MAX_AGE_S:
                out.skipped.append("联网查询：电脑开的时候已经过了 2 小时，没有补查")
            elif why_not:
                out.skipped.append(why_not)
            else:
                research_id = research.start(it.text, out.escalate, device_id)
        db.log_event("voice", it.text, res.reply.strip(),
                     {"changes": out.changes, "skipped": out.skipped, "error": False, "offline": True,
                      "spoken_at": int(spoken_at), "device": device_id, "research": research_id})
        log.info("offline item %s (%s): %r -> %s", it.id, time.strftime("%H:%M", time.localtime(spoken_at)),
                 it.text, out.changes)
        _mark(it.id, device_id, spoken_at)
        done.append(it.id)
    return done
