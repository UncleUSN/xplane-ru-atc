"""Клиент протокола v1 и фейковый плагин. Сеть — только 127.0.0.1, часы подставные."""
import json
import socket
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from ru_atc import __version__
from ru_atc.config import load_config
from ru_atc.traffic.plugin_link import (
    UDP_RESET_READS,
    PacketTooLarge,
    PluginLink,
    SeqWindow,
    configure_udp_socket,
    encode_datagram,
    load_constants,
    load_schema,
    split_commands,
    udp_icmp_unreachable,
)
from tests.fakes.fake_plugin import FakePlugin

ROOT = Path(__file__).resolve().parents[1]


class ManualClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def constants():
    return load_constants()


@pytest.fixture
def link_pair(constants):
    clock = ManualClock()
    fake = FakePlugin(clock=clock, timeout_s=constants["heartbeat_timeout_s"])
    fake.start()
    link = PluginLink(
        plugin_port=fake.port,
        listen_port=0,
        clock=clock,
        hello_interval_s=1.0 / constants["hello_hz"],
        heartbeat_interval_s=1.0 / constants["heartbeat_hz"],
        timeout_s=constants["heartbeat_timeout_s"],
    )
    link.start(background=False)
    try:
        yield link, fake, clock
    finally:
        link.close()
        fake.close()


def plane(ident="sbi213", **over):
    body = {
        "id": ident,
        "icao_type": "B738",
        "callsign": "SBI213" if ident == "sbi213" else ident.upper()[:8],
        "lat": 55.972642,
        "lon": 37.414589,
        "alt_ft": 630,
        "heading": 263,
    }
    body.update(over)
    return body


def handshake(link, fake):
    for _ in range(8):
        link.poll()
        fake.poll()
        if link.up and link.tcas == "owned":
            return
    raise AssertionError(f"нет рукопожатия, up={link.up} tcas={link.tcas}")


def pump_until(link, fake, ready, rounds=8):
    for _ in range(rounds):
        link.poll()
        fake.poll()
        if ready():
            return
    raise AssertionError("состояние не дождались")


def test_seq_window_matches_contract(constants):
    modulus = constants["seq_modulus"]
    window = constants["seq_window"]
    for case in constants["seq_cases"]:
        seqs = SeqWindow(modulus, window)
        if case["last"] is not None:
            seqs.last = case["last"]
            seen = case.get("seen_parts", [1])
            seqs.seen[case["last"]] = set(seen)
            seqs.expected[case["last"]] = case.get("parts", 1)
        part = case.get("part", 1)
        parts = case.get("parts", 1)
        got = seqs.check(case["new"], part, parts) == "accept"
        assert got is case["accept"], case


def test_handshake(link_pair):
    link, fake, _clock = link_pair
    handshake(link, fake)
    assert link.session == fake.session
    assert link.plugin_session == fake.plugin_session
    assert link.version_ok is True
    assert link.socket.getsockname()[0] == load_constants()["host"]
    assert fake.inbox[0]["op"] == "hello"
    assert fake.inbox[0]["app"] == load_constants()["app_name"]
    assert fake.outbox[0]["op"] == "hello_ack"
    assert fake.outbox[0]["v_ok"] is True
    assert fake.outbox[1]["op"] == "status"
    assert fake.outbox[1]["tcas"] == "owned"


def test_spawn_update_remove_and_gear_defaults(link_pair):
    link, fake, _clock = link_pair
    handshake(link, fake)
    link.spawn(plane(on_ground=True))
    pump_until(link, fake, lambda: "sbi213" in fake.aircraft)
    assert fake.aircraft["sbi213"]["gear"] == 1
    assert fake.aircraft["sbi213"]["lights"]["beacon"] is True
    link.spawn(plane("afl100", callsign="AFL100", icao_type="A320", alt_ft=10000))
    pump_until(link, fake, lambda: "afl100" in fake.aircraft)
    assert fake.aircraft["afl100"]["gear"] == 0
    assert fake.aircraft["afl100"]["on_ground"] is False
    link.update({"id": "sbi213", "lat": 55.9812, "lon": 37.431, "alt_ft": 2500, "heading": 270})
    pump_until(link, fake, lambda: fake.aircraft["sbi213"]["alt_ft"] == 2500)
    link.remove("sbi213")
    pump_until(link, fake, lambda: "sbi213" not in fake.aircraft)
    assert "afl100" in fake.aircraft


def test_lost_hello_ack_then_retry(link_pair):
    link, fake, clock = link_pair
    session = link.session
    fake.drop_hello_acks = 1
    link.poll()
    fake.poll()
    assert not link.up
    assert fake.session == session
    assert fake.dropped_acks == 1
    clock.advance(1)
    link.poll()
    fake.poll()
    link.poll()
    assert link.up
    assert link.session == session
    hellos = [message["seq"] for message in fake.inbox if message["op"] == "hello"]
    assert hellos == [1, 2]


def test_repeated_hello_is_acked_and_keeps_aircraft(link_pair, constants):
    link, fake, _clock = link_pair
    handshake(link, fake)
    link.spawn(plane())
    pump_until(link, fake, lambda: "sbi213" in fake.aircraft)
    last = fake.rx_last
    acks = sum(1 for message in fake.outbox if message["op"] == "hello_ack")
    raw = encode_datagram({
        "v": constants["protocol"],
        "op": "hello",
        "seq": 1,
        "session": link.session,
        "app": constants["app_name"],
    })
    link.socket.sendto(raw, (constants["host"], fake.port))
    fake.poll()
    assert "sbi213" in fake.aircraft
    assert fake.rx_last == last
    assert sum(1 for message in fake.outbox if message["op"] == "hello_ack") == acks + 1


