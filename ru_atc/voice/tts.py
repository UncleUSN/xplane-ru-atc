"""Синтез русской речи: Silero TTS (офлайн, torch) -> pyttsx3 (SAPI5 Windows) -> edge-tts (онлайн) -> только текст."""
from __future__ import annotations

import logging
import queue
import sys
import threading
from typing import Callable, Optional

from .voices import speaking_voice, voice_gender

log = logging.getLogger(__name__)


class TTSBase:
    name = "none"
    sample_rate = 48000

    def synth(self, text: str, voice: Optional[str] = None):  # -> np.ndarray float32 | None
        return None


def _prepare_torch_cache() -> None:
    """Кеш torch.hub — ``models/torch`` в папке программы, если ``TORCH_HOME`` не задан.

    И у установленной копии, и при запуске из исходников. Свой ``TORCH_HOME`` не трогаем.
    """
    from ..config import prepare_runtime_caches
    prepare_runtime_caches()


def _sapi_com_init() -> bool:
    """COM нужен SAPI5 на Windows. На Linux и в тестах ``pythoncom`` может не быть.

    Повторный вызов на том же потоке безопасен: ``CoInitialize`` вернёт ``S_FALSE``.
    Если поток уже в другой модели COM, ошибку глотаем — SAPI тогда опирается на свой init.
    """
    if sys.platform != "win32":
        return False
    try:
        import pythoncom
    except ImportError:
        return False
    try:
        pythoncom.CoInitialize()
    except Exception as e:
        log.debug("pyttsx3: CoInitialize: %s", e)
        return False
    return True


def _sapi_com_uninit(initialized: bool) -> None:
    if not initialized:
        return
    try:
        import pythoncom
        pythoncom.CoUninitialize()
    except Exception:
        pass


def _voice_blob(voice) -> str:
    languages = getattr(voice, "languages", "") or ""
    name = getattr(voice, "name", "") or ""
    vid = getattr(voice, "id", "") or ""
    return f"{languages}{name}{vid}".lower()


def _pick_sapi_voice(engine) -> tuple[Optional[str], str, str]:
    """Выбрать русский (или Irina) голос SAPI. Вернуть id, имя и пол."""
    chosen = None
    try:
        voices = list(engine.getProperty("voices") or [])
    except Exception as e:
        log.debug("pyttsx3: список голосов недоступен: %s", e)
        voices = []
    for voice in voices:
        blob = _voice_blob(voice)
        if "ru" in blob or "irina" in blob:
            chosen = voice
            break
    if chosen is None and voices:
        chosen = voices[0]
    if chosen is None:
        return None, "", "male"
    voice_id = str(getattr(chosen, "id", "") or "")
    voice_name = str(getattr(chosen, "name", "") or voice_id)
    gender_meta = str(getattr(chosen, "gender", "") or "").strip().lower()
    if gender_meta in ("female", "woman", "женский"):
        gender = "female"
    elif gender_meta in ("male", "man", "мужской"):
        gender = "male"
    else:
        gender = voice_gender(voice_name)
    if voice_id:
        try:
            engine.setProperty("voice", voice_id)
        except Exception as e:
            log.debug("pyttsx3: не удалось выбрать голос %s: %s", voice_name, e)
    return voice_id or None, voice_name, gender


def _release_engine(engine) -> None:
    if engine is None:
        return
    try:
        engine.stop()
    except Exception:
        pass


class SileroTTS(TTSBase):
    """https://github.com/snakers4/silero-models — модель v4_ru (голоса aidar, baya, kseniya, xenia, eugene).
    При первом запуске скачивается через torch.hub (~40 МБ) и кешируется."""
    name = "silero"

    def __init__(self, speaker: str = "aidar", sample_rate: int = 48000, device: str = "cpu"):
        _prepare_torch_cache()
        import torch  # noqa
        self.torch = torch
        self.model, _ = torch.hub.load(repo_or_dir="snakers4/silero-models", model="silero_tts",
                                       language="ru", speaker="v4_ru", trust_repo=True, verbose=False)
        self.model.to(torch.device(device))
        self.speaker = speaker
        self.sample_rate = sample_rate

    def synth(self, text: str, voice: Optional[str] = None):
        audio = self.model.apply_tts(text=text, speaker=voice or self.speaker, sample_rate=self.sample_rate,
                                     put_accent=True, put_yo=True)
        return audio.numpy()


