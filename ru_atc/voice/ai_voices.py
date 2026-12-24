"""Пул голосов Silero v4_ru для AI-пилотов.

Голос и параметры радио закрепляются за бортом (id, иначе позывной) на сессию:
повторный вызов отдаёт ту же карточку. Соседние борта по возможности получают
разных спикеров, и ни один не совпадает с голосом диспетчера. Если спикеров
меньше, чем бортов, отличаются скорость, питч и шум эфира.
"""
from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .catalog import SILERO_VOICES, default_speaker
from .voices import speaking_voice

# Порядок как в каталоге установщика: aidar, baya, kseniya, xenia, eugene.
SILERO_V4_RU: Tuple[str, ...] = tuple(item["id"] for item in SILERO_VOICES)

# Органы, у которых в конфиге может быть свой голос.
_ATC_UNITS = ("delivery", "ground", "tower", "radar", "approach", "control")

# Узкие коридоры, чтобы речь оставалась разборчивой, но борта отличались на слух.
_RATE_MIN, _RATE_MAX = 0.92, 1.10
_PITCH_MIN, _PITCH_MAX = -1.2, 1.2
_NOISE_MIN, _NOISE_MAX = 0.010, 0.024
_BAND_LOW_MIN, _BAND_LOW_MAX = 260.0, 360.0
_BAND_HIGH_MIN, _BAND_HIGH_MAX = 3100.0, 3550.0


def normalize_aircraft_key(callsign: str = "", aircraft_id: str = "") -> str:
    """Ключ закрепления: сначала id борта, иначе позывной."""
    ident = " ".join(str(aircraft_id or "").split())
    if ident:
        return ident
    spoken = " ".join(str(callsign or "").split())
    return spoken or "?"


def _norm_speaker(name: Optional[str]) -> str:
    return str(name or "").strip().lower()


def atc_speaker_ids(voice_cfg: Optional[dict] = None, unit_type: Optional[str] = None) -> Tuple[str, ...]:
    """Голоса, которыми говорит диспетчер.

    Если указан орган — только его текущий голос. Иначе все настроенные голоса
    органов и ``silero_speaker``, чтобы AI не совпал ни с одним диспетчером сессии.
    """
    cfg = voice_cfg or {}
    found: List[str] = []
    if unit_type:
        found.append(_norm_speaker(speaking_voice(cfg, unit_type, "silero")))
    else:
        found.append(_norm_speaker(cfg.get("silero_speaker") or default_speaker()))
        mapped = cfg.get("unit_voices") or {}
        if isinstance(mapped, dict):
            for unit in _ATC_UNITS:
                value = mapped.get(unit)
                if value:
                    found.append(_norm_speaker(value))
            for value in mapped.values():
                if value:
                    found.append(_norm_speaker(value))
        # На случай, если голос органа ещё не попал в unit_voices.
        for unit in _ATC_UNITS:
            found.append(_norm_speaker(speaking_voice(cfg, unit, "silero")))
    out: List[str] = []
    seen = set()
    for item in found:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def ai_speaker_pool(
    voice_cfg: Optional[dict] = None,
    *,
    exclude: Optional[Iterable[str]] = None,
    unit_type: Optional[str] = None,
) -> Tuple[str, ...]:
    """Спикеры v4_ru без голоса диспетчера. Пустой пул не оставляем.

    Если ``unit_voices`` заняли почти все голоса, остаётся свободный спикер.
    Если заняты все пять, Silero больше не из чего выбрать без совпадения:
    тогда берём остальные голоса ``v4_ru``, кроме основного ``silero_speaker``,
    и отличаем борта скоростью, питчем и радиоэффектом.
    """
    blocked = {_norm_speaker(item) for item in (exclude if exclude is not None else atc_speaker_ids(voice_cfg, unit_type))}
    blocked.discard("")
    pool = tuple(speaker for speaker in SILERO_V4_RU if speaker not in blocked)
    if pool:
        return pool
    primary = _norm_speaker((voice_cfg or {}).get("silero_speaker") or default_speaker())
    fallback = tuple(speaker for speaker in SILERO_V4_RU if speaker != primary)
    return fallback or SILERO_V4_RU


