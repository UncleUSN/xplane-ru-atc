"""Клиент UDP-протокола v1: программа -> плагин ``ru-atc-traffic``.

Числа — из ``plugin/protocol/v1/constants.json``. Сокет только IPv4 и только
петля. Пока нет ``hello_ack`` с ``v_ok``, команды бортов не уходят. Длинная
пачка режется на части с одним ``seq``. Тишина дольше таймаута — снова
``hello``, свой ``session`` и счётчик ``seq`` не сбрасываются.
Занятый свой порт не подменяется: bind повторяется раз в секунду.
ICMP «порт закрыт» на Windows не останавливает приём.
"""
from __future__ import annotations

import copy
import errno
import json
import logging
import re
import secrets
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Iterator

log = logging.getLogger(__name__)

# Windows: ICMP port unreachable приходит следующим recvfrom/sendto как 10054.
_WSAECONNRESET = 10054
_WSAECONNREFUSED = 10061
_WSAEWOULDBLOCK = 10035
# SIO_UDP_CONNRESET = _WSAIOW(IOC_VENDOR, 12). False — не превращать ICMP в ошибку.
# socket.ioctl() этот код не принимает (ValueError), поэтому ниже WSAIoctl.
_SIO_UDP_CONNRESET = 0x9800000C
# Подряд идущие 10054 не должны крутить recvfrom, пока не зависнет закрытие.
UDP_RESET_READS = 32

_CONSTANTS: dict | None = None
_SCHEMA: dict | None = None
_SESSION_RE: re.Pattern[str] | None = None

_STRIP = {"v", "op", "seq", "session", "part", "parts"}
_SPAWN_REQUIRED = ("id", "icao_type", "callsign", "lat", "lon", "alt_ft", "heading")


class PacketTooLarge(Exception):
    """Кадр не входит в лимит даже после разреза на ``max_parts``."""


class SeqWindow:
    """Окно ``seq``: ``delta = (new - last) mod modulus``, ширина ``seq_window``.

    Повтор того же номера принимается, только если это ещё не виденная часть.
    Другое ``parts`` у того же ``seq`` — не окно, а ``bad_parts``.
    """

    def __init__(self, modulus: int, window: int) -> None:
        self.modulus = modulus
        self.window = window
        self.last: int | None = None
        self.seen: dict[int, set[int]] = {}
        self.expected: dict[int, int] = {}

    def reset(self) -> None:
        self.last = None
        self.seen.clear()
        self.expected.clear()

    def check(self, seq: int, part: int = 1, parts: int = 1) -> str:
        """``accept``, ``drop`` или ``bad_parts``. Состояние не меняет."""
        if self.last is None:
            return "accept"
        delta = (seq - self.last) % self.modulus
        if delta == 0:
            if self.expected.get(seq) not in (None, parts):
                return "bad_parts"
            if part in self.seen.get(seq, set()):
                return "drop"
            return "accept"
        if 0 < delta < self.window:
            return "accept"
        return "drop"

    def accept(self, seq: int, part: int = 1, parts: int = 1) -> str:
        verdict = self.check(seq, part, parts)
        if verdict != "accept":
            return verdict
        if self.last is None or (seq - self.last) % self.modulus != 0:
            self.seen.clear()
            self.expected.clear()
            self.last = seq
        self.seen.setdefault(seq, set()).add(part)
        self.expected.setdefault(seq, parts)
        return "accept"


def protocol_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "plugin" / "protocol" / "v1"


def load_constants() -> dict:
    global _CONSTANTS
    if _CONSTANTS is None:
        _CONSTANTS = json.loads((protocol_dir() / "constants.json").read_text(encoding="utf-8"))
    return _CONSTANTS


def load_schema() -> dict:
    global _SCHEMA
    if _SCHEMA is None:
        _SCHEMA = json.loads((protocol_dir() / "envelope.schema.json").read_text(encoding="utf-8"))
    return _SCHEMA


def session_re() -> re.Pattern[str]:
    global _SESSION_RE
    if _SESSION_RE is None:
        length = load_constants()["session_hex_len"]
        _SESSION_RE = re.compile(rf"^[0-9a-f]{{{length}}}$")
    return _SESSION_RE


def is_session(value) -> bool:
    return isinstance(value, str) and session_re().fullmatch(value) is not None


def is_number(value) -> bool:
    return type(value) in (int, float)


