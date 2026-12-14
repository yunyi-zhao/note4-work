"""小票读完后，用这台电脑上的 Chrome 去那家超市的网站核对：每样东西在网站上怎么卖（冷藏 / 冷冻 / 常温）、
存放说明和保质期写的是什么，据此改库存里的位置和到期日。

- 用 Claude Agent SDK 开 Claude Code 会话，带 --chrome（Claude in Chrome 扩展）：用的是用户 Chrome 里的
  真实浏览器（超市网站挡机器人，直接抓网页抓不到）。Claude in Chrome 只认 claude.ai 登录（API key 登录时
  Claude Code 会关掉它），所以这一步走这台电脑 Claude Code 的 claude.ai 登录额度，不走设置里的 Anthropic key。
- 模型和思考力度按设置（ai_models.choice("receipt_web")，默认 Sonnet 5.5、effort high）。只给读网页的浏览器工具（开 / 关自己的标签页、打开网址、读页面、找元素），
  不给点击、填表、执行 JS；打开网址由钩子限制在这家超市的域名里。不加载用户的 Claude Code 设置（钩子、权限）
  和 claude.ai 连接器。
- 每批 6 样开一个新会话（页面文字很长，一个会话查三十样上下文会爆）。后台线程跑，一张小票几分钟到十几分钟；
  结果和进度记在 receipts.web（JSON），冰箱页显示。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, ValidationError

from . import ai_models, clock, db, inventory, receipts
from .inventory import ItemOp
from .receipts import ReceiptItem

log = logging.getLogger("fridge.receipt_web")

BATCH = 6
MAX_TURNS = 80            # 每批
BUDGET_USD = 4.0          # 每批（Claude Code 自己估的费用；走订阅额度，防止跑飞）
BATCH_TIMEOUT_S = 20 * 60
CHROME = "mcp__claude-in-chrome__"
TOOLS = [CHROME + t for t in ("tabs_context_mcp", "tabs_create_mcp", "tabs_close_mcp", "navigate",
                              "get_page_text", "read_page", "find")]
WORKDIR = db.DEFAULT_DB.parent / "receipt_agent"  # 会话的工作目录：空的，什么也不放


@dataclass(frozen=True)
class Store:
    label: str
    domain: str
    search: str  # 搜索网址，{q} 换成关键词


# 只有 Sainsbury's 实测过；其他几家的搜索网址是按网站现在的格式写的，不对的话 agent 会报告。
STORES: tuple[tuple[str, Store], ...] = (
    (r"sainsbury", Store("Sainsbury's", "sainsburys.co.uk", "https://www.sainsburys.co.uk/gol-ui/SearchResults/{q}")),
    (r"tesco", Store("Tesco", "tesco.com", "https://www.tesco.com/groceries/en-GB/search?query={q}")),
    (r"waitrose", Store("Waitrose", "waitrose.com", "https://www.waitrose.com/ecom/shop/search?searchTerm={q}")),
    (r"\basda\b", Store("Asda", "asda.com", "https://www.asda.com/groceries/search/{q}")),
    (r"morrisons", Store("Morrisons", "morrisons.com", "https://groceries.morrisons.com/search?q={q}")),
    (r"ocado", Store("Ocado", "ocado.com", "https://www.ocado.com/search?entry={q}")),
)


def find_store(name: str | None) -> Store | None:
    for pattern, store in STORES:
        if name and re.search(pattern, name, re.I):
            return store
    return None


def enabled() -> bool:
    return db.get_setting("receipt_web_check") != "0"


def unavailable(store_name: str | None) -> str | None:
    """不能核对的原因（给用户看）；能核对返回 None。"""
    if not enabled():
        return "设置里关掉了“小票核对超市网站”"
    if find_store(store_name) is None:
        return f"还不认识这家超市的网站（{store_name or '小票上没看出是哪家'}）"
    try:
        import claude_agent_sdk  # noqa: F401
    except ImportError:
        return ("没装 Claude Agent SDK：工作版 Windows 在 PowerShell 里运行 "
                "& \"$env:LOCALAPPDATA\\NOTE4Work\\server\\install_agent_sdk.ps1\"，Ubuntu 和家里版见 README")
    if os.environ.get("FRIDGE_NO_AGENT") == "1":
        return "测试里不开 Claude Code 会话"
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return "后端的环境变量里有 ANTHROPIC_API_KEY：Claude in Chrome 只能用 claude.ai 登录，请去掉这个环境变量"
    if not _logged_in():
        return "这台电脑的 Claude Code 还没用 claude.ai 账号登录：在终端里运行 claude，输入 /login 登录（Pro / Max 等订阅）"
    return None


def _logged_in() -> bool:
    """Claude Code 有没有登录过（Windows / Linux 把登录信息存在 ~/.claude/.credentials.json；macOS 存在钥匙串，不查）。"""
    if sys.platform == "darwin":
        return True
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return (config / ".credentials.json").is_file()


# ---------------------------------------------------------------- agent 返回的结构

class WebCheck(BaseModel):
    index: int = Field(description="给你的列表里的序号")
    found: bool = Field(description="在网站上找到了对应的商品")
    product: str | None = Field(description="网站上的商品名，照抄；没找到就 null")
    url: str | None = Field(description="商品页网址；没找到就 null")
    storage: str | None = Field(description="网站上的存放说明原文（英文照抄，删到一两句）；网站没写就 null")
    life: str | None = Field(description="网站上关于保质期的原文，例如 Product life 几天、开封后几天内吃完；没写就 null")
    location: Literal["冷藏", "冷冻", "其他"] = Field(description="买回家该放哪")
    shelf_days: int = Field(description="从购买那天算，放在 location 里大约还能放几天")
    name: str | None = Field(description="原来的中文名认错了才填更准确的中文名，否则 null")
    note: str | None = Field(description="给用户的很短的中文提示，例如“开封后 3 天内吃完”；没有就 null")


class WebAdd(BaseModel):
    text: str = Field(description="没放进库存的那行小票原文，照抄")
    name: str = Field(description="简短中文名")
    quantity: float | None
    unit: str | None
    location: Literal["冷藏", "冷冻", "其他"]
    shelf_days: int
    url: str | None
    storage: str | None
    note: str | None


class WebBatch(BaseModel):
    browser_ok: bool = Field(description="浏览器工具能正常用、网站能打开就 true；扩展没连上、网站一直打不开等就 false")
    problem: str | None = Field(description="browser_ok 为 false 时说明是什么问题，中文一句话")
    checks: list[WebCheck] = Field(description="列表里每样一条")
    add: list[WebAdd] = Field(description="“没放进库存的行”里，查了网站发现其实该放进库存的；没有就空列表")


SYSTEM = """你帮用户核对刚买的东西该怎么存放、能放多久。用户给你一张超市小票上的几样商品，你用浏览器工具（这台电脑上用户自己的 Chrome）去这家超市的官网找到对应的商品，读商品页上的存放说明（Storage、Keep refrigerated、Store in a cool dry place、Suitable for freezing 之类）和保质期信息（Product life、Use by、Once opened 之类），然后定下每样东西放哪、能放几天。

