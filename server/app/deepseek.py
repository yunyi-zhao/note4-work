"""DeepSeek 语音接口：ASR（POST /v1/tools/asr，multipart file）和 TTS（POST /v1/tools/tts，流式音频）。

ASR：16 位 PCM WAV 或 Ogg Opus，≤ 8 MiB、≤ 120 秒，返回 {"request_id", "text", "duration_ms"}。
TTS：JSON {text, voice_id, format}；format=pcm 时是 24 kHz 16 位单声道裸 PCM，边合成边返回，
     合成中途失败会截断响应，所以读完后要检查是否异常结束。音色只有 stella（女声，默认）和 tide（男声），
     没有模型 / 语速参数，语言按文字自动判断；text ≤ 1 万计费字符（汉字算 2 个）、请求体 ≤ 64 KiB。
     （按 DeepSeek 文档 2026-12-14 核对：V4.1-Flash-1214 那次更新没动语音接口和音色。）
"""

from __future__ import annotations

import logging
import os
import time

import httpx
import numpy as np

from . import db

log = logging.getLogger("fridge.deepseek")

BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
TTS_RATE = 24_000
_RETRYABLE = {408, 429, 500, 502, 503, 504}
_VOICES = ("stella", "tide")


class SpeechError(Exception):
    """可以直接展示给用户的语音错误。"""


# 识别和合成共用一个连接池：同一句话的识别、合成，以及隔几十秒的下一句，都不用重新 TLS 握手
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
    return f"DeepSeek 语音服务出错（{status}）。"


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


def synthesize(text: str, voice: str | None = None, timeout_s: float = 60.0) -> np.ndarray:
    """文字 → 24 kHz int16 单声道样本。失败抛 SpeechError。"""
    key = _key()
    voice = voice if voice in _VOICES else (db.get_setting("tts_voice") or "stella")
    payload = {"text": text, "voice_id": voice, "format": "pcm", "filter_markdown": True}
    last: Exception | None = None
    for delay in (0.0, 1.0):
        if delay:
            time.sleep(delay)
        try:
            with _http.stream("POST", f"{BASE_URL}/v1/tools/tts", json=payload,
                              headers={"Authorization": f"Bearer {key}"}, timeout=timeout_s) as resp:
                if resp.status_code != 200:
                    body = resp.read().decode("utf-8", "replace")[:300]
                    last = SpeechError(_describe(resp.status_code, body))
                    if resp.status_code in _RETRYABLE:
                        continue
                    break
                chunks = [c for c in resp.iter_bytes()]
        except (httpx.HTTPError, httpx.StreamError) as exc:
            # 合成中途失败时连接会被截断，按失败处理
            last = SpeechError(f"语音合成中断：{exc.__class__.__name__}")
            continue
        pcm = b"".join(chunks)
        if len(pcm) % 2:
            pcm = pcm[:-1]
        if not pcm:
            last = SpeechError("语音合成返回了空音频。")
            continue
        return np.frombuffer(pcm, dtype="<i2").copy()
    assert last is not None
    raise last
