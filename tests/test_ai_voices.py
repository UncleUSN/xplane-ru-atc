"""Голоса AI-пилотов: пул Silero, вариации радио, кэш синтеза и очередь эфира без блокировки."""
import threading
import time

import numpy as np

from ru_atc.radio_bus import ROLE_AI, RadioBus, RadioTransmission
from ru_atc.voice.ai_radio import AiRadioVoice
from ru_atc.voice.ai_voices import (
    SILERO_V4_RU,
    AiVoiceBook,
    ai_speaker_pool,
    atc_speaker_ids,
)
from ru_atc.voice.radio_fx import apply_pitch, apply_rate, radio_effect
from ru_atc.voice.synth_cache import SynthCache, phrase_cache_key

UUEE = (55.9726, 37.4146)


class FakeTTS:
    """Синтезатор без весов Silero: короткий тон, голос пишется в журнал вызовов."""

    name = "silero"
    sample_rate = 16000

    def __init__(self, delay: float = 0.0):
        self.delay = float(delay)
        self.calls = []

    def synth(self, text, voice=None):
        self.calls.append((text, voice))
        if self.delay:
            time.sleep(self.delay)
        n = 1600
        t = np.arange(n) / float(self.sample_rate)
        freq = 420.0 + (sum(ord(ch) for ch in str(voice or "")) % 80)
        return (0.25 * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _voice_cfg(**kw):
    cfg = {
        "tts_engine": "silero",
        "silero_speaker": "aidar",
        "unit_voices": {},
        "radio_effect": True,
        "radio_noise": 0.015,
    }
    cfg.update(kw)
    return cfg


def _player_bus(voice=None):
    from ru_atc.radio_bus import PlayerRadio

    bus = RadioBus(
        on_air=(voice.on_air if voice is not None else None),
        on_enqueue=(voice.on_enqueue if voice is not None else None),
    )
    bus.set_player(PlayerRadio(
        com1_khz=118700, listen_com1=True, lat=UUEE[0], lon=UUEE[1], alt_ft=0.0,
    ))
    return bus


def test_ai_pool_excludes_dispatcher_speaker():
    cfg = _voice_cfg(silero_speaker="aidar")
    assert "aidar" in atc_speaker_ids(cfg)
    pool = ai_speaker_pool(cfg)
    assert "aidar" not in pool
    assert set(pool) == set(SILERO_V4_RU) - {"aidar"}
    book = AiVoiceBook(cfg)
    for i, callsign in enumerate(("АФЛ101", "СДМ202", "ЮТР303", "СБИ404")):
        profile = book.profile_for(callsign)
        assert profile.speaker != "aidar"
        assert profile.speaker in pool


def test_ai_pool_excludes_all_configured_unit_voices():
    cfg = _voice_cfg(
        silero_speaker="aidar",
        unit_voices={"delivery": "baya", "ground": "eugene", "tower": "xenia"},
    )
    blocked = set(atc_speaker_ids(cfg))
    assert {"aidar", "baya", "eugene", "xenia"} <= blocked
    pool = ai_speaker_pool(cfg)
    assert pool == ("kseniya",)
    book = AiVoiceBook(cfg)
    first = book.profile_for("АФЛ101")
    second = book.profile_for("СДМ202")
    assert first.speaker == "kseniya" and second.speaker == "kseniya"
    # Спикер один, но параметры радио всё равно разные.
    assert (first.rate, first.pitch, first.noise, first.seed) != (
        second.rate, second.pitch, second.noise, second.seed,
    )


def test_neighbor_aircraft_get_different_voices():
    book = AiVoiceBook(_voice_cfg(silero_speaker="xenia"))
    profiles = [book.profile_for(name) for name in ("АФЛ101", "СДМ202", "ЮТР303", "СБИ404")]
    speakers = [item.speaker for item in profiles]
    assert "xenia" not in speakers
    assert len(set(speakers)) == len(speakers)
    # Пятый борт уже может повторить спикера, но не голос диспетчера.
    fifth = book.profile_for("РЛУ505")
    assert fifth.speaker != "xenia"


def test_voice_assignment_is_stable_for_the_session():
    book = AiVoiceBook(_voice_cfg())
    first = book.profile_for("АФЛ101", aircraft_id="ac-1")
    again = book.profile_for("другой позывной", aircraft_id="ac-1")
    assert again is first
    assert again.speaker == first.speaker
    assert again.rate == first.rate and again.pitch == first.pitch
    other = AiVoiceBook(_voice_cfg())
    copy = other.profile_for("АФЛ101", aircraft_id="ac-1")
    assert copy.speaker == first.speaker
    assert copy.cache_tuple() == first.cache_tuple()


def test_radio_fx_rate_pitch_and_noise_change_the_waveform():
    sr = 16000
    t = np.arange(sr // 2) / sr
    # 700 Гц внутри обеих полос; 3250 Гц проходит широкую полосу и режется узкой.
    tone = (
        0.25 * np.sin(2 * np.pi * 700 * t) + 0.25 * np.sin(2 * np.pi * 3250 * t)
    ).astype(np.float32)
    base = radio_effect(tone, sr, noise=0.015, seed=1)
    faster = radio_effect(tone, sr, noise=0.015, seed=1, rate=1.12)
    pitched = radio_effect(tone, sr, noise=0.015, seed=1, pitch=1.0)
    noisy = radio_effect(tone, sr, noise=0.03, seed=1)
    narrow = radio_effect(tone, sr, noise=0.015, seed=1, band_low=340.0, band_high=3100.0)
    assert faster.size != base.size
    assert apply_rate(tone, 1.12).size < tone.size
    shifted = apply_pitch(tone, 1.0)
    assert shifted.size == tone.size
    assert not np.allclose(shifted, tone)
    n = min(base.size, pitched.size, noisy.size, narrow.size)
    assert not np.allclose(base[:n], pitched[:n])
    assert not np.allclose(base[:n], noisy[:n])
    assert not np.allclose(base[:n], narrow[:n])
    # Старый вызов диспетчера без вариаций по-прежнему работает.
    plain = radio_effect(tone, sr, 0.015)
    assert plain.dtype == np.float32 and plain.size > tone.size


def test_neighbor_profiles_make_radio_fx_sound_different():
    book = AiVoiceBook(_voice_cfg())
    left = book.profile_for("АФЛ101")
    right = book.profile_for("СДМ202")
    sr = 16000
    t = np.arange(sr // 4) / sr
    tone = (0.3 * np.sin(2 * np.pi * 650 * t)).astype(np.float32)
    a = radio_effect(
        tone, sr, left.noise, seed=left.seed, rate=left.rate, pitch=left.pitch,
        band_low=left.band_low, band_high=left.band_high,
    )
    b = radio_effect(
        tone, sr, right.noise, seed=right.seed, rate=right.rate, pitch=right.pitch,
        band_low=right.band_low, band_high=right.band_high,
    )
    n = min(a.size, b.size)
    assert a.size != b.size or not np.allclose(a[:n], b[:n])


def test_synth_cache_hits_same_phrase_and_respects_speaker_and_limit():
    cache = SynthCache(max_items=2, max_bytes=10_000_000)
    tts = FakeTTS()
    voice = AiRadioVoice(tts, _voice_cfg(), play=False, cache=cache)
    try:
        first = voice.render("АФЛ101", "исполнительный занял")
        second = voice.render("АФЛ101", "исполнительный занял")
        assert first is not None and second is not None
        assert np.allclose(first, second)
        assert len(tts.calls) == 1
        assert cache.hits >= 1
        voice.render("СДМ202", "исполнительный занял")
        assert len(tts.calls) == 2
        key_a = phrase_cache_key("понял", "baya", sample_rate=16000, rate=1.0)
        key_b = phrase_cache_key("понял", "eugene", sample_rate=16000, rate=1.0)
        cache.put(key_a, np.ones(8, dtype=np.float32))
        cache.put(key_b, np.ones(8, dtype=np.float32) * 2)
        cache.put(phrase_cache_key("жду", "baya", sample_rate=16000), np.ones(8, dtype=np.float32) * 3)
        assert len(cache) == 2
        assert cache.get(key_a) is None
        assert cache.get(key_b) is not None
    finally:
        voice.close()


def test_synth_cache_evicts_when_byte_budget_is_exceeded():
    cache = SynthCache(max_items=10, max_bytes=64)
    cache.put("a", np.ones(16, dtype=np.float32))  # 64 байта
    cache.put("b", np.ones(16, dtype=np.float32))
    assert cache.get("a") is None
    assert cache.get("b") is not None
    assert cache.nbytes <= 64


def test_slow_synth_does_not_block_radio_queue():
    tts = FakeTTS(delay=0.35)
    voice = AiRadioVoice(tts, _voice_cfg(), play=False)
    bus = _player_bus(voice)
    try:
        first = bus.enqueue(
            118700, ROLE_AI, "АФЛ101", "Шереметьево-руление, на стоянке",
            duration_s=1.0, lat=UUEE[0], lon=UUEE[1], alt_ft=0.0, now=0.0,
        )
        second = bus.enqueue(
            118700, ROLE_AI, "СДМ202", "разрешение получил",
            duration_s=1.0, lat=UUEE[0], lon=UUEE[1], alt_ft=0.0, now=0.0,
        )
        t0 = time.monotonic()
        started = bus.tick(0.0)
        enqueue_and_tick = time.monotonic() - t0
        assert enqueue_and_tick < 0.2
        assert started and started[0] is first
        assert first.heard is True
        t1 = time.monotonic()
        later = bus.tick(1.0)
        assert time.monotonic() - t1 < 0.2
        assert later and later[0] is second
        assert second.start_t == 1.0
        assert bus.pending() == []
        assert voice.wait_idle(timeout=3.0)
        assert tts.calls
        speakers = {item.speaker for item in voice.book.assigned().values()}
        assert "aidar" not in speakers
        assert voice.book.profile_for("АФЛ101").speaker != voice.book.profile_for("СДМ202").speaker
    finally:
        voice.close()


def test_prefetch_uses_aircraft_id_when_present():
    tts = FakeTTS()
    voice = AiRadioVoice(tts, _voice_cfg(), play=False)
    bus = _player_bus(voice)
    try:
        tx = bus.enqueue(
            118700, ROLE_AI, "АФЛ101", "на предварительном",
            duration_s=0.5, lat=UUEE[0], lon=UUEE[1], alt_ft=0.0,
            aircraft_id="slot-7", now=0.0,
        )
        bus.tick(0.0)
        assert voice.wait_idle(timeout=2.0)
        profile = voice.book.profile_for("другой", "slot-7")
        assert profile.aircraft_key == "slot-7"
        assert tx.aircraft_id == "slot-7"
        assert tts.calls and tts.calls[0][1] == profile.speaker
    finally:
        voice.close()


def test_ai_pool_when_unit_voices_take_every_speaker():
    cfg = _voice_cfg(
        silero_speaker="aidar",
        unit_voices={
            "delivery": "baya",
            "ground": "eugene",
            "tower": "xenia",
            "radar": "kseniya",
            "approach": "aidar",
            "control": "baya",
        },
    )
    blocked = set(atc_speaker_ids(cfg))
    assert blocked == set(SILERO_V4_RU)
    pool = ai_speaker_pool(cfg)
    assert pool
    assert "aidar" not in pool
    assert set(pool) <= set(SILERO_V4_RU)
    book = AiVoiceBook(cfg)
    first = book.profile_for("АФЛ101")
    second = book.profile_for("СДМ202")
    assert first.speaker in pool and second.speaker in pool
    assert (first.rate, first.pitch, first.noise, first.seed) != (
        second.rate, second.pitch, second.noise, second.seed,
    )


def test_voice_falls_back_to_callsign_without_aircraft_id():
    book = AiVoiceBook(_voice_cfg())
    first = book.profile_for("АФЛ101")
    again = book.profile_for("  АФЛ101  ")
    other = book.profile_for("СДМ202")
    assert first.aircraft_key == "АФЛ101"
    assert again is first
    assert other.aircraft_key == "СДМ202"
    assert other.speaker != first.speaker or other.cache_tuple() != first.cache_tuple()


def test_synth_cache_lru_keeps_recently_used_phrase():
    cache = SynthCache(max_items=2, max_bytes=10_000_000)
    cache.put("a", np.ones(4, dtype=np.float32))
    cache.put("b", np.ones(4, dtype=np.float32) * 2)
    assert cache.get("a") is not None
    cache.put("c", np.ones(4, dtype=np.float32) * 3)
    assert cache.get("b") is None
    assert cache.get("a") is not None
    assert cache.get("c") is not None


def test_synth_cache_skips_item_larger_than_byte_budget():
    cache = SynthCache(max_items=4, max_bytes=32)
    cache.put("keep", np.ones(4, dtype=np.float32))
    cache.put("huge", np.ones(16, dtype=np.float32))
    assert cache.get("huge") is None
    assert cache.get("keep") is not None
    assert cache.nbytes <= 32


def test_synth_cache_is_thread_safe():
    cache = SynthCache(max_items=32, max_bytes=10_000_000)

    def worker(n):
        for i in range(100):
            key = f"{n}-{i % 10}"
            cache.put(key, np.ones(8, dtype=np.float32) * i)
            cache.get(key)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(cache) <= 32
    assert cache.nbytes <= 10_000_000


def test_cache_key_includes_speaker_and_radio_params():
    base = phrase_cache_key("понял", "baya", sample_rate=16000, rate=1.0, pitch=0.0, noise=0.015)
    other_speaker = phrase_cache_key("понял", "eugene", sample_rate=16000, rate=1.0, pitch=0.0, noise=0.015)
    other_rate = phrase_cache_key("понял", "baya", sample_rate=16000, rate=1.05, pitch=0.0, noise=0.015)
    other_pitch = phrase_cache_key("понял", "baya", sample_rate=16000, rate=1.0, pitch=0.4, noise=0.015)
    assert len({base, other_speaker, other_rate, other_pitch}) == 4


def test_radio_fx_output_stays_inside_unit_peak():
    sr = 16000
    t = np.arange(sr // 2) / sr
    tone = (0.95 * np.sin(2 * np.pi * 700 * t)).astype(np.float32)
    audio = radio_effect(
        tone, sr, noise=0.024, seed=7, rate=1.08, pitch=1.1, band_low=260.0, band_high=3550.0,
    )
    assert audio.dtype == np.float32
    assert np.isfinite(audio).all()
    assert float(np.max(np.abs(audio))) <= 1.0


def test_tts_error_does_not_stop_worker():
    class BoomTTS(FakeTTS):
        def synth(self, text, voice=None):
            if "бум" in str(text):
                raise RuntimeError("tts failed")
            return super().synth(text, voice)

    tts = BoomTTS()
    voice = AiRadioVoice(tts, _voice_cfg(), play=False)
    try:
        voice.prefetch("АФЛ101", "бум")
        voice.prefetch("АФЛ101", "после ошибки")
        assert voice.wait_idle(timeout=2.0)
        assert any(text == "после ошибки" for text, _ in tts.calls)
        assert voice._worker.is_alive()
    finally:
        voice.close()
        assert not voice._worker.is_alive()


def test_ai_play_waits_until_ptt_released():
    played = []
    ptt = {"down": True}
    tts = FakeTTS()
    voice = AiRadioVoice(
        tts, _voice_cfg(), play=True,
        player=lambda audio, sr: played.append(float(np.max(np.abs(audio)))),
        is_ptt_down=lambda: ptt["down"],
    )
    try:
        tx = RadioTransmission(
            freq_khz=118700, role=ROLE_AI, callsign="АФЛ101",
            text="на предварительном", heard=True,
        )
        voice.on_air(tx)
        time.sleep(0.2)
        assert played == []
        ptt["down"] = False
        assert voice.wait_idle(timeout=2.0)
        assert played and played[0] <= 1.0
    finally:
        voice.close()


def test_shared_synth_lock_serializes_dispatcher_and_ai():
    class CountingTTS(FakeTTS):
        def __init__(self):
            super().__init__(delay=0.05)
            self.inflight = 0
            self.max_inflight = 0
            self._guard = threading.Lock()

        def synth(self, text, voice=None):
            with self._guard:
                self.inflight += 1
                self.max_inflight = max(self.max_inflight, self.inflight)
            try:
                return super().synth(text, voice)
            finally:
                with self._guard:
                    self.inflight -= 1

    tts = CountingTTS()
    lock = threading.Lock()
    tts.synth_lock = lock
    voice = AiRadioVoice(tts, _voice_cfg(), play=False, synth_lock=lock)

    def dispatcher():
        with lock:
            tts.synth("диспетчер", "aidar")

    try:
        thread = threading.Thread(target=dispatcher)
        thread.start()
        voice.prefetch("АФЛ101", "пилот")
        assert voice.wait_idle(timeout=2.0)
        thread.join()
        assert tts.max_inflight == 1
    finally:
        voice.close()


def test_neighbor_assignment_is_unique_under_concurrency():
    book = AiVoiceBook(_voice_cfg(silero_speaker="aidar"))
    speakers = []
    guard = threading.Lock()

    def assign(idx):
        profile = book.profile_for(f"БОРТ{idx}")
        with guard:
            speakers.append(profile.speaker)

    threads = [threading.Thread(target=assign, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(speakers) == 4
    assert len(set(speakers)) == 4
    assert "aidar" not in speakers