class Pyttsx3TTS(TTSBase):
    """Голоса Windows (SAPI5). Для русского нужен установленный русский голос (напр. Microsoft Irina).

    COM-объект SAPI нельзя создавать в одном потоке и вызывать из другого.
    Поэтому ``pyttsx3.init()`` откладывается до потока воспроизведения ``Speaker._run``.
    В конструкторе только проверяется, что пакет импортируется, и запоминается имя голоса.
    """
    name = "pyttsx3"

    def __init__(self):
        import pyttsx3
        self._pyttsx3 = pyttsx3
        self.engine = None
        self.voice_id: Optional[str] = None
        self.voice_name = ""
        self.voice_gender = "male"
        self._owner_ident: Optional[int] = None
        self._com_initialized = False
        self._bound_output = None
        self._probe()

    def _probe(self) -> None:
        """Пробная проверка SAPI: движок создаётся и сразу отпускается, без шаринга COM."""
        com = _sapi_com_init()
        engine = None
        try:
            engine = self._pyttsx3.init()
            self.voice_id, self.voice_name, self.voice_gender = _pick_sapi_voice(engine)
            engine.setProperty("rate", 185)
        finally:
            _release_engine(engine)
            self.engine = None
            _sapi_com_uninit(com)

    def bind_to_current_thread(self) -> None:
        """Создать COM-движок в потоке, который будет вызывать ``runAndWait``."""
        ident = threading.get_ident()
        if self.engine is not None and self._owner_ident == ident:
            return
        if self.engine is not None and self._owner_ident != ident:
            log.debug("pyttsx3: движок был в другом потоке, пересоздаю")
            self.release_thread()
        self._com_initialized = _sapi_com_init()
        try:
            self.engine = self._pyttsx3.init()
            self._owner_ident = ident
            if self.voice_id:
                try:
                    self.engine.setProperty("voice", self.voice_id)
                except Exception as e:
                    log.debug("pyttsx3: голос %s не выставился: %s", self.voice_name, e)
            else:
                self.voice_id, self.voice_name, self.voice_gender = _pick_sapi_voice(self.engine)
            self.engine.setProperty("rate", 185)
        except Exception:
            self.release_thread()
            raise
        log.info("pyttsx3: движок готов в потоке %s, голос SAPI %s",
                 threading.current_thread().name, self.voice_name or "по умолчанию")

    def release_thread(self) -> None:
        engine = self.engine
        self.engine = None
        self._owner_ident = None
        _release_engine(engine)
        _sapi_com_uninit(self._com_initialized)
        self._com_initialized = False
        self._bound_output = None

    def follow_default_output(self, device_key) -> None:
        """SAPI запоминает устройство при создании движка. Смена default — пересоздать."""
        key = None if device_key in (None, "") else str(device_key)
        if self.engine is not None and self._bound_output == key:
            return
        if self.engine is not None:
            self.release_thread()
        self.bind_to_current_thread()
        self._bound_output = key

    def speak_direct(self, text: str):
        self.bind_to_current_thread()
        log.debug("pyttsx3: воспроизведение %r", text)
        try:
            self.engine.say(text)
            self.engine.runAndWait()
        except Exception:
            log.exception("pyttsx3: ошибка воспроизведения")
            raise
        log.debug("pyttsx3: воспроизведение завершено")

    def synth_to_wav(self, text: str, path: str) -> None:
        """Свести фразу в WAV, чтобы играть её общим путём sounddevice."""
        self.bind_to_current_thread()
        self.engine.save_to_file(text, path)
        self.engine.runAndWait()


class EdgeTTS(TTSBase):
    """Microsoft Edge online TTS (нужен интернет). Требует edge-tts и miniaudio для декодирования mp3."""
    name = "edge"

    def __init__(self, voice: str = "ru-RU-DmitryNeural"):
        import edge_tts  # noqa
        import miniaudio  # noqa
        self.voice = voice
        self.sample_rate = 24000

    def synth(self, text: str, voice: Optional[str] = None):
        import asyncio
        import edge_tts
        import miniaudio
        import numpy as np

        async def run():
            data = b""
            async for chunk in edge_tts.Communicate(text, self.voice).stream():
                if chunk["type"] == "audio":
                    data += chunk["data"]
            return data
        mp3 = asyncio.run(run())
        dec = miniaudio.decode(mp3, output_format=miniaudio.SampleFormat.FLOAT32, nchannels=1,
                               sample_rate=self.sample_rate)
        return np.frombuffer(dec.samples, dtype=np.float32)


