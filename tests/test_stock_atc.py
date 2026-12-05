"""Занятый TCAS, приглушение штатного ATC и флаг «не трогать».

Фейковый плагин держит громкость радио, ATIS и число AI Laminar.
Голос диспетчера от занятых слотов не зависит: предупреждение только в окно.
"""
import queue

import pytest
import yaml

from ru_atc.app import App
from ru_atc.config import load_config
from ru_atc.traffic.plugin_link import PluginLink, load_constants, tcas_occupied_message
from tests.fakes.fake_plugin import FakePlugin
from tests.test_plugin_link import ManualClock, ROOT, handshake, plane


@pytest.fixture
def constants():
    return load_constants()


def _pair(constants, *, tcas="owned", owner="", leave=False):
    clock = ManualClock()
    fake = FakePlugin(
        clock=clock,
        timeout_s=constants["heartbeat_timeout_s"],
        tcas_on_hello=tcas,
        tcas_owner_name=owner,
    )
    fake.stock.radio_volume = 0.65
    fake.stock.atis_enabled = 1
    fake.stock.ai_count = 4
    fake.start()
    link = PluginLink(
        plugin_port=fake.port,
        listen_port=0,
        clock=clock,
        hello_interval_s=1.0,
        heartbeat_interval_s=1.0,
        timeout_s=constants["heartbeat_timeout_s"],
        leave_stock_atc=leave,
    )
    link.start(background=False)
    return link, fake, clock


def test_busy_names_owner_and_holds_spawn(constants):
    link, fake, _clock = _pair(constants, tcas="busy", owner="LiveTraffic")
    try:
        for _ in range(6):
            link.poll()
            fake.poll()
            if link.up:
                break
        assert link.up
        assert link.tcas == "busy"
        assert link.tcas_owner == "LiveTraffic"
        text = tcas_occupied_message(link.status)
        assert text == (
            "Трафик занят плагином LiveTraffic, отключите его или выключите трафик RU ATC"
        )
        link.spawn(plane())
        link.poll()
        fake.poll()
        assert fake.aircraft == {}
        assert "sbi213" in link.desired_ids
        assert fake.stock.radio_volume == 0.0
        assert fake.stock.atis_enabled == 0
        assert fake.stock.ai_count == 4
    finally:
        link.close()
        fake.close()


def test_pending_names_owner_before_callback(constants):
    link, fake, _clock = _pair(constants, tcas="pending", owner="Traffic Global")
    try:
        for _ in range(6):
            link.poll()
            fake.poll()
            if link.up:
                break
        assert link.tcas == "pending"
        assert link.tcas_owner == "Traffic Global"
        assert tcas_occupied_message(link.status) == (
            "Трафик занят плагином Traffic Global, отключите его или выключите трафик RU ATC"
        )
        assert tcas_occupied_message({"tcas": "pending"}) is None
        assert tcas_occupied_message({"tcas": "owned", "tcas_owner": ""}) is None
        assert "unknown" in tcas_occupied_message({"tcas": "busy"})
    finally:
        link.close()
        fake.close()


def test_mute_restores_audio_and_ai_on_bye(constants):
    link, fake, _clock = _pair(constants, leave=False)
    try:
        handshake(link, fake)
        assert fake.inbox[0]["stock_atc"] == "mute"
        assert fake.stock.radio_volume == 0.0
        assert fake.stock.atis_enabled == 0
        assert fake.stock.ai_count == 0
        link.close()
        fake.poll()
        assert fake.stock.radio_volume == 0.65
        assert fake.stock.atis_enabled == 1
        assert fake.stock.ai_count == 4
    finally:
        link.close()
        fake.close()


def test_silence_restores_stock(constants):
    link, fake, clock = _pair(constants, leave=False)
    try:
        handshake(link, fake)
        assert fake.stock.ai_count == 0
        clock.advance(constants["heartbeat_timeout_s"])
        fake.poll()
        assert fake.session is None
        assert fake.stock.radio_volume == 0.65
        assert fake.stock.atis_enabled == 1
        assert fake.stock.ai_count == 4
    finally:
        link.close()
        fake.close()


def test_leave_flag_does_not_touch_stock(constants):
    link, fake, _clock = _pair(constants, leave=True)
    try:
        handshake(link, fake)
        assert fake.inbox[0]["stock_atc"] == "leave"
        assert fake.tcas == "owned"
        assert fake.stock.radio_volume == 0.65
        assert fake.stock.atis_enabled == 1
        assert fake.stock.ai_count == 4
        link.spawn(plane())
        for _ in range(4):
            link.poll()
            fake.poll()
            if "sbi213" in fake.aircraft:
                break
        assert "sbi213" in fake.aircraft
        assert fake.stock.ai_count == 4
    finally:
        link.close()
        fake.close()


def test_toggle_to_leave_restores_audio_before_bye(constants):
    link, fake, _clock = _pair(constants, leave=False)
    try:
        handshake(link, fake)
        assert fake.stock.radio_volume == 0.0
        assert fake.stock.ai_count == 0
        link.set_leave_stock_atc(True)
        fake.poll()
        assert fake.stock.radio_volume == 0.65
        assert fake.stock.atis_enabled == 1
        assert fake.stock.ai_count == 0
        link.close()
        fake.poll()
        assert fake.stock.ai_count == 4
        assert fake.stock.radio_volume == 0.65
    finally:
        link.close()
        fake.close()


