"""音频小工具：读设备录音（WAV）、音量估计。这个版本设备完全不出声，不生成任何音频。"""

from __future__ import annotations

import io
import struct
import wave

import numpy as np


class AudioError(Exception):
    pass


def read_wav(data: bytes) -> tuple[np.ndarray, int]:
    """返回 (int16 单声道样本, 采样率)。立体声取左声道。"""
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            if w.getsampwidth() != 2:
                raise AudioError("只支持 16 位 PCM WAV")
            rate = w.getframerate()
            channels = w.getnchannels()
            frames = w.readframes(w.getnframes())
    except (wave.Error, EOFError) as exc:
        raise AudioError(f"无效的 WAV：{exc}") from exc
    samples = np.frombuffer(frames, dtype="<i2")
    if channels > 1:
        samples = samples[::channels]
    return samples.copy(), rate


def build_wav(samples: np.ndarray, rate: int) -> bytes:
    pcm = np.asarray(samples, dtype="<i2").tobytes()
    header = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    header += b"data" + struct.pack("<I", len(pcm))
    return header + pcm


def rms_dbfs(samples: np.ndarray) -> float:
    if len(samples) == 0:
        return -120.0
    x = np.asarray(samples, dtype=np.float64) / 32768.0
    rms = float(np.sqrt(np.mean(x * x)))
    return 20 * np.log10(max(rms, 1e-6))


def duration_s(samples: np.ndarray, rate: int) -> float:
    return len(samples) / float(rate) if rate else 0.0