def _digest(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8")).digest()


def _unit(digest: bytes, offset: int) -> float:
    return int.from_bytes(digest[offset:offset + 2], "big") / 65535.0


def _lerp(lo: float, hi: float, t: float) -> float:
    return lo + (hi - lo) * t


@dataclass(frozen=True)
class AiVoiceProfile:
    """Закреплённые за бортом спикер и параметры радио на сессию."""

    aircraft_key: str
    speaker: str
    rate: float
    pitch: float
    noise: float
    band_low: float
    band_high: float
    seed: int

    def cache_tuple(self) -> Tuple:
        return (
            self.speaker,
            round(self.rate, 4),
            round(self.pitch, 4),
            round(self.noise, 5),
            round(self.band_low, 1),
            round(self.band_high, 1),
            int(self.seed),
        )


def profile_params(aircraft_key: str, speaker: str, *, base_noise: float = 0.015) -> AiVoiceProfile:
    """Детерминированные вариации по ключу борта. Спикер задаётся отдельно."""
    digest = _digest(aircraft_key)
    rate = _lerp(_RATE_MIN, _RATE_MAX, _unit(digest, 0))
    pitch = _lerp(_PITCH_MIN, _PITCH_MAX, _unit(digest, 2))
    # Шум крутится вокруг настройки диспетчера, чтобы эфир не стал тише или громче целиком.
    noise_span = _NOISE_MAX - _NOISE_MIN
    noise = _NOISE_MIN + noise_span * _unit(digest, 4)
    if base_noise and base_noise > 0:
        noise = 0.5 * noise + 0.5 * float(base_noise)
    band_low = _lerp(_BAND_LOW_MIN, _BAND_LOW_MAX, _unit(digest, 6))
    band_high = _lerp(_BAND_HIGH_MIN, _BAND_HIGH_MAX, _unit(digest, 8))
    seed = int.from_bytes(digest[10:14], "big")
    return AiVoiceProfile(
        aircraft_key=aircraft_key,
        speaker=speaker,
        rate=round(rate, 4),
        pitch=round(pitch, 4),
        noise=round(noise, 5),
        band_low=round(band_low, 1),
        band_high=round(band_high, 1),
        seed=seed,
    )


class AiVoiceBook:
    """Сессионная книга: ключ борта → голос. Соседи не делят спикера, пока пул позволяет."""

    def __init__(
        self,
        voice_cfg: Optional[dict] = None,
        *,
        dispatcher_voices: Optional[Sequence[str]] = None,
        unit_type: Optional[str] = None,
    ):
        self.voice_cfg = dict(voice_cfg or {})
        self.unit_type = unit_type
        if dispatcher_voices is None:
            self.dispatcher_voices = atc_speaker_ids(self.voice_cfg, unit_type)
        else:
            self.dispatcher_voices = tuple(_norm_speaker(item) for item in dispatcher_voices if item)
        self.pool = ai_speaker_pool(self.voice_cfg, exclude=self.dispatcher_voices, unit_type=unit_type)
        self._assigned: Dict[str, AiVoiceProfile] = {}
        self._base_noise = float(self.voice_cfg.get("radio_noise", 0.015) or 0.015)
        self._lock = threading.Lock()

    def assigned(self) -> Dict[str, AiVoiceProfile]:
        with self._lock:
            return dict(self._assigned)

    def profile_for(self, callsign: str = "", aircraft_id: str = "", neighbors: Optional[Iterable[str]] = None) -> AiVoiceProfile:
        key = normalize_aircraft_key(callsign, aircraft_id)
        with self._lock:
            existing = self._assigned.get(key)
            if existing is not None:
                return existing
            neighbor_keys = [normalize_aircraft_key(item) for item in (neighbors or ())]
            if not neighbor_keys:
                neighbor_keys = [item for item in self._assigned if item != key]
            taken = {
                self._assigned[item].speaker
                for item in neighbor_keys
                if item in self._assigned and item != key
            }
            free = tuple(speaker for speaker in self.pool if speaker not in taken)
            choices = free or self.pool
            digest = _digest(key)
            speaker = choices[int.from_bytes(digest[:2], "big") % len(choices)]
            profile = profile_params(key, speaker, base_noise=self._base_noise)
            self._assigned[key] = profile
            return profile