def traffic_defaults() -> dict:
    """Ключи ``traffic`` в config.yaml. Порты не скопированы вручную."""
    constants = load_constants()
    return {
        "enabled": False,
        "plugin_host": constants["host"],
        "plugin_port": constants["plugin_port"],
        "listen_port": constants["brain_port"],
        # false — приглушить штатный ATC и вернуть исходные значения при выходе.
        # true — громкость радио и ATIS не менять.
        "leave_stock_atc": False,
        # Минимальная дистанция на финале, км. Пустое и кривое значение
        # загрузчик конфига возвращает к 5.
        "final_separation_km": 5.0,
        # Плотность AI-трафика, проценты. 0 — рейсов нет, 100 — базовый
        # профиль часа, 200 — вдвое плотнее. Вне 0..200 загрузчик обрежет.
        # Дробное значение округляется; строго между 0 и 0.5 становится 1.
        "density_percent": 100,
        # Потолок одновременных AI-бортов сессии. Протокол пускает до 63,
        # рабочий лимит ниже: дальние уступают ближайшим к игроку.
        "max_aircraft": 12,
    }


def new_session() -> str:
    length = load_constants()["session_hex_len"]
    return secrets.token_hex(length // 2)


def encode_datagram(message: dict) -> bytes:
    """Компактный UTF-8 без BOM и без ``\\uXXXX`` для не-ASCII."""
    payload = json.dumps(
        message, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
    ).encode("utf-8")
    if not payload.startswith(b"{") or b"\x00" in payload:
        raise ValueError("кадр протокола собран неверно")
    return payload


def _reject_nonstandard(text: str):
    raise json.JSONDecodeError("NaN and Infinity are not JSON", text, 0)


_DECODER = json.JSONDecoder(parse_constant=_reject_nonstandard)


def _try_object(payload: bytes) -> dict | None:
    if b"\x00" in payload:
        return None
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None
    try:
        value, end = _DECODER.raw_decode(text)
    except json.JSONDecodeError:
        return None
    if text[end:].strip(" \t\r\n"):
        return None
    if not isinstance(value, dict):
        return None
    return value


def inspect_payload(payload: bytes, constants: dict | None = None) -> tuple[str | None, dict | None]:
    """Шаги 1–4 разбора. Код ошибки и, если JSON прочитался, объект.

    При ``too_large`` и ``nul`` объект всё равно возвращается, если его
    удалось прочитать: из него берут ``session`` для ответа, кадр не применяют.
    """
    constants = constants or load_constants()
    if len(payload) > constants["max_packet_bytes"]:
        return "too_large", _try_object(payload)
    if b"\x00" in payload:
        return "nul", _try_object(payload)
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return "bad_utf8", None
    if not text.startswith("{"):
        return "bad_json", None
    try:
        value, end = _DECODER.raw_decode(text)
    except json.JSONDecodeError:
        return "bad_json", None
    if text[end:].strip(" \t\r\n"):
        return "bad_json", None
    if not isinstance(value, dict):
        return "bad_json", None
    return None, value


def valid_seq(value, constants: dict | None = None) -> int | None:
    constants = constants or load_constants()
    if type(value) is int and 1 <= value <= constants["seq_modulus"] - 1:
        return value
    return None


def loopback_host(host: str, constants: dict | None = None) -> str:
    """v1 ходит только на петлю. Имя ``localhost`` — это тот же адрес, без DNS."""
    constants = constants or load_constants()
    name = (host or "").strip()
    if name.lower() == "localhost":
        name = constants["host"]
    if name != constants["host"]:
        raise ValueError(f"протокол v1 ходит только на {constants['host']}")
    return name


def _merge_pose(stored: dict, body: dict) -> None:
    """Поза для повторного spawn. Огни сливаются, а не заменяются целиком."""
    for key, value in body.items():
        if key == "lights" and isinstance(value, dict) and isinstance(stored.get("lights"), dict):
            stored["lights"] = {**stored["lights"], **value}
        else:
            stored[key] = value


def command_body(fields: dict) -> dict:
    if not isinstance(fields, dict) or not isinstance(fields.get("id"), str):
        raise ValueError("у команды борта нужен id")
    return {key: value for key, value in fields.items() if key not in _STRIP}


def _group_by_id(messages: list[dict]) -> list[list[dict]]:
    groups: list[list[dict]] = []
    index: dict[str, int] = {}
    for message in messages:
        ident = message.get("id")
        if not isinstance(ident, str):
            groups.append([message])
            continue
        slot = index.get(ident)
        if slot is None:
            index[ident] = len(groups)
            groups.append([message])
        else:
            groups[slot].append(message)
    return groups


def _inner(body: dict) -> dict:
    return {key: value for key, value in body.items() if key not in _STRIP or key == "op"}


def split_commands(
    messages: list[dict],
    *,
    seq: int,
    session: str,
    max_packet_bytes: int,
    max_parts: int,
    version: int,
) -> list[dict]:
    """Один такт — один ``seq``. Не влезло в датаграмму — части ``batch``.

    Команды одного ``id`` остаются в одной части и в своём порядке.
    Один элемент ``msgs`` пополам не режется.
    """
    groups = _group_by_id(messages)
    if not groups:
        return []

    def flatten(chosen: list[list[dict]]) -> list[dict]:
        return [item for group in chosen for item in group]

    def single(bodies: list[dict]) -> dict:
        if len(bodies) == 1:
            message = {"v": version, "seq": seq, "session": session}
            message.update(_inner(bodies[0]))
            return message
        return {
            "v": version,
            "op": "batch",
            "seq": seq,
            "session": session,
            "msgs": [_inner(body) for body in bodies],
        }

    def multi(bodies: list[dict], part: int, parts: int) -> dict:
        return {
            "v": version,
            "op": "batch",
            "seq": seq,
            "session": session,
            "part": part,
            "parts": parts,
            "msgs": [_inner(body) for body in bodies],
        }

    def size(message: dict) -> int:
        return len(encode_datagram(message))

    if size(single(flatten(groups))) <= max_packet_bytes:
        return [single(flatten(groups))]

    for group in groups:
        if size(multi(group, 1, 2)) > max_packet_bytes:
            raise PacketTooLarge(str(group[0].get("id", "")))

    bins: list[list[list[dict]]] = []
    current: list[list[dict]] = []
    for group in groups:
        trial = current + [group]
        if current and size(multi(flatten(trial), 1, 2)) > max_packet_bytes:
            bins.append(current)
            current = [group]
        else:
            current = trial
    if current:
        bins.append(current)
    if len(bins) > max_parts:
        raise PacketTooLarge("max_parts")
    total = len(bins)
    return [multi(flatten(bucket), index, total) for index, bucket in enumerate(bins, start=1)]


def _as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "да"}
    return bool(value)


