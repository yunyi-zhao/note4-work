"""小票 → 冰箱库存。

用户在网页或小程序里上传超市小票的照片（长小票可以分几张拍，相邻的有重叠），Claude Sonnet 5.5
（自适应思考，effort high）读出每一行：抵掉收银员取消的、合并重复买的、跳过折扣行，挑出该进库存的东西，
估一个保质期，直接加进库存（到期日标“估算”）；不放的（酒、宠物食品、常温久放的）列出来写明原因。

不管语音那边设置的是哪家 AI，小票都用 Claude Sonnet 5.5（要 Anthropic key）：要看图，还要想清楚取消、
重复和照片重叠，快模型容易算错。一张小票通常要一两分钟。

每张小票记一条（receipts 表）：网页冰箱页能看到放了什么、跳过了什么，也能整张撤销（删掉它加进来的、还在库存里的）。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal

import anthropic
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, Field, ValidationError

from . import clock, db, inventory, llm
from .inventory import ItemOp

log = logging.getLogger("fridge.receipts")

MODEL = "claude-sonnet-5-5"
EFFORT = "high"
MAX_TOKENS = 32_000
TIMEOUT_S = 600.0
MAX_PHOTOS = 8
MAX_PHOTO_BYTES = 30 * 1024 * 1024
# Sonnet 5.5 看图的上限：长边 2576 像素、每张 4784 个图像 token（每 28×28 像素一个）；超了 API 会自己缩，
# 这里先缩好再发，省上传。
MAX_EDGE = 2576
MAX_VISUAL_TOKENS = 4784
OLDEST_RECEIPT_DAYS = 60  # 小票上的日期比这还早（多半看错了）就按今天算


class ReceiptError(Exception):
    """可以直接展示给用户的错误。"""


# ---------------------------------------------------------------- Claude 读出来的结构

class ReceiptItem(BaseModel):
    lines: list[str] = Field(description="这一样东西对应的小票原文，照抄；合并了几行就写几行")
    name: str = Field(description="简短的中文名，一看就知道是什么，例如“散养鸡蛋”“鸭胸”“小柑橘”；不带品牌和规格")
    quantity: float | None = Field(description="买了多少（几件合并后的总数）；说不清就 null")
    unit: str | None = Field(description="单位，按日常说法：个、盒、袋、瓶、根、棵、把、kg 等")
    location: Literal["冷藏", "冷冻", "其他"] = Field(
        description="买回家放哪：店里冷柜卖的 → 冷藏，冷冻柜卖的 → 冷冻，常温放的新鲜食物 → 其他")
    shelf_days: int = Field(description="从购买那天算，放在 location 里大约还能放几天")
    note: str | None = Field(description="很短的备注：规格或存放提示，例如“250g×2”“开封后 3 天内吃完”；没有就 null")


class SkippedLine(BaseModel):
    text: str = Field(description="小票原文，照抄")
    reason: str = Field(description="为什么不放进库存，几个字，例如“酒”“猫粮”“常温干货”“已取消”")


class ReceiptReading(BaseModel):
    store: str | None = Field(description="超市名，看不出就 null")
    purchased_on: str | None = Field(description="小票上的购买日期 YYYY-MM-DD；照片里没有就 null")
    items: list[ReceiptItem] = Field(description="放进库存的东西")
    skipped: list[SkippedLine] = Field(description="小票上的其他商品行（不包括折扣、合计、支付这些非商品行）")
    unclear: list[str] = Field(description="看不清或拿不准的地方，每条一句话；没有就空列表")


SYSTEM = """你帮用户把超市小票整理进家里的冰箱库存。用户上传了同一张小票的一张或几张照片。

读小票：
- 几张照片通常是一张长小票从上到下分段拍的，相邻照片有重叠。按行的内容和顺序把它们对齐，重叠部分只算一次。真的买了两件的商品会在小票上出现两行（相邻或不相邻都有可能），别把重叠误当成多买，也别把多买误当成重叠。
- ITEM CANCELLED（或“取消”）后面跟着的负价行是收银员撤掉的商品，抵掉前面同名的一件。
- 折扣和会员价（如 Nectar Price Saving）、合计、支付、找零、积分这些不是商品，不用管。
- 小票上的名字多是缩写，先还原成真实商品再判断，例如 TTD = Sainsbury's Taste the Difference，JS = Sainsbury's，SO = Sainsbury's SO Organic，F/RANGE = 散养，CLEM = 小柑橘。还原不了或拿不准的写进 unclear。