def test_old_hello_without_field_leaves_stock(constants):
    from ru_atc.traffic.plugin_link import encode_datagram

    clock = ManualClock()
    fake = FakePlugin(clock=clock, timeout_s=constants["heartbeat_timeout_s"])
    fake.stock.radio_volume = 0.4
    fake.stock.ai_count = 2
    fake.start()
    try:
        import socket

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((constants["host"], 0))
        sock.sendto(encode_datagram({
            "v": 1,
            "op": "hello",
            "seq": 1,
            "session": "a1b2c3d4e5f60718",
            "app": constants["app_name"],
        }), (constants["host"], fake.port))
        fake.poll()
        assert fake.tcas == "owned"
        assert fake.stock.radio_volume == 0.4
        assert fake.stock.atis_enabled == 1
        assert fake.stock.ai_count == 2
        assert fake.stock_mode is None
    finally:
        fake.close()


def test_second_mute_does_not_overwrite_saved_values():
    from tests.fakes.fake_plugin import StockAtc

    stock = StockAtc()
    stock.radio_volume = 0.2
    stock.mute_audio()
    stock.radio_volume = 0.0
    stock.mute_audio()
    stock.restore_audio()
    assert stock.radio_volume == 0.2


def test_config_flag_defaults_off(cfg):
    assert cfg["traffic"]["leave_stock_atc"] is False
    example = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    assert example["traffic"]["leave_stock_atc"] is False
    path_text = (ROOT / "docs" / "wiki" / "Настройка.md").read_text(encoding="utf-8")
    assert "leave_stock_atc" in path_text
    assert "traffic.leave_stock_atc" in (
        ROOT / "docs" / "wiki" / "Протокол-плагина.md"
    ).read_text(encoding="utf-8")


def test_missing_key_stays_false(tmp_path, constants):
    path = tmp_path / "config.yaml"
    path.write_text("traffic:\n  enabled: true\n", encoding="utf-8")
    loaded = load_config(str(path))
    assert loaded["traffic"]["leave_stock_atc"] is False
    assert loaded["traffic"]["plugin_port"] == constants["plugin_port"]


def test_window_warning_does_not_stop_the_controller(cfg):
    app = App(cfg, demo=True, no_voice=True)

    class Link:
        status = {"tcas": "busy", "tcas_owner": "LiveTraffic"}

    app.plugin_link = Link()
    app._note_tcas()
    app._note_tcas()
    warnings = []
    while True:
        try:
            kind, payload = app.ui_q.get_nowait()
        except queue.Empty:
            break
        if kind == "tcas_warning":
            warnings.append(payload)
    assert warnings == [
        "Трафик занят плагином LiveTraffic, отключите его или выключите трафик RU ATC"
    ]
    with app.lock:
        snapshot = app.source.snapshot()
        events = app.ctl.update(snapshot)
    assert isinstance(events, list)
    app.plugin_link = Link()
    app.plugin_link.status = {"tcas": "owned", "tcas_owner": ""}
    app._note_tcas()
    kind, payload = app.ui_q.get_nowait()
    assert kind == "tcas_warning"
    assert payload == ""


def test_status_without_owner_is_still_accepted(constants):
    """Старый плагин мог не прислать tcas_owner. Кадр не отбрасывается."""
    import socket

    from ru_atc.traffic.plugin_link import encode_datagram

    link, fake, _clock = _pair(constants, tcas="owned")
    try:
        handshake(link, fake)
        body = {
            "v": 1,
            "op": "status",
            "seq": fake._tx_seq,
            "session": link.session,
            "plugin_session": fake.plugin_session,
            "plugin": constants["plugin_name"],
            "plugin_version": fake.plugin_version,
            "loaded": True,
            "sim_time_s": 1.0,
            "paused": False,
            "csl": "ok",
            "csl_packages": 1,
            "tcas": "busy",
            "aircraft": 0,
            "aircraft_ids": [],
            "link": "up",
            "errors": [],
        }
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(encode_datagram(body), (constants["host"], link.listen_port))
        finally:
            sock.close()
        link.poll()
        assert link.up
        assert link.tcas == "busy"
        assert "unknown" in tcas_occupied_message(link.status)
    finally:
        link.close()
        fake.close()


def test_poc_still_spawns_and_stock_returns_once(constants):
    from ru_atc.traffic.scripted import ScriptedTraffic, load_scenario, poc_scenario_path

    link, fake, clock = _pair(constants, leave=False)
    try:
        handshake(link, fake)
        traffic = ScriptedTraffic(link, load_scenario(poc_scenario_path()), clock=clock)
        traffic.tick()
        link.poll()
        fake.poll()
        assert set(fake.aircraft) == {"poc-taxi", "poc-app", "poc-park"}
        assert fake.stock.radio_volume == 0.0
        assert fake.stock.ai_count == 0
        fake.set_tcas("busy", "LiveTraffic")
        link.poll()
        assert link.tcas == "busy"
        assert fake.aircraft == {}
        assert "poc-taxi" in link.desired_ids
        clock.advance(1.0)
        traffic.tick()
        fake.poll()
        link.poll()
        fake.poll()
        assert link.tcas == "owned"
        assert set(fake.aircraft) == {"poc-taxi", "poc-app", "poc-park"}
        link.close()
        fake.poll()
        assert fake.stock.radio_volume == 0.65
        assert fake.stock.atis_enabled == 1
        assert fake.stock.ai_count == 4
        fake.stock.radio_volume = 0.33
        fake.poll()
        assert fake.stock.radio_volume == 0.33
    finally:
        link.close()
        fake.close()