def test_heartbeat_when_idle(link_pair, constants):
    link, fake, clock = link_pair
    handshake(link, fake)
    # 0.5 и 1.0 точно представимы в binary64, граница «раз в секунду» не разъезжается.
    period = 1.0 / constants["heartbeat_hz"]
    clock.advance(period / 2)
    link.poll()
    fake.poll()
    assert not [message for message in fake.inbox if message["op"] == "heartbeat"]
    clock.advance(period / 2)
    link.poll()
    fake.poll()
    beats = [message for message in fake.inbox if message["op"] == "heartbeat"]
    assert len(beats) == 1
    assert beats[0]["session"] == link.session
    clock.advance(period)
    link.poll()
    fake.poll()
    assert len([message for message in fake.inbox if message["op"] == "heartbeat"]) == 2


def test_timeout_respawns_without_new_session(link_pair):
    link, fake, clock = link_pair
    handshake(link, fake)
    link.spawn(plane())
    pump_until(link, fake, lambda: "sbi213" in fake.aircraft)
    session = link.session
    seq_before = link.next_seq
    clock.advance(link._timeout_s)
    fake.hold_tx = True
    fake.poll()
    assert fake.session is None
    assert fake.aircraft == {}
    fake.hold_tx = False
    link.poll()
    assert not link.up
    fake.poll()
    hello = [message for message in fake.inbox if message["op"] == "hello"][-1]
    assert hello["session"] == session
    assert hello["seq"] == seq_before
    assert hello["seq"] != 1
    link.poll()
    assert link.up
    assert link.session == session
    fake.poll()
    assert "sbi213" in fake.aircraft
    assert link.plugin_session == fake.plugin_session


def test_plugin_restart_accepts_seq_from_one_and_respawns(link_pair):
    link, fake, clock = link_pair
    handshake(link, fake)
    link.spawn(plane())
    pump_until(link, fake, lambda: "sbi213" in fake.aircraft)
    old_plugin = fake.plugin_session
    session = link.session
    seq_before = link.next_seq
    fake.restart()
    assert fake.plugin_session != old_plugin
    clock.advance(link._timeout_s)
    link.poll()
    fake.poll()
    link.poll()
    assert link.up
    assert link.session == session
    assert link.plugin_session == fake.plugin_session
    assert link.plugin_session != old_plugin
    assert link.next_seq > seq_before
    fake.poll()
    assert "sbi213" in fake.aircraft
    ack = [message for message in fake.outbox if message["op"] == "hello_ack"][-1]
    assert ack["seq"] == 1
    assert ack["plugin_session"] == fake.plugin_session


def test_tcas_pending_holds_spawn(constants):
    clock = ManualClock()
    fake = FakePlugin(clock=clock, tcas_on_hello="pending", timeout_s=constants["heartbeat_timeout_s"])
    fake.start()
    link = PluginLink(
        plugin_port=fake.port,
        listen_port=0,
        clock=clock,
        hello_interval_s=1,
        heartbeat_interval_s=1,
        timeout_s=constants["heartbeat_timeout_s"],
    )
    link.start(background=False)
    try:
        for _ in range(8):
            link.poll()
            fake.poll()
            if link.up:
                break
        assert link.up
        assert link.tcas == "pending"
        link.spawn(plane())
        link.poll()
        fake.poll()
        assert "sbi213" not in fake.aircraft
        assert not [message for message in fake.inbox if message["op"] in ("spawn", "batch")]
        fake.set_tcas("owned")
        link.poll()
        fake.poll()
        assert "sbi213" in fake.aircraft
    finally:
        link.close()
        fake.close()


def test_split_frames_share_seq(link_pair, constants):
    link, fake, _clock = link_pair
    handshake(link, fake)
    bodies = [plane(f"a{index:02d}", callsign=f"A{index:02d}", lat=55.1 + index * 0.01) for index in range(6)]
    queued = [{"op": "spawn", **body} for body in bodies]
    whole = split_commands(
        queued,
        seq=1,
        session=link.session,
        max_packet_bytes=constants["max_packet_bytes"],
        max_parts=constants["max_parts"],
        version=constants["protocol"],
    )
    assert len(whole) == 1
    link.max_packet_bytes = len(encode_datagram(whole[0])) - 1
    for body in bodies:
        link.spawn(body)
    link.poll()
    fake.poll()
    parts = [message for message in fake.inbox if message.get("op") == "batch" and "part" in message]
    assert len(parts) >= 2
    assert len({message["seq"] for message in parts}) == 1
    assert parts[0]["parts"] == len(parts)
    assert parts[0]["parts"] <= constants["max_parts"]
    assert {message["part"] for message in parts} == set(range(1, len(parts) + 1))
    for body in bodies:
        assert body["id"] in fake.aircraft
    assert not fake.rejects


