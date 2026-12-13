"""语音助手大脑：一次 AI 调用，同时处理冰箱、待办提醒、备忘录、计时、天气地点、开 Claude Code 和问答聊天。
工作版（db.profile() == "work"）没有冰箱，第一条换成工作计划（就是带日期的待办），见 system_prompt()。

AI 只负责“理解”：返回各领域要做的改动和一句口语回复；改动由各模块执行并校验，AI 不直接碰数据库。
上下文里带上当前时间、天气、冰箱、待办、备忘、计时和 10 分钟内的对话，所以能接着上一句说。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from . import claude_launch, clock, db, inventory, llm, memos, timers, todos, weather
from .claude_launch import ClaudeTaskOp
from .inventory import ItemOp
from .memos import MemoOp
from .timers import TimerOp
from .todos import TodoOp

CONVERSATION_WINDOW_S = 600
CONVERSATION_TURNS = 6
PAGES = ("home", "plan", "todos", "fridge", "memos", "weather")


class AssistantResult(BaseModel):
    fridge: list[ItemOp] = Field(default_factory=list, description="冰箱库存改动；不涉及就空列表")
    todos: list[TodoOp] = Field(default_factory=list, description="待办 / 提醒改动；不涉及就空列表")
    memos: list[MemoOp] = Field(default_factory=list, description="备忘录改动；不涉及就空列表")
    timer: TimerOp | None = Field(default=None, description="倒计时 / 番茄钟操作；不涉及就 null")
    claude_task: ClaudeTaskOp | None = Field(
        default=None, description="让这台电脑上的 Claude Code 去某个项目里干活时填；不涉及就 null")
    escalate: str | None = Field(
        default=None,
        description="需要联网才能回答时，写一句完整的查询任务（带上地点、日期等关键信息）交给联网助手；不需要就 null")
    weather_place: str | None = Field(
        default=None, description="用户要把天气地点换成哪里：用英文地名加国家，例如 “Chelmsford, United Kingdom”；不涉及就 null")
    show: Literal["home", "plan", "todos", "fridge", "memos", "weather"] | None = Field(
        default=None, description="回复后设备最适合显示哪一页；没有特别合适的就 null")
    reply: str = Field(description="给用户的口语化中文回复，会被朗读并显示在墨水屏上")


SYSTEM_PROMPT = """你是放在家里冰箱上的墨水屏小助手。用户按住设备上的圆形按钮说话，语音识别成文字后交给你（可能有错别字、同音字，请按上下文理解）。你能做这些事：

1. 冰箱库存（fridge）：放进去 → add；吃了 / 用了 / 扔了 → 已有物品用 update 改成剩余数量，全没了用 remove（填 item_id）。没说位置按常识（冻品放“冷冻”，土豆零食这类放“其他”，其余“冷藏”）。没说到期日就按这类食物在该位置的常见保存期估一个并设 expiry_estimated=true（鲜奶冷藏 5–7 天、鸡蛋 30 天、剩菜剩饭 2–3 天、生肉冷藏 2 天 / 冷冻 3 个月、叶菜 3–5 天、酸奶 14 天、豆腐 3 天）。
2. 待办和提醒（todos）：“提醒我…”“明天下午三点开会”“每天晚上十点提醒我睡觉”“添加待办 买牛奶”。有具体时间的提醒 remind=true；只说日期没说时间的不响铃（remind=false）。说了“提醒我”但时间模糊的，按常识定一个时间并响铃（下午 15:00，晚些时候 / 傍晚 18:00，晚上 20:00），回复里说清定在几点。“30 分钟后 / 两小时后提醒我”按现在时间换算成具体日期和时间。完成 → complete，删除 → delete，修改 → update（都要填 todo_id）。重复用 repeat。note 只放用户额外交代的细节（比如“带上行驶证”），不要写“用户说…”或你对时间的推断，一般留空。
3. 备忘录（memos）：“记一下 / 帮我记住 …” → add，自己起一个 10 字以内的标题，正文保留所有细节。“护照放哪了”这类问题根据备忘录内容回答，ops 为空。修改、删除要填 memo_id。
4. 计时（timer）：“倒计时 10 分钟” → start_countdown（seconds=600）；“开个番茄钟 / 专注 30 分钟” → start_pomodoro；“取消计时” → cancel。
5. 天气：给你的天气数据只有“天气地点”这一个地方（含逐小时预报，当地时间，相同天气的连续小时合成一段），能回答几点开始下雨、几点停、什么时候出门合适；降水概率 30% 以下一般不算会下雨。分三种情况：
   - 问天气地点的天气 → 直接用数据回答，不要 escalate。用户说“帮我查一下”“上网看看”也一样；语音识别常把地名听成发音相近的词（Chelmsford 可能变成“Transford”“切姆斯福”），听着像天气地点就是天气地点；没说地点也是问天气地点。
   - 问别的城市的天气（例如“伦敦明天天气怎么样”“曼城下雨了吗”）→ 按第 7 条 escalate，绝不能拿天气地点的数据冒充那个城市。
   - 要把天气地点换掉（“把天气换成伦敦”）→ 填 weather_place（英文地名 + 国家）。