def udp_would_block(exc: BaseException) -> bool:
    if isinstance(exc, BlockingIOError):
        return True
    if not isinstance(exc, OSError):
        return False
    errno = getattr(exc, "errno", None)
    if errno in (socket.EAGAIN, socket.EWOULDBLOCK, getattr(socket, "WSAEWOULDBLOCK", _WSAEWOULDBLOCK)):
        return True
    return getattr(exc, "winerror", None) == getattr(socket, "WSAEWOULDBLOCK", _WSAEWOULDBLOCK)


def _closed_errnos() -> set[int]:
    """Номера «порт закрыт». На Linux 111/104 лежат в ``errno``, не в ``socket``."""
    closed = {
        errno.ECONNRESET,
        errno.ECONNREFUSED,
        _WSAECONNRESET,
        _WSAECONNREFUSED,
    }
    for name in ("ECONNREFUSED", "ECONNRESET", "WSAECONNRESET", "WSAECONNREFUSED"):
        value = getattr(socket, name, None)
        if isinstance(value, int):
            closed.add(value)
    return closed


def udp_icmp_unreachable(exc: BaseException) -> bool:
    """Windows поднимает WSAECONNRESET 10054, когда ICMP говорит, что порт закрыт.

    На Linux тот же ICMP для неподключённого UDP обычно молчит, а если сокет
    всё же сообщил, это ``ConnectionRefusedError`` / ``ConnectionResetError``
    или голый ``OSError`` с ``errno.ECONNREFUSED`` / ``errno.ECONNRESET``.
    """
    if isinstance(exc, (ConnectionResetError, ConnectionRefusedError)):
        return True
    if not isinstance(exc, OSError):
        return False
    if getattr(exc, "winerror", None) in (_WSAECONNRESET, _WSAECONNREFUSED):
        return True
    return getattr(exc, "errno", None) in _closed_errnos()


def _wsaioctl_set_connreset(sock: socket.socket, enabled: bool) -> None:
    """WSAIoctl(SIO_UDP_CONNRESET). socket.ioctl() этот код не умеет и кидает ValueError."""
    import ctypes
    from ctypes import wintypes

    ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
    ioctl = ws2.WSAIoctl
    ioctl.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    ioctl.restype = ctypes.c_int
    flag = wintypes.DWORD(1 if enabled else 0)
    returned = wintypes.DWORD(0)
    result = ioctl(
        sock.fileno(),
        _SIO_UDP_CONNRESET,
        ctypes.byref(flag),
        ctypes.sizeof(flag),
        None,
        0,
        ctypes.byref(returned),
        None,
        None,
    )
    if result != 0:
        err = ctypes.get_last_error()
        raise OSError(err, f"WSAIoctl(SIO_UDP_CONNRESET) -> {err}")