def _log_tts_choice(tts: TTSBase) -> None:
    if tts.name == "pyttsx3":
        voice = getattr(tts, "voice_name", "") or "системный"
        gender = getattr(tts, "voice_gender", "") or ""
        extra = f", пол {gender}" if gender else ""
        log.info("Синтез речи: pyttsx3, голос SAPI %s%s", voice, extra)
        return
    if tts.name == "silero":
        log.info("Синтез речи: silero, голос %s", getattr(tts, "speaker", "") or "по умолчанию")
        return
    if tts.name == "edge":
        log.info("Синтез речи: edge, голос %s", getattr(tts, "voice", "") or "по умолчанию")
        return
    log.info("Синтез речи: %s", tts.name)


def make_tts(cfg: dict) -> TTSBase:
    order = [cfg.get("tts_engine", "silero"), "silero", "pyttsx3", "edge"]
    seen = set()
    for name in order:
        if name in seen or name == "none":
            if name == "none":
                break
            continue
        seen.add(name)
        try:
            if name == "silero":
                tts = SileroTTS(cfg.get("silero_speaker", "aidar"))
                _log_tts_choice(tts)
                return tts
            if name == "pyttsx3":
                import pyttsx3  # noqa: F401  — нет пакета, будет fallback
                tts = Pyttsx3TTS()
                _log_tts_choice(tts)
                return tts
            if name == "edge":
                tts = EdgeTTS(cfg.get("edge_voice", "ru-RU-DmitryNeural"))
                _log_tts_choice(tts)
                return tts
        except Exception as e:
            log.warning("TTS %s недоступен: %s", name, e)
    log.warning("Синтез речи отключён — сообщения диспетчера будут только текстом")
    tts = TTSBase()
    _log_tts_choice(tts)
    return tts


def _shared_lock(owner, name: str, fallback: Optional[threading.Lock] = None) -> threading.Lock:
    """Взять общий lock с объекта TTS или создать свой, если его ещё нет."""
    if fallback is not None:
        return fallback
    lock = getattr(owner, name, None)
    if isinstance(lock, type(threading.Lock())):
        return lock
    lock = threading.Lock()
    try:
        setattr(owner, name, lock)
    except Exception:
        pass
    return lock


