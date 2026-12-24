"""Кэш синтеза частых фраз. Ключ учитывает текст, спикера и параметры радио."""
from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Hashable, Optional, Tuple

import numpy as np

# Разумный потолок: короткие радиофразы, десятки бортов, без бесконечного роста памяти.
DEFAULT_MAX_ITEMS = 64
DEFAULT_MAX_BYTES = 8 * 1024 * 1024


def phrase_cache_key(
    text: str,
    speaker: str,
    *,
    sample_rate: int,
    rate: float = 1.0,
    pitch: float = 0.0,
    noise: float = 0.015,
    band_low: float = 300.0,
    band_high: float = 3400.0,
    radio: bool = True,
    seed: int = 0,
) -> Tuple:
    spoken = " ".join(str(text or "").split())
    return (
        spoken,
        str(speaker or ""),
        int(sample_rate),
        round(float(rate), 4),
        round(float(pitch), 4),
        round(float(noise), 5),
        round(float(band_low), 1),
        round(float(band_high), 1),
        bool(radio),
        int(seed),
    )


class SynthCache:
    """LRU: при переполнении выкидывает самые давние фразы."""

    def __init__(self, max_items: int = DEFAULT_MAX_ITEMS, max_bytes: int = DEFAULT_MAX_BYTES):
        self.max_items = max(1, int(max_items))
        self.max_bytes = max(1, int(max_bytes))
        self._lock = threading.Lock()
        self._items: "OrderedDict[Hashable, np.ndarray]" = OrderedDict()
        self._bytes = 0
        self.hits = 0
        self.misses = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    @property
    def nbytes(self) -> int:
        with self._lock:
            return self._bytes

    def get(self, key: Hashable) -> Optional[np.ndarray]:
        with self._lock:
            audio = self._items.get(key)
            if audio is None:
                self.misses += 1
                return None
            self._items.move_to_end(key)
            self.hits += 1
            return np.array(audio, copy=True)

    def put(self, key: Hashable, audio: np.ndarray) -> None:
        data = np.asarray(audio, dtype=np.float32).flatten()
        stored = np.array(data, copy=True)
        size = int(stored.nbytes)
        with self._lock:
            old = self._items.pop(key, None)
            if old is not None:
                self._bytes -= int(old.nbytes)
            # Одна слишком большая фраза не должна вычистить весь кэш и тут же выпасть.
            if size > self.max_bytes:
                if self._bytes < 0:
                    self._bytes = 0
                return
            self._items[key] = stored
            self._bytes += size
            self._evict_locked()

    def _evict_locked(self) -> None:
        while self._items and (len(self._items) > self.max_items or self._bytes > self.max_bytes):
            _, old = self._items.popitem(last=False)
            self._bytes -= int(old.nbytes)
            if self._bytes < 0:
                self._bytes = 0
