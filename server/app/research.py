"""联网查询：需要实时信息的问题交给 Claude（设置里选模型，默认 Sonnet 5.5），带联网搜索在后台查。

流程：
  快模型（DeepSeek / Haiku）在同一次调用里判断要不要联网，要的话填 escalate（查什么）→
  设备先显示、朗读“好的，我查一下” → 这里起后台线程调 Claude（web_search 是服务端工具，
  搜索在 Anthropic 那边执行，一次请求里可以搜好几次）→ 结果写进 research 表，并提前合成朗读 →
  设备每 2 秒问一次 /api/device/task/{id}，查好了就显示、朗读；设备等不及睡着了，
  下次醒来同步时从 /api/device/config 的 result 字段拿到。网页上的文字指令也能触发，结果记在总览的记录里。
回答引用的网页记在 detail.sources：设备显示查询结果时手机碰 NFC 打开第一个，总览的记录里列出全部。

模型和思考力度按设置（ai_models.choice("research")，默认 Sonnet 5.5 + low，最快）；
联网结果带引用，和结构化输出不能同时用，所以这里让它直接输出一段口语中文。
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import anthropic

from . import ai_models, audio, clock, db, deepseek, llm, weather

log = logging.getLogger("fridge.research")

TOOLS = [{"type": "web_search_20260209", "name": "web_search"}]
MAX_TOKENS = 8000
MAX_TOKENS_DEEP = 32000   # xhigh / max 思考得多
MAX_CONTINUE = 2          # 服务端搜索循环到上限（pause_turn）时最多接着跑几次
TIMEOUT_S = 180.0
TIMEOUT_DEEP_S = 600.0
DELIVER_WITHIN_S = 12 * 3600  # 设备醒来时只补送 12 小时内的结果
DEVICE_AUDIO_RATE = 16_000
AUDIO_WAIT_S = 25.0

SYSTEM = """你是家里冰箱上墨水屏小助手的“联网查询”部分。用户在英国生活，说中文。你会收到用户的原话、整理好的查询任务和背景（现在的时间、所在城市）。

用 web_search 搜索最新信息后回答。一般搜一两次就够，最多三次。

