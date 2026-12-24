"""Эффект «радио»: полоса 300–3400 Гц, лёгкая компрессия/перегруз, шум и щелчки.

Для AI-пилотов те же фильтры принимают скорость речи, лёгкий питч и свою
полосу/шум, чтобы даже один спикер Silero звучал по-разному у соседних бортов.
Диспетчер по-прежнему вызывает ``radio_effect(audio, sr, noise)`` без этих полей.
"""
from __future__ import annotations

import numpy as np

# Границы «телефонной» полосы УКВ. Вариации борта чуть двигают края, не ломая узнаваемость.
DEFAULT_BAND_LOW = 300.0
DEFAULT_BAND_HIGH = 3400.0
_MIN_RATE = 0.75
_MAX_RATE = 1.30
_MAX_PITCH_ST = 3.0


def _as_mono(audio: np.ndarray) -> np.ndarray:
    return np.asarray(audio, dtype=np.float32).flatten()


def _resample(x: np.ndarray, new_len: int) -> np.ndarray:
    """Линейная передискретизация без scipy: в тестах и на слабой машине её может не быть."""
    n = int(x.size)
    target = max(1, int(new_len))
    if n == 0:
        return x
    if n == target:
        return x.astype(np.float32, copy=False)
    src = np.linspace(0.0, 1.0, n, endpoint=False)
    dst = np.linspace(0.0, 1.0, target, endpoint=False)
    return np.interp(dst, src, x.astype(np.float64)).astype(np.float32)


def apply_rate(audio: np.ndarray, rate: float) -> np.ndarray:
    """Скорость речи: ``rate`` > 1 короче и быстрее, < 1 — медленнее."""
    x = _as_mono(audio)
    if x.size == 0:
        return x
    factor = float(rate) if rate else 1.0
    factor = min(_MAX_RATE, max(_MIN_RATE, factor))
    if abs(factor - 1.0) < 1e-4:
        return x
    new_len = max(1, int(round(x.size / factor)))
    return _resample(x, new_len)


def apply_pitch(audio: np.ndarray, semitones: float) -> np.ndarray:
    """Лёгкий питч в полутонах. Длительность сохраняется: сначала сдвиг, потом возврат длины."""
    x = _as_mono(audio)
    if x.size == 0:
        return x
    shift = float(semitones or 0.0)
    shift = min(_MAX_PITCH_ST, max(-_MAX_PITCH_ST, shift))
    if abs(shift) < 1e-4:
        return x
    ratio = 2.0 ** (shift / 12.0)
    pitched_len = max(1, int(round(x.size / ratio)))
    pitched = _resample(x, pitched_len)
    return _resample(pitched, x.size)


def radio_effect(
    audio: np.ndarray,
    sr: int,
    noise: float = 0.015,
    seed: int | None = None,
    *,
    rate: float = 1.0,
    pitch: float = 0.0,
    band_low: float = DEFAULT_BAND_LOW,
    band_high: float = DEFAULT_BAND_HIGH,
) -> np.ndarray:
    x = _as_mono(audio)
    if x.size == 0:
        return x
    x = apply_pitch(apply_rate(x, rate), pitch)
    rng = np.random.default_rng(seed)
    # полосовой фильтр через FFT
    spec = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(x.size, 1.0 / sr)
    low = float(band_low) if band_low else DEFAULT_BAND_LOW
    high = float(band_high) if band_high else DEFAULT_BAND_HIGH
    if high <= low:
        low, high = DEFAULT_BAND_LOW, DEFAULT_BAND_HIGH
    mask = (freqs >= low) & (freqs <= high)
    # плавные края вокруг выбранной полосы
    edge_lo = max(50.0, low - 100.0)
    edge_hi = high + 200.0
    rise = np.clip((freqs - edge_lo) / max(low - edge_lo, 1.0), 0, 1)
    fall = np.clip((edge_hi - freqs) / max(edge_hi - high, 1.0), 0, 1)
    spec *= np.where(mask, 1.0, rise * fall)
    y = np.fft.irfft(spec, n=x.size)
    peak = np.max(np.abs(y)) or 1.0
    y = y / peak
    y = np.tanh(y * 2.2) / np.tanh(2.2)          # перегруз
    level = max(0.0, float(noise))
    y += rng.normal(0, level, y.size)             # шум эфира
    # «щелчки» тангенты в начале и в конце + короткий шум шумоподавителя
    tail = int(0.12 * sr)
    sq = rng.normal(0, level * 6, tail).astype(np.float32)
    sq *= np.linspace(1, 0, tail)
    click = np.zeros(int(0.01 * sr), dtype=np.float32)
    click[0] = 0.6
    out = np.concatenate([click, y.astype(np.float32), click, sq])
    # Шум и щелчок после нормализации речи не должны выталкивать пик за ±1.
    return np.clip(out * 0.8, -1.0, 1.0).astype(np.float32)
