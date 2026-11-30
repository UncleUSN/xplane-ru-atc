#!/usr/bin/env python3
"""Ручная проверка плагина в X-Plane 12.4.

Шлёт hello, дожидается hello_ack и status с tcas=owned, создаёт борта
у UUEE и двигает их командой update на 10 Гц. Симулятор должен быть загружен,
плагин ru-atc-traffic включён. Пока ждём TCAS, раз в секунду уходит heartbeat:
иначе через 3 с плагин забудет сессию. t_s не шлётся: это часы сима, не
секунды скрипта, и плагин сам ставит время приёма.

По умолчанию у стоянки два борта: B738 (SBI738) и A320 (AFL320), центры в 60 м
друг от друга (по 30 м в стороны от курса). С пакетами csl/BB_Boeing и csl/BB_Airbus оба типа совпадают
точно. Без CSL оба рисуются статичной моделью, в status поле csl равно none.
Один тип: --type B738 или --type A320.

    python tools/plugin_smoke.py
    python tools/plugin_smoke.py --type A320 --seconds 30

Hello повторяется раз в секунду до 30 с. Если порт закрыт, Windows 10054
не печатает трассировку: код выхода 2 и строка про Plugin Admin и Log.txt.
SIO_UDP_CONNRESET снимается через WSAIoctl: socket.ioctl() этот код не
принимает и на Windows кидает ValueError.
Останов по Ctrl+C шлёт bye. Строки плагина в Log.txt начинаются с
«RU ATC Traffic:».
"""

from __future__ import annotations

import argparse
import errno
import json
import math
import secrets
import select
import socket
import sys
import time

PLUGIN_HOST = "127.0.0.1"
PLUGIN_PORT = 16420
LISTEN_PORT = 16421
UPDATE_HZ = 10
HELLO_TIMEOUT_S = 30.0
# SIO_UDP_CONNRESET = _WSAIOW(IOC_VENDOR, 12). False — ICMP «порт закрыт»
# не превращается в WinError 10054 на следующем recvfrom.
# socket.ioctl() умеет только SIO_RCVALL, SIO_KEEPALIVE_VALS и
# SIO_LOOPBACK_FAST_PATH. Этот код туда передавать нельзя: будет ValueError.
SIO_UDP_CONNRESET = 0x9800000C
_WSAECONNRESET = 10054
_WSAECONNREFUSED = 10061
# Пока 10054 не снят, select на Windows возвращается сразу. Пауза не даёт
# крутить ядро всю секунду между hello.
_RESET_PAUSE_S = 0.05

# Стоянка 1 терминала D, AIP 06 FEB 14: 55°57'53.26"N 037°23'51.09"E.
# Сама стоянка — на перроне. 250 м курсом 263 от неё уже за кромкой:
# в apt.dat шлюза X-Plane (пакет 89298) твёрдое покрытие вдоль этого
# луча кончается на 211 м, а 15 с на 20 узлах проходят ещё 154 м.
# Старт поэтому на самой стоянке, нос курсом 263 — в сторону этой кромки.
# Высота 628 футов — поле в том же apt.dat, аэропорт сплющен под неё.
# Текущий AIP пишет 622 фута. 630 — старые 192 м: на 2 фута выше сетки,
# а ClampToGround поднимает модель только если она ниже рельефа.
STAND_D1_LAT = 55 + 57 / 60 + 53.26 / 3600
STAND_D1_LON = 37 + 23 / 60 + 51.09 / 3600
APRON_OFFSET_M = 0.0
UUEE_ALT = 628.0
UUEE_HDG = 263.0
TAXI_S = 15.0
TAXI_KT = 20.0
AIR_KT = 180.0
CLIMB_FPM = 1500.0
TURN_DPS = 3.0
_M_PER_DEG_LAT = 111_320.0
_MPS_PER_KT = 1852.0 / 3600.0


def compact(message: dict) -> bytes:
    return json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
        "utf-8"
    )


def _closed_errnos() -> set[int]:
    """Номера «порт закрыт» и с Windows, и с Linux.

    В CPython ``socket.ECONNREFUSED`` на Linux нет: 111 и 104 живут в ``errno``.
    На Windows те же имена равны 10061 и 10054.
    """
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


