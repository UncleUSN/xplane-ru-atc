#!/usr/bin/env python3
"""Ручная проверка плагина в X-Plane 12.4.

Шлёт hello, дожидается hello_ack и status с tcas=owned, создаёт один борт
у UUEE и двигает его командой update на 10 Гц. Симулятор должен быть загружен,
плагин ru-atc-traffic включён. Пока ждём TCAS, раз в секунду уходит heartbeat:
иначе через 3 с плагин забудет сессию. t_s не шлётся: это часы сима, не
секунды скрипта, и плагин сам ставит время приёма.

Без своего CSL борт всё равно появляется запасной моделью (серый бокс),
а в status поле csl равно none. Свой каталог — ключ csl_path в
ru-atc-traffic.cfg рядом с плагином.

    python tools/plugin_smoke.py
    python tools/plugin_smoke.py --seconds 30

Hello повторяется раз в секунду до 30 с. Если порт закрыт, Windows 10054
не печатает трассировку: код выхода 2 и строка про Plugin Admin и Log.txt.
Останов по Ctrl+C шлёт bye. Строки плагина в Log.txt начинаются с
«RU ATC Traffic:».
"""

from __future__ import annotations

import argparse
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
SIO_UDP_CONNRESET = 0x9800000C
_WSAECONNRESET = 10054
_WSAECONNREFUSED = 10061

# Стоянка у Шереметьево, те же градусы, что в примере протокола.
UUEE_LAT = 55.972642
UUEE_LON = 37.414589
UUEE_ALT = 630.0
UUEE_HDG = 263.0


def compact(message: dict) -> bytes:
    return json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
        "utf-8"
    )


def udp_port_closed(exc: BaseException) -> bool:
    """Windows: 10054 после sendto в пустой порт. Linux: ECONNREFUSED, если ICMP дошёл."""
    if isinstance(exc, (ConnectionResetError, ConnectionRefusedError)):
        return True
    if not isinstance(exc, OSError):
        return False
    winerror = getattr(exc, "winerror", None)
    if winerror in (_WSAECONNRESET, _WSAECONNREFUSED):
        return True
    closed = {_WSAECONNRESET, _WSAECONNREFUSED}
    for name in ("ECONNREFUSED", "ECONNRESET", "WSAECONNRESET", "WSAECONNREFUSED"):
        value = getattr(socket, name, None)
        if isinstance(value, int):
            closed.add(value)
    return getattr(exc, "errno", None) in closed


def disable_udp_connreset(sock: socket.socket) -> None:
    """Выключает SIO_UDP_CONNRESET, если у сокета есть такой ioctl. Ошибка не роняет скрипт."""
    ioctl = getattr(sock, "ioctl", None)
    if ioctl is None:
        return
    try:
        ioctl(SIO_UDP_CONNRESET, False)
    except OSError:
        return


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
        wait = timeout if timeout > 0 else 0.0
        try:
            ready, _, _ = select.select([self.sock], [], [], wait)
        except OSError as exc:
            if udp_port_closed(exc):
                return None
            raise
        if not ready:
            return None
        try:
            data, _addr = self.sock.recvfrom(65536)
        except OSError as exc:
            if udp_port_closed(exc):
                return None
            raise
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


def position(elapsed: float) -> dict:
    """15 с руление на запад, дальше разворот и набор."""
    if elapsed < 15:
        return {
            "lat": UUEE_LAT,
            "lon": UUEE_LON - elapsed * 0.00015,
            "alt_ft": UUEE_ALT,
            "heading": UUEE_HDG,
            "pitch": 0,
            "roll": 0,
            "on_ground": True,
            "gear": 1,
            "gs_kt": 20,
        }
    air = elapsed - 15
    heading = (UUEE_HDG + air * 3) % 360
    rad = math.radians(heading)
    return {
        "lat": UUEE_LAT + math.cos(rad) * air * 0.0004,
        "lon": UUEE_LON - 15 * 0.00015 + math.sin(rad) * air * 0.0004,
        "alt_ft": UUEE_ALT + air * 400,
        "heading": heading,
        "pitch": 8,
        "roll": 5,
        "on_ground": False,
        "gear": 0,
        "gs_kt": 180,
        "vs_fpm": 1500,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Один борт у UUEE для проверки ru-atc-traffic")
    parser.add_argument("--plugin-port", type=int, default=PLUGIN_PORT)
    parser.add_argument("--listen-port", type=int, default=LISTEN_PORT)
    parser.add_argument("--seconds", type=float, default=60, help="сколько секунд двигать борт")
    parser.add_argument(
        "--hello-timeout",
        type=float,
        default=HELLO_TIMEOUT_S,
        help="сколько секунд повторять hello, если плагин молчит",
    )
    args = parser.parse_args(argv)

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
        print("смотрите на запад от терминала UUEE, борт SBI213, курс 263")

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
            if not told_csl and status.get("csl") == "none":
                print("своего CSL нет: борт будет запасным боксом, csl=none")
                told_csl = True
            if status.get("tcas") == "owned":
                owned = status
            else:
                print(f"  TCAS {status.get('tcas')} {status.get('tcas_owner', '')}, жду owned")
        if owned is None:
            print("TCAS так и не стал owned. Отключите другой трафик и повторите.", file=sys.stderr)
            return 1

        smoke.send(
            "spawn",
            id="sbi213",
            icao_type="B738",
            airline="SBI",
            callsign="SBI213",
            lat=UUEE_LAT,
            lon=UUEE_LON,
            alt_ft=UUEE_ALT,
            heading=UUEE_HDG,
            on_ground=True,
            gear=1,
            lights={"taxi": True, "landing": False, "beacon": True, "strobe": False, "nav": True},
        )
        print("  -> spawn sbi213 у UUEE")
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
                pose = position(elapsed)
                smoke.send("update", id="sbi213", **pose)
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
