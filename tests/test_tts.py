"""Защита Silero без консоли, выбор движка TTS и потокобезопасный pyttsx3."""
from __future__ import annotations

import logging
import sys
import threading
import time
import types

from ru_atc.app import _NullWriter, ensure_stdio
from ru_atc.voice.tts import Pyttsx3TTS, SileroTTS, Speaker, make_tts


class _FakeVoice:
    def __init__(self, vid: str, name: str, languages=("ru",), gender: str = ""):
        self.id = vid
        self.name = name
        self.languages = list(languages)
        self.gender = gender


class _FakeEngine:
    def __init__(self, owner: str, voices):
        self.owner = owner
        self._voices = voices
        self.props = {"rate": None, "voice": None}
        self.spoken = []

    def getProperty(self, name):
        if name == "voices":
            return list(self._voices)
        return self.props.get(name)

    def setProperty(self, name, value):
        self.props[name] = value

    def say(self, text):
        self.spoken.append(text)

    def runAndWait(self):
        self.owner_at_speak = threading.current_thread().name

    def stop(self):
        pass


def _install_fake_pyttsx3(monkeypatch, voices=None, inits=None):
    voices = voices or [_FakeVoice("irina", "Microsoft Irina Desktop")]
    inits = inits if inits is not None else []

    def init():
        engine = _FakeEngine(threading.current_thread().name, voices)
        inits.append(engine)
        return engine

    fake = types.ModuleType("pyttsx3")
    fake.init = init
    monkeypatch.setitem(sys.modules, "pyttsx3", fake)
    return inits


def test_ensure_stdio_replaces_none_streams(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    ensure_stdio()
    assert sys.stdout is not None
    assert sys.stderr is not None
    sys.stdout.write("Using cache found in ...\n")
    sys.stderr.write("Using cache found in ...\n")
    sys.stdout.flush()
    sys.stderr.flush()
    assert sys.stdout.isatty() is False
    writer = _NullWriter()
    assert writer.write("torch.hub") == len("torch.hub")
    writer.flush()
    assert writer.isatty() is False


def test_null_writer_accepts_library_writes_when_stdio_is_none(monkeypatch):
    monkeypatch.setattr(sys, "stderr", None)
    if sys.stderr is None:
        sys.stderr = _NullWriter()
    sys.stderr.write("Using cache found in hub\n")


def test_silero_hub_load_uses_verbose_false(monkeypatch):
    captured = {}

    class _Model:
        def to(self, device):
            self.device = device

    class _Hub:
        @staticmethod
        def load(**kwargs):
            captured.update(kwargs)
            return _Model(), None

    fake_torch = types.ModuleType("torch")
    fake_torch.hub = _Hub()
    fake_torch.device = lambda name: name
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setattr("ru_atc.voice.tts._prepare_torch_cache", lambda: None)

    tts = SileroTTS("aidar")
    assert tts.name == "silero"
    assert captured.get("verbose") is False
    assert captured.get("trust_repo") is True
    assert captured.get("model") == "silero_tts"


def test_silero_survives_none_stderr(monkeypatch):
    monkeypatch.setattr(sys, "stderr", None)
    ensure_stdio()

    class _Model:
        def to(self, device):
            pass

    class _Hub:
        @staticmethod
        def load(**kwargs):
            sys.stderr.write("Using cache found in models/torch\n")
            return _Model(), None

    fake_torch = types.ModuleType("torch")
    fake_torch.hub = _Hub()
    fake_torch.device = lambda name: name
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setattr("ru_atc.voice.tts._prepare_torch_cache", lambda: None)
    SileroTTS("baya")


def test_pyttsx3_probe_does_not_keep_engine_and_selects_russian_voice(monkeypatch):
    inits = _install_fake_pyttsx3(monkeypatch)
    tts = Pyttsx3TTS()
    assert tts.engine is None
    assert tts.voice_name == "Microsoft Irina Desktop"
    assert tts.voice_gender == "female"
    assert inits  # пробная проверка доступности


def test_pyttsx3_init_and_speak_run_on_speaker_thread(monkeypatch):
    inits = _install_fake_pyttsx3(
        monkeypatch,
        voices=[
            _FakeVoice("david", "Microsoft David Desktop", languages=("en",)),
            _FakeVoice("pavel", "Microsoft Pavel Desktop", languages=("ru",)),
        ],
    )
    tts = Pyttsx3TTS()
    assert tts.engine is None
    speaker = Speaker(tts, {"radio_effect": False})
    speaker.say("рулите к предварительному")
    deadline = time.time() + 2.0
    while time.time() < deadline:
        speaking = [engine for engine in inits if getattr(engine, "owner_at_speak", None)]
        if speaking:
            break
        time.sleep(0.02)
    speaking = [engine for engine in inits if getattr(engine, "owner_at_speak", None)]
    assert speaking, "pyttsx3 не воспроизвёл фразу"
    engine = speaking[-1]
    assert engine.owner == "tts"
    assert engine.owner_at_speak == "tts"
    assert engine.props["voice"] == "pavel"
    assert tts.voice_name == "Microsoft Pavel Desktop"
    assert tts.voice_gender == "male"
    # Пробный движок из конструктора не должен говорить: COM не шарится между потоками.
    probe_engines = [item for item in inits if item is not engine]
    assert all(not item.spoken for item in probe_engines)


def test_make_tts_logs_selected_engine(monkeypatch, caplog):
    _install_fake_pyttsx3(monkeypatch)

    def boom(*_a, **_k):
        raise RuntimeError("silero недоступен")

    monkeypatch.setattr("ru_atc.voice.tts.SileroTTS", boom)
    with caplog.at_level(logging.INFO, logger="ru_atc.voice.tts"):
        tts = make_tts({"tts_engine": "silero"})
    assert tts.name == "pyttsx3"
    assert "pyttsx3" in caplog.text
    assert "Irina" in caplog.text


def test_make_tts_falls_back_when_pyttsx3_missing(monkeypatch):
    def no_silero(*_a, **_k):
        raise RuntimeError("no silero")

    monkeypatch.setattr("ru_atc.voice.tts.SileroTTS", no_silero)
    monkeypatch.setitem(sys.modules, "pyttsx3", None)
    tts = make_tts({"tts_engine": "silero"})
    assert tts.name in ("edge", "none")