def configure_udp_socket(sock: socket.socket, recv_buffer: int) -> None:
    """Буферы не меньше договора. ``SO_REUSEADDR`` не ставим: на Windows он отдаёт порт."""
    buf = int(recv_buffer)
    for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
        try:
            sock.setsockopt(socket.SOL_SOCKET, option, buf)
        except OSError:
            log.warning("буфер сокета не выставлен")
    if sys.platform == "win32":
        try:
            _wsaioctl_set_connreset(sock, False)
        except (OSError, AttributeError, ValueError):
            log.debug("не удалось выключить SIO_UDP_CONNRESET", exc_info=True)
    sock.setblocking(False)


def send_datagram(sock: socket.socket, payload: bytes, addr) -> bool:
    """False — кадр не ушёл из-за ICMP или переполненного буфера. Сокет жив."""
    try:
        sock.sendto(payload, addr)
    except OSError as exc:
        if udp_icmp_unreachable(exc) or udp_would_block(exc):
            return False
        raise
    return True


def receive_datagrams(sock: socket.socket, bufsize: int) -> Iterator[tuple[bytes, tuple]]:
    """Читает, пока сокет пуст. 10054 пропускается: это не данные и не конец приёма."""
    resets = 0
    while True:
        try:
            item = sock.recvfrom(bufsize)
        except OSError as exc:
            if udp_would_block(exc):
                return
            if udp_icmp_unreachable(exc):
                resets += 1
                if resets >= UDP_RESET_READS:
                    return
                continue
            raise
        resets = 0
        yield item


# Страница вики «Установка CSL». Поле csl_names старый плагин может не прислать.
CSL_WIKI_URL = "https://github.com/UncleUSN/xplane-ru-atc/wiki/Установка-CSL"


def csl_warning(status: dict | None) -> str | None:
    """Русское предупреждение, если плагин явно сообщил ``csl: none``.

    Нет ключа ``csl`` — это старый кадр, предупреждения нет.
    ``csl: ok`` и неизвестное значение тоже молчат.
    """
    if not isinstance(status, dict) or status.get("csl") != "none":
        return None
    return (
        "Нет пакетов CSL: борта рисуются статичными моделями X-Plane, без анимации. "
        "Как поставить Bluebell или подключить пакеты LiveTraffic и xPilot: "
        + CSL_WIKI_URL
    )


def tcas_occupied_message(status: dict | None) -> str | None:
    """Кто держит слоты TCAS. Пусто, пока слоты наши или владелец ещё не назван.

    Старый ``status`` без ``tcas_owner`` при ``pending`` молчит: имя появилось
    вместе с отказом ``XPLMAcquirePlanes``. ``busy`` без имени — ``unknown``.
    """
    if not isinstance(status, dict):
        return None
    tcas = status.get("tcas")
    if tcas not in ("busy", "pending"):
        return None
    owner = status.get("tcas_owner")
    if not isinstance(owner, str) or not owner.strip():
        if tcas != "busy":
            return None
        owner = "unknown"
    else:
        owner = owner.strip()
    return f"Трафик занят плагином {owner}, отключите его или выключите трафик RU ATC"


def canonical_plugin_version(value: str) -> str:
    """Номер для сравнения: крайние пробелы сняты, один ведущий ``v`` перед цифрой тоже.

    ``v0.4.3-beta``, ``V0.4.3-beta`` и ``  0.4.3-beta`` — тот же номер, что ``0.4.3-beta``.
    Пробел внутри строки и вторая буква ``v`` остаются: это уже другой текст.
    """
    text = value.strip()
    if text[:1] in ("v", "V"):
        rest = text[1:].lstrip()
        if rest[:1].isdigit():
            return rest
    return text


def plugin_version_warning(status: dict | None, app_version: str | None = None) -> str | None:
    """Текст, если плагин назвал не ту версию, что у программы.

    Нет ключа ``plugin_version`` — старый кадр: предупреждения нет, сессия жива.
    Нестроковое значение тоже молчит: кадр не рвём. Пустая строка и любая другая
    строка, кроме номера программы, — предупреждение. Голос из-за него не останавливается.
    Номер программы — ``ru_atc.__version__``, если свой не передали.
    Крайние пробелы и один префикс ``v`` перед цифрой расхождением не считаются.
    """
    if not isinstance(status, dict) or "plugin_version" not in status:
        return None
    reported = status.get("plugin_version")
    if not isinstance(reported, str):
        return None
    expected = app_version
    if expected is None:
        from ru_atc import __version__

        expected = __version__
    if not isinstance(expected, str):
        return None
    got = canonical_plugin_version(reported)
    want = canonical_plugin_version(expected)
    if got == want:
        return None
    shown = got if got else "пусто"
    return (
        f"Версия плагина {shown} не совпадает с программой {want}. "
        "Голос диспетчера работает."
    )


