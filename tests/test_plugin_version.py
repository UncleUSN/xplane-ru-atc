"""Версия плагина в status и предупреждение в окне.

Голос диспетчера от расхождения не зависит: предупреждение только в очередь UI.
Старый кадр без ``plugin_version`` принимается и молчит.
"""
import queue

from ru_atc import __version__
from ru_atc.app import App
from ru_atc.events import Transmission
from ru_atc.traffic.plugin_link import (
    PluginLink,
    canonical_plugin_version,
    load_constants,
    plugin_version_warning,
)
from tests.fakes.fake_plugin import FakePlugin
from tests.test_controller import sim, tx
from tests.test_plugin_link import ManualClock, handshake


def _status(**over):
    message = {
        "v": 1,
        "op": "status",
        "plugin_version": __version__,
        "tcas": "owned",
        "link": "up",
    }
    message.update(over)
    return message


def test_warning_only_on_string_mismatch():
    assert plugin_version_warning(_status()) is None
    assert plugin_version_warning(_status(), app_version=__version__) is None
    text = plugin_version_warning(_status(plugin_version="0.4.0-beta"))
    assert text == (
        f"Версия плагина 0.4.0-beta не совпадает с программой {__version__}. "
        "Голос диспетчера работает."
    )
    assert "Голос диспетчера работает" in plugin_version_warning(
        _status(plugin_version=""), app_version="0.3.3-beta",
    )
    assert plugin_version_warning(None) is None
    assert plugin_version_warning({"tcas": "owned"}) is None
    old = _status()
    del old["plugin_version"]
    assert plugin_version_warning(old) is None
    assert plugin_version_warning(_status(plugin_version=1)) is None
    assert plugin_version_warning("0.4.0-beta") is None
    assert plugin_version_warning(_status(plugin_version=None), app_version=1) is None


def test_whitespace_and_v_prefix_are_the_same_version():
    assert canonical_plugin_version(f"  {__version__}\n") == __version__
    assert canonical_plugin_version(f"v{__version__}") == __version__
    assert canonical_plugin_version(f"V{__version__}") == __version__
    assert canonical_plugin_version(f"v {__version__}") == __version__
    assert canonical_plugin_version("vv1.0") == "vv1.0"
    assert canonical_plugin_version("  beta  ") == "beta"
    assert plugin_version_warning(_status(plugin_version=f"  {__version__}  ")) is None
    assert plugin_version_warning(_status(plugin_version=f"v{__version__}")) is None
    assert plugin_version_warning(
        _status(plugin_version=f"V {__version__}"),
        app_version=f"  {__version__} ",
    ) is None
    text = plugin_version_warning(_status(plugin_version="  v0.4.0-beta\t"))
    assert text == (
        f"Версия плагина 0.4.0-beta не совпадает с программой {__version__}. "
        "Голос диспетчера работает."
    )
    blank = plugin_version_warning(_status(plugin_version="  \t"), app_version=__version__)
    assert blank is not None and "пусто" in blank and "Голос диспетчера работает" in blank
    internal = plugin_version_warning(_status(plugin_version=f"{__version__} "))
    assert internal is None
    spaced = plugin_version_warning(_status(plugin_version=__version__.replace("-", " -")))
    assert spaced is not None and __version__.replace("-", " -") in spaced


def test_same_build_is_quiet_and_other_build_warns():
    constants = load_constants()

    def _pair(version):
        clock = ManualClock()
        fake = FakePlugin(
            clock=clock,
            timeout_s=constants["heartbeat_timeout_s"],
            plugin_version=version,
        )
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
        return link, fake

    link, fake = _pair(__version__)
    try:
        handshake(link, fake)
        assert link.status["plugin_version"] == __version__
        assert plugin_version_warning(link.status) is None
    finally:
        link.close()
        fake.close()

    link, fake = _pair("9.9.9-beta")
    try:
        handshake(link, fake)
        assert link.up
        text = plugin_version_warning(link.status)
        assert text is not None
        assert "9.9.9-beta" in text and __version__ in text
        link.spawn({"id": "sbi213", "icao_type": "B738", "callsign": "SBI213",
                     "lat": 55.97, "lon": 37.41, "alt_ft": 630, "heading": 263})
        link.poll()
        fake.poll()
        assert link.up
    finally:
        link.close()
        fake.close()

    # Пробелы схема v1 в исходящий кадр не пускает. Префикс v схема принимает,
    # и без нормализации он дал бы ложное предупреждение.
    link, fake = _pair(f"v{__version__}")
    try:
        handshake(link, fake)
        assert link.up
        assert link.status["plugin_version"] == f"v{__version__}"
        assert plugin_version_warning(link.status) is None
    finally:
        link.close()
        fake.close()


def test_old_status_without_version_is_accepted():
    """Кадр без plugin_version не отбрасывается и предупреждения не даёт."""
    import socket

    from ru_atc.traffic.plugin_link import encode_datagram

    constants = load_constants()
    clock = ManualClock()
    fake = FakePlugin(clock=clock, timeout_s=constants["heartbeat_timeout_s"])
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
        handshake(link, fake)
        body = fake._status_message(link.session)
        del body["plugin_version"]
        body["seq"] = fake._tx_seq
        body["tcas"] = "owned"
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(encode_datagram(body), (constants["host"], link.listen_port))
        finally:
            sock.close()
        link.poll()
        assert link.up
        assert link.tcas == "owned"
        assert "plugin_version" not in link.status
        assert plugin_version_warning(link.status) is None
    finally:
        link.close()
        fake.close()


def test_window_warning_does_not_stop_the_controller(cfg):
    app = App(cfg, demo=True, no_voice=True)

    class Link:
        status = {"plugin_version": "0.4.0-beta", "tcas": "owned"}

    app.plugin_link = Link()
    app._note_version()
    app._note_version()
    warnings = []
    while True:
        try:
            kind, payload = app.ui_q.get_nowait()
        except queue.Empty:
            break
        if kind == "version_warning":
            warnings.append(payload)
    assert warnings == [
        f"Версия плагина 0.4.0-beta не совпадает с программой {__version__}. "
        "Голос диспетчера работает."
    ]
    with app.lock:
        snapshot = app.source.snapshot()
        events = app.ctl.update(snapshot)
    assert isinstance(events, list)
    said = tx(app.ctl.on_pilot(
        "Шереметьево Деливери, Аэрофлот 1234, прошу разрешение до Пулково",
        sim(app.ctl),
    ))
    assert said and isinstance(said[0], Transmission)
    assert "разрешено" in said[0].display
    assert app.voice_on is False

    app.plugin_link.status = {"plugin_version": __version__}
    app._note_version()
    kind, payload = app.ui_q.get_nowait()
    assert kind == "version_warning"
    assert payload == ""
    app._note_version()
    assert app.ui_q.empty()


def test_ui_shows_version_warning_in_both_layouts():
    from pathlib import Path

    ui = (Path(__file__).resolve().parents[1] / "ru_atc" / "ui.py").read_text(encoding="utf-8")
    handler = ui.split('elif kind == "version_warning"', 1)[1].split("elif kind ==", 1)[0]
    assert "version_var.set" in handler
    assert "c_version.set" in handler
    assert "version_var" in ui.split("полный режим", 1)[1].split("компактная панель", 1)[0]
    compact = ui.split("компактная панель", 1)[1]
    assert "c_version" in compact
