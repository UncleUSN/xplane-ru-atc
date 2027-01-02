"""Озвучка AI-пилотов: закреплённый голос, кэш синтеза, очередь без блокировки эфира.

``prefetch`` и ``on_air`` только ставят задачу в очередь и сразу возвращаются.
Синтез и воспроизведение идут в фоновом потоке, поэтому ``RadioBus.tick`` не ждёт Silero.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Callable, Optional

import numpy as np

from ..radio_bus import ROLE_AI, RadioBus, RadioTransmission
from .ai_voices import AiVoiceBook, AiVoiceProfile
from .radio_fx import radio_effect
from .synth_cache import SynthCache, phrase_cache_key
from .tts import _shared_lock

log = logging.getLogger(__name__)


class AiRadioVoice:
    """Готовит и (по желанию) играет слышимые передачи AI."""

    def __init__(
        self,
        tts,
        voice_cfg: Optional[dict] = None,
        *,
        play: bool = True,
        cache: Optional[SynthCache] = None,
        book: Optional[AiVoiceBook] = None,
        player: Optional[Callable] = None,
        is_ptt_down: Optional[Callable[[], bool]] = None,
        synth_lock: Optional[threading.Lock] = None,
        play_lock: Optional[threading.Lock] = None,
    ):
        self.tts = tts
        self.cfg = dict(voice_cfg or {})
        self.play_enabled = bool(play)
        self.cache = cache if cache is not None else SynthCache()
        self.book = book if book is not None else AiVoiceBook(self.cfg)
        self._player = player
        self.is_ptt_down = is_ptt_down or (lambda: False)
        self.synth_lock = _shared_lock(tts, "synth_lock", synth_lock)
        self.play_lock = _shared_lock(tts, "play_lock", play_lock)
        self._jobs: "queue.Queue" = queue.Queue()
        self._stop = threading.Event()
        self._prefetch_lock = threading.Lock()
        self._prefetching = set()
        self.synth_calls = 0
        self._worker = threading.Thread(target=self._run, name="ai-tts", daemon=True)
        self._worker.start()

    def close(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._jobs.put(None)
        worker = self._worker
        if worker.is_alive() and threading.current_thread() is not worker:
            worker.join(timeout)

    def profile_for(self, tx: RadioTransmission) -> AiVoiceProfile:
        aircraft_id = str(getattr(tx, "aircraft_id", "") or "")
        return self.book.profile_for(tx.callsign, aircraft_id)

    def prefetch(self, callsign: str, text: str, aircraft_id: str = "") -> None:
        """Поставить синтез в очередь. Вызов не ждёт готовности аудио."""
        spoken = " ".join(str(text or "").split())
        if not spoken or self._stop.is_set():
            return
        callsign_key = " ".join(str(callsign or "").split())
        aircraft_key = " ".join(str(aircraft_id or "").split())
        token = (callsign_key, spoken, aircraft_key)
        with self._prefetch_lock:
            if token in self._prefetching:
                return
            self._prefetching.add(token)
        self._jobs.put(("prefetch", callsign_key, spoken, aircraft_key))

    def prefetch_tx(self, tx: RadioTransmission) -> None:
        if tx.role != ROLE_AI:
            return
        self.prefetch(tx.callsign, tx.text, str(getattr(tx, "aircraft_id", "") or ""))

    def prefetch_pending(self, bus: RadioBus) -> None:
        for tx in bus.pending():
            self.prefetch_tx(tx)

    def on_enqueue(self, tx: RadioTransmission) -> None:
        self.prefetch_tx(tx)

    def on_air(self, tx: RadioTransmission) -> None:
        """Слышимая передача AI: играть в фоне, шину не держать."""
        if tx.role != ROLE_AI or not tx.heard:
            return
        if self._stop.is_set():
            return
        aircraft_id = str(getattr(tx, "aircraft_id", "") or "")
        if not self.play_enabled:
            self.prefetch_tx(tx)
            return
        self._jobs.put(("play", tx.callsign, tx.text, aircraft_id))

    def render(self, callsign: str, text: str, aircraft_id: str = "") -> Optional[np.ndarray]:
        """Синхронный синтез для тестов и прогрева кэша. Боевой путь сюда не заходит из tick."""
        profile = self.book.profile_for(callsign, aircraft_id)
        return self._render_profile(text, profile)

    def wait_idle(self, timeout: float = 2.0) -> bool:
        """Дождаться опустошения очереди задач. Только для тестов."""
        if self._stop.is_set() or not self._worker.is_alive():
            return self._jobs.empty()
        done = threading.Event()

        def _mark():
            done.set()

        self._jobs.put(("barrier", _mark))
        return done.wait(timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            job = self._jobs.get()
            if job is None:
                break
            kind = job[0]
            try:
                if kind == "barrier":
                    job[1]()
                    continue
                _, callsign, text, aircraft_id = job
                try:
                    audio = self.render(callsign, text, aircraft_id)
                    if kind == "play" and audio is not None and self.play_enabled:
                        self._play_when_clear(audio)
                finally:
                    if kind == "prefetch":
                        token = (
                            " ".join(str(callsign or "").split()),
                            " ".join(str(text or "").split()),
                            " ".join(str(aircraft_id or "").split()),
                        )
                        with self._prefetch_lock:
                            self._prefetching.discard(token)
            except Exception as e:
                log.warning("AI TTS: %s", e)

    def _render_profile(self, text: str, profile: AiVoiceProfile) -> Optional[np.ndarray]:
        spoken = " ".join(str(text or "").split())
        if not spoken:
            return None
        sr = int(getattr(self.tts, "sample_rate", 48000) or 48000)
        radio_on = bool(self.cfg.get("radio_effect", True))
        key = phrase_cache_key(
            spoken,
            profile.speaker,
            sample_rate=sr,
            rate=profile.rate,
            pitch=profile.pitch,
            noise=profile.noise,
            band_low=profile.band_low,
            band_high=profile.band_high,
            radio=radio_on,
            seed=profile.seed,
        )
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        self.synth_calls += 1
        with self.synth_lock:
            raw = self.tts.synth(spoken, profile.speaker)
        if raw is None:
            return None
        audio = np.asarray(raw, dtype=np.float32).flatten()
        if radio_on:
            audio = radio_effect(
                audio,
                sr,
                profile.noise,
                seed=profile.seed,
                rate=profile.rate,
                pitch=profile.pitch,
                band_low=profile.band_low,
                band_high=profile.band_high,
            )
        else:
            from .radio_fx import apply_pitch, apply_rate
            audio = apply_pitch(apply_rate(audio, profile.rate), profile.pitch)
        self.cache.put(key, audio)
        return audio

    def _play_when_clear(self, audio: np.ndarray) -> None:
        """Не начинать реплику AI, пока зажата тангента — как очередь диспетчера."""
        while self.is_ptt_down() and not self._stop.is_set():
            time.sleep(0.05)
        if self._stop.is_set():
            return
        self._play(audio)

    def _play(self, audio: np.ndarray) -> None:
        player = self._player
        sr = int(getattr(self.tts, "sample_rate", 48000) or 48000)
        with self.play_lock:
            if player is not None:
                player(audio, sr)
                return
            try:
                from .audio import play_audio, resolve_output_device
                device = None
                try:
                    device = resolve_output_device(
                        self.cfg.get("output_device"), self.cfg.get("host_api"),
                    )
                except Exception:
                    device = None
                play_audio(audio, sr, device=device)
            except Exception as e:
                log.warning("AI воспроизведение: %s", e)
