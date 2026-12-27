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
    sys.stdout.writelines(["torch.hub\n"])
    sys.stderr.writelines(["Using cache found in ...\n"])
    sys.stdout.flush()
    sys.stderr.flush()
    assert sys.stdout.isatty() is False
    assert sys.stdout.encoding
    assert sys.stderr.encoding
    writer = _NullWriter()
    assert writer.write("torch.hub") == len("torch.hub")
    writer.writelines(["a\n", "b\n"])
    writer.flush()
    assert writer.isatty() is False
    assert writer.encoding == "utf-8"


def test_ensure_stdio_leaves_dunder_streams_alone(monkeypatch):
    stdout = sys.__stdout__
    stderr = sys.__stderr__
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    ensure_stdio()
    assert sys.__stdout__ is stdout
    assert sys.__stderr__ is stderr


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
    speaker.stop()
    assert not speaker._thread.is_alive()
    assert tts.engine is None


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


def test_sapi_com_init_is_noop_off_windows():
    from ru_atc.voice.tts import _sapi_com_init, _sapi_com_uninit

    assert _sapi_com_init() is False
    _sapi_com_uninit(False)
    _sapi_com_uninit(True)


def test_pyttsx3_speak_error_does_not_kill_speaker(monkeypatch):
    inits = _install_fake_pyttsx3(monkeypatch)
    tts = Pyttsx3TTS()
    speaker = Speaker(tts, {"radio_effect": False})

    original_bind = tts.bind_to_current_thread

    def boom_once():
        original_bind()
        engine = tts.engine

        def fail():
            raise RuntimeError("sapi упал")

        engine.runAndWait = fail

    tts.bind_to_current_thread = boom_once
    speaker.say("первая")
    deadline = time.time() + 2.0
    while time.time() < deadline and speaker.busy:
        time.sleep(0.02)
    time.sleep(0.05)
    tts.bind_to_current_thread = original_bind
    if tts.engine is not None:
        tts.engine.runAndWait = lambda: setattr(tts.engine, "owner_at_speak", threading.current_thread().name)
    speaker.say("вторая")
    deadline = time.time() + 2.0
    while time.time() < deadline:
        speaking = [engine for engine in inits if getattr(engine, "owner_at_speak", None)]
        if speaking:
            break
        time.sleep(0.02)
    speaking = [engine for engine in inits if getattr(engine, "owner_at_speak", None)]
    assert speaking, "после ошибки поток Speaker должен говорить дальше"
    speaker.stop()


def test_pyttsx3_voice_is_known_before_first_speak(monkeypatch):
    _install_fake_pyttsx3(monkeypatch)
    tts = Pyttsx3TTS()
    speaker = Speaker(tts, {"radio_effect": False})
    # show_avatar может вызваться до первой фразы: имя и пол уже есть после probe.
    assert tts.voice_name == "Microsoft Irina Desktop"
    assert tts.voice_gender == "female"
    speaker.stop()


def test_make_tts_falls_back_when_pyttsx3_missing(monkeypatch):
    def no_silero(*_a, **_k):
        raise RuntimeError("no silero")

    monkeypatch.setattr("ru_atc.voice.tts.SileroTTS", no_silero)
    monkeypatch.setitem(sys.modules, "pyttsx3", None)
    tts = make_tts({"tts_engine": "silero"})
    assert tts.name in ("edge", "none")