def test_same_id_stays_in_one_part(constants):
    session = "a1b2c3d4e5f60718"
    first = {"op": "spawn", **plane("sbi213", on_ground=True, gear=1)}
    second = {"op": "update", "id": "sbi213", "lat": 56.0, "lon": 37.5, "alt_ft": 4000, "heading": 90}
    other = {"op": "spawn", **plane("afl100", callsign="AFL100", icao_type="A320")}
    version = constants["protocol"]
    # Размер пары как части batch: поля part/parts уже входят, вместе с чужим бортом не влезет.
    pair_part = {
        "v": version, "op": "batch", "seq": 4, "session": session, "part": 1, "parts": 2,
        "msgs": [first, second],
    }
    limit = len(encode_datagram(pair_part))
    parts = split_commands(
        [first, second, other], seq=4, session=session,
        max_packet_bytes=limit, max_parts=constants["max_parts"], version=version,
    )
    assert len(parts) == 2
    assert parts[0]["seq"] == parts[1]["seq"] == 4
    home = next(part for part in parts if any(item["id"] == "sbi213" for item in part["msgs"]))
    assert [item["op"] for item in home["msgs"]] == ["spawn", "update"]
    assert all(item["id"] == "sbi213" for item in home["msgs"])
    with pytest.raises(PacketTooLarge):
        split_commands(
            [first, second, other], seq=4, session=session,
            max_packet_bytes=20, max_parts=constants["max_parts"], version=version,
        )


def test_reordered_parts_both_apply(constants):
    clock = ManualClock()
    fake = FakePlugin(clock=clock)
    fake.start()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((constants["host"], 0))
    sock.setblocking(False)
    try:
        session = "a1b2c3d4e5f60718"
        hello = {
            "v": constants["protocol"], "op": "hello", "seq": 1, "session": session,
            "app": constants["app_name"],
        }
        sock.sendto(encode_datagram(hello), (constants["host"], fake.port))
        fake.poll()
        assert fake.session == session

        def part(number, ident):
            return {
                "v": constants["protocol"],
                "op": "batch",
                "seq": 2,
                "session": session,
                "part": number,
                "parts": 2,
                "msgs": [dict(plane(ident, callsign=ident.upper()), op="spawn")],
            }

        sock.sendto(encode_datagram(part(2, "second")), (constants["host"], fake.port))
        sock.sendto(encode_datagram(part(1, "first")), (constants["host"], fake.port))
        fake.poll()
        assert list(fake.aircraft) == ["second", "first"]
        batches = [message for message in fake.inbox if message["op"] == "batch"]
        assert [message["part"] for message in batches] == [2, 1]
        assert {message["seq"] for message in batches} == {2}
    finally:
        sock.close()
        fake.close()


def test_client_frames_match_schema(link_pair):
    link, fake, clock = link_pair
    handshake(link, fake)
    link.spawn(plane())
    pump_until(link, fake, lambda: "sbi213" in fake.aircraft)
    link.update({"id": "sbi213", "lat": 56.0, "lon": 37.5, "alt_ft": 2500, "heading": 270})
    pump_until(link, fake, lambda: fake.aircraft["sbi213"]["alt_ft"] == 2500)
    clock.advance(1)
    link.poll()
    fake.poll()
    link.remove("sbi213")
    pump_until(link, fake, lambda: "sbi213" not in fake.aircraft)
    schema = Draft202012Validator(load_schema())
    ops = set()
    for message in fake.inbox:
        errors = list(schema.iter_errors(message))
        assert not errors, (message["op"], [err.message for err in errors])
        ops.add(message["op"])
    assert {"hello", "spawn", "update", "remove", "heartbeat"} <= ops
    assert fake.rejects == []
    for message in fake.outbox:
        assert not list(schema.iter_errors(message))


def test_invalid_item_rejects_whole_datagram(link_pair, constants):
    link, fake, _clock = link_pair
    handshake(link, fake)
    link.spawn(plane())
    pump_until(link, fake, lambda: "sbi213" in fake.aircraft)
    bad = {
        "v": constants["protocol"],
        "op": "batch",
        "seq": fake.rx_last + 1,
        "session": link.session,
        "msgs": [
            dict(plane("good01", callsign="GOOD01"), op="spawn"),
            dict(plane("bad01", callsign="BAD01", lat=999), op="spawn"),
        ],
    }
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((constants["host"], 0))
    try:
        sock.sendto(encode_datagram(bad), (constants["host"], fake.port))
        fake.poll()
        assert "sbi213" in fake.aircraft
        assert "good01" not in fake.aircraft
        assert "bad01" not in fake.aircraft
        assert len(fake.rejects) == 1
        assert fake.rejects[0]["code"] == "schema"
        assert fake.rejects[0]["index"] == 1
        sock.setblocking(False)
        payload, _addr = sock.recvfrom(constants["recv_buffer_bytes"])
        message = json.loads(payload.decode("utf-8"))
        assert message["op"] == "error"
        assert message["code"] == "schema"
        assert message["index"] == 1
        assert message["session"] == link.session
        assert "схему" in message["detail"]
        with pytest.raises(BlockingIOError):
            sock.recvfrom(constants["recv_buffer_bytes"])
        schema = Draft202012Validator(load_schema())
        assert not list(schema.iter_errors(message))
    finally:
        sock.close()