def udp_port_closed(exc: BaseException) -> bool:
    """Windows: 10054 после sendto в пустой порт. Linux: ECONNREFUSED, если ICMP дошёл."""
    if isinstance(exc, (ConnectionResetError, ConnectionRefusedError)):
        return True
    if not isinstance(exc, OSError):
        return False
    winerror = getattr(exc, "winerror", None)
    if winerror in (_WSAECONNRESET, _WSAECONNREFUSED):
        return True
    return getattr(exc, "errno", None) in _closed_errnos()


def _wsaioctl_set_connreset(sock: socket.socket, enabled: bool) -> None:
    """WSAIoctl(SIO_UDP_CONNRESET). socket.ioctl() этот код не умеет."""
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
        SIO_UDP_CONNRESET,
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


def disable_udp_connreset(sock: socket.socket) -> None:
    """Выключает SIO_UDP_CONNRESET на Windows. Ошибка не роняет скрипт."""
    if sys.platform != "win32":
        return
    try:
        _wsaioctl_set_connreset(sock, False)
    except (OSError, AttributeError, ValueError):
        return


def _pause_after_reset(deadline: float) -> bool:
    """True — таймаут ещё не вышел, можно читать снова. False — время вышло."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    time.sleep(min(_RESET_PAUSE_S, remaining))
    return True


def plugin_silent_message(host: str, port: int) -> str:
    return (
        f"плагин не отвечает на {host}:{port} — проверьте, что плагин загружен "
        "в Plugin Admin и Log.txt"
    )


class Smoke:
    def __init__(self, plugin_port: int, listen_port: int) -> None:
        self.session = secrets.token_hex(8)
        self.seq = 0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((PLUGIN_HOST, listen_port))
        disable_udp_connreset(self.sock)
        self.sock.setblocking(False)
        self.plugin = (PLUGIN_HOST, plugin_port)

    def close(self) -> None:
        self.sock.close()

    def send(self, op: str, **fields: object) -> int:
        self.seq += 1
        message = {"v": 1, "op": op, "seq": self.seq, "session": self.session, **fields}
        try:
            self.sock.sendto(compact(message), self.plugin)
        except OSError as exc:
            if not udp_port_closed(exc):
                raise
        return self.seq

    def recv(self, timeout: float) -> dict | None:
        deadline = time.monotonic() + (timeout if timeout > 0 else 0.0)
        while True:
            remaining = deadline - time.monotonic()
            if remaining < 0:
                remaining = 0.0
            try:
                ready, _, _ = select.select([self.sock], [], [], remaining)
            except OSError as exc:
                if not udp_port_closed(exc):
                    raise
                if not _pause_after_reset(deadline):
                    return None
                continue
            if not ready:
                return None
            try:
                data, _addr = self.sock.recvfrom(65536)
            except OSError as exc:
                if not udp_port_closed(exc):
                    raise
                if not _pause_after_reset(deadline):
                    return None
                continue
            break
        try:
            value = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f"ответ не JSON: {exc}", file=sys.stderr)
            return None
        if isinstance(value, dict):
            print(
                f"  <- {value.get('op')} "
                f"tcas={value.get('tcas', '')} link={value.get('link', '')} "
                f"v_ok={value.get('v_ok', '')} code={value.get('code', '')} "
                f"aircraft={value.get('aircraft', '')}"
            )
        return value if isinstance(value, dict) else None

    def wait_op(self, op: str, seconds: float) -> dict | None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            message = self.recv(min(0.5, deadline - time.monotonic()))
            if message and message.get("op") == op and message.get("session") == self.session:
                return message
        return None


def _advance(lat: float, lon: float, heading: float, distance_m: float) -> tuple[float, float]:
    """Сдвиг по земле: курс от севера по часовой, расстояние в метрах."""
    rad = math.radians(heading)
    north = math.cos(rad) * distance_m
    east = math.sin(rad) * distance_m
    return (
        lat + north / _M_PER_DEG_LAT,
        lon + east / (_M_PER_DEG_LAT * math.cos(math.radians(lat))),
    )


def _fly(
    lat: float,
    lon: float,
    heading: float,
    gs_kt: float,
    seconds: float,
    turn_dps: float,
) -> tuple[float, float, float]:
    """Путь с постоянной путевой скоростью. turn_dps — градусы курса в секунду."""
    if seconds <= 0:
        return lat, lon, heading % 360
    if abs(turn_dps) < 1e-9:
        lat, lon = _advance(lat, lon, heading, gs_kt * _MPS_PER_KT * seconds)
        return lat, lon, heading % 360
    speed = gs_kt * _MPS_PER_KT
    omega = math.radians(turn_dps)
    h0 = math.radians(heading)
    h1 = h0 + omega * seconds
    north = speed * (math.sin(h1) - math.sin(h0)) / omega
    east = speed * (math.cos(h0) - math.cos(h1)) / omega
    return (
        lat + north / _M_PER_DEG_LAT,
        lon + east / (_M_PER_DEG_LAT * math.cos(math.radians(lat))),
        (heading + turn_dps * seconds) % 360,
    )


UUEE_LAT, UUEE_LON = _advance(STAND_D1_LAT, STAND_D1_LON, UUEE_HDG, APRON_OFFSET_M)
# Два борта рядом: центры в 60 м, крылья не накладываются. Сторона — вправо от курса.
SIDE_M = 30.0

SMOKE_PLANES = (
    {"id": "sbi738", "icao_type": "B738", "airline": "SBI", "callsign": "SBI738", "side_m": -SIDE_M},
    {"id": "afl320", "icao_type": "A320", "airline": "AFL", "callsign": "AFL320", "side_m": SIDE_M},
)


def planes_for(kind: str) -> list[dict]:
    """both — B738 и A320. Иначе один тип, без бокового сдвига, на самой стоянке."""
    key = (kind or "both").strip().upper()
    if key == "BOTH":
        return [dict(item) for item in SMOKE_PLANES]
    for item in SMOKE_PLANES:
        if item["icao_type"] == key:
            one = dict(item)
            one["side_m"] = 0.0
            return [one]
    raise ValueError("тип должен быть B738, A320 или both")


def plane_delta(side_m: float) -> tuple[float, float]:
    if abs(side_m) < 1e-9:
        return 0.0, 0.0
    lat, lon = _advance(UUEE_LAT, UUEE_LON, (UUEE_HDG + 90.0) % 360.0, side_m)
    return lat - UUEE_LAT, lon - UUEE_LON


def position_for(elapsed: float, side_m: float = 0.0) -> dict:
    pose = position(elapsed)
    dlat, dlon = plane_delta(side_m)
    pose["lat"] += dlat
    pose["lon"] += dlon
    return pose


def format_csl(status: dict) -> str:
    if status.get("csl") == "none":
        return "своего CSL нет: борта будут статичными моделями X-Plane, csl=none"
    names = status.get("csl_names")
    count = status.get("csl_packages")
    if isinstance(names, list) and names:
        shown = ", ".join(str(name) for name in names)
        return f"CSL пакетов {count}: {shown}"
    return f"CSL: {status.get('csl')}, пакетов {count}"


def position(elapsed: float) -> dict:
    """15 с руление курсом 263 на 20 узлах, дальше разворот и набор 1500 фут/мин.

    Высота на земле не растёт. В воздухе вертикаль — это ``vs_fpm``, не футы в секунду.
    Горизонталь идёт вдоль курса с заявленной путевой скоростью.
    """
    if elapsed < 0:
        elapsed = 0.0
    if elapsed <= TAXI_S:
        lat, lon, heading = _fly(UUEE_LAT, UUEE_LON, UUEE_HDG, TAXI_KT, elapsed, 0.0)
        return {
            "lat": lat,
            "lon": lon,
            "alt_ft": UUEE_ALT,
            "heading": heading,
            "pitch": 0,
            "roll": 0,
            "on_ground": True,
            "gear": 1,
            "gs_kt": TAXI_KT,
        }
    lat, lon, _heading = _fly(UUEE_LAT, UUEE_LON, UUEE_HDG, TAXI_KT, TAXI_S, 0.0)
    air = elapsed - TAXI_S
    lat, lon, heading = _fly(lat, lon, UUEE_HDG, AIR_KT, air, TURN_DPS)
    return {
        "lat": lat,
        "lon": lon,
        "alt_ft": UUEE_ALT + CLIMB_FPM * air / 60.0,
        "heading": heading,
        "pitch": 8,
        "roll": 5,
        "on_ground": False,
        "gear": 0,
        "gs_kt": AIR_KT,
        "vs_fpm": CLIMB_FPM,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Борта у UUEE для проверки ru-atc-traffic")
    parser.add_argument("--plugin-port", type=int, default=PLUGIN_PORT)
    parser.add_argument("--listen-port", type=int, default=LISTEN_PORT)
    parser.add_argument("--seconds", type=float, default=60, help="сколько секунд двигать борта")
    parser.add_argument(
        "--type",
        default="both",
        help="B738, A320 или both (по умолчанию оба, рядом на стоянке)",
    )
    parser.add_argument(
        "--hello-timeout",
        type=float,
        default=HELLO_TIMEOUT_S,
        help="сколько секунд повторять hello, если плагин молчит",
    )
    args = parser.parse_args(argv)
    try:
        planes = planes_for(args.type)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        smoke = Smoke(args.plugin_port, args.listen_port)
    except OSError as exc:
        print(f"не удалось занять 127.0.0.1:{args.listen_port}: {exc}", file=sys.stderr)
        return 1

    print(f"сессия {smoke.session}, плагин {PLUGIN_HOST}:{args.plugin_port}")
    try:
        ack = None
        deadline = time.monotonic() + args.hello_timeout
        while time.monotonic() < deadline and ack is None:
            smoke.send("hello", app="ru-atc")
            print("  -> hello")
            remaining = deadline - time.monotonic()
            got = smoke.wait_op("hello_ack", min(1.0, remaining))
            if got and got.get("v_ok") is True:
                ack = got
            elif got and got.get("v_ok") is False:
                print("плагин не принял версию протокола", file=sys.stderr)
                return 1
        if ack is None:
            print(plugin_silent_message(PLUGIN_HOST, args.plugin_port), file=sys.stderr)
            return 2
        print(f"плагин {ack.get('plugin_version')}, сессия плагина {ack.get('plugin_session')}")
        shown = ", ".join(f"{item['callsign']} ({item['icao_type']})" for item in planes)
        print(f"смотрите на стоянку 1 терминала D: {shown}, курс 263, сначала руление")

        owned = None
        told_csl = False
        deadline = time.monotonic() + 20
        next_beat = 0.0
        while time.monotonic() < deadline and owned is None:
            now = time.monotonic()
            if now >= next_beat:
                smoke.send("heartbeat")
                next_beat = now + 1.0
            status = smoke.recv(0.2)
            if status is None or status.get("op") != "status" or status.get("session") != smoke.session:
                continue
            if not told_csl and status.get("csl") in ("none", "ok"):
                print(format_csl(status))
                told_csl = True
            if status.get("tcas") == "owned":
                owned = status
            else:
                print(f"  TCAS {status.get('tcas')} {status.get('tcas_owner', '')}, жду owned")
        if owned is None:
            print("TCAS так и не стал owned. Отключите другой трафик и повторите.", file=sys.stderr)
            return 1

        for plane in planes:
            pose = position_for(0, plane["side_m"])
            smoke.send(
                "spawn",
                id=plane["id"],
                icao_type=plane["icao_type"],
                airline=plane["airline"],
                callsign=plane["callsign"],
                lat=pose["lat"],
                lon=pose["lon"],
                alt_ft=UUEE_ALT,
                heading=UUEE_HDG,
                on_ground=True,
                gear=1,
                lights={"taxi": True, "landing": False, "beacon": True, "strobe": False, "nav": True},
            )
            print(f"  -> spawn {plane['id']} {plane['icao_type']} у UUEE")
        spawn_deadline = time.monotonic() + 1.0
        while time.monotonic() < spawn_deadline:
            message = smoke.recv(0.2)
            if message and message.get("op") == "error":
                print(f"ошибка плагина: {message.get('code')} {message.get('detail')}", file=sys.stderr)
                if message.get("code") in {"tcas_busy", "too_many", "internal"}:
                    return 1
        started = time.monotonic()
        period = 1.0 / UPDATE_HZ
        next_tick = started
        while True:
            now = time.monotonic()
            elapsed = now - started
            if elapsed >= args.seconds:
                break
            if now >= next_tick:
                for plane in planes:
                    pose = position_for(elapsed, plane["side_m"])
                    smoke.send("update", id=plane["id"], **pose)
                next_tick += period
            message = smoke.recv(max(0.0, min(period, next_tick - time.monotonic())))
            if message and message.get("op") == "error":
                print(f"ошибка плагина: {message.get('code')} {message.get('detail')}", file=sys.stderr)
        print("движение закончено, bye")
        smoke.send("bye")
        smoke.wait_op("status", 1.0)
        return 0
    except KeyboardInterrupt:
        print("\nbye")
        try:
            smoke.send("bye")
        except OSError:
            pass
        return 0
    finally:
        smoke.close()


if __name__ == "__main__":
    sys.exit(main())