回答要求：
- 直接对用户说结论，不要讲你怎么搜的（不说“搜索结果显示”“这些数据看起来”）。
- 问的是“今天 / 现在”但正好休市、关门、停运时，先说明这一点，再给最近一次的情况并说清是哪天的。
- 中文口语，会被朗读，也会显示在一块很小的墨水屏上：先给结论，再补一两个关键数字或细节，总共不超过 100 个字。
- 不要 Markdown、列表符号、链接、表情。数字带单位，时效性的信息说明是什么时候的（例如“截至伦敦时间下午三点”）。
- 提到来源只说网站或机构名（例如“据 BBC”），不要念网址。
- 查不到、或者各处说法对不上，就直说，不要编。"""


@dataclass
class Task:
    id: str
    device: str | None
    question: str
    task: str
    status: str            # running / done / error
    answer: str | None
    created_at: str
    finished_at: str | None
    delivered: bool
    sources: list[dict[str, str]] = field(default_factory=list)  # 回答引用的网页，见 sources()


_audio = audio.PcmCache()
_audio_keys: dict[str, str] = {}   # 任务 id → 朗读缓存的 key
_lock = threading.Lock()


def enabled() -> bool:
    return db.get_setting("research_enabled") != "0"


def available() -> str | None:
    """能不能联网查；不能时返回可以直接朗读的原因。"""
    if not enabled():
        return "联网查询在设置里关掉了，这个问题我答不了。"
    if not db.get_setting("anthropic_api_key").strip():
        return "这个问题要联网查，但还没有填写 Anthropic API key，在网页设置里填好就能查了。"
    return None


def _row(r: Any) -> Task:
    try:
        detail = json.loads(r["detail"] or "{}")
    except ValueError:
        detail = {}
    srcs = detail.get("sources") if isinstance(detail, dict) else None
    return Task(id=r["id"], device=r["device"], question=r["question"], task=r["task"], status=r["status"],
                answer=r["answer"], created_at=r["created_at"], finished_at=r["finished_at"],
                delivered=bool(r["delivered"]), sources=srcs if isinstance(srcs, list) else [])


def get(task_id: str) -> Task | None:
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM research WHERE id = ?", (task_id,)).fetchone()
    return _row(r) if r else None


def mark_delivered(task_id: str) -> None:
    with db.connect() as conn:
        conn.execute("UPDATE research SET delivered = 1 WHERE id = ?", (task_id,))


def undelivered_for(device_id: str) -> Task | None:
    """这台设备还没看到的最近一个结果（设备醒来同步时补送）。"""
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - DELIVER_WITHIN_S))
    with db.connect() as conn:
        r = conn.execute(
            """SELECT * FROM research WHERE device = ? AND delivered = 0 AND status != 'running'
               AND created_at >= ? ORDER BY created_at DESC LIMIT 1""", (device_id, since)).fetchone()
    return _row(r) if r else None


def mark_interrupted() -> None:
    """后端启动时：上次没跑完的查询标成失败（线程已经没了）。"""
    with db.connect() as conn:
        conn.execute("""UPDATE research SET status = 'error', answer = '后端重启了，这次查询没有完成，请再问一次。',
                        finished_at = ? WHERE status = 'running'""", (db.now_iso(),))


def start(question: str, task: str, device_id: str | None) -> str:
    """登记一个查询并在后台开始查，立刻返回任务 id。"""
    task_id = secrets.token_hex(6)
    with db.connect() as conn:
        conn.execute("""INSERT INTO research(id, device, question, task, status, created_at)
                        VALUES(?, ?, ?, ?, 'running', ?)""", (task_id, device_id, question, task, db.now_iso()))
    threading.Thread(target=_run, args=(task_id,), name=f"research-{task_id}", daemon=True).start()
    return task_id


def _run(task_id: str) -> None:
    t = get(task_id)
    if t is None:
        return
    t0 = time.monotonic()
    detail: dict[str, Any] = {"model": ai_models.choice("research")[0]}
    try:
        answer, info = ask(t.question, t.task)
        status = "done"
        detail.update(info)
    except llm.LLMError as exc:
        answer, status = str(exc), "error"
    except Exception as exc:  # noqa: BLE001 - 后台线程里任何异常都要变成可展示的结果
        log.exception("research %s failed", task_id)
        answer, status = f"联网查询出错了（{exc.__class__.__name__}），请稍后再问。", "error"
    detail["ms"] = int((time.monotonic() - t0) * 1000)
    with db.connect() as conn:
        conn.execute("UPDATE research SET status = ?, answer = ?, detail = ?, finished_at = ? WHERE id = ?",
                     (status, answer, json.dumps(detail, ensure_ascii=False), db.now_iso(), task_id))
    db.log_event("research", t.question, answer, {"task": t.task, "status": status, **detail})
    log.info("research %s %s in %d ms: %r", task_id, status, detail["ms"], answer)
    if t.device:
        prepare_audio(task_id, answer)  # 设备来取时朗读多半已经合成好了


def prepare_audio(task_id: str, text: str, chime: bool = False) -> None:
    """提前合成朗读，存起来等设备按 id 来取（联网查询结果、Claude Code 提醒共用）。chime：前面加“叮咚”。"""
    if not deepseek.has_key() or not text:
        return
    key = _audio.reserve()
    with _lock:
        _audio_keys[task_id] = key
    data = None
    try:
        data = audio.device_pcm(deepseek.synthesize(text), deepseek.TTS_RATE, DEVICE_AUDIO_RATE)
        if chime:
            data = audio.chime(DEVICE_AUDIO_RATE) + data
    except deepseek.SpeechError as exc:
        log.warning("TTS for %s failed: %s", task_id, exc)
        if chime:
            data = audio.chime(DEVICE_AUDIO_RATE)  # 至少响一声
    finally:
        _audio.fill(key, data)


def audio_for(task_id: str, wait_s: float = AUDIO_WAIT_S) -> bytes | None:
    with _lock:
        key = _audio_keys.get(task_id)
    if key is None:
        return None
    return _audio.get(key, wait_s=wait_s)


# ---------------------------------------------------------------- 调 Claude 联网查

def ask(question: str, task: str) -> tuple[str, dict[str, Any]]:
    """同步调用 Claude + 联网搜索，返回 (口语回答, 统计)。失败抛 llm.LLMError。"""
    key = db.get_setting("anthropic_api_key").strip()
    if not key:
        raise llm.LLMError("还没有填写 Anthropic API key，没法联网查。")
    model, effort = ai_models.choice("research")
    deep = effort in ("xhigh", "max")
    client = llm._client(key, None).with_options(
        timeout=anthropic.Timeout(TIMEOUT_DEEP_S if deep else TIMEOUT_S, connect=10.0))
    now = clock.now()
    place = weather.current_place()
    user = (f"现在：{now:%Y-%m-%d %H:%M}（{clock.weekday_cn(now.date())}），时区 {clock.tz_name()}；"
            f"用户所在城市：{place.name if place else '英国'}\n"
            f"用户原话：{question}\n查询任务：{task}")
    messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
    assistant_blocks: list[Any] = []
    usage = {"in": 0, "out": 0}
    stop = ""
    try:
        for _ in range(MAX_CONTINUE + 1):
            msg = client.beta.messages.create(
                model=model, max_tokens=MAX_TOKENS_DEEP if deep else MAX_TOKENS, system=SYSTEM, messages=messages, tools=TOOLS,
                **llm.claude_params(model, effort))
            usage["in"] += int(getattr(msg.usage, "input_tokens", 0) or 0)
            usage["out"] += int(getattr(msg.usage, "output_tokens", 0) or 0)
            assistant_blocks += list(msg.content)
            stop = msg.stop_reason or ""
            if stop != "pause_turn":
                break
            # 服务端搜索循环到了上限：把到目前为止的回答原样带回去，服务端会接着做（不要另加“继续”）
            messages = [messages[0], {"role": "assistant", "content": list(assistant_blocks)}]
    except Exception as exc:  # noqa: BLE001
        raise llm._map_error(exc, "claude", model) from exc
    if stop == "refusal":
        raise llm.LLMError("Claude 拒绝查这个问题。")
    answer = clean(final_text(assistant_blocks))
    if not answer:
        raise llm.LLMError("没查到能用的结果，换个问法试试。")
    searches = sum(1 for b in assistant_blocks
                   if getattr(b, "type", "") == "server_tool_use" and getattr(b, "name", "") == "web_search")
    return answer, {"model": model, "usage": usage, "searches": searches, "effort": effort, "stop": stop,
                    "sources": sources(assistant_blocks)}


def _final_blocks(blocks: list[Any]) -> list[Any]:
    """最后一次工具调用之后的文字块（之前的“我先搜一下”不要）。"""
    out: list[Any] = []
    for b in blocks:
        kind = getattr(b, "type", "")
        if kind == "text":
            out.append(b)
        elif kind not in ("thinking", "redacted_thinking"):
            out = []
    return out


def final_text(blocks: list[Any]) -> str:
    """引用把回答切成好几段文字块，拼起来。"""
    return "".join(getattr(b, "text", "") or "" for b in _final_blocks(blocks)).strip()


MAX_SOURCES = 5


def _field(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def sources(blocks: list[Any]) -> list[dict[str, str]]:
    """回答引用的网页 [{url, title}]，按在回答里出现的先后、去重；回答没带引用就退回到搜索结果的顺序。
    手机碰 NFC 时打开第一个（nfc.py）。"""
    found: list[Any] = [c for b in _final_blocks(blocks) for c in (_field(b, "citations") or [])]
    if not found:
        for b in blocks:
            content = _field(b, "content") if _field(b, "type") == "web_search_tool_result" else None
            if isinstance(content, list):  # 出错时是一个错误对象，不是列表
                found += content
    out: list[dict[str, str]] = []
    for c in found:
        url = str(_field(c, "url") or "")
        if not url.startswith(("https://", "http://")) or any(s["url"] == url for s in out):
            continue
        out.append({"url": url, "title": str(_field(c, "title") or "").strip()})
        if len(out) >= MAX_SOURCES:
            break
    return out


_MD = re.compile(r"\*\*|__|^#+\s*|^\s*[-*•]\s+|`", re.M)
_LINK = re.compile(r"\[([^\]]+)\]\((?:https?://)[^)]+\)")
_URL = re.compile(r"https?://\S+")


def clean(text: str) -> str:
    """去掉 Markdown 符号和网址，合并空白（要朗读、要上墨水屏）。"""
    text = _LINK.sub(r"\1", text)
    text = _URL.sub("", text)
    text = _MD.sub("", text)
    text = re.sub(r"\s*\n\s*", "", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()