def test_wrong_session_keeps_aircraft_and_client_session(link_pair, constants):
    link, fake, clock = link_pair
    handshake(link, fake)
    link.spawn(plane())
    pump_until(link, fake, lambda: "sbi213" in fake.aircraft)
    last = fake.rx_last
    other = "0123456789abcdef" if link.session != "0123456789abcdef" else "fedcba9876543210"
    foreign = {
        "v": constants["protocol"],
        "op": "remove",
        "seq": last + 1,
        "session": other,
        "id": "sbi213",
    }
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((constants["host"], 0))
    try:
        sock.sendto(encode_datagram(foreign), (constants["host"], fake.port))
        fake.poll()
        assert "sbi213" in fake.aircraft
        assert fake.tcas == "owned"
        assert fake.rx_last == last
        sock.setblocking(False)
        payload, _addr = sock.recvfrom(constants["recv_buffer_bytes"])
        message = json.loads(payload.decode("utf-8"))
        assert message["code"] == "wrong_session"
        assert message["session"] == other
        with pytest.raises(BlockingIOError):
            sock.recvfrom(constants["recv_buffer_bytes"])
    finally:
        sock.close()

    session = link.session
    fake.session = other
    clock.advance(1)
    link.poll()
    fake.poll()
    assert "sbi213" in fake.aircraft
    assert fake.tcas == "owned"
    link.poll()
    assert any(item.get("code") == "wrong_session" for item in link.errors)
    assert link.session == session
    assert "sbi213" in link.desired_ids
    assert "sbi213" in fake.aircraft


def test_parts_mismatch_does_not_apply_second_datagram(constants):
    fake = FakePlugin()
    fake.start()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((constants["host"], 0))
    try:
        session = "a1b2c3d4e5f60718"
        sock.sendto(encode_datagram({
            "v": constants["protocol"], "op": "hello", "seq": 1, "session": session,
            "app": constants["app_name"],
        }), (constants["host"], fake.port))
        fake.poll()

        def batch(part, parts, ident):
            return {
                "v": constants["protocol"], "op": "batch", "seq": 2, "session": session,
                "part": part, "parts": parts,
                "msgs": [dict(plane(ident, callsign=ident.upper()), op="spawn")],
            }

        sock.sendto(encode_datagram(batch(1, 2, "first")), (constants["host"], fake.port))
        sock.sendto(encode_datagram(batch(2, 3, "second")), (constants["host"], fake.port))
        fake.poll()
        assert "first" in fake.aircraft
        assert "second" not in fake.aircraft
        errors = [message for message in fake.outbox if message["op"] == "error"]
        assert len(errors) == 1
        assert errors[0]["code"] == "schema"
    finally:
        sock.close()
        fake.close()


def test_traffic_config_defaults_come_from_constants(cfg, constants):
    assert cfg["traffic"]["enabled"] is False
    assert cfg["traffic"]["plugin_host"] == constants["host"]
    assert cfg["traffic"]["plugin_port"] == constants["plugin_port"]
    assert cfg["traffic"]["listen_port"] == constants["brain_port"]
    example = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    assert example["traffic"]["enabled"] is False
    assert example["traffic"]["plugin_host"] == constants["host"]
    assert example["traffic"]["plugin_port"] == constants["plugin_port"]
    assert example["traffic"]["listen_port"] == constants["brain_port"]
    setup = (ROOT / "docs" / "wiki" / "Настройка.md").read_text(encoding="utf-8")
    assert f"plugin_port: {constants['plugin_port']}" in setup
    assert f"listen_port: {constants['brain_port']}" in setup


def test_traffic_config_override(tmp_path, constants):
    path = tmp_path / "config.yaml"
    path.write_text("traffic:\n  enabled: true\n  listen_port: 20000\n", encoding="utf-8")
    cfg = load_config(str(path))
    assert cfg["traffic"]["enabled"] is True
    assert cfg["traffic"]["listen_port"] == 20000
    assert cfg["traffic"]["plugin_port"] == constants["plugin_port"]


def test_disabled_does_not_bind(cfg):
    link = PluginLink.from_config(cfg)
    link.start()
    try:
        assert link.socket is None
        link.spawn(plane())
        link.poll()
        assert link.desired_ids == ["sbi213"]
        assert not link.up
    finally:
        link.close()


def test_only_loopback_host(constants):
    with pytest.raises(ValueError):
        PluginLink(plugin_host="10.1.2.3", plugin_port=9, listen_port=0).start(background=False)
    clock = ManualClock()
    fake = FakePlugin(clock=clock)
    fake.start()
    link = PluginLink(plugin_host="localhost", plugin_port=fake.port, listen_port=0, clock=clock)
    link.start(background=False)
    try:
        link.poll()
        fake.poll()
        assert fake.inbox[0]["op"] == "hello"
        assert link._host == constants["host"]
    finally:
        link.close()
        fake.close()


def test_protocol_numbers_are_not_copied_into_python():
    banned = ("16420", "16421", "32768", "127.0.0.1")
    for relative in (
        "ru_atc/traffic/plugin_link.py",
        "ru_atc/config.py",
        "tests/fakes/fake_plugin.py",
    ):
        text = (ROOT / relative).read_text(encoding="utf-8")
        for token in banned:
            assert token not in text, (relative, token)


def _wsa_reset() -> ConnectionResetError:
    err = ConnectionResetError(10054, "An existing connection was forcibly closed by the remote host")
    err.winerror = 10054
    err.errno = 10054
    return err