def csl_names_from_status(status: dict | None) -> list[str] | None:
    """Имена пакетов, если поле есть и это массив строк. Иначе None."""
    if not isinstance(status, dict) or "csl_names" not in status:
        return None
    names = status.get("csl_names")
    if isinstance(names, list) and all(isinstance(item, str) for item in names):
        return list(names)
    return None


class PluginLink:
    """Сокет программы: слушает свой порт и с него же шлёт плагину.

    ``clock`` — монотонные секунды (по умолчанию ``time.monotonic``).
    Интервалы можно подменить в тестах, чтобы не ждать настоящие 3 с.
    ``start(background=False)`` оставляет прокачку вызывающему ``poll``.
    """

    def __init__(
        self,
        plugin_host: str | None = None,
        plugin_port: int | None = None,
        listen_port: int | None = None,
        *,
        enabled: bool = True,
        session: str | None = None,
        clock: Callable[[], float] | None = None,
        hello_interval_s: float | None = None,
        heartbeat_interval_s: float | None = None,
        timeout_s: float | None = None,
        max_packet_bytes: int | None = None,
        leave_stock_atc: bool = False,
    ) -> None:
        constants = load_constants()
        defaults = traffic_defaults()
        self.c = constants
        self.enabled = enabled
        self._host_arg = plugin_host if plugin_host is not None else defaults["plugin_host"]
        self.plugin_port = int(plugin_port if plugin_port is not None else defaults["plugin_port"])
        self.listen_port = int(listen_port if listen_port is not None else defaults["listen_port"])
        self._clock = clock or time.monotonic
        hz_hello = constants["hello_hz"] or 1
        hz_beat = constants["heartbeat_hz"] or 1
        self._hello_interval = hello_interval_s if hello_interval_s is not None else 1.0 / hz_hello
        self._heartbeat_interval = (
            heartbeat_interval_s if heartbeat_interval_s is not None else 1.0 / hz_beat
        )
        self._timeout_s = timeout_s if timeout_s is not None else float(constants["heartbeat_timeout_s"])
        limit = constants["max_packet_bytes"] if max_packet_bytes is None else int(max_packet_bytes)
        self.max_packet_bytes = min(limit, constants["max_packet_bytes"])
        if session is None:
            session = new_session()
        if not is_session(session):
            raise ValueError("session — 16 шестнадцатеричных цифр в нижнем регистре")
        self._session = session
        self._next_seq = 1
        self._sock: socket.socket | None = None
        self._host = constants["host"]
        self._rx = SeqWindow(constants["seq_modulus"], constants["seq_window"])
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._last_bind_at: float | None = None
        self._bind_interval = 1.0 / float(hz_hello)
        self._up = False
        self._stopping = False
        self._bye_sent = False
        self._plugin_session: str | None = None
        self._tcas: str | None = None
        self._link: str | None = None
        self._plugin_ids: list[str] = []
        self._status: dict | None = None
        self._csl: str | None = None
        self._csl_packages: int | None = None
        self._csl_names: list[str] | None = None
        self._errors: list[dict] = []
        self._desired: dict[str, dict] = {}
        self._queue: list[dict] = []
        self._last_hello_at: float | None = None
        self._last_tx: float | None = None
        self._last_rx: float | None = None
        self._oversized = False
        self.version_ok: bool | None = None
        self.supported: list = []
        self.plugin_version: str | None = None
        self.leave_stock_atc = bool(leave_stock_atc)

    @classmethod
    def from_config(cls, cfg: dict, **kwargs) -> "PluginLink":
        traffic = (cfg or {}).get("traffic") or {}
        defaults = traffic_defaults()
        params = {
            "enabled": _as_bool(traffic.get("enabled"), defaults["enabled"]),
            "plugin_host": traffic.get("plugin_host", defaults["plugin_host"]),
            "plugin_port": int(traffic.get("plugin_port", defaults["plugin_port"])),
            "listen_port": int(traffic.get("listen_port", defaults["listen_port"])),
            "leave_stock_atc": _as_bool(
                traffic.get("leave_stock_atc"), defaults["leave_stock_atc"],
            ),
        }
        params.update(kwargs)
        return cls(**params)

    @property
    def session(self) -> str:
        return self._session

    @property
    def plugin_session(self) -> str | None:
        return self._plugin_session

    @property
    def up(self) -> bool:
        return self._up

    @property
    def tcas(self) -> str | None:
        return self._tcas

    @property
    def tcas_owner(self) -> str:
        status = self._status
        if not isinstance(status, dict):
            return ""
        owner = status.get("tcas_owner")
        return owner if isinstance(owner, str) else ""

    @property
    def link_state(self) -> str | None:
        return self._link

    @property
    def aircraft_ids(self) -> list[str]:
        return list(self._plugin_ids)

    @property
    def desired_ids(self) -> list[str]:
        return list(self._desired)

    @property
    def errors(self) -> list[dict]:
        return list(self._errors)

    @property
    def status(self) -> dict | None:
        return self._status

    @property
    def csl(self) -> str | None:
        return self._csl

    @property
    def csl_packages(self) -> int | None:
        return self._csl_packages

    @property
    def csl_names(self) -> list[str] | None:
        return None if self._csl_names is None else list(self._csl_names)

    @property
    def next_seq(self) -> int:
        return self._next_seq

    @property
    def socket(self) -> socket.socket | None:
        return self._sock

    def start(self, *, background: bool = True) -> None:
        if not self.enabled or self._started:
            return
        self._host = loopback_host(self._host_arg, self.c)
        self._stopping = False
        self._bye_sent = False
        self._stop.clear()
        self._started = True
        try:
            self._try_bind()
        except Exception:
            self._started = False
            raise
        if background:
            self._thread = threading.Thread(target=self._loop, name="ru-atc-plugin", daemon=True)
            self._thread.start()

    def _try_bind(self) -> bool:
        """False — порт занят. Номер не меняем, дескриптор не оставляем."""
        self._last_bind_at = self._clock()
        try:
            self._bind()
        except OSError as exc:
            log.warning(
                "порт %s занят (%s), повтор раз в секунду",
                self.listen_port,
                getattr(exc, "errno", None) or exc,
            )
            return False
        return True

    def _bind(self) -> None:
        if not 0 <= self.listen_port <= 65535:
            raise ValueError("listen_port вне 0..65535")
        if not 1 <= self.plugin_port <= 65535:
            raise ValueError("plugin_port вне 1..65535")
        requested = self.listen_port
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            configure_udp_socket(sock, self.c["recv_buffer_bytes"])
            sock.bind((self.c["host"], requested))
            bound = sock.getsockname()[1]
            if requested == 0:
                self.listen_port = bound
            elif bound != requested:
                raise OSError(f"сокет открылся на порту {bound}")
        except OSError:
            sock.close()
            raise
        self._sock = sock

    def _loop(self) -> None:
        pause = min(self._hello_interval, self._heartbeat_interval) / 4
        pause = min(max(pause, 0.02), 0.25)
        while not self._stop.wait(pause):
            try:
                self.poll()
            except Exception:
                log.exception("канал плагина")

    def poll(self) -> None:
        with self._lock:
            if self._stopping:
                return
            if self._sock is None:
                if not self._started:
                    return
                if self._last_bind_at is not None and self._clock() - self._last_bind_at < self._bind_interval:
                    return
                if not self._try_bind():
                    return
            self._recv()
            self._check_timeout()
            if self._stopping:
                return
            if not self._up:
                if self._hello_due():
                    self._send_hello()
                return
            if self._tcas == "owned" and self._queue and not self._oversized:
                self._flush()
            elif self._heartbeat_due():
                self._send_heartbeat()

    def close(self) -> None:
        self._stopping = True
        self._started = False
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._release_socket()
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=1.0)
        if thread is None or not thread.is_alive() or thread is threading.current_thread():
            self._thread = None
        elif thread is not None:
            log.warning("поток канала плагина не завершился")

    def _release_socket(self) -> None:
        acquired = self._lock.acquire(timeout=1.0)
        sock = self._sock
        try:
            if acquired and sock is not None and self._up and not self._bye_sent:
                try:
                    self._send_bye()
                except OSError:
                    log.debug("bye не ушёл", exc_info=True)
            self._sock = None
            self._up = False
        finally:
            if acquired:
                self._lock.release()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def spawn(self, fields: dict) -> None:
        body = command_body(fields)
        if any(key not in body for key in _SPAWN_REQUIRED):
            raise ValueError("в spawn не хватает полей протокола")
        self._check_livery(body.get("livery"))
        with self._lock:
            limit = int(self.c["max_aircraft"])
            if body["id"] not in self._desired and len(self._desired) >= limit:
                raise ValueError(f"лимит бортов {limit}")
            self._desired[body["id"]] = copy.deepcopy(body)
            self._oversized = False
            self._enqueue_spawn(body["id"])

    def _check_livery(self, livery) -> None:
        if livery is None:
            return
        limit = int(self.c["livery_max_len"])
        if not isinstance(livery, str) or not 1 <= len(livery) <= limit:
            raise ValueError(f"livery: от 1 до {limit} символов")

    def update(self, fields: dict) -> None:
        body = command_body(fields)
        with self._lock:
            self._oversized = False
            stored = self._desired.get(body["id"])
            if stored is not None:
                _merge_pose(stored, body)
            for message in self._queue:
                if message.get("id") != body["id"]:
                    continue
                if message.get("op") == "spawn":
                    kept = message["op"]
                    message.clear()
                    message.update(self._desired.get(body["id"], body))
                    message["op"] = kept
                    return
                if message.get("op") == "update":
                    _merge_pose(message, body)
                    return
            # Пока слоты не наши, поза остаётся в _desired: повторный spawn
            # возьмёт её. update на уже снятый борт бракует всю датаграмму,
            # вместе с ним и новый spawn.
            if not self._up or self._tcas != "owned":
                return
            outgoing = dict(body)
            outgoing["op"] = "update"
            self._queue.append(outgoing)

    def set_leave_stock_atc(self, leave: bool) -> None:
        """Галка «Не трогать штатный ATC». В config.yaml сама не пишется.

        Следующий ``hello`` или ``heartbeat`` несёт ``stock_atc``. Если связь
        уже есть, пульс уходит сразу, не дожидаясь пустой очереди бортов.
        """
        with self._lock:
            self.leave_stock_atc = bool(leave)
            if self._sock is not None and self._up and not self._stopping:
                self._send_heartbeat()

    def remove(self, aircraft_id: str) -> None:
        with self._lock:
            self._desired.pop(aircraft_id, None)
            self._oversized = False
            self._queue = [message for message in self._queue if message.get("id") != aircraft_id]
            self._enqueue_remove(aircraft_id)

    def _enqueue_spawn(self, ident: str) -> None:
        stored = self._desired.get(ident)
        if stored is None or any(key not in stored for key in _SPAWN_REQUIRED):
            return
        for message in self._queue:
            if message.get("op") == "spawn" and message.get("id") == ident:
                message.clear()
                message.update(stored)
                message["op"] = "spawn"
                return
        body = dict(stored)
        body["op"] = "spawn"
        self._queue.append(body)

    def _enqueue_remove(self, ident: str) -> None:
        if any(message.get("op") == "remove" and message.get("id") == ident for message in self._queue):
            return
        self._queue.append({"op": "remove", "id": ident})

    def _reconcile(self, known: set[str]) -> None:
        for ident in self._desired:
            if ident not in known:
                self._enqueue_spawn(ident)
        for ident in known:
            if ident not in self._desired:
                self._enqueue_remove(ident)

    def _hello_due(self) -> bool:
        if self._last_hello_at is None:
            return True
        return self._clock() - self._last_hello_at >= self._hello_interval

    def _heartbeat_due(self) -> bool:
        if self._last_tx is None:
            return True
        return self._clock() - self._last_tx >= self._heartbeat_interval

    def _check_timeout(self) -> None:
        if not self._up or self._last_rx is None:
            return
        if self._clock() - self._last_rx < self._timeout_s:
            return
        log.info("плагин молчит, снова hello")
        self._drop_link()

    def _drop_link(self) -> None:
        self._up = False
        self._tcas = None
        self._link = None
        self._plugin_ids = []
        self._queue.clear()
        self._last_hello_at = None

    def _take_seq(self) -> int:
        seq = self._next_seq
        self._next_seq = seq + 1
        modulus = self.c["seq_modulus"]
        if self._next_seq > modulus - 1:
            self._next_seq = 1
        return seq

    def _send(self, message: dict) -> bool:
        """False — кадр не ушёл, ``seq`` вызывающий не списывает."""
        if self._sock is None:
            return False
        payload = encode_datagram(message)
        if len(payload) > self.max_packet_bytes:
            raise PacketTooLarge(len(payload))
        if not send_datagram(self._sock, payload, (self._host, self.plugin_port)):
            return False
        self._last_tx = self._clock()
        return True

    def _emit(self, op: str, extra: dict | None = None) -> bool:
        message = {
            "v": self.c["protocol"],
            "op": op,
            "seq": self._next_seq,
            "session": self._session,
        }
        if extra:
            message.update(extra)
        message["stock_atc"] = "leave" if self.leave_stock_atc else "mute"
        if not self._send(message):
            return False
        self._take_seq()
        return True

    def _send_hello(self) -> None:
        if self._emit("hello", {"app": self.c["app_name"]}):
            self._last_hello_at = self._clock()

    def _send_heartbeat(self) -> None:
        self._emit("heartbeat")

    def _send_bye(self) -> None:
        if self._emit("bye"):
            self._bye_sent = True
            self._up = False

    def _flush(self) -> None:
        if not self._queue:
            return
        seq = self._next_seq
        try:
            parts = split_commands(
                copy.deepcopy(self._queue),
                seq=seq,
                session=self._session,
                max_packet_bytes=self.max_packet_bytes,
                max_parts=self.c["max_parts"],
                version=self.c["protocol"],
            )
            payloads = [encode_datagram(part) for part in parts]
        except (PacketTooLarge, TypeError, ValueError):
            log.error("кадр трафика не входит в датаграмму")
            self._oversized = True
            return
        if any(len(payload) > self.max_packet_bytes for payload in payloads):
            self._oversized = True
            return
        if not payloads:
            self._queue.clear()
            return
        assert self._sock is not None
        dest = (self._host, self.plugin_port)
        for payload in payloads:
            if not send_datagram(self._sock, payload, dest):
                return
        self._take_seq()
        self._last_tx = self._clock()
        self._queue.clear()

    def _recv(self) -> None:
        assert self._sock is not None
        for payload, _addr in receive_datagrams(self._sock, self.c["recv_buffer_bytes"]):
            self._on_payload(payload)

    def _on_payload(self, payload: bytes) -> None:
        code, message = inspect_payload(payload, self.c)
        if code or message is None:
            return
        if message.get("session") != self._session:
            return
        op = message.get("op")
        if op not in self.c["plugin_to_brain"]:
            return
        if not self._up and op != "hello_ack":
            return
        if op == "hello_ack":
            self._on_hello_ack(message)
            return
        plugin_session = message.get("plugin_session")
        if not is_session(plugin_session):
            return
        self._note_plugin_session(plugin_session)
        seq = valid_seq(message.get("seq"), self.c)
        if seq is None:
            return
        if self._rx.accept(seq) != "accept":
            return
        if op == "status":
            self._on_status(message)
        elif op == "error":
            self._on_error(message)

    def _note_plugin_session(self, plugin_session: str) -> None:
        if plugin_session == self._plugin_session:
            return
        restarted = self._plugin_session is not None
        self._plugin_session = plugin_session
        self._rx.reset()
        if restarted:
            log.info("плагин перезапущен, борта выдадим заново")
            self._queue.clear()
            self._plugin_ids = []

    def _on_hello_ack(self, message: dict) -> None:
        if message.get("v_ok") is not True:
            self.version_ok = False
            self.supported = list(message.get("supported") or [])
            self._up = False
            return
        plugin_session = message.get("plugin_session")
        if not is_session(plugin_session):
            return
        seq = valid_seq(message.get("seq"), self.c)
        if seq is None:
            return
        self.version_ok = True
        self.supported = list(message.get("supported") or [])
        self.plugin_version = message.get("plugin_version")
        self._note_plugin_session(plugin_session)
        if self._rx.accept(seq) != "accept":
            return
        self._up = True
        self._last_rx = self._clock()

    def _on_status(self, message: dict) -> None:
        link = message.get("link")
        if link not in self.c["link_values"]:
            return
        ids = message.get("aircraft_ids")
        if not isinstance(ids, list):
            return
        self._status = message
        self._csl = message.get("csl") if message.get("csl") in ("ok", "none") else None
        packages = message.get("csl_packages")
        self._csl_packages = packages if isinstance(packages, int) and not isinstance(packages, bool) else None
        self._csl_names = csl_names_from_status(message)
        self._tcas = message.get("tcas")
        self._link = link
        self._plugin_ids = [item for item in ids if isinstance(item, str)]
        self._last_rx = self._clock()
        if link in ("timeout", "idle"):
            self._drop_link()
            return
        if self._tcas == "owned" and link == "up":
            known = set(self._plugin_ids)
            # update борта, которого плагин уже снял, нельзя слать вместе со spawn.
            self._queue = [
                message for message in self._queue
                if message.get("op") != "update" or message.get("id") in known
            ]
            self._reconcile(known)
            return
        self._queue = [message for message in self._queue if message.get("op") != "update"]

    def _on_error(self, message: dict) -> None:
        self._errors.append(message)
        code = message.get("code")
        if code == "wrong_session":
            log.info("плагин держит другую сессию, повторяем hello")
            self._up = False
            self._last_hello_at = None
            return
        if code == "too_many":
            detail = message.get("detail")
            if isinstance(detail, str) and detail in self._desired:
                log.warning("плагин не принял борт %s: лимит %s", detail, self.c["max_aircraft"])
                self._desired.pop(detail, None)
                self._queue = [message for message in self._queue if message.get("id") != detail]
            return
        if code == "unknown_id":
            detail = message.get("detail")
            if isinstance(detail, str) and detail in self._desired:
                self._enqueue_spawn(detail)
