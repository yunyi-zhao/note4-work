"""语音助手大脑：一次 AI 调用，处理工作提醒（带日期 / 时间的待办）和备忘录，也能回答 Claude Code 现在的情况。

AI 只负责“理解”：返回要做的改动和一句回复；改动由各模块执行并校验，AI 不直接碰数据库。
上下文里带上当前时间、待办、备忘、Claude Code 会话和 10 分钟内的对话，所以能接着上一句说。
这个版本只要语音输入：回复只显示在墨水屏上，不朗读。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from . import claude_watch, clock, db, llm, memos, todos
from .memos import MemoOp
from .todos import TodoOp

CONVERSATION_WINDOW_S = 600
CONVERSATION_TURNS = 6
PAGES = ("home", "claude", "plan", "todos", "memos")


class AssistantResult(BaseModel):
    todos: list[TodoOp] = Field(default_factory=list, description="工作提醒 / 待办改动；不涉及就空列表")
    memos: list[MemoOp] = Field(default_factory=list, description="备忘录改动；不涉及就空列表")
    show: Literal["home", "claude", "plan", "todos", "memos"] | None = Field(
        default=None, description="回复后设备最适合显示哪一页；没有特别合适的就 null")
    reply: str = Field(description="给用户的简短中文回复，显示在墨水屏上")


SYSTEM_PROMPT = """你是跟着笔记本电脑走的墨水屏工作助手。用户按住设备上的圆形按钮说话，语音识别成文字后交给你（可能有错别字、同音字，请按上下文理解）。你只管三件事：

1. 工作提醒和计划（todos）：
   - “提醒我…”“明天下午三点开会”“每个工作日九点半站会”“添加待办 写周报”。有具体时间的提醒 remind=true；只说日期没说时间的不到点提醒（remind=false）。说了“提醒我”但时间模糊的，按常识定一个时间到点提醒（上午 10:00，下午 15:00，傍晚 18:00），回复里说清定在几点。“30 分钟后 / 两小时后提醒我”按现在时间换算成具体日期和时间。
   - 工作计划也是带日期的待办：“今天上午写周报”“下周三下午两点评审”“这周五前交报告”。说了几点就填 due_time；开会、约好的时间点要到点提醒（remind=true），只是打算做的事（没说提醒）remind=false。show 填 plan。
   - 完成 → complete，删除 → delete，修改 / 改时间 → update（都要填 todo_id）。重复用 repeat。note 只放用户额外交代的细节（比如“带上电脑”），不要写“用户说…”或你对时间的推断，一般留空。
   - “今天有什么安排 / 明天要干嘛 / 下午几点开会”按时间顺序根据待办回答，ops 为空。
2. 备忘录（memos）：“记一下 / 帮我记住 …” → add，自己起一个 10 字以内的标题，正文保留所有细节（数字、人名、地址、命令）。“服务器密码提示放哪了”这类问题根据备忘录内容回答，ops 为空。修改、删除要填 memo_id。
3. Claude Code 的情况：上下文里有这台电脑上 Claude Code 会话的状态（在干活 / 等你确认 / 做完了）。用户问“Claude 做完了吗 / 哪个在等我”就照实回答，show 填 claude。你不能替用户操作 Claude Code，也不能开新会话。

规则：
- 一句话可以同时涉及多件事，就分别放进对应列表。
- 只改用户明确要求的东西，不要编造待办或备忘里没有的内容。
- 日期一律按“现在”换算成 YYYY-MM-DD，时间用 24 小时制 HH:MM。
- reply 显示在墨水屏上（不朗读）：先说做了什么（“好的，明早九点半提醒你站会”），一般一两句、50 字以内；回答安排、备忘内容时可以长一点，但不超过 120 字。不要用 Markdown、列表符号、表情。
- 和这三件事无关的（天气、新闻、闲聊、算数等）不要回答，简短说明你能帮什么：记提醒、记备忘、看 Claude Code 的情况。"""


def system_prompt() -> str:
    return SYSTEM_PROMPT


@dataclass
class Outcome:
    reply: str = ""
    changes: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    model: str = ""
    show: str | None = None
    error: bool = False
    usage: dict[str, int] = field(default_factory=dict)  # AI 用了多少 token（排查慢 / 贵用）
    todo_ids: dict[int, int] = field(default_factory=dict)  # 第几个待办改动 → 新建的待办 id


def _recent_conversation() -> list[tuple[str, str]]:
    cutoff = time.time() - CONVERSATION_WINDOW_S
    with db.connect() as conn:
        rows = conn.execute("SELECT role, text FROM conversation WHERE at >= ? ORDER BY id DESC LIMIT ?",
                            (cutoff, CONVERSATION_TURNS)).fetchall()
    return [(r["role"], r["text"]) for r in reversed(rows)]


def remember(role: str, text: str) -> None:
    with db.connect() as conn:
        conn.execute("INSERT INTO conversation(at, role, text) VALUES(?, ?, ?)", (clock.epoch(), role, text))
        conn.execute("DELETE FROM conversation WHERE at < ?", (time.time() - 86400,))


_STATE_CN = {claude_watch.WORKING: "在干活", claude_watch.WAITING: "等你确认", claude_watch.DONE: "做完了",
             claude_watch.IDLE: "空闲"}


def claude_line() -> str:
    ss = claude_watch.sessions()
    if not ss:
        return "Claude Code：现在没有会话"
    return "Claude Code 会话：" + "、".join(f"{s.project}（{_STATE_CN.get(s.state, s.state)}）" for s in ss[:8])


def data_lines() -> list[str]:
    return [
        f"待办：{json.dumps([t.to_prompt() for t in todos.list_open()], ensure_ascii=False)}",
        f"备忘录：{json.dumps(memos.for_prompt(), ensure_ascii=False)}",
        claude_line(),
    ]


def build_context(transcript: str) -> str:
    now = clock.now()
    lines = [
        f"现在：{now.strftime('%Y-%m-%d %H:%M')}（{clock.weekday_cn(now.date())}），时区 {clock.tz_name()}，"
        f"{clock.lunar_text(now.date())}",
        *data_lines(),
    ]
    convo = _recent_conversation()
    if convo:
        lines.append("最近对话：" + " / ".join(f"{'用户' if r == 'user' else '你'}：{t}" for r, t in convo))
    lines.append(f"用户说：{transcript}")
    return "\n".join(lines)


def run(transcript: str) -> Outcome:
    """文字指令 → AI → 执行改动。失败时 Outcome.error=True，reply 是可展示的错误。"""
    try:
        result, model = llm.structured(system_prompt(), build_context(transcript), AssistantResult)
    except llm.LLMError as exc:
        return Outcome(reply=str(exc), error=True, usage=llm.take_usage())
    out = execute(result, transcript)
    out.model, out.usage = model, llm.take_usage()
    return out


def execute(result: AssistantResult, transcript: str) -> Outcome:
    """执行 AI 给出的改动。"""
    out = Outcome()
    applied = [todos.apply_ops(result.todos), memos.apply_ops(result.memos)]
    out.todo_ids = applied[0].created
    for a in applied:
        out.changes += a.changes
        out.skipped += a.skipped
    out.reply = result.reply.strip()
    out.show = result.show if result.show in PAGES else None
    remember("user", transcript)
    remember("assistant", out.reply)
    return out
