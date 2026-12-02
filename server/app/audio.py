"""音频小工具：WAV 读写、重采样（numpy 加窗 sinc 低通 + 多相抽取）、音量估计、设备朗读缓存。"""

from __future__ import annotations

import io
import secrets
import struct
import threading
import time
import wave
from math import gcd

import numpy as np


class AudioError(Exception):
    pass


def device_pcm(pcm: np.ndarray, src_rate: int, dst_rate: int) -> bytes:
    """合成出来的语音 → 设备播放用的 s16le 裸 PCM（重采样，前面垫 50 ms 静音：功放刚打开时会吞掉开头）。"""
    out = resample(pcm, src_rate, dst_rate)
    lead = np.zeros(int(dst_rate * 0.05), dtype=np.int16)
    return np.concatenate([lead, out]).astype("<i2").tobytes()


def chime(rate: int) -> bytes:
    """“叮咚”两声（E6 → C6），带淡入淡出，s16le。"""
    parts = []
    for freq, dur in ((1318.5, 0.16), (1046.5, 0.26)):
        t = np.arange(int(rate * dur)) / rate
        env = np.minimum(1.0, t / 0.01) * np.exp(-t * 6.0)
        parts.append(np.sin(2 * np.pi * freq * t) * env * 0.45 * 32767)
        parts.append(np.zeros(int(rate * 0.03)))
    parts.append(np.zeros(int(rate * 0.12)))
    return np.concatenate(parts).astype("<i2").tobytes()


class _Slot:
    def __init__(self) -> None:
        self.created = time.monotonic()
        self.ready = threading.Event()
        self.data: bytes | None = None


class PcmCache:
    """朗读音频短暂留在内存里等设备来取。可以先占位（后台还在合成），合成完再填；取的时候可以等。"""

    def __init__(self, ttl_s: float = 600.0) -> None:
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._items: dict[str, _Slot] = {}

    def reserve(self) -> str:
        key = secrets.token_hex(8)
        now = time.monotonic()
        with self._lock:
            self._items = {k: v for k, v in self._items.items() if now - v.created < self.ttl_s}
            self._items[key] = _Slot()
        return key

    def fill(self, key: str, pcm: bytes | None) -> None:
        """pcm=None 表示合成失败。"""
        with self._lock:
            slot = self._items.get(key)
        if slot is not None:
            slot.data = pcm
            slot.ready.set()

    def put(self, pcm: bytes) -> str:
        key = self.reserve()
        self.fill(key, pcm)
        return key

    def get(self, key: str, wait_s: float = 0.0) -> bytes | None:
        with self._lock:
            slot = self._items.get(key)
        if slot is None or not slot.ready.wait(wait_s):
            return None
        return slot.data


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


def resample(samples: np.ndarray, src: int, dst: int) -> np.ndarray:
    """有理数倍率重采样。24 kHz → 16 kHz 即上采样 2、下采样 3。"""
    if src == dst or len(samples) == 0:
        return np.asarray(samples, dtype=np.int16)
    g = gcd(src, dst)
    up, down = dst // g, src // g
    x = np.asarray(samples, dtype=np.float64)
    # 截止频率取两侧奈奎斯特的较小者（以上采样后的速率归一化）
    cutoff = 0.5 / max(up, down)
    half = 16 * max(up, down)
    n = np.arange(-half, half + 1)
    h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.kaiser(len(n), 8.0)
    h *= up / h.sum()
    stuffed = np.zeros(len(x) * up)
    stuffed[::up] = x
    y = np.convolve(stuffed, h, mode="same")[::down]
    return np.clip(np.round(y), -32768, 32767).astype(np.int16)


def rms_dbfs(samples: np.ndarray) -> float:
    if len(samples) == 0:
        return -120.0
    x = np.asarray(samples, dtype=np.float64) / 32768.0
    rms = float(np.sqrt(np.mean(x * x)))
    return 20 * np.log10(max(rms, 1e-6))


def duration_s(samples: np.ndarray, rate: int) -> float:
    return len(samples) / float(rate) if rate else 0.0


def beep(rate: int, freq: float = 880.0, ms: int = 120, volume: float = 0.3) -> np.ndarray:
    t = np.arange(int(rate * ms / 1000)) / rate
    env = np.minimum(1.0, np.minimum(t, t[-1] - t) / 0.01)
    return (np.sin(2 * np.pi * freq * t) * env * volume * 32767).astype(np.int16)