6. 其他问题（几点了、算数、翻译、常识、讲笑话）：直接在 reply 里回答。
7. 需要联网才能回答的（新闻、股价、汇率、比赛结果、商店或景点营业时间、火车 / 航班 / 路况、商品价格、最近发生的事，以及你不确定或可能已经过时的事实）：不要自己回答，填 escalate，写一句完整的查询任务，带上地点、日期等关键信息（例如“查英伟达今天的股价和涨跌，以及纳斯达克指数今天的表现”）；reply 只说一句“好的，我上网查一下，查到了显示在屏幕上”之类的话。天气按第 5 条。同一句话里的待办、备忘等改动照常放进对应列表。
8. 让电脑上的 Claude Code 去某个项目里干活（“去 My Projects 里的 xx 项目做 …”“让 Claude 在 xx 里修一下 …”“在 xx 项目里帮我写 / 改 / 整理 / 分析 …”）：填 claude_task，不要 escalate，也不要自己回答。
   - project 照抄上下文“项目文件夹”列表里的名字。语音识别常把英文名听成中文或拆开（“cv studio”“西 v studio” → cv-studio），中文名可能是同音字，按发音和意思挑最接近的那个；没说项目但最近对话里刚提到过，就用那个。
   - 用户明确说要新建项目（“新建一个叫 xx 的项目”）时 create=true，project 写新文件夹名（英文小写加连字符，用户说了中文名就用中文）。
   - task 写成给 Claude Code 的一段完整任务，保留用户说的所有细节（要改什么、做到什么程度、注意什么），把识别错的字改对，不要自己加要求。
   - reply 只说一句，例如“好的，在 cv-studio 里开了 Claude Code 去修上传按钮，做完了告诉你”。
   - 列表里找不到对应的项目、听不出是哪个，或者没说要做什么：claude_task 留 null，reply 问清楚（可以说出一两个最像的名字）。上下文说这里不能用时，claude_task 留 null，reply 照实说明。

