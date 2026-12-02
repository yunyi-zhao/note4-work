"""语音流水线：设备录音（WAV）→ DeepSeek ASR → AI 理解 → 执行改动 → DeepSeek TTS。

任何一步失败都不抛给设备，而是变成一句可显示、尽量可朗读的错误回复，设备照常显示结果页。

设备接口用后台合成（background_tts=True）：AI 一出结果就把回复和音频地址回给设备，
设备先刷屏显示回复，同时后端合成语音；设备来取音频时还没合成完就等着。这样屏幕上的回复
比“合成完再一起返回”早 2–4 秒出现，声音也不会更晚（刷屏通常比合成快）。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

from . import assistant, audio, db, deepseek, research
from .render import VoiceView

log = logging.getLogger("fridge.voice")

MIN_SPEECH_S = 0.4
SILENCE_DBFS = -55.0
AUDIO_TTL_S = 600
AUDIO_WAIT_S = 25.0  # 设备取音频时最多等后台合成多久


@dataclass
class VoiceOutcome:
    transcript: str = ""
    reply: str = ""
    changes: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    error: bool = False
    audio_id: str | None = None
    audio_bytes: int = 0
    model: str = ""
    show: str | None = None  # 回复后最适合显示的页面
    timings_ms: dict[str, int] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)
    research_id: str | None = None  # 交给 Sonnet 联网查的任务（结果稍后送到设备）

    def view(self) -> VoiceView:
        return VoiceView(transcript=self.transcript, reply=self.reply,
                         changes=self.changes + [f"未执行：{s}" for s in self.skipped], error=self.error)


audio_cache = audio.PcmCache(AUDIO_TTL_S)
_last_views: dict[str, VoiceView] = {}
_views_lock = threading.Lock()


def last_view(device_id: str) -> VoiceView | None:
    with _views_lock:
        return _last_views.get(device_id)


def remember_view(device_id: str, view: VoiceView) -> None:
    with _views_lock:
        _last_views[device_id] = view


def _synthesize(text: str, device_rate: int, timings: dict[str, int]) -> bytes | None:
    """给回复配音，返回设备采样率的 s16le PCM；失败只记日志（屏幕上仍有文字）。"""
    t0 = time.monotonic()
    try:
        pcm24 = deepseek.synthesize(text)
    except deepseek.SpeechError as exc:
        log.warning("TTS failed: %s", exc)
        return None
    finally:
        timings["tts"] = int((time.monotonic() - t0) * 1000)
    return audio.device_pcm(pcm24, deepseek.TTS_RATE, device_rate)


def _speak(outcome: VoiceOutcome, device_rate: int) -> None:
    if not outcome.reply:
        return
    data = _synthesize(outcome.reply, device_rate, outcome.timings_ms)
    if data is not None:
        outcome.audio_id = audio_cache.put(data)
        outcome.audio_bytes = len(data)


def run_text(transcript: str, outcome: VoiceOutcome | None = None, device_id: str | None = None,
             allow_claude: bool = False) -> VoiceOutcome:
    """文字指令 → AI 助手 → 执行改动。网页上的“文字指令”也走这里（device_id=None：联网结果不送设备）。

    AI 判断要联网时（res.escalate）在后台开一个 Sonnet 查询，outcome.research_id 是它的 id。
    allow_claude：能不能开 Claude Code 会话（见 assistant.run）。
    """
    outcome = outcome or VoiceOutcome()
    outcome.transcript = transcript
    t0 = time.monotonic()
    try:
        res = assistant.run(transcript, allow_claude)
    finally:
        outcome.timings_ms["ai"] = int((time.monotonic() - t0) * 1000)
    outcome.reply, outcome.error = res.reply, res.error
    outcome.changes, outcome.skipped = res.changes, res.skipped
    outcome.model, outcome.show, outcome.usage = res.model, res.show, res.usage
    if res.escalate and not res.error:
        why_not = research.available()
        if why_not:
            outcome.reply = why_not
        else:
            outcome.research_id = research.start(transcript, res.escalate, device_id)
    return outcome


def handle_voice(wav: bytes, device_id: str, device_rate: int = 16_000, speak: bool = True,
                 background_tts: bool = False, device_ms: dict[str, int] | None = None) -> VoiceOutcome:
    """background_tts=True：不等合成就返回，outcome.audio_id 指向合成中的占位（见模块说明）。
    device_ms：设备上报的耗时（dev_beep / dev_wait），一起记进日志。"""
    outcome = VoiceOutcome()
    outcome.timings_ms.update(device_ms or {})

    def finish() -> VoiceOutcome:
        return _finish(outcome, device_id, device_rate, speak, background_tts)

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

    run_text(transcript, outcome, device_id, allow_claude=True)  # 能带设备令牌说话的，就是你自己的设备
    return finish()


def _finish(outcome: VoiceOutcome, device_id: str, device_rate: int, speak: bool,
            background_tts: bool = False) -> VoiceOutcome:
    remember_view(device_id, outcome.view())
    if speak and outcome.reply and background_tts and deepseek.has_key():
        key = audio_cache.reserve()
        outcome.audio_id = key
        timings = dict(outcome.timings_ms)  # 后台线程只改这份副本，返回给设备的那份不变

        def job() -> None:
            data = None
            try:
                data = _synthesize(outcome.reply, device_rate, timings)
            finally:
                audio_cache.fill(key, data)
                _log(outcome, device_id, timings)

        threading.Thread(target=job, name="tts", daemon=True).start()
        return outcome
    if speak:
        _speak(outcome, device_rate)
    _log(outcome, device_id, outcome.timings_ms)
    return outcome


def _log(outcome: VoiceOutcome, device_id: str, timings: dict[str, int]) -> None:
    db.log_event("voice", outcome.transcript or None, outcome.reply,
                 {"changes": outcome.changes, "skipped": outcome.skipped, "error": outcome.error,
                  "model": outcome.model, "timings_ms": timings, "usage": outcome.usage, "device": device_id,
                  "research": outcome.research_id})
    log.info("voice %s: %r -> %r %s %s", device_id, outcome.transcript, outcome.reply, timings, outcome.usage)