哪些放进库存（items）：
- 买回家要放冷藏或冷冻的食物和饮料。location 按它在店里的状态：冷柜里卖的放冷藏，冷冻柜里卖的放冷冻。不要替用户决定把冷藏的拿去冷冻；吃不完可以冻的，在 note 里提一句。
- 常温放、但几天到几周就会坏、需要盯着吃的新鲜食物（香蕉、面包、糕点、常温的新鲜蔬果等），location 写“其他”。
- 用户消息里会列出家里已有的东西各放在哪（用户自己放的）。同类东西照用户的习惯放（比如用户把鸡蛋、橘子放冷藏，那鸡蛋、柑橘类就放冷藏），保质期按放的地方估。
- 同一种商品买了几件合成一条，quantity 写总数。

哪些不放（skipped，写明原因）：酒、宠物食品、日用品，以及常温能放一两个月以上的东西（罐头、干货、真空包装的常温零食、没开封的常温饮料等）。

保质期 shelf_days：从购买那天算，放在 location 里还能放几天。包装食品按这家超市同类商品买回来时包装上通常印的 use by / best before 估；散装蔬果按放在那里实际能放多久估。拿不准时往短里估。"""


@dataclass
class Receipt:
    id: int
    created_at: str
    store: str | None
    purchased_on: str | None
    photos: int
    model: str
    reading: ReceiptReading
    item_ids: list[int]
    detail: dict[str, Any]
    undone_at: str | None
    web: dict[str, Any]  # 核对超市网站的状态和结果（receipt_web.py），没核对过是 {}

    @classmethod
    def from_row(cls, row: Any) -> "Receipt":
        return cls(id=row["id"], created_at=row["created_at"], store=row["store"], purchased_on=row["purchased_on"],
                   photos=row["photos"], model=row["model"] or "",
                   reading=ReceiptReading.model_validate_json(row["result"]),
                   item_ids=json.loads(row["item_ids"]), detail=json.loads(row["detail"] or "{}"),
                   undone_at=row["undone_at"], web=json.loads(row["web"] or "{}"))

    def message(self) -> str:
        n, m = len(self.reading.items), len(self.reading.skipped)
        text = f"小票读好了：放进库存 {n} 样" + (f"，另外 {m} 行没放（原因见冰箱页）" if m else "")
        if self.reading.unclear:
            text += f"，有 {len(self.reading.unclear)} 处拿不准"
        status = self.web.get("status")
        if status == "running":
            text += (f"。正在用 Chrome 到 {self.web.get('store')} 网站核对存放方式和保质期"
                     "（几分钟到十几分钟），核对完库存会自己更新")
        elif status == "off":
            text += f"（没核对超市网站：{self.web.get('reason')}）"
        return text

    def to_dict(self) -> dict[str, Any]:
        live = {it.id: it for it in inventory.list_items()}
        checks = {c.get("index"): c for c in self.web.get("checks") or []}
        added_by_web = {a.get("text"): a for a in self.web.get("added") or []}
        added = []
        for i, (item_id, it) in enumerate(zip(self.item_ids, self.reading.items)):
            cur = live.get(item_id)
            site = checks.get(i) or added_by_web.get(it.lines[0] if it.lines else None) or {}
            added.append({"id": item_id, "name": cur.name if cur else it.name, "lines": it.lines,
                          "location": cur.location if cur else it.location,
                          "qty_text": cur.qty_text() if cur else _qty_text(it.quantity, it.unit),
                          "expires_on": cur.expires_on if cur else None, "note": cur.note if cur else it.note,
                          "in_stock": cur is not None,
                          "site": {"url": site.get("url"), "storage": site.get("storage"), "life": site.get("life"),
                                   "product": site.get("product"), "found": site.get("found", bool(site.get("url"))),
                                   "by_web": it.lines[0] in added_by_web if it.lines else False} if site else None})
        return {"id": self.id, "created_at": self.created_at, "store": self.store,
                "purchased_on": self.purchased_on, "photos": self.photos, "model": self.model,
                "added": added, "skipped": [s.model_dump() for s in self.reading.skipped],
                "unclear": list(self.reading.unclear), "undone": self.undone_at is not None,
                "web": {k: v for k, v in self.web.items() if k not in ("checks", "added")},
                "message": self.message()}


def _qty_text(quantity: float | None, unit: str | None) -> str:
    if quantity is None:
        return ""
    return f"{quantity:g}{unit or ''}"


# ---------------------------------------------------------------- 照片

def prepare_photo(data: bytes) -> bytes:
    """转正（手机照片的 EXIF 方向）、缩到 Sonnet 看图的上限以内，存成 JPEG。打不开抛 ReceiptError。"""
    if len(data) > MAX_PHOTO_BYTES:
        raise ReceiptError("有一张照片太大了（超过 30MB）")
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
        img.load()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ReceiptError("有一张照片打不开（支持 JPG / PNG / WebP 这些常见格式）") from exc
    img = img.convert("RGB")
    w, h = img.size
    scale = min(1.0, MAX_EDGE / max(w, h), math.sqrt(MAX_VISUAL_TOKENS * 28 * 28 / (w * h)))
    while scale < 1.0 and math.ceil(w * scale / 28) * math.ceil(h * scale / 28) > MAX_VISUAL_TOKENS:
        scale *= 0.98
    if scale < 1.0:
        img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=90)
    return out.getvalue()


# ---------------------------------------------------------------- 识别

def _habits(limit: int = 40) -> str:
    """库存里用户自己放的东西（不算小票加进来的）各放在哪，例如“鸡蛋（冷藏）、五花肉（冷冻）”：让 Claude 照用户的习惯放。"""
    with db.connect() as conn:
        from_receipts = {i for r in conn.execute("SELECT item_ids FROM receipts").fetchall()
                         for i in json.loads(r["item_ids"])}
    seen: dict[str, str] = {}
    for it in inventory.list_items():
        if it.id not in from_receipts and it.name not in seen:
            seen[it.name] = it.location
    return "、".join(f"{name}（{loc}）" for name, loc in list(seen.items())[:limit])


def read(photos: list[bytes]) -> tuple[ReceiptReading, dict[str, Any]]:
    """把照片交给 Claude Sonnet 读，返回 (结果, 用量信息)。失败抛 ReceiptError / llm.LLMError。"""
    key = db.get_setting("anthropic_api_key").strip()
    if not key:
        raise ReceiptError("读小票要用 Claude Sonnet：请先在“设置 → AI”里填 Anthropic API key（语音可以继续用 DeepSeek）。")
    images = [prepare_photo(p) for p in photos]
    today = clock.today()
    content: list[dict[str, Any]] = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                     "data": base64.standard_b64encode(img).decode("ascii")}}
        for img in images
    ]
    habits = _habits()
    content.append({"type": "text", "text": (
        f"今天是 {today.isoformat()}（{clock.weekday_cn(today)}）。上面是同一张小票的 {len(images)} 张照片"
        + ("，按顺序从上往下。" if len(images) > 1 else "。")
        + (f"\n家里已有的东西放在哪（用户自己放的）：{habits}。" if habits else "")
        + "\n请整理进库存。")})
    client = llm._client(key, None).with_options(timeout=anthropic.Timeout(TIMEOUT_S, connect=10.0), max_retries=1)
    started = time.monotonic()
    for attempt in range(2):
        try:
            message = client.beta.messages.parse(
                model=MODEL, max_tokens=MAX_TOKENS, system=SYSTEM,
                messages=[{"role": "user", "content": content}],
                output_format=ReceiptReading,
                thinking={"type": "adaptive"}, output_config={"effort": EFFORT},
                **llm._fallback_kwargs(MODEL),
            )
        except (ValidationError, ValueError) as exc:
            log.warning("receipt output invalid (attempt %d): %s", attempt + 1, exc)
            continue
        except Exception as exc:  # noqa: BLE001 - 统一映射成可展示的错误
            log.warning("receipt call failed: %s", exc)
            raise llm._map_error(exc, "claude", MODEL) from exc
        if message.stop_reason == "refusal":
            raise ReceiptError("Claude 拒绝处理这几张照片，换一张清楚点的小票照片试试。")
        if message.stop_reason == "max_tokens":
            log.warning("receipt output truncated (attempt %d)", attempt + 1)
            continue
        parsed = getattr(message, "parsed_output", None)
        if parsed is None:  # 发生服务端 fallback 时答案在最后一个文本块里
            parsed = next((b.parsed_output for b in reversed(message.content)
                           if b.type == "text" and getattr(b, "parsed_output", None) is not None), None)
        if parsed is None:
            log.warning("receipt: no structured output (attempt %d)", attempt + 1)
            continue
        reading = parsed if isinstance(parsed, ReceiptReading) else ReceiptReading.model_validate(parsed)
        u = getattr(message, "usage", None)
        usage = {"in": int(getattr(u, "input_tokens", 0) or 0), "out": int(getattr(u, "output_tokens", 0) or 0)}
        return reading, {"model": getattr(message, "model", "") or MODEL, "usage": usage, "effort": EFFORT,
                         "seconds": round(time.monotonic() - started, 1)}
    raise ReceiptError("Claude 返回的结果不完整，请再传一次。")


# ---------------------------------------------------------------- 入库

def _purchase_date(reading: ReceiptReading) -> date:
    today = clock.today()
    try:
        d = date.fromisoformat((reading.purchased_on or "").strip()[:10])
    except ValueError:
        return today
    return d if today - timedelta(days=OLDEST_RECEIPT_DAYS) <= d <= today else today


def ops_for(reading: ReceiptReading) -> list[ItemOp]:
    bought = _purchase_date(reading)
    ops = []
    for it in reading.items:
        days = max(0, min(int(it.shelf_days), 3650))
        qty = it.quantity if it.quantity is None or it.quantity > 0 else None
        ops.append(ItemOp(action="add", name=it.name, quantity=qty, unit=it.unit, location=it.location,
                          expires_on=(bought + timedelta(days=days)).isoformat(), expiry_estimated=True,
                          note=(it.note or "").strip()[:60] or None))
    return ops


def save(reading: ReceiptReading, photos: int, info: dict[str, Any]) -> Receipt:
    """把读出来的东西加进库存，记一条小票。"""
    result = inventory.apply_ops(ops_for(reading))
    ids = [result.created[i] for i in range(len(reading.items)) if i in result.created]
    if len(ids) != len(reading.items):  # 名字是空的那条没加进去：只保留加进去的，好和 id 一一对应
        reading = reading.model_copy(update={"items": [it for i, it in enumerate(reading.items) if i in result.created]})
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO receipts(created_at, store, purchased_on, photos, model, result, item_ids, detail) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (db.now_iso(), (reading.store or "").strip()[:40] or None, _purchase_date(reading).isoformat(), photos,
             info.get("model"), reading.model_dump_json(), json.dumps(ids), json.dumps(info, ensure_ascii=False)))
        receipt_id = int(cur.lastrowid)
    rec = get(receipt_id)
    assert rec is not None
    names = "、".join(it.name for it in reading.items[:10]) + ("等" if len(reading.items) > 10 else "")
    db.log_event("receipt", None, f"小票：放进 {len(ids)} 样（{names or '无'}），{len(reading.skipped)} 行没放",
                 {"receipt": receipt_id, **info})
    return rec


_busy = threading.Lock()


def process(photos: list[bytes]) -> Receipt:
    """读一张小票并入库。同一时间只处理一张（防止连点两次加两遍）。"""
    photos = [p for p in photos if p]
    if not photos:
        raise ReceiptError("没收到照片。")
    if len(photos) > MAX_PHOTOS:
        raise ReceiptError(f"一次最多 {MAX_PHOTOS} 张照片。")
    if not _busy.acquire(blocking=False):
        raise ReceiptError("上一张小票还在读，等它好了再传。")
    try:
        reading, info = read(photos)
        rec = save(reading, len(photos), info)
    finally:
        _busy.release()
    from . import receipt_web  # 这里才导入：receipt_web 也导入本模块
    reason = receipt_web.start(rec.id)
    if reason:
        with db.connect() as conn:
            conn.execute("UPDATE receipts SET web = ? WHERE id = ?",
                         (json.dumps({"status": "off", "reason": reason}, ensure_ascii=False), rec.id))
    return get(rec.id) or rec


# ---------------------------------------------------------------- 查看 / 撤销

def get(receipt_id: int) -> Receipt | None:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
    return Receipt.from_row(row) if row else None


def latest(days: int = 7) -> Receipt | None:
    """最近一张没撤销的小票（days 天以内），冰箱页上显示。"""
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM receipts WHERE undone_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return None
    rec = Receipt.from_row(row)
    try:
        made = date.fromisoformat(rec.created_at[:10])
    except ValueError:
        return rec
    return rec if (clock.today() - made).days <= days else None


def undo(receipt_id: int) -> int:
    """撤销一张小票：删掉它加进来、现在还在库存里的东西。返回删了几样；没有这张或已撤销返回 -1。"""
    rec = get(receipt_id)
    if rec is None or rec.undone_at:
        return -1
    stamp = db.now_iso()
    with db.connect() as conn:
        n = 0
        for item_id in rec.item_ids:
            n += conn.execute("UPDATE items SET status = 'deleted', updated_at = ? WHERE id = ? AND status = 'active'",
                              (stamp, item_id)).rowcount
        conn.execute("UPDATE receipts SET undone_at = ? WHERE id = ?", (stamp, receipt_id))
    db.log_event("receipt", None, f"撤销小票：删掉它加进来的 {n} 样", {"receipt": receipt_id, "undo": True})
    return n