class _ScriptedSocket:
    """Подмена UDP-сокета: очередь приёма и запись исходящих, без ядра."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.sent: list[bytes] = []
        self.closed = False

    def recvfrom(self, _size):
        if not self.steps:
            raise BlockingIOError()
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    def sendto(self, payload, _addr):
        self.sent.append(payload)

    def close(self):
        self.closed = True

    def getsockname(self):
        return (load_constants()["host"], 1)


def _swap_socket(link: PluginLink, dummy: _ScriptedSocket):
    real = link.socket
    link._sock = dummy
    if real is not None:
        real.close()


def test_windows_connreset_does_not_stop_receive(constants):
    clock = ManualClock()
    link = PluginLink(plugin_port=9, listen_port=0, clock=clock)
    link.start(background=False)
    plugin_session = "0f1e2d3c4b5a6978"
    ack = {
        "v": constants["protocol"],
        "op": "hello_ack",
        "seq": 1,
        "session": link.session,
        "plugin_session": plugin_session,
        "plugin": constants["plugin_name"],
        "plugin_version": __version__,
        "supported": [constants["protocol"]],
        "v_ok": True,
    }
    dummy = _ScriptedSocket([
        _wsa_reset(),
        (encode_datagram(ack), (constants["host"], 9)),
        BlockingIOError(),
    ])
    _swap_socket(link, dummy)
    try:
        link.poll()
        assert link.up
        assert link.plugin_session == plugin_session
        assert link.version_ok is True
        assert dummy.steps == []
    finally:
        link._sock = None
        link.close()


def test_windows_connreset_burst_returns_and_hello_still_goes(constants):
    link = PluginLink(plugin_port=9, listen_port=0)
    link.start(background=False)
    dummy = _ScriptedSocket([_wsa_reset() for _ in range(UDP_RESET_READS + 5)])
    _swap_socket(link, dummy)
    try:
        link.poll()
        assert not link.up
        assert len(dummy.steps) == 5
        assert dummy.sent, "hello должен уйти после пачки 10054"
        hello = json.loads(dummy.sent[-1].decode("utf-8"))
        assert hello["op"] == "hello"
        assert hello["session"] == link.session
    finally:
        link._sock = None
        link.close()


def test_windows_send_connreset_retries_same_seq():
    link = PluginLink(plugin_port=9, listen_port=0)
    link.start(background=False)

    class SendReset(_ScriptedSocket):
        def __init__(self):
            super().__init__([])
            self.failed = False

        def recvfrom(self, _size):
            raise BlockingIOError()

        def sendto(self, payload, _addr):
            if not self.failed:
                self.failed = True
                raise _wsa_reset()
            self.sent.append(payload)

    dummy = SendReset()
    _swap_socket(link, dummy)
    try:
        link.poll()
        assert dummy.sent == []
        assert link.next_seq == 1
        link.poll()
        assert len(dummy.sent) == 1
        first = json.loads(dummy.sent[0].decode("utf-8"))
        assert first["op"] == "hello"
        assert first["seq"] == 1
        assert link.next_seq == 2
    finally:
        link._sock = None
        link.close()


def test_udp_icmp_unreachable_accepts_reset_and_refused():
    import errno

    reset = ConnectionResetError(10054, "forcibly closed")
    reset.winerror = 10054
    refused = ConnectionRefusedError(111, "connection refused")
    refused.errno = 111
    bare = OSError("icmp")
    bare.winerror = 10061
    # OSError(111) конструктор превращает в ConnectionRefusedError.
    linux_refused = OSError.__new__(OSError)
    linux_refused.errno = errno.ECONNREFUSED
    linux_reset = OSError.__new__(OSError)
    linux_reset.errno = errno.ECONNRESET
    assert not isinstance(linux_refused, ConnectionRefusedError)
    assert not isinstance(linux_reset, ConnectionResetError)
    assert udp_icmp_unreachable(reset)
    assert udp_icmp_unreachable(refused)
    assert udp_icmp_unreachable(bare)
    assert udp_icmp_unreachable(linux_refused)
    assert udp_icmp_unreachable(linux_reset)
    assert not udp_icmp_unreachable(TimeoutError())
    assert not udp_icmp_unreachable(OSError(errno.EBADF, "bad fd"))


def test_configure_udp_socket_disables_connreset_on_windows(monkeypatch):
    import ctypes

    from ru_atc.traffic import plugin_link as link

    calls: list[tuple] = []

    class Ioctl:
        def __call__(self, handle, code, inbuf, inlen, outbuf, outlen, returned, overlapped, completion):
            calls.append((handle, int(code), int(inlen), outbuf, outlen, overlapped, completion))
            return 0

    class WinDLL:
        def __init__(self, name, use_last_error=False):
            assert name == "ws2_32"
            assert use_last_error is True
            self.WSAIoctl = Ioctl()

    monkeypatch.setattr(link.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", WinDLL, raising=False)

    class Sock:
        def __init__(self) -> None:
            self.blocking: bool | None = None

        def setsockopt(self, _level, _opt, _value) -> None:
            return None

        def ioctl(self, _code, _value) -> None:
            raise AssertionError("socket.ioctl не принимает SIO_UDP_CONNRESET")

        def fileno(self) -> int:
            return 42

        def setblocking(self, flag: bool) -> None:
            self.blocking = flag

    sock = Sock()
    configure_udp_socket(sock, 65536)
    assert calls == [(
        42,
        link._SIO_UDP_CONNRESET,
        ctypes.sizeof(ctypes.wintypes.DWORD),
        None,
        0,
        None,
        None,
    )]
    assert sock.blocking is False

    class BrokenIoctl:
        def __call__(self, *_args):
            raise ValueError("invalid ioctl command")

    class BrokenDLL:
        def __init__(self, _name, use_last_error=False):
            self.WSAIoctl = BrokenIoctl()

    monkeypatch.setattr(ctypes, "WinDLL", BrokenDLL, raising=False)
    configure_udp_socket(sock, 65536)
    assert sock.blocking is False


def test_configure_udp_socket_skips_connreset_off_windows(monkeypatch):
    import ctypes

    from ru_atc.traffic import plugin_link as link

    monkeypatch.setattr(link.sys, "platform", "linux")

    def no_windll(*_args, **_kwargs):
        raise AssertionError("WSAIoctl на Linux не нужен")

    monkeypatch.setattr(ctypes, "WinDLL", no_windll, raising=False)

    class Sock:
        def __init__(self) -> None:
            self.blocking: bool | None = None

        def setsockopt(self, _level, _opt, _value) -> None:
            return None

        def ioctl(self, _code, _value) -> None:
            raise AssertionError("socket.ioctl на Linux не вызываем")

        def setblocking(self, flag: bool) -> None:
            self.blocking = flag

    sock = Sock()
    configure_udp_socket(sock, 65536)
    assert sock.blocking is False


def test_busy_listen_port_retries_same_port(constants):
    clock = ManualClock()
    holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    holder.bind((constants["host"], 0))
    port = holder.getsockname()[1]
    fake = FakePlugin(clock=clock)
    fake.start()
    before = len(list(Path("/proc/self/fd").iterdir())) if Path("/proc/self/fd").is_dir() else None
    link = PluginLink(
        plugin_port=fake.port,
        listen_port=port,
        clock=clock,
        hello_interval_s=1.0,
        heartbeat_interval_s=1.0,
        timeout_s=constants["heartbeat_timeout_s"],
    )
    try:
        link.start(background=False)
        if before is not None:
            after = len(list(Path("/proc/self/fd").iterdir()))
            assert after == before
        assert link.socket is None
        assert link.listen_port == port
        link.poll()
        assert link.socket is None
        holder.close()
        holder = None
        link.poll()
        assert link.socket is None
        clock.advance(link._bind_interval)
        link.poll()
        assert link.socket is not None
        assert link.socket.getsockname() == (constants["host"], port)
        fake.poll()
        assert fake.inbox[0]["op"] == "hello"
        assert fake.inbox[0]["session"] == link.session
    finally:
        link.close()
        fake.close()
        if holder is not None:
            holder.close()
    again = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        again.bind((constants["host"], port))
    finally:
        again.close()


def test_busy_port_background_thread_stops(constants):
    holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    holder.bind((constants["host"], 0))
    port = holder.getsockname()[1]
    link = PluginLink(plugin_port=9, listen_port=port)
    try:
        link.start()
        thread = link._thread
        assert thread is not None and thread.is_alive()
        assert link.socket is None
        assert link.listen_port == port
        link.close()
        assert not thread.is_alive()
        assert link.socket is None
    finally:
        holder.close()
        link.close()


def test_background_thread_stops_and_releases_port(constants):
    link = PluginLink(plugin_port=9, listen_port=0)
    link.start()
    thread = link._thread
    assert thread is not None and thread.is_alive()
    port = link.listen_port
    assert port != 0
    link.close()
    assert not thread.is_alive()
    assert link.socket is None
    link.close()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind((constants["host"], port))
    finally:
        sock.close()


def test_disabled_traffic_does_not_touch_the_app(cfg):
    from ru_atc.app import App

    app = App(cfg, demo=True, no_voice=True)
    assert cfg["traffic"]["enabled"] is False
    app._start_plugin_link()
    assert app.plugin_link is None
    app._stop_plugin_link()


def test_disabled_traffic_is_logged_at_start(cfg, caplog):
    import logging

    from ru_atc.app import App

    app = App(cfg, demo=True, no_voice=True)
    with caplog.at_level(logging.INFO, logger="ru_atc"):
        app._start_plugin_link()
    assert "Трафик выключен (traffic.enabled=false в config.yaml)" in caplog.text
    assert caplog.text.count("Трафик выключен (traffic.enabled=false в config.yaml)") == 1
    app._stop_plugin_link()


def test_enabled_traffic_is_logged_at_start(cfg, caplog):
    import logging

    from ru_atc.app import App

    cfg["traffic"]["enabled"] = True
    cfg["traffic"]["listen_port"] = 0
    cfg["traffic"]["plugin_port"] = 9
    app = App(cfg, demo=True, no_voice=True)
    with caplog.at_level(logging.INFO, logger="ru_atc"):
        app._start_plugin_link()
    assert "Трафик включён (traffic.enabled=true)" in caplog.text
    assert "traffic.enabled=false" not in caplog.text
    app._stop_plugin_link()


def test_app_stop_closes_plugin_thread_and_port(cfg, constants):
    from ru_atc.app import App

    cfg["traffic"]["enabled"] = True
    cfg["traffic"]["listen_port"] = 0
    cfg["traffic"]["plugin_port"] = 9
    app = App(cfg, demo=True, no_voice=True)
    app._start_plugin_link()
    link = app.plugin_link
    assert link is not None and link.socket is not None
    thread = link._thread
    port = link.listen_port
    assert thread is not None and thread.is_alive()
    app._stop_plugin_link()
    assert app.plugin_link is None
    assert not thread.is_alive()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind((constants["host"], port))
    finally:
        sock.close()


def test_periodic_status_holds_the_link(link_pair, constants):
    link, fake, clock = link_pair
    handshake(link, fake)
    session = link.session
    period = 1.0 / constants["status_hz"]
    for step in range(4):
        clock.advance(period)
        link.poll()
        fake.poll()
        link.poll()
        assert link.up, step
        assert fake.session == session
        assert fake.tcas == "owned"
    assert link.session == session
    assert link.tcas == "owned"
    assert link.plugin_session == fake.plugin_session


def test_tcas_loss_keeps_session_and_respawns_at_1hz(link_pair, constants):
    link, fake, clock = link_pair
    handshake(link, fake)
    link.spawn(plane())
    pump_until(link, fake, lambda: "sbi213" in fake.aircraft)
    session = link.session
    plugin_session = fake.plugin_session
    fake.set_tcas("busy", "LiveTraffic")
    link.poll()
    assert link.up
    assert link.tcas == "busy"
    assert link.session == session
    assert link.plugin_session == plugin_session
    assert fake.session == session
    assert "sbi213" not in fake.aircraft
    assert "sbi213" in link.desired_ids
    fake.poll()
    link.poll()
    assert fake.tcas == "busy"
    assert "sbi213" not in fake.aircraft
    clock.advance(1.0 / constants["hello_hz"])
    fake.poll()
    assert fake.tcas == "owned"
    assert fake.aircraft == {}
    link.poll()
    fake.poll()
    assert link.up
    assert link.session == session
    assert "sbi213" in fake.aircraft


def test_pending_is_not_acquired_again(constants):
    clock = ManualClock()
    fake = FakePlugin(clock=clock, tcas_on_hello="pending", timeout_s=constants["heartbeat_timeout_s"])
    fake.start()
    link = PluginLink(
        plugin_port=fake.port,
        listen_port=0,
        clock=clock,
        hello_interval_s=1.0,
        heartbeat_interval_s=1.0,
        timeout_s=constants["heartbeat_timeout_s"],
    )
    link.start(background=False)
    try:
        for _ in range(6):
            link.poll()
            fake.poll()
            if link.up:
                break
        assert link.tcas == "pending"
        for _ in range(3):
            clock.advance(1.0)
            link.poll()
            fake.poll()
            link.poll()
            assert fake.tcas == "pending"
            assert link.tcas == "pending"
            assert fake.session == link.session
        assert fake.aircraft == {}
    finally:
        link.close()
        fake.close()


def test_unknown_field_is_kept(constants):
    clock = ManualClock()
    fake = FakePlugin(clock=clock)
    fake.start()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((constants["host"], 0))
    try:
        session = "a1b2c3d4e5f60718"
        sock.sendto(encode_datagram({
            "v": constants["protocol"],
            "op": "hello",
            "seq": 1,
            "session": session,
            "app": constants["app_name"],
        }), (constants["host"], fake.port))
        fake.poll()
        spawn = {
            "v": constants["protocol"],
            "op": "spawn",
            "seq": 2,
            "session": session,
            "future_field": True,
            "lights": {"nav": True, "logo": True},
            **plane(),
        }
        sock.sendto(encode_datagram(spawn), (constants["host"], fake.port))
        fake.poll()
        assert "sbi213" in fake.aircraft
        assert fake.rejects == []
        assert not [message for message in fake.outbox if message.get("op") == "error"]
    finally:
        sock.close()
        fake.close()


def test_livery_at_limit_is_applied_and_longer_is_rejected(link_pair, constants):
    link, fake, _clock = link_pair
    handshake(link, fake)
    ok = "L" * constants["livery_max_len"]
    link.spawn(plane(livery=ok))
    pump_until(link, fake, lambda: fake.aircraft.get("sbi213", {}).get("livery") == ok)
    bad = {
        "v": constants["protocol"],
        "op": "spawn",
        "seq": fake.rx_last + 1,
        "session": link.session,
        "livery": "L" * (constants["livery_max_len"] + 1),
        **{key: value for key, value in plane().items()},
    }
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((constants["host"], 0))
    sock.setblocking(False)
    try:
        sock.sendto(encode_datagram(bad), (constants["host"], fake.port))
        fake.poll()
        assert fake.aircraft["sbi213"]["livery"] == ok
        payload, _addr = sock.recvfrom(constants["recv_buffer_bytes"])
        message = json.loads(payload.decode("utf-8"))
        assert message["op"] == "error"
        assert message["code"] == "schema"
        with pytest.raises(BlockingIOError):
            sock.recvfrom(constants["recv_buffer_bytes"])
    finally:
        sock.close()


def test_client_rejects_livery_and_aircraft_over_the_limit(constants):
    link = PluginLink(plugin_port=9, listen_port=0)
    try:
        link.spawn(plane(livery="L" * constants["livery_max_len"]))
        with pytest.raises(ValueError):
            link.spawn(plane("long", callsign="LONG", livery="L" * (constants["livery_max_len"] + 1)))
        with pytest.raises(ValueError):
            link.spawn(plane("empty", callsign="EMPTY", livery=""))
        assert link.desired_ids == ["sbi213"]
    finally:
        link.close()


def test_sixty_fourth_aircraft_is_too_many(link_pair, constants):
    link, fake, _clock = link_pair
    handshake(link, fake)
    limit = constants["max_aircraft"]
    for index in range(limit):
        link.spawn(plane(f"a{index:02d}", callsign=f"C{index:02d}"))
    pump_until(link, fake, lambda: len(fake.aircraft) == limit, rounds=6)
    with pytest.raises(ValueError):
        link.spawn(plane("overflow", callsign="OVERFLOW"))
    assert "overflow" not in link.desired_ids
    assert len(fake.aircraft) == limit
    # Повтор уже существующего id на потолке — замена, не 64-й борт.
    link.spawn(plane("a00", callsign="C00", alt_ft=700))
    pump_until(link, fake, lambda: fake.aircraft["a00"]["alt_ft"] == 700)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((constants["host"], 0))
    sock.setblocking(False)
    try:
        extra = {
            "v": constants["protocol"],
            "op": "spawn",
            "seq": fake.rx_last + 1,
            "session": link.session,
            **plane("overflow", callsign="OVERFLOW"),
        }
        sock.sendto(encode_datagram(extra), (constants["host"], fake.port))
        fake.poll()
        assert "overflow" not in fake.aircraft
        assert len(fake.aircraft) == limit
        payload, _addr = sock.recvfrom(constants["recv_buffer_bytes"])
        message = json.loads(payload.decode("utf-8"))
        assert message["code"] == "too_many"
        assert message["detail"] == "overflow"
        with pytest.raises(BlockingIOError):
            sock.recvfrom(constants["recv_buffer_bytes"])
    finally:
        sock.close()


def test_distinct_errors_share_the_log_budget(constants):
    clock = ManualClock()
    fake = FakePlugin(clock=clock)
    fake.start()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((constants["host"], 0))
    sock.setblocking(False)
    try:
        session = "a1b2c3d4e5f60718"
        sock.sendto(encode_datagram({
            "v": constants["protocol"], "op": "hello", "seq": 1, "session": session,
            "app": constants["app_name"],
        }), (constants["host"], fake.port))
        fake.poll()
        cap = constants["log_lines_per_s"]
        for index in range(cap + 1):
            good = [dict(plane(f"g{index}{slot}", callsign=f"G{slot}"), op="spawn") for slot in range(index)]
            bad = dict(plane(f"b{index:02d}", callsign="BAD", lat=999), op="spawn")
            packet = {
                "v": constants["protocol"],
                "op": "batch",
                "seq": 2,
                "session": session,
                "msgs": good + [bad],
            }
            sock.sendto(encode_datagram(packet), (constants["host"], fake.port))
        fake.poll()
        assert len(fake.log_lines) == cap
        assert all(line.startswith("RU ATC Traffic:") for line in fake.log_lines)
        got = []
        while True:
            try:
                payload, _addr = sock.recvfrom(constants["recv_buffer_bytes"])
            except BlockingIOError:
                break
            message = json.loads(payload.decode("utf-8"))
            if message.get("op") == "error":
                got.append(message)
        assert len(got) == constants["error_datagrams_per_s"]
        assert fake.aircraft == {}
    finally:
        sock.close()
        fake.close()


def test_error_datagrams_and_log_are_rate_limited(link_pair, constants):
    link, fake, clock = link_pair
    handshake(link, fake)
    bad = {
        "v": constants["protocol"],
        "op": "batch",
        "seq": fake.rx_last + 1,
        "session": link.session,
        "msgs": [
            dict(plane("good01", callsign="GOOD01"), op="spawn"),
            dict(plane("bad01", callsign="BAD01", lat=999), op="spawn"),
        ],
    }
    raw = encode_datagram(bad)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((constants["host"], 0))
    sock.setblocking(False)
    try:
        for _ in range(constants["error_datagrams_per_s"] + 1):
            sock.sendto(raw, (constants["host"], fake.port))
        fake.poll()
        got = []
        while True:
            try:
                payload, _addr = sock.recvfrom(constants["recv_buffer_bytes"])
            except BlockingIOError:
                break
            got.append(json.loads(payload.decode("utf-8")))
        assert len(got) == constants["error_datagrams_per_s"]
        assert {message["code"] for message in got} == {"schema"}
        assert len(fake.log_lines) == 1
        assert fake.log_lines[0].startswith("RU ATC Traffic:")
        clock.advance(1.0)
        fake.poll()
        link.poll()
        assert link.status is not None
        assert len(link.status["errors"]) == constants["error_datagrams_per_s"] + 1
        assert {item["code"] for item in link.status["errors"]} == {"schema"}
        sock.sendto(raw, (constants["host"], fake.port))
        fake.poll()
        assert len(fake.log_lines) == 2
        assert f"ещё {constants['error_datagrams_per_s']}" in fake.log_lines[-1]
        assert fake.log_lines[-1].startswith("RU ATC Traffic:")
    finally:
        sock.close()


def test_installer_templates_keep_traffic_disabled(constants):
    files = sorted((ROOT / "installer" / "generated").glob("config-*.yaml"))
    assert files
    for path in files:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert data["traffic"]["enabled"] is False, path.name
        assert data["traffic"]["plugin_host"] == constants["host"]
        assert data["traffic"]["plugin_port"] == constants["plugin_port"]
        assert data["traffic"]["listen_port"] == constants["brain_port"]