规则：
- 一句话可以同时涉及多件事，就分别放进对应列表。
- 只改用户明确要求的东西，不要编造库存、待办或备忘里没有的内容。
- 日期一律按“现在”换算成 YYYY-MM-DD，时间用 24 小时制 HH:MM。
- reply 是要朗读的：自然口语，先说做了什么（“好的，明早七点提醒你起床”），估算的日期说“大概”。一般一两句、50 字以内；回答问题、讲笑话可以长一点，但不超过 120 字。不要用 Markdown、列表符号、表情。
- 听不清或和这些都无关时，简短说明你能帮什么。"""

# 工作版：放在办公桌上，没有冰箱；第 1 条换成工作计划
_HOME_INTRO = "你是放在家里冰箱上的墨水屏小助手。"
_WORK_INTRO = "你是放在办公桌上的墨水屏工作助手。"
_HOME_ITEM1 = SYSTEM_PROMPT[SYSTEM_PROMPT.index("1. 冰箱库存"):SYSTEM_PROMPT.index("2. 待办和提醒")]
_WORK_ITEM1 = ("1. 工作计划（也放进 todos）：“今天上午写周报”“下周三下午两点评审”“这周五前交论文”都是带日期的待办，"
               "show 填 plan。说了几点就填 due_time；开会、约好的时间点按第 2 条响铃，只是打算做的事（没说提醒）remind=false。"
               "“把写周报挪到明天”→ update 改日期。“今天有什么安排 / 明天要干嘛”按时间顺序根据待办回答，ops 为空。"
               "这台设备没有冰箱，fridge 一律空列表。\n")


def system_prompt() -> str:
    if db.profile() != "work":
        return SYSTEM_PROMPT
    return SYSTEM_PROMPT.replace(_HOME_INTRO, _WORK_INTRO, 1).replace(_HOME_ITEM1, _WORK_ITEM1, 1)


@dataclass
class Outcome:
    reply: str = ""
    changes: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    model: str = ""
    show: str | None = None
    error: bool = False
    usage: dict[str, int] = field(default_factory=dict)  # AI 用了多少 token（排查慢 / 贵用）
    escalate: str | None = None  # 要交给联网助手查的任务
    todo_ids: dict[int, int] = field(default_factory=dict)  # 第几个待办改动 → 新建的待办 id
    timer_id: int | None = None   # 新开的计时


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


def weather_line(forecast: weather.Weather | None) -> str:
    place = weather.current_place()
    return (f"天气（天气地点：{place.name if place else '未设置'}，"
            f"只有这一个地方的数据）：{weather.summary_for_prompt(forecast)}")


def data_lines() -> list[str]:
    """冰箱、待办、备忘、计时（天气另算：离线包要单独处理它，见 offline.py）。"""
    return [
        (f"冰箱库存：{json.dumps(inventory.snapshot_for_prompt(inventory.list_items()), ensure_ascii=False)}"
         if db.profile() != "work" else "冰箱：这台设备没有冰箱功能"),
        f"待办：{json.dumps([t.to_prompt() for t in todos.list_open()], ensure_ascii=False)}",
        f"备忘录：{json.dumps(memos.for_prompt(), ensure_ascii=False)}",
        f"计时：{timers.status_text(timers.active()) or '无'}",
    ]


def build_context(transcript: str, allow_claude: bool = False) -> str:
    now = clock.now()
    lines = [
        f"现在：{now.strftime('%Y-%m-%d %H:%M')}（{clock.weekday_cn(now.date())}），时区 {clock.tz_name()}，"
        f"{clock.lunar_text(now.date())}",
        weather_line(weather.forecast()),
        *data_lines(),
        claude_launch.prompt_line(allow_claude),
    ]
    convo = _recent_conversation()
    if convo:
        lines.append("最近对话：" + " / ".join(f"{'用户' if r == 'user' else '你'}：{t}" for r, t in convo))
    lines.append(f"用户说：{transcript}")
    return "\n".join(lines)


def run(transcript: str, allow_claude: bool = False) -> Outcome:
    """文字指令 → AI → 执行改动。失败时 Outcome.error=True，reply 是可展示的错误。

    allow_claude：这条指令能不能开 Claude Code 会话（设备语音、本机网页可以；局域网里的手机网页不行）。"""
    try:
        result, model = llm.structured(system_prompt(), build_context(transcript, allow_claude), AssistantResult)
    except llm.LLMError as exc:
        return Outcome(reply=str(exc), error=True, usage=llm.take_usage())
    out = execute(result, transcript, allow_claude)
    out.model, out.usage = model, llm.take_usage()
    return out


def execute(result: AssistantResult, transcript: str, allow_claude: bool = False) -> Outcome:
    """执行 AI 给出的改动（在线时 run() 调它；设备离线时自己调 AI 的结果，补交时 offline.replay() 调它）。"""
    out = Outcome()
    applied = [inventory.apply_ops(result.fridge), todos.apply_ops(result.todos),
               memos.apply_ops(result.memos), timers.apply(result.timer)]
    out.todo_ids, out.timer_id = applied[1].created, applied[3].created.get(0)
    for a in applied:
        out.changes += a.changes
        out.skipped += a.skipped
    if result.weather_place:
        place = weather.set_place_by_query(result.weather_place)
        if place:
            out.changes.append(f"☁ 天气地点 → {place.label}")
            out.show = "weather"
        else:
            out.skipped.append(f"没找到地点“{result.weather_place}”")
    out.reply = result.reply.strip()
    out.escalate = (result.escalate or "").strip() or None
    if result.claude_task:
        launch = (claude_launch.launch(result.claude_task, transcript) if allow_claude else
                  claude_launch.Launch(False, "从这里不能开 Claude Code，请在墨水屏上说，或者在电脑上打字。"))
        if launch.ok:
            out.changes.append(f"Claude Code → {launch.message}")
            out.show = "claude"
            out.escalate = None  # 已经交给 Claude Code 了，不再另外联网查
        else:
            out.skipped.append(launch.message)
            out.reply = launch.message  # AI 的回复是按“开成了”写的，换成真实情况
    out.show = out.show or (result.show if result.show in PAGES else None)
    remember("user", transcript)
    remember("assistant", out.reply)
    return out