class Speaker:
    """Очередь воспроизведения (диспетчер не перебивает сам себя и ждёт, пока отпущена тангента)."""

    def __init__(
        self,
        tts: TTSBase,
        cfg: dict,
        is_ptt_down: Callable[[], bool] = lambda: False,
        synth_lock: Optional[threading.Lock] = None,
        play_lock: Optional[threading.Lock] = None,
    ):
        self.tts = tts
        self.cfg = cfg
        self.q: "queue.Queue" = queue.Queue()
        self.is_ptt_down = is_ptt_down
        self.synth_lock = _shared_lock(tts, "synth_lock", synth_lock)
        self.play_lock = _shared_lock(tts, "play_lock", play_lock)
        self.busy = False
        self._stop = threading.Event()
        voice_name = getattr(tts, "voice_name", "") or ""
        if tts.name == "pyttsx3" and voice_name:
            log.info("Speaker: движок %s, голос SAPI %s", tts.name, voice_name)
        else:
            log.info("Speaker: движок %s", tts.name)
        self._thread = threading.Thread(target=self._run, name="tts", daemon=True)
        self._thread.start()

    def say(self, text: str, unit_type: str = "control"):
        if self._stop.is_set():
            return
        self.q.put((text, unit_type))

    def stop(self, timeout: float = 2.0) -> None:
        """Остановить поток воспроизведения и отпустить COM в том же потоке.

        ``engine.stop()`` с другого потока не вызываем: SAPI нельзя трогать вне ``_run``.
        Если сейчас идёт ``runAndWait``, ждём его окончания или ``timeout``.
        """
        self._stop.set()
        self.q.put(None)
        thread = getattr(self, "_thread", None)
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout)

    def _run(self):
        import time
        try:
            if isinstance(self.tts, Pyttsx3TTS):
                try:
                    self.tts.bind_to_current_thread()
                except Exception as e:
                    log.warning("pyttsx3: не удалось открыть движок в потоке воспроизведения: %s", e)
            while not self._stop.is_set():
                item = self.q.get()
                if item is None or self._stop.is_set():
                    break
                text, unit_type = item
                while self.is_ptt_down() and not self._stop.is_set():
                    time.sleep(0.1)
                if self._stop.is_set():
                    break
                self.busy = True
                try:
                    self._speak(text, unit_type)
                except Exception as e:
                    log.warning("Ошибка синтеза/воспроизведения: %s", e)
                finally:
                    self.busy = False
        finally:
            # speak_direct мог открыть движок позже, если стартовый bind не удался.
            if isinstance(self.tts, Pyttsx3TTS):
                self.tts.release_thread()

    def _speak(self, text: str, unit_type: str):
        if isinstance(self.tts, Pyttsx3TTS):
            log.debug("TTS: говорю через pyttsx3")
            # SAPI сам берёт текущее устройство Windows по умолчанию.
            # Явный output_device SAPI не умеет, поэтому тогда пишем WAV
            # и играем тем же выбором, что Silero и AI-радио.
            from .audio import resolve_output_device, windows_default_output_name
            device_key = None
            try:
                device_key = resolve_output_device(self.cfg.get("output_device"), self.cfg.get("host_api"))
            except Exception as e:
                log.debug("pyttsx3: устройство вывода: %s", e)
            spec = self.cfg.get("output_device")
            if spec not in (None, ""):
                self._speak_pyttsx3_file(text)
                return
            # SAPI сам играет в default Windows, но кэширует endpoint на время жизни движка.
            follow = windows_default_output_name() or device_key
            try:
                self.tts.follow_default_output(follow)
            except Exception as e:
                log.debug("pyttsx3: смена устройства: %s", e)
            self.tts.speak_direct(text)
            return
        # Тот же выбор, что и у портрета в окне: unit_voices, иначе silero_speaker.
        voice = speaking_voice(self.cfg, unit_type, "silero") if self.tts.name == "silero" else None
        with self.synth_lock:
            audio = self.tts.synth(text, voice)
        if audio is None:
            return
        sr = self.tts.sample_rate
        if self.cfg.get("radio_effect", True):
            from .radio_fx import radio_effect
            audio = radio_effect(audio, sr, float(self.cfg.get("radio_noise", 0.015)))
        from .audio import play_audio, resolve_output_device
        # Выбор устройства и воспроизведение под одной блокировкой с AI-радио:
        # иначе соседний поток успевает перечитать PortAudio, пока этот ещё не открыл выход.
        with self.play_lock:
            try:
                device = resolve_output_device(self.cfg.get("output_device"), self.cfg.get("host_api"))
            except Exception as e:
                log.error("Устройство вывода: %s — использую устройство по умолчанию", e)
                device = None
            play_audio(audio, sr, device=device)

    def _speak_pyttsx3_file(self, text: str) -> None:
        import tempfile
        import wave
        from pathlib import Path

        import numpy as np

        from .audio import play_audio, resolve_output_device

        handle = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
        handle.close()
        path = Path(handle.name)
        try:
            self.tts.synth_to_wav(text, str(path))
            with wave.open(str(path), "rb") as wav:
                sr = wav.getframerate()
                channels = wav.getnchannels()
                width = wav.getsampwidth()
                raw = wav.readframes(wav.getnframes())
            if width == 2:
                audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            else:
                audio = np.frombuffer(raw, dtype=np.uint8).astype(np.float32)
                audio = (audio - 128.0) / 128.0
            if channels > 1:
                audio = audio.reshape(-1, channels).mean(axis=1)
            with self.play_lock:
                device = resolve_output_device(self.cfg.get("output_device"), self.cfg.get("host_api"))
                play_audio(audio, sr, device=device)
        finally:
            try:
                path.unlink()
            except OSError:
                pass
