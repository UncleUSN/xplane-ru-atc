"""Выбор аудиоустройств и надёжная запись с микрофона (Windows: MME / DirectSound / WASAPI).

* Устройство задаётся индексом ИЛИ подстрокой имени (без учёта регистра), плюс предпочтение host API.
* Если 16 кГц/моно не поддерживается — открываем на родной частоте устройства и/или с его числом
  каналов, затем сводим в моно и передискретизируем в 16 кГц для распознавания.
* Понятные русские сообщения об ошибках (нет устройства, занято, запрет доступа к микрофону).
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from fractions import Fraction
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np

log = logging.getLogger(__name__)

TARGET_SR = 16000
# PortAudio перечитываем не чаще, чем перед фразой: этого хватает, чтобы
# смена динамиков на гарнитуру попала в следующую реплику без заметной паузы.
_REFRESH_MIN_S = 0.35
_pa_lock = threading.RLock()
_active_inputs = 0
_active_outputs = 0
_last_refresh = 0.0
_last_output_name: Optional[str] = None
HOSTAPI_ALIASES = {"wasapi": "wasapi", "mme": "mme", "directsound": "directsound", "ds": "directsound",
                   "wdm": "wdm-ks", "wdm-ks": "wdm-ks", "asio": "asio"}

PRIVACY_HINT = ("Проверьте доступ к микрофону: Параметры Windows → Конфиденциальность и защита → Микрофон → "
                "включите «Доступ к микрофону» и «Разрешить классическим приложениям доступ к микрофону».")


class MicError(RuntimeError):
    """Ошибка микрофона с понятным русским текстом."""


def _sd():
    try:
        import sounddevice as sd
        return sd
    except OSError as e:  # нет PortAudio
        raise MicError(f"Библиотека звука PortAudio не найдена ({e}). Переустановите: pip install --force-reinstall sounddevice")
    except ImportError:
        raise MicError("Не установлен пакет sounddevice: pip install sounddevice")


def _hostapi_name(sd, dev: Dict[str, Any]) -> str:
    try:
        return sd.query_hostapis(dev["hostapi"])["name"]
    except Exception:
        return "?"


def list_devices(kind: str = "input", sd=None) -> List[Dict[str, Any]]:
    """[{index, name, hostapi, channels, default_samplerate}] для устройств ввода/вывода."""
    sd = sd or _sd()
    key = "max_input_channels" if kind == "input" else "max_output_channels"
    out = []
    for i, d in enumerate(sd.query_devices()):
        if d.get(key, 0) > 0:
            out.append({"index": i, "name": d["name"], "hostapi": _hostapi_name(sd, d),
                        "channels": int(d[key]), "default_samplerate": float(d.get("default_samplerate") or 0)})
    return out


def _hostapi_matches(api_name: str, pref: Optional[str]) -> bool:
    if not pref:
        return True
    p = HOSTAPI_ALIASES.get(pref.strip().lower(), pref.strip().lower())
    return p in api_name.lower().replace(" ", "")  # "Windows WASAPI", "MME", "Windows DirectSound"


def _note_input_locked(delta: int) -> None:
    global _active_inputs
    _active_inputs = max(0, _active_inputs + int(delta))


def _note_output_locked(delta: int) -> None:
    global _active_outputs
    _active_outputs = max(0, _active_outputs + int(delta))


def note_input_stream(delta: int) -> None:
    """Учёт открытых потоков записи: переинициализация PortAudio их рвёт."""
    with _pa_lock:
        _note_input_locked(delta)


def note_output_stream(delta: int) -> None:
    with _pa_lock:
        _note_output_locked(delta)


def portaudio_lock():
    """Общая блокировка PortAudio: открытие потока и переинициализация не пересекаются."""
    return _pa_lock


def active_input_streams() -> int:
    with _pa_lock:
        return _active_inputs


def active_output_streams() -> int:
    with _pa_lock:
        return _active_outputs


def refresh_portaudio(sd=None, *, force: bool = False) -> bool:
    """Перечитать список устройств PortAudio, если нет открытых потоков.

    ``Pa_Initialize`` кэширует и список, и устройство по умолчанию. Повторный
    ``_terminate``/``_initialize`` обновляет кэш, но закрывает любой живой
    ``InputStream`` тангенты. Поэтому переинициализация только когда запись
    и воспроизведение уже остановлены. Пока микрофон открыт, default endpoint
    берём у Windows Core Audio и сопоставляем с уже известным списком.
    """
    global _last_refresh
    sd = sd or _sd()
    with _pa_lock:
        return _refresh_portaudio_locked(sd, force=force)


def _refresh_portaudio_locked(sd, *, force: bool = False) -> bool:
    """То же, что ``refresh_portaudio``, но вызывающий уже держит ``_pa_lock``."""
    global _last_refresh
    if _active_inputs or _active_outputs:
        return False
    now = time.monotonic()
    if not force and now - _last_refresh < _REFRESH_MIN_S:
        return False
    terminate = getattr(sd, "_terminate", None)
    initialize = getattr(sd, "_initialize", None)
    if not callable(terminate) or not callable(initialize):
        _last_refresh = now
        return False
    try:
        terminate()
        initialize()
    except Exception as e:
        log.warning("Не удалось обновить список аудиоустройств: %s", e)
        return False
    _last_refresh = now
    return True


def windows_default_output_name() -> Optional[str]:
    """Имя текущего устройства вывода Windows (WASAPI), без PortAudio.

    Нужно, чтобы смена динамиков на гарнитуру была видна даже когда
    микрофонный поток не даёт переинициализировать PortAudio.
    """
    if sys.platform != "win32":
        return None
    try:
        return _windows_default_render_name()
    except Exception as e:
        log.debug("WASAPI default output: %s", e)
        return None


def _com_release(obj) -> None:
    if not obj:
        return
    try:
        import ctypes
        from ctypes import POINTER, c_void_p
        vtbl = ctypes.cast(obj, POINTER(c_void_p))[0]
        fn = ctypes.cast(vtbl, POINTER(c_void_p))[2]
        release = ctypes.WINFUNCTYPE(ctypes.c_ulong, c_void_p)(fn)
        release(obj)
    except Exception:
        pass


def _windows_default_render_name() -> Optional[str]:
    import ctypes
    from ctypes import POINTER, byref, c_void_p, wintypes

    ole32 = ctypes.windll.ole32
    ole32.CoInitialize.argtypes = [c_void_p]
    ole32.CoInitialize.restype = ctypes.HRESULT
    hr_init = int(ole32.CoInitialize(None))
    # S_OK = 0, S_FALSE = 1: этот вызов должен быть уравновешен CoUninitialize.
    # RPC_E_CHANGED_MODE: поток уже в другой модели COM, чужой init не трогаем.
    should_uninit = hr_init in (0, 1)
    if hr_init < 0 and hr_init != -2147417850:  # RPC_E_CHANGED_MODE
        return None

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", wintypes.BYTE * 8),
        ]

    def _guid(text: str) -> GUID:
        import uuid
        parsed = uuid.UUID(text)
        data = parsed.bytes_le
        guid = GUID()
        ctypes.memmove(ctypes.byref(guid), data, 16)
        return guid

    cls_enum = _guid("BCDE0395-E52F-467C-8E3D-C4579291692E")
    iid_enum = _guid("A95664D2-9614-4F35-A746-DE8DB63617E6")
    fmtid = _guid("A45C254E-DF1C-4EFD-8020-67D146A850E0")

    class PROPERTYKEY(ctypes.Structure):
        _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]

    class PROPVARIANT(ctypes.Structure):
        # x64: заголовок 8 байт и объединение 16 байт. Указатель строки лежит в начале объединения.
        _fields_ = [
            ("vt", wintypes.USHORT),
            ("wReserved1", wintypes.USHORT),
            ("wReserved2", wintypes.USHORT),
            ("wReserved3", wintypes.USHORT),
            ("pwszVal", ctypes.c_void_p),
            ("pad", ctypes.c_byte * 8),
        ]

    enumerator = c_void_p()
    device = c_void_p()
    store = c_void_p()
    value = PROPVARIANT()
    name = None
    try:
        ole32.CoCreateInstance.argtypes = [
            POINTER(GUID), c_void_p, wintypes.DWORD, POINTER(GUID), POINTER(c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.HRESULT
        hr = ole32.CoCreateInstance(byref(cls_enum), None, 1, byref(iid_enum), byref(enumerator))
        if hr != 0 or not enumerator:
            return None

        def _vtbl(obj, index, restype, *argtypes):
            vtbl = ctypes.cast(obj, POINTER(c_void_p))[0]
            fn = ctypes.cast(vtbl, POINTER(c_void_p))[index]
            proto = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
            return proto(fn)

        # GetDefaultAudioEndpoint(eRender=0, eConsole=0)
        get_default = _vtbl(enumerator, 4, ctypes.HRESULT, ctypes.c_int, ctypes.c_int, POINTER(c_void_p))
        hr = get_default(enumerator, 0, 0, byref(device))
        if hr != 0 or not device:
            return None
        open_store = _vtbl(device, 4, ctypes.HRESULT, wintypes.DWORD, POINTER(c_void_p))
        hr = open_store(device, 0, byref(store))  # STGM_READ
        if hr != 0 or not store:
            return None
        key = PROPERTYKEY(fmtid, 14)  # PKEY_Device_FriendlyName
        get_value = _vtbl(store, 5, ctypes.HRESULT, POINTER(PROPERTYKEY), POINTER(PROPVARIANT))
        hr = get_value(store, byref(key), byref(value))
        if hr == 0 and value.vt == 31 and value.pwszVal:  # VT_LPWSTR
            name = ctypes.wstring_at(value.pwszVal)
        return name or None
    finally:
        try:
            ole32.PropVariantClear(byref(value))
        except Exception:
            pass
        _com_release(store)
        _com_release(device)
        _com_release(enumerator)
        if should_uninit:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


def _device_name(sd, index: Optional[int]) -> str:
    try:
        if index is None:
            info = sd.query_devices(kind="output")
        else:
            info = sd.query_devices(index)
        return str(info.get("name") or index)
    except Exception:
        return "устройство по умолчанию" if index is None else str(index)


def _log_output_device(name: str) -> None:
    global _last_output_name
    text = " ".join(str(name or "").split()) or "устройство по умолчанию"
    if text == _last_output_name:
        return
    _last_output_name = text
    log.info("Устройство вывода: %s", text)


def _names_match_score(want: str, name: str) -> int:
    """Сопоставить имя Core Audio с PortAudio, включая обрезку MME до 31 символа."""
    if not want or not name:
        return 0
    if want == name:
        return 3
    if want in name or name in want:
        return 2
    # MME отдаёт не больше 31 символа, WASAPI — полное имя. Кириллица тоже режется по символам.
    want31 = want[:31]
    name31 = name[:31]
    if want31 and name31 and (want31 == name31 or want.startswith(name31) or name.startswith(want31)):
        return 2
    return 0


def _match_output_by_name(sd, needle: str, hostapi: Optional[str] = None) -> Optional[int]:
    want = " ".join(str(needle or "").lower().split())
    if not want:
        return None
    best = None
    best_score = -1
    for item in list_devices("output", sd):
        name = " ".join(str(item["name"] or "").lower().split())
        if not name:
            continue
        score = _names_match_score(want, name)
        if score <= 0:
            continue
        if hostapi and _hostapi_matches(item["hostapi"], hostapi):
            score += 2
        elif "wasapi" in str(item["hostapi"]).lower():
            score += 1
        if score > best_score:
            best_score = score
            best = int(item["index"])
    return best


def _portaudio_default_output(sd, hostapi: Optional[str] = None) -> Optional[int]:
    if hostapi:
        try:
            for api in sd.query_hostapis():
                if _hostapi_matches(api["name"], hostapi):
                    idx = api.get("default_output_device", -1)
                    if idx is not None and int(idx) >= 0:
                        return int(idx)
        except Exception:
            pass
    try:
        info = sd.query_devices(kind="output")
        # sounddevice кладёт индекс в default.device или отдаёт сам словарь устройства.
        index = info.get("index") if isinstance(info, dict) else None
        if index is None:
            default = getattr(sd, "default", None)
            pair = getattr(default, "device", None)
            if isinstance(pair, (list, tuple)) and len(pair) >= 2 and pair[1] is not None:
                index = pair[1]
        if index is not None and int(index) >= 0:
            return int(index)
    except Exception:
        pass
    devices = list_devices("output", sd)
    return int(devices[0]["index"]) if devices else None


def resolve_output_device(
    spec: Union[None, int, str] = None,
    hostapi: Optional[str] = None,
    sd=None,
    *,
    windows_name: Optional[str] = None,
) -> Optional[int]:
    """Индекс устройства вывода для очередной фразы.

    ``spec is None`` — текущее системное устройство по умолчанию, с учётом
    смены динамиков и гарнитуры на лету. Заданное имя или индекс, которого
    больше нет, даёт предупреждение и откат на текущее устройство по умолчанию.
    """
    sd = sd or _sd()
    # Имя endpoint читаем до блокировки PortAudio: COM не должен держать открытие потоков.
    endpoint = windows_name if windows_name is not None else windows_default_output_name()
    with _pa_lock:
        _refresh_portaudio_locked(sd)
        chosen: Optional[int] = None
        if spec is None or (isinstance(spec, str) and spec.strip() == ""):
            if endpoint:
                chosen = _match_output_by_name(sd, endpoint, hostapi)
            if chosen is None:
                chosen = _portaudio_default_output(sd, hostapi)
        else:
            try:
                chosen = resolve_device(spec, "output", hostapi, sd)
            except MicError as e:
                log.warning("Устройство вывода «%s» не найдено (%s) — беру текущее по умолчанию", spec, e)
                chosen = None
            except Exception as e:
                log.warning("Устройство вывода «%s» недоступно (%s) — беру текущее по умолчанию", spec, e)
                chosen = None
            if chosen is None:
                if endpoint:
                    chosen = _match_output_by_name(sd, endpoint, hostapi)
                if chosen is None:
                    chosen = _portaudio_default_output(sd, hostapi)
        _log_output_device(_device_name(sd, chosen))
        return chosen


def resolve_device(spec: Union[None, int, str], kind: str = "input", hostapi: Optional[str] = None,
                   sd=None) -> Optional[int]:
    """Индекс устройства по индексу/подстроке имени (+ предпочтение host API). None = устройство по умолчанию."""
    sd = sd or _sd()
    devs = list_devices(kind, sd)
    if not devs:
        raise MicError("В системе не найдено ни одного устройства " +
                       ("записи (микрофона). Подключите гарнитуру и проверьте Панель управления → Звук → Запись."
                        if kind == "input" else "воспроизведения."))
    if spec is None or (isinstance(spec, str) and spec.strip() == ""):
        if hostapi:   # устройство по умолчанию выбранного host API
            for api_idx, api in enumerate(sd.query_hostapis()):
                if _hostapi_matches(api["name"], hostapi):
                    key = "default_input_device" if kind == "input" else "default_output_device"
                    idx = api.get(key, -1)
                    if idx is not None and idx >= 0:
                        log.info("Аудио (%s): устройство по умолчанию %s: [%d] %s", kind, api["name"], idx,
                                 sd.query_devices(idx)["name"])
                        return int(idx)
        return None
    if isinstance(spec, int) or (isinstance(spec, str) and spec.strip().isdigit()):
        idx = int(spec)
        match = [d for d in devs if d["index"] == idx]
        if not match:
            raise MicError(f"Устройство с индексом {idx} не найдено или не является устройством "
                           f"{'записи' if kind == 'input' else 'вывода'}. Список: python tools/mictest.py --list")
        log.info("Аудио (%s): [%d] %s (%s)", kind, idx, match[0]["name"], match[0]["hostapi"])
        return idx
    needle = str(spec).strip().lower()
    cands = [d for d in devs if needle in d["name"].lower()]
    if not cands:
        names = "; ".join(f"[{d['index']}] {d['name']}" for d in devs)
        raise MicError(f"Не найдено устройство, содержащее «{spec}». Доступные: {names}")
    pref = [d for d in cands if _hostapi_matches(d["hostapi"], hostapi)] if hostapi else cands
    chosen = (pref or cands)[0]
    if hostapi and not pref:
        log.warning("Устройство «%s» с host API %s не найдено, беру %s", spec, hostapi, chosen["hostapi"])
    log.info("Аудио (%s): [%d] %s (%s, %d кан., %.0f Гц)", kind, chosen["index"], chosen["name"],
             chosen["hostapi"], chosen["channels"], chosen["default_samplerate"])
    return chosen["index"]


def resample_to(audio: np.ndarray, sr_from: int, sr_to: int = TARGET_SR) -> np.ndarray:
    """Передискретизация (scipy.signal.resample_poly, иначе линейная интерполяция). float32 на выходе."""
    x = np.asarray(audio, dtype=np.float32).flatten()
    if sr_from == sr_to or x.size == 0:
        return x
    try:
        from scipy.signal import resample_poly
        fr = Fraction(sr_to, int(sr_from)).limit_denominator(1000)
        return resample_poly(x, fr.numerator, fr.denominator).astype(np.float32)
    except ImportError:
        n = int(round(x.size * sr_to / sr_from))
        return np.interp(np.linspace(0, x.size - 1, n), np.arange(x.size), x).astype(np.float32)


def to_mono(frames: np.ndarray) -> np.ndarray:
    a = np.asarray(frames)
    if a.ndim == 2 and a.shape[1] > 1:
        return a.astype(np.float32).mean(axis=1)
    return a.astype(np.float32).flatten()


def explain_error(e: Exception, device_desc: str = "") -> str:
    msg = str(e)
    low = msg.lower()
    where = f" ({device_desc})" if device_desc else ""
    if "-9985" in msg or "unavailable" in low or "busy" in low or "in use" in low:
        return (f"Микрофон занят другим приложением{where} (Discord, Teams, браузер или эксклюзивный режим). "
                "Закройте его или в свойствах устройства записи → Дополнительно снимите «Разрешить приложениям "
                "использовать устройство в монопольном режиме».")
    if "-9999" in msg or "unanticipated host error" in low or "access" in low or "denied" in low:
        return f"Windows не дал доступ к микрофону{where}. " + PRIVACY_HINT
    if "-9996" in msg or "invalid device" in low or "no default" in low:
        return (f"Устройство записи не найдено{where}. Подключите гарнитуру, назначьте её устройством записи по "
                "умолчанию (Параметры → Система → Звук → Ввод) или укажите voice.input_device в config.yaml.")
    if "-9997" in msg or "sample rate" in low:
        return f"Устройство не поддерживает частоту дискретизации{where}: {msg}"
    if "-9998" in msg or "channels" in low:
        return f"Устройство не поддерживает число каналов{where}: {msg}"
    return f"Ошибка микрофона{where}: {msg}"


class Recorder:
    """Запись с микрофона, пока нажата тангента. Возвращает int16 моно 16 кГц."""

    def __init__(self, device: Union[None, int, str] = None, hostapi: Optional[str] = None, sd=None):
        self.spec = device
        self.hostapi = hostapi
        self._sd = sd
        self.frames: List[np.ndarray] = []
        self.stream = None
        self.sr = TARGET_SR
        self.channels = 1
        self.device_index: Optional[int] = None
        self._resolved = False
        self.last_peak = 0.0

    @property
    def sd(self):
        if self._sd is None:
            self._sd = _sd()
        return self._sd

    def describe(self) -> str:
        try:
            d = self.sd.query_devices(self.device_index if self.device_index is not None else None, "input")
            return f"[{self.device_index if self.device_index is not None else 'по умолч.'}] {d['name']}"
        except Exception:
            return str(self.spec or "устройство по умолчанию")

    def _candidates(self) -> List[Tuple[int, int]]:
        sd = self.sd
        try:
            info = sd.query_devices(self.device_index, "input")
        except Exception as e:
            raise MicError(explain_error(e, str(self.spec or "по умолчанию")))
        if int(info.get("max_input_channels", 0)) < 1:
            raise MicError(f"«{info['name']}» не является устройством записи. Список: python tools/mictest.py --list")
        native = int(round(float(info.get("default_samplerate") or 0))) or 48000
        maxch = max(1, int(info.get("max_input_channels", 1)))
        cands = [(TARGET_SR, 1), (native, 1), (native, min(maxch, 2)), (native, maxch), (48000, 1), (44100, 1)]
        seen, out = set(), []
        for c in cands:
            if c not in seen:
                seen.add(c)
                out.append(c)
        return out

    def _resolve(self):
        if not self._resolved:
            self.device_index = resolve_device(self.spec, "input", self.hostapi, self.sd)
            self._resolved = True

    def start(self):
        sd = self.sd
        self._resolve()
        self.frames = []

        def cb(indata, frames, t, status):
            self.frames.append(indata.copy())

        last_err: Optional[Exception] = None
        for sr, ch in self._candidates():
            stream = None
            # Счётчик поднимаем до открытия: иначе другой поток успевает
            # сделать _terminate, пока InputStream ещё создаётся.
            with _pa_lock:
                note_held = False
                try:
                    try:
                        sd.check_input_settings(device=self.device_index, samplerate=sr, channels=ch, dtype="int16")
                    except AttributeError:
                        pass
                    _note_input_locked(1)
                    note_held = True
                    stream = sd.InputStream(samplerate=sr, channels=ch, dtype="int16", device=self.device_index,
                                            callback=cb)
                    stream.start()
                except Exception as e:  # PortAudioError / ValueError
                    last_err = e
                    if note_held:
                        _note_input_locked(-1)
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
                    log.debug("Микрофон: %d Гц / %d кан. не подошло: %s", sr, ch, e)
                    continue
            self.stream, self.sr, self.channels = stream, sr, ch
            if (sr, ch) != (TARGET_SR, 1):
                log.info("Микрофон открыт на %d Гц, %d кан. (сведение в моно и пересчёт в 16 кГц)", sr, ch)
            return
        raise MicError(explain_error(last_err or RuntimeError("не удалось открыть"), self.describe()))

    def stop(self) -> np.ndarray:
        if self.stream:
            with _pa_lock:
                try:
                    self.stream.stop()
                    self.stream.close()
                finally:
                    self.stream = None
                    _note_input_locked(-1)
        if not self.frames:
            return np.zeros(0, dtype=np.int16)
        mono = to_mono(np.concatenate(self.frames, axis=0))
        audio = resample_to(mono, self.sr, TARGET_SR)
        self.last_peak = float(np.max(np.abs(audio))) / 32768.0 if audio.size else 0.0
        if audio.size > TARGET_SR * 0.3 and self.last_peak == 0.0:
            log.warning("Микрофон пишет абсолютную тишину — вероятно, запрещён доступ. %s", PRIVACY_HINT)
        return np.clip(audio, -32768, 32767).astype(np.int16)


def play_audio(audio: np.ndarray, sr: int, device=None, timeout_extra: float = 1.5) -> None:
    """Проигрывает звук на устройстве в его родной частоте и никогда не зависает.

    Некоторые USB-гарнитуры под Windows (особенно через WASAPI) молча принимают
    «чужую» частоту, но поток так и не завершается, и sd.wait() висит вечно.
    Поэтому: всегда пересчитываем в default_samplerate устройства, ждём с таймаутом
    и принудительно останавливаем поток.
    """
    sd = _sd()
    data = np.asarray(audio, dtype=np.float32)
    if data.dtype != np.float32:
        data = data.astype(np.float32)
    with _pa_lock:
        try:
            native = int(sd.query_devices(device, "output")["default_samplerate"])
        except Exception:
            native = sr
        if native and native != sr:
            data = resample_to(data, sr, native).astype(np.float32)
            sr = native
        duration = len(data) / float(sr) if sr else 0.0
        _note_output_locked(1)
        try:
            sd.play(data, sr, device=device)
        except Exception:
            _note_output_locked(-1)
            raise
    deadline = time.monotonic() + duration + timeout_extra
    try:
        while time.monotonic() < deadline:
            stream = sd.get_stream()
            if stream is None or not stream.active:
                return
            time.sleep(0.05)
        log.warning("Воспроизведение не завершилось само за %.1f с — останавливаю поток (устройство: %s)",
                    duration + timeout_extra, device)
    except Exception:
        time.sleep(max(0.0, deadline - time.monotonic()))
    finally:
        with _pa_lock:
            try:
                sd.stop()
            except Exception:
                pass
            _note_output_locked(-1)