怎么查：
- 先用 tabs_context_mcp（createIfEmpty 为 true）拿到你自己的标签页，之后都在这个标签页里操作。用户的其他标签页别碰。
- 只在这家超市的网站上看。直接打开搜索网址搜（关键词用还原后的英文商品名，几个词就够），在结果里按名字和价格找到小票上那一行，再进商品页读。
- 你没有点击和执行脚本的工具，进商品页这样做：用 find 在搜索结果里找到那件商品的链接（拿到 ref），对这个 ref 用 read_page，返回里有 href（相对路径前面补上网站域名），再用 navigate 打开。
- 商品页上的存放说明常常是折叠的，get_page_text 读不到：用 find 搜 Storage、Typical life、Product life、use by 之类，再对找到的 ref 用 read_page。读到的句子可能被截断，够判断就行。商品卡片和商品页上的“Typical life N days”是这家超市给的典型保质期，注意是不是这件商品自己的（页面下面“类似商品”里也有）。
- 只读页面：不登录、不加购物车、不填任何表单。网站弹 cookie 提示不用管。
- 每样东西开的页面尽量少；找了两三次还找不到就算了（found = false），按常识估。
- 做完用 tabs_close_mcp 关掉你开的标签页。

怎么定：
- location：网站写要冷藏（Keep refrigerated、在 chilled / fridge 分类里卖）→ 冷藏；冷冻食品 → 冷冻；写 Store in a cool dry place 等常温存放 → 其他。网站建议买回家后冷藏的（比如鸡蛋盒上常写的 keep refrigerated after purchase）→ 冷藏。
- shelf_days：网站写了 Product life / 保质天数就按它；没写就按存放说明和这类商品买回来时包装上通常印的 use by / best before 估，从购买那天算。拿不准往短里估。
- 只有浏览器工具根本用不了（例如扩展没连上）或者网站一直打不开时，browser_ok 才填 false，在 problem 里说明，每样按常识填。个别商品进不了商品页、读不全不算，照常填 browser_ok = true。"""


def _prompt(store: Store, bought: date, items: list[tuple[int, ReceiptItem]], skipped: list[dict[str, str]]) -> str:
    rows = [{"index": i, "receipt": it.lines, "name": it.name, "quantity": it.quantity, "unit": it.unit,
             "guess": {"location": it.location, "shelf_days": it.shelf_days}} for i, it in items]
    text = (f"超市：{store.label}（网站 {store.domain}，搜索网址 {store.search}）\n"
            f"购买日期：{bought.isoformat()}（今天 {clock.today().isoformat()}）\n\n"
            f"要核对的商品（guess 是只看小票时的估计）：\n{json.dumps(rows, ensure_ascii=False, indent=1)}\n")
    if skipped:
        text += ("\n没放进库存的行（只看小票时判断的原因）。如果哪行查了网站发现其实是要冷藏 / 冷冻、或很快会坏的食物，"
                 f"放进 add；酒、宠物食品、取消的不用查：\n{json.dumps(skipped, ensure_ascii=False, indent=1)}\n")
    return text + "\n查完按要求的格式交结果。"


# ---------------------------------------------------------------- 跑 agent

def _agent_env() -> dict[str, str]:
    """给 Claude Code 子进程的环境变量：不加载 claude.ai 连接器；后端要是从某个 Claude Code 会话里启动的，
    清掉继承来的 CLAUDE_CODE_*（会话 id、消息通道），免得新会话挂到那个会话上（SDK 只能覆盖、不能删，空串等于没设）。"""
    env = {k: "" for k in os.environ if k.startswith("CLAUDE_CODE_")}
    env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
    return env


def _arun(coro: Any) -> Any:
    """在后台线程里跑一段 asyncio。Windows 上要 Proactor 循环才能开子进程（Claude Code）。"""
    factory = asyncio.ProactorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        return runner.run(coro)


def _allowed_url(url: str, store: Store) -> bool:
    if url in ("back", "forward"):
        return True
    host = (urlparse(url if "://" in url else "https://" + url).hostname or "").lower()
    return host == store.domain or host.endswith("." + store.domain)


async def _run_batch(store: Store, prompt: str, model: str, effort: str) -> tuple[WebBatch, dict[str, Any]]:
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, ResultMessage, query

    async def guard(data: dict[str, Any], _tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
        url = str((data.get("tool_input") or {}).get("url") or "")
        if _allowed_url(url, store):
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": f"只能打开 {store.domain} 的网页"}}

    WORKDIR.mkdir(parents=True, exist_ok=True)
    options = ClaudeAgentOptions(
        model=model, effort=effort, thinking={"type": "adaptive"},
        system_prompt=SYSTEM,
        allowed_tools=TOOLS, permission_mode="dontAsk",
        disallowed_tools=["Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch", "Task", "Agent"],
        hooks={"PreToolUse": [HookMatcher(matcher=CHROME + "navigate", hooks=[guard])]},
        setting_sources=[],
        extra_args={"chrome": None, "no-session-persistence": None},
        env=_agent_env(),
        output_format={"type": "json_schema", "schema": WebBatch.model_json_schema()},
        max_turns=MAX_TURNS, max_budget_usd=BUDGET_USD,
        cwd=str(WORKDIR),
        stderr=lambda line: log.debug("agent: %s", line.rstrip()),
    )
    final = None
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, ResultMessage):
            final = message
    if final is None:
        raise RuntimeError("Claude Code 会话没有返回结果")
    info = {"cost_usd": float(final.total_cost_usd or 0), "turns": int(final.num_turns or 0),
            "seconds": round((final.duration_ms or 0) / 1000, 1), "subtype": final.subtype}
    if final.is_error or not final.structured_output:
        raise RuntimeError(f"Claude Code 会话出错（{final.subtype}）：{(final.result or '')[:200]}")
    return WebBatch.model_validate(final.structured_output), info


# ---------------------------------------------------------------- 状态（receipts.web）

def _save_web(receipt_id: int, web: dict[str, Any]) -> None:
    with db.connect() as conn:
        conn.execute("UPDATE receipts SET web = ? WHERE id = ?", (json.dumps(web, ensure_ascii=False), receipt_id))


_lock = threading.Lock()
_running: set[int] = set()


def start(receipt_id: int) -> str | None:
    """后台核对一张小票。返回不能核对的原因；开始了返回 None。"""
    rec = receipts.get(receipt_id)
    if rec is None or rec.undone_at:
        return "没有这张小票"
    reason = unavailable(rec.store)
    if reason:
        return reason
    with _lock:
        if _running:
            return "上一张小票还在核对"
        _running.add(receipt_id)
    store = find_store(rec.store)
    assert store is not None
    _save_web(receipt_id, {"status": "running", "store": store.label, "started_at": db.now_iso(),
                           "done": 0, "total": len(rec.item_ids)})
    if os.environ.get("FRIDGE_NO_BACKGROUND") == "1":  # 测试：同步跑
        _run(receipt_id, store)
    else:
        threading.Thread(target=_run, args=(receipt_id, store), name=f"receipt-web-{receipt_id}", daemon=True).start()
    return None


def mark_interrupted() -> None:
    """后端重启时还在跑的核对算失败（线程没了）。"""
    with db.connect() as conn:
        rows = conn.execute("SELECT id, web FROM receipts WHERE web LIKE '%\"status\": \"running\"%'").fetchall()
    for r in rows:
        web = json.loads(r["web"])
        web.update(status="error", error="后端重启了，核对没做完；可以再点一次“用 Chrome 核对网站”")
        _save_web(r["id"], web)


def _run(receipt_id: int, store: Store) -> None:
    started = time.monotonic()
    web: dict[str, Any] = {}
    model, effort = ai_models.choice("receipt_web")
    try:
        rec = receipts.get(receipt_id)
        assert rec is not None
        web = rec.web or {}
        bought = date.fromisoformat(rec.purchased_on) if rec.purchased_on else clock.today()
        indexed = list(enumerate(rec.reading.items))
        skipped = [s.model_dump() for s in rec.reading.skipped]
        checks: list[WebCheck] = []
        adds: list[WebAdd] = []
        cost, turns = 0.0, 0
        batches = [indexed[i:i + BATCH] for i in range(0, len(indexed), BATCH)] or [[]]
        for n, batch in enumerate(batches):
            prompt = _prompt(store, bought, batch, skipped if n == len(batches) - 1 else [])
            result, info = _arun(asyncio.wait_for(_run_batch(store, prompt, model, effort), BATCH_TIMEOUT_S))
            cost += info["cost_usd"]
            turns += info["turns"]
            if not result.browser_ok and not any(c.found for c in result.checks):
                raise RuntimeError(result.problem or "浏览器用不了")
            if result.problem:
                web.setdefault("problems", []).append(result.problem[:200])
            wanted = {i for i, _ in batch}
            checks += [c for c in result.checks if c.index in wanted]
            adds += result.add
            web.update(done=min(len(indexed), (n + 1) * BATCH), cost_usd=round(cost, 3), turns=turns)
            _save_web(receipt_id, web)
        changes, applied_at = apply(receipt_id, checks, adds)
        web.update(status="done", finished_at=db.now_iso(), applied_at=applied_at, seconds=round(time.monotonic() - started),
                   checks=[c.model_dump() for c in checks], added=[a.model_dump() for a in adds], changes=changes,
                   model=model, effort=effort)
        _save_web(receipt_id, web)
        found = sum(c.found for c in checks)
        db.log_event("receipt", None,
                     f"小票核对完 {store.label} 网站：找到 {found}/{len(checks)} 样，改了 {len(changes)} 处"
                     + (f"，补进 {len(adds)} 样" if adds else ""),
                     {"receipt": receipt_id, "cost_usd": round(cost, 3), "turns": turns,
                      "seconds": web["seconds"]})
    except Exception as exc:  # noqa: BLE001 - 结果写进状态给用户看
        log.warning("receipt web check failed: %s", exc, exc_info=not isinstance(exc, (RuntimeError, ValidationError)))
        msg = str(exc) if isinstance(exc, RuntimeError) else (
            "核对超时了" if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else f"核对失败：{exc}")
        if "not connected" in msg.lower() or "没连上" in msg:
            msg += "（要开着 Chrome，Claude 扩展登录和这台电脑 Claude Code 同一个账号）"
        web.update(status="error", error=msg[:300], finished_at=db.now_iso())
        _save_web(receipt_id, web)
    finally:
        with _lock:
            _running.discard(receipt_id)


# ---------------------------------------------------------------- 改库存

def _note(check: WebCheck | WebAdd) -> str | None:
    return (check.note or "").strip()[:60] or None


def apply(receipt_id: int, checks: list[WebCheck], adds: list[WebAdd]) -> tuple[list[str], str]:
    """按网站核对结果改库存：位置、到期日（购买日 + 天数）、名字、备注。用户在这之后自己改过的不动。
    该放没放的补进库存（算这张小票的，撤销时一起删）。返回 (改动描述, 这次改的时间戳)。"""
    stamp = db.now_iso()
    rec = receipts.get(receipt_id)
    if rec is None or rec.undone_at:
        return [], stamp
    bought = date.fromisoformat(rec.purchased_on) if rec.purchased_on else clock.today()
    since = max(rec.created_at, (rec.web or {}).get("applied_at") or "")
    changes: list[str] = []
    with db.connect() as conn:
        for c in checks:
            if not 0 <= c.index < len(rec.item_ids):
                continue
            row = conn.execute("SELECT * FROM items WHERE id = ? AND status = 'active'",
                               (rec.item_ids[c.index],)).fetchone()
            if row is None or (row["updated_at"] or "") > since:
                continue  # 吃完 / 删了，或者用户自己改过
            old = inventory.Item.from_row(row)
            name = (c.name or "").strip()[:40] or old.name
            expires = (bought + timedelta(days=max(0, min(c.shelf_days, 3650)))).isoformat()
            note = _note(c) or old.note
            parts = []
            if name != old.name:
                parts.append(f"改名 {name}")
            if c.location != old.location:
                parts.append(f"{old.location}→{c.location}")
            if expires != old.expires_on:
                parts.append(f"到期 {(old.expires_on or '?')[5:]}→{expires[5:]}")
            conn.execute("UPDATE items SET name = ?, location = ?, expires_on = ?, expiry_estimated = 1, note = ?, "
                         "updated_at = ? WHERE id = ?", (name, c.location, expires, note, stamp, old.id))
            if parts:
                changes.append(f"{old.name}：{'，'.join(parts)}")
    if adds:
        ops = [ItemOp(action="add", name=a.name, quantity=a.quantity if a.quantity and a.quantity > 0 else None,
                      unit=a.unit, location=a.location, expiry_estimated=True, note=_note(a),
                      expires_on=(bought + timedelta(days=max(0, min(a.shelf_days, 3650)))).isoformat())
               for a in adds]
        res = inventory.apply_ops(ops)
        new_items = [ReceiptItem(lines=[a.text], name=a.name, quantity=a.quantity, unit=a.unit, location=a.location,
                                 shelf_days=a.shelf_days, note=a.note) for a in adds]
        ids = [res.created[i] for i in range(len(adds)) if i in res.created]
        texts = {a.text for a in adds}
        reading = rec.reading.model_copy(update={
            "items": rec.reading.items + [it for i, it in enumerate(new_items) if i in res.created],
            "skipped": [s for s in rec.reading.skipped if s.text not in texts]})
        with db.connect() as conn:
            conn.execute("UPDATE receipts SET result = ?, item_ids = ? WHERE id = ?",
                         (reading.model_dump_json(), json.dumps(rec.item_ids + ids), receipt_id))
        changes += [f"补进 {a.name}（{a.location}）" for a in adds]
    return changes, stamp
