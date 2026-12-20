"""语音流水线：设备录音（WAV）→ DeepSeek ASR → AI 理解 → 执行改动 → 回复显示在墨水屏上。

这个版本只要语音输入，不朗读：回复只上屏，不合成语音。
任何一步失败都不抛给设备，而是变成一句可显示的错误回复，设备照常显示结果页。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

from . import assistant, audio, db, deepseek
from .render import VoiceView

log = logging.getLogger("fridge.voice")

MIN_SPEECH_S = 0.4
SILENCE_DBFS = -55.0


@dataclass
class VoiceOutcome:
    transcript: str = ""
    reply: str = ""
    changes: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    error: bool = False
    model: str = ""
    show: str | None = None  # 回复后最适合显示的页面
    timings_ms: dict[str, int] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)

    def view(self) -> VoiceView:
        return VoiceView(transcript=self.transcript, reply=self.reply,
                         changes=self.changes + [f"未执行：{s}" for s in self.skipped], error=self.error)


_last_views: dict[str, VoiceView] = {}
_views_lock = threading.Lock()


def last_view(device_id: str) -> VoiceView | None:
    with _views_lock:
        return _last_views.get(device_id)


def remember_view(device_id: str, view: VoiceView) -> None:
    with _views_lock:
        _last_views[device_id] = view


def run_text(transcript: str, outcome: VoiceOutcome | None = None) -> VoiceOutcome:
    """文字指令 → AI 助手 → 执行改动。网页上的“文字指令”也走这里。"""
    outcome = outcome or VoiceOutcome()
    outcome.transcript = transcript
    t0 = time.monotonic()
    try:
        res = assistant.run(transcript)
    finally:
        outcome.timings_ms["ai"] = int((time.monotonic() - t0) * 1000)
    outcome.reply, outcome.error = res.reply, res.error
    outcome.changes, outcome.skipped = res.changes, res.skipped
    outcome.model, outcome.show, outcome.usage = res.model, res.show, res.usage
    return outcome


def handle_voice(wav: bytes, device_id: str, device_ms: dict[str, int] | None = None) -> VoiceOutcome:
    """device_ms：设备上报的耗时（dev_beep / dev_wait），一起记进日志。"""
    outcome = VoiceOutcome()
    outcome.timings_ms.update(device_ms or {})

    def finish() -> VoiceOutcome:
        remember_view(device_id, outcome.view())
        _log(outcome, device_id)
        return outcome

    try:
        samples, rate = audio.read_wav(wav)
    except audio.AudioError as exc:
        outcome.reply, outcome.error = f"录音格式不对：{exc}", True
        return finish()

    if audio.duration_s(samples, rate) < MIN_SPEECH_S or audio.rms_dbfs(samples) < SILENCE_DBFS:
        outcome.reply, outcome.error = "没有听到声音，请按住圆键再说一次。", True
        return finish()

    t0 = time.monotonic()
    try:
        transcript = deepseek.transcribe(wav)
    except deepseek.SpeechError as exc:
        outcome.reply, outcome.error = str(exc), True
        return finish()
    finally:
        outcome.timings_ms["asr"] = int((time.monotonic() - t0) * 1000)

    if not transcript:
        outcome.reply, outcome.error = "没听清，请靠近一点再说一次。", True
        return finish()

    run_text(transcript, outcome)
    return finish()


def _log(outcome: VoiceOutcome, device_id: str) -> None:
    db.log_event("voice", outcome.transcript or None, outcome.reply,
                 {"changes": outcome.changes, "skipped": outcome.skipped, "error": outcome.error,
                  "model": outcome.model, "timings_ms": outcome.timings_ms, "usage": outcome.usage,
                  "device": device_id})
    log.info("voice %s: %r -> %r %s %s", device_id, outcome.transcript, outcome.reply, outcome.timings_ms,
             outcome.usage)
