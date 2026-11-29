"""UDP-сторона плагина по протоколу v1.

Каждая входящая датаграмма проверяется JSON Schema целиком. Негодный
элемент ``batch`` (и любая другая ошибка схемы или исполнения) бракует
всю датаграмму: в живые борта не пишется ничего, в ответ уходит один ``error``.
"""
from __future__ import annotations

import copy
import logging
import socket
import time

from jsonschema import Draft202012Validator

from ru_atc.traffic.plugin_link import (
    SeqWindow,
    encode_datagram,
    inspect_payload,
    is_number,
    is_session,
    load_constants,
    load_schema,
    new_session,
    valid_seq,
)

log = logging.getLogger(__name__)

_VALIDATOR: Draft202012Validator | None = None


def validator() -> Draft202012Validator:
    global _VALIDATOR
    if _VALIDATOR is None:
        schema = load_schema()
        Draft202012Validator.check_schema(schema)
        _VALIDATOR = Draft202012Validator(schema)
    return _VALIDATOR


class ApplyError(Exception):
    def __init__(self, code: str, detail: str, index: int | None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.index = index


def _schema_index(errors) -> int | None:
    found: list[int] = []

    def walk(err) -> None:
        path = list(err.absolute_path)
        for pos, part in enumerate(path):
            if part == "msgs" and pos + 1 < len(path) and type(path[pos + 1]) is int:
                found.append(path[pos + 1])
        for sub in getattr(err, "context", ()) or ():
            walk(sub)

    for err in errors:
        walk(err)
    return min(found) if found else None


def _parts(message: dict) -> tuple[int, int]:
    if message.get("op") != "batch" or ("part" not in message and "parts" not in message):
        return 1, 1
    return int(message["part"]), int(message["parts"])


class FakePlugin:
    """Слушает петлю и отвечает отправителю, не на зашитый порт программы."""

    def __init__(
        self,
        listen_port: int = 0,
        *,
        clock=None,
        timeout_s: float | None = None,
        tcas_on_hello: str = "owned",
        plugin_version: str = "0.4.0-beta",
    ) -> None:
        self.c = load_constants()
        if tcas_on_hello not in self.c["tcas_values"]:
            raise ValueError(tcas_on_hello)
        self.listen_port = listen_port
        self.port = listen_port
        self.clock = clock or time.monotonic
        self.timeout_s = float(self.c["heartbeat_timeout_s"] if timeout_s is None else timeout_s)
        self.tcas_on_hello = tcas_on_hello
        self.plugin_version = plugin_version
        self.plugin_session = new_session()
        self.session: str | None = None
        self.window = SeqWindow(self.c["seq_modulus"], self.c["seq_window"])
        self.aircraft: dict[str, dict] = {}
        self.tcas = "released"
        self.tcas_owner = ""
        self.link = "idle"
        self.csl = "ok"
        self.csl_packages = 1
        self.sim_time_s = 0
        self.paused = False
        self.peer = None
        self.last_rx: float | None = None
        self._tx_seq = 1
        self._silenced = False
        self._error_items: list[dict] = []
        self._sock: socket.socket | None = None
        self.inbox: list[dict] = []
        self.outbox: list[dict] = []
        self.rejects: list[dict] = []
        self.dropped_acks = 0
        self.drop_hello_acks = 0
        self.hold_tx = False
        self.log_lines: list[str] = []

    def start(self) -> None:
        if self._sock is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        buf = int(self.c["recv_buffer_bytes"])
        for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
            try:
                sock.setsockopt(socket.SOL_SOCKET, option, buf)
            except OSError:
                log.warning("буфер фейкового плагина не выставлен")
        sock.bind((self.c["host"], self.listen_port))
        sock.setblocking(False)
        self._sock = sock
        self.port = sock.getsockname()[1]
        self.listen_port = self.port

    def close(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            sock.close()

    def __enter__(self) -> "FakePlugin":
        self.start()
        return self

    def __exit__(self, *_) -> None:
        self.close()

    @property
    def rx_last(self):
        return self.window.last

    def poll(self) -> None:
        if self._sock is None:
            return
        self._recv_all()
        self._check_silence()

    def set_tcas(self, tcas: str, owner: str = "") -> None:
        if tcas not in self.c["tcas_values"]:
            raise ValueError(tcas)
        self.tcas = tcas
        self.tcas_owner = (owner or "LiveTraffic") if tcas == "busy" else ""
        if self.session and self.peer:
            self._send(self._status_message(self.session))

    def restart(self) -> None:
        """Новый процесс плагина: другой ``plugin_session``, бортов нет, тишина."""
        self.plugin_session = new_session()
        self.session = None
        self.aircraft.clear()
        self.window.reset()
        self._tx_seq = 1
        self.tcas = "released"
        self.tcas_owner = ""
        self.link = "idle"
        self._silenced = False
        self.last_rx = None
        self._error_items.clear()
        self.peer = None

    def _recv_all(self) -> None:
        assert self._sock is not None
        while True:
            try:
                payload, addr = self._sock.recvfrom(self.c["recv_buffer_bytes"])
            except BlockingIOError:
                return
            except OSError as exc:
                if getattr(exc, "errno", None) in (socket.EAGAIN, socket.EWOULDBLOCK):
                    return
                raise
            self._on_datagram(payload, addr)

    def _on_datagram(self, payload: bytes, addr) -> None:
        code, message = inspect_payload(payload, self.c)
        if code:
            self._reply_framing(code, message, addr)
            return
        assert message is not None
        version = message.get("v")
        session = message.get("session")
        if message.get("op") == "hello" and is_session(session) and is_number(version) and version != 1:
            self._send(self._hello_ack(session, False), addr)
            return
        if not (is_number(version) and version == 1):
            if is_session(session):
                self._fail(message, addr, "version", "нужна версия 1")
            else:
                self.log_lines.append("version")
            return
        op = message.get("op")
        if isinstance(op, str) and op not in self.c["brain_to_plugin"]:
            self._fail(message, addr, "unknown_op", op[: self.c["detail_max_len"]] or "op")
            return
        errors = sorted(validator().iter_errors(message), key=lambda err: list(err.path))
        if errors:
            index = _schema_index(errors)
            self.rejects.append({"code": "schema", "index": index})
            self._fail(message, addr, "schema", "датаграмма не прошла схему", index=index)
            return
        self.inbox.append(copy.deepcopy(message))
        if op == "hello":
            self._on_hello(message, addr)
            return
        self._on_command(message, addr)

    def _reply_framing(self, code: str, message: dict | None, addr) -> None:
        if not message or not is_session(message.get("session")):
            self.log_lines.append(code)
            return
        self._fail(message, addr, code, code)

    def _on_hello(self, message: dict, addr) -> None:
        session = message["session"]
        seq = message["seq"]
        if self.session is None:
            self._open(session, seq, replace=False)
        elif session != self.session:
            self._open(session, seq, replace=True)
        else:
            if self.window.check(seq) == "accept":
                self.window.accept(seq)
            self._touch()
        self.peer = addr
        self._send(self._hello_ack(session, True), addr)
        self._send(self._status_message(session), addr)

    def _open(self, session: str, seq: int, replace: bool) -> None:
        if replace:
            self.aircraft.clear()
        self.session = session
        self.window.reset()
        self.window.accept(seq)
        self.link = "up"
        self._silenced = False
        self._touch()
        if self.tcas not in ("owned", "pending"):
            self.tcas = self.tcas_on_hello
            if self.tcas == "busy":
                self.tcas_owner = self.tcas_owner or "LiveTraffic"
            else:
                self.tcas_owner = ""

    def _on_command(self, message: dict, addr) -> None:
        if self.session is None:
            self._fail(message, addr, "no_session", "нет сессии")
            return
        if message["session"] != self.session:
            self._fail(message, addr, "wrong_session", "чужая сессия")
            return
        seq = message["seq"]
        part, parts = _parts(message)
        verdict = self.window.check(seq, part, parts)
        if verdict == "bad_parts":
            self._fail(message, addr, "schema", "parts не совпали")
            return
        if verdict == "drop":
            return
        self.peer = addr
        self._touch()
        op = message["op"]
        if op == "heartbeat":
            self.window.accept(seq, part, parts)
            return
        if op == "status_req":
            self.window.accept(seq, part, parts)
            self._send(self._status_message(self.session), addr)
            return
        if op == "bye":
            self.window.accept(seq, part, parts)
            self._shutdown("idle")
            return
        indexed = op == "batch"
        bodies = message["msgs"] if indexed else [message]
        error = self._apply(bodies, indexed)
        if error is not None:
            self._fail(message, addr, error.code, error.detail, index=error.index)
            return
        self.window.accept(seq, part, parts)

    def _apply(self, messages: list[dict], indexed: bool) -> ApplyError | None:
        draft = copy.deepcopy(self.aircraft)
        try:
            for index, message in enumerate(messages):
                self._apply_one(draft, message, index if indexed else None)
        except ApplyError as exc:
            return exc
        self.aircraft = draft
        return None

    def _apply_one(self, draft: dict, message: dict, index: int | None) -> None:
        op = message["op"]
        ident = message["id"]
        if op == "remove":
            draft.pop(ident, None)
            return
        if op == "update":
            if ident not in draft:
                raise ApplyError("unknown_id", ident, index)
            _apply_update(draft[ident], message)
            return
        if op != "spawn":
            raise ApplyError("schema", "команда", index)
        if self.tcas != "owned":
            raise ApplyError("tcas_busy", "слоты не наши", index)
        if ident not in draft and len(draft) >= self.c["max_aircraft"]:
            raise ApplyError("too_many", ident, index)
        mode_s = message.get("mode_s")
        if mode_s is not None:
            for other_id, other in draft.items():
                if other_id != ident and other.get("mode_s") == mode_s:
                    raise ApplyError("mode_s_busy", ident, index)
        draft[ident] = _spawn_record(message, draft.get(ident), self.c)

    def _shutdown(self, link: str) -> None:
        session = self.session
        self.aircraft.clear()
        self.tcas = "released"
        self.tcas_owner = ""
        self.link = link
        self.session = None
        self.window.reset()
        self._silenced = True
        if session and self.peer:
            self._send(self._status_message(session))

    def _check_silence(self) -> None:
        if self.session is None or self.last_rx is None or self._silenced:
            return
        if self.clock() - self.last_rx < self.timeout_s:
            return
        self._shutdown("timeout")

    def _touch(self) -> None:
        self.last_rx = self.clock()

    def _take_tx(self) -> int:
        seq = self._tx_seq
        self._tx_seq += 1
        if self._tx_seq > self.c["seq_modulus"] - 1:
            self._tx_seq = 1
        return seq

    def _hello_ack(self, session: str, v_ok: bool) -> dict:
        return {
            "v": self.c["protocol"],
            "op": "hello_ack",
            "seq": self._take_tx(),
            "session": session,
            "plugin_session": self.plugin_session,
            "plugin": self.c["plugin_name"],
            "plugin_version": self.plugin_version,
            "supported": [self.c["protocol"]],
            "v_ok": v_ok,
        }

    def _status_message(self, session: str) -> dict:
        ids = list(self.aircraft)
        return {
            "v": self.c["protocol"],
            "op": "status",
            "seq": self._take_tx(),
            "session": session,
            "plugin_session": self.plugin_session,
            "plugin": self.c["plugin_name"],
            "plugin_version": self.plugin_version,
            "loaded": True,
            "sim_time_s": float(self.sim_time_s),
            "paused": bool(self.paused),
            "csl": self.csl,
            "csl_packages": int(self.csl_packages),
            "tcas": self.tcas,
            "tcas_owner": self.tcas_owner,
            "aircraft": len(ids),
            "aircraft_ids": ids,
            "link": self.link,
            "errors": [dict(item) for item in self._error_items],
        }

    def _remember(self, item: dict) -> None:
        self._error_items.append(dict(item))
        cap = self.c["max_errors_retained"]
        if len(self._error_items) > cap:
            self._error_items = self._error_items[-cap:]

    def _fail(self, message: dict, addr, code: str, detail: str, index: int | None = None) -> None:
        session = message.get("session") if isinstance(message, dict) else None
        if not is_session(session):
            self.log_lines.append(code)
            return
        text = (detail or code)[: self.c["detail_max_len"]] or code
        item = {"code": code, "detail": text}
        ref = valid_seq(message.get("seq"), self.c) if isinstance(message, dict) else None
        if ref is not None:
            item["ref_seq"] = ref
        if index is not None:
            item["index"] = index
        self._remember(item)
        body = {
            "v": self.c["protocol"],
            "op": "error",
            "seq": self._take_tx(),
            "session": session,
            "plugin_session": self.plugin_session,
            **item,
        }
        self._send(body, addr)

    def _send(self, message: dict, addr=None) -> None:
        errors = list(validator().iter_errors(message))
        if errors:
            text = "; ".join(err.message for err in errors[:4])
            raise RuntimeError(f"фейк собрал негодный {message.get('op')}: {text}")
        if message.get("op") == "hello_ack" and self.drop_hello_acks > 0:
            self.drop_hello_acks -= 1
            self.dropped_acks += 1
            return
        self.outbox.append(message)
        if self.hold_tx or self._sock is None:
            return
        dest = addr or self.peer
        if dest is None:
            return
        self._sock.sendto(encode_datagram(message), dest)


def _spawn_record(message: dict, previous: dict | None, constants: dict) -> dict:
    defaults = constants["spawn_defaults"]
    lights = dict(defaults["lights"])
    if isinstance(message.get("lights"), dict):
        lights.update(message["lights"])
    on_ground = message["on_ground"] if "on_ground" in message else defaults["on_ground"]
    if "gear" in message:
        gear = message["gear"]
    else:
        gear = 1 if on_ground else 0
    record = {
        "id": message["id"],
        "icao_type": message["icao_type"],
        "callsign": message["callsign"],
        "lat": message["lat"],
        "lon": message["lon"],
        "alt_ft": message["alt_ft"],
        "heading": message["heading"],
        "pitch": message.get("pitch", defaults["pitch"]),
        "roll": message.get("roll", defaults["roll"]),
        "on_ground": on_ground,
        "gear": gear,
        "flaps": message.get("flaps", defaults["flaps"]),
        "spoilers": message.get("spoilers", defaults["spoilers"]),
        "speedbrakes": message.get("speedbrakes", defaults["speedbrakes"]),
        "slats": message.get("slats", defaults["slats"]),
        "thrust": message.get("thrust", defaults["thrust"]),
        "reverse": message.get("reverse", defaults["reverse"]),
        "nose_wheel_deg": message.get("nose_wheel_deg", defaults["nose_wheel_deg"]),
        "gs_kt": message.get("gs_kt", defaults["gs_kt"]),
        "lights": lights,
    }
    for key in ("airline", "livery", "vs_fpm", "t_s"):
        if key in message:
            record[key] = message[key]
    if "mode_s" in message:
        record["mode_s"] = message["mode_s"]
    elif previous and "mode_s" in previous:
        record["mode_s"] = previous["mode_s"]
    return record


def _apply_update(record: dict, message: dict) -> None:
    for key in (
        "lat", "lon", "alt_ft", "heading", "pitch", "roll", "on_ground", "gear",
        "flaps", "spoilers", "speedbrakes", "slats", "thrust", "reverse",
        "nose_wheel_deg", "gs_kt", "vs_fpm", "t_s",
    ):
        if key in message:
            record[key] = message[key]
    if isinstance(message.get("lights"), dict):
        record.setdefault("lights", {}).update(message["lights"])
