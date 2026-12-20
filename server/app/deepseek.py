"""DeepSeek 语音识别：ASR（POST /v1/tools/asr，multipart file）。

16 位 PCM WAV 或 Ogg Opus，≤ 8 MiB、≤ 120 秒，返回 {"request_id", "text", "duration_ms"}。
这个版本只要语音输入，不朗读，所以没有 TTS。
"""

from __future__ import annotations

import logging
import os
import time

import httpx

from . import db

log = logging.getLogger("fridge.deepseek")

BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
_RETRYABLE = {408, 429, 500, 502, 503, 504}


class SpeechError(Exception):
    """可以直接展示给用户的语音错误。"""


# 共用一个连接池：隔几十秒的下一句不用重新 TLS 握手
_http = httpx.Client(limits=httpx.Limits(max_connections=10, max_keepalive_connections=4, keepalive_expiry=120.0))


def has_key() -> bool:
    return bool(db.get_setting("deepseek_api_key").strip())


def _key() -> str:
    key = db.get_setting("deepseek_api_key").strip()
    if not key:
        raise SpeechError("还没有填写 DeepSeek API key，请在网页设置里填写。")
    return key


def _describe(status: int, body: str) -> str:
    if status == 401:
        return "DeepSeek API key 无效，请在设置里检查。"
    if status == 402:
        return "DeepSeek 账户余额不足。"
    if status == 413:
        return "录音太长了，请说短一点。"
    if status == 400 and "Risk" in body:
        return "这句话没有通过内容审核。"
    if status == 429:
        return "DeepSeek 请求太多，请稍后再试。"
    return f"DeepSeek 语音识别出错（{status}）。"


def transcribe(wav: bytes, timeout_s: float = 60.0) -> str:
    """WAV → 文字。失败抛 SpeechError。"""
    key = _key()
    delays = [0.0, 1.0, 2.0]
    last: Exception | None = None
    for delay in delays:
        if delay:
            time.sleep(delay)
        try:
            resp = _http.post(
                f"{BASE_URL}/v1/tools/asr",
                headers={"Authorization": f"Bearer {key}"},
                files={"file": ("speech.wav", wav, "audio/wav")},
                timeout=timeout_s,
            )
        except httpx.HTTPError as exc:
            last = SpeechError(f"连不上 DeepSeek：{exc.__class__.__name__}")
            continue
        if resp.status_code == 200:
            return str(resp.json().get("text") or "").strip()
        last = SpeechError(_describe(resp.status_code, resp.text[:300]))
        if resp.status_code not in _RETRYABLE:
            break
    assert last is not None
    raise last
