"""Предупреждение об отсутствии CSL и поле csl_names в status."""
import queue
from pathlib import Path

from ru_atc import __version__
from ru_atc.traffic.plugin_link import (
    CSL_WIKI_URL,
    PluginLink,
    csl_names_from_status,
    csl_warning,
)
from tests.fakes.fake_plugin import FakePlugin


def _status(**over):
    message = {
        "v": 1,
        "op": "status",
        "seq": 3,
        "session": "a1b2c3d4e5f60718",
        "plugin_session": "0f1e2d3c4b5a6978",
        "plugin": "ru-atc-traffic",
        "plugin_version": __version__,
        "loaded": True,
        "sim_time_s": 10,
        "paused": False,
        "csl": "ok",
        "csl_packages": 2,
        "tcas": "busy",
        "tcas_owner": "LiveTraffic",
        "aircraft": 0,
        "aircraft_ids": [],
        "link": "up",
        "errors": [],
    }
    message.update(over)
    return message


def test_warning_only_when_csl_is_none():
    text = csl_warning(_status(csl="none", csl_packages=0, csl_names=[]))
    assert text is not None
    assert "статичн" in text
    assert "CSL" in text
    assert CSL_WIKI_URL in text
    assert "Установка-CSL" in text
    assert csl_warning(_status()) is None
    assert csl_warning(_status(csl="ok", csl_names=["BB_Boeing"])) is None
    assert csl_warning(None) is None
    # Старый плагин поле csl не присылает — предупреждения нет.
    old = _status()
    del old["csl"]
    assert csl_warning(old) is None
    assert csl_warning({"csl": "later"}) is None


def test_names_are_optional():
    assert csl_names_from_status(_status()) is None
    assert csl_names_from_status(_status(csl_names=["BB_Airbus", "BB_Boeing"])) == [
        "BB_Airbus",
        "BB_Boeing",
    ]
    assert csl_names_from_status(_status(csl_names=[])) == []
    assert csl_names_from_status(_status(csl_names="BB_Boeing")) is None
    assert csl_names_from_status(None) is None


def test_client_keeps_old_status_and_new_names():
    link = PluginLink(plugin_port=9, listen_port=0)
    old = _status()
    link._on_status(old)
    assert link.csl == "ok"
    assert link.csl_packages == 2
    assert link.csl_names is None
    assert csl_warning(link.status) is None

    link._on_status(_status(csl="none", csl_packages=0))
    assert link.csl == "none"
    assert link.csl_names is None
    assert csl_warning(link.status)

    link._on_status(_status(csl="ok", csl_packages=2, csl_names=["BB_Airbus", "BB_Boeing"]))
    assert link.csl_names == ["BB_Airbus", "BB_Boeing"]
    assert csl_warning(link.status) is None


def test_fake_plugin_omits_names_until_asked():
    fake = FakePlugin()
    plain = fake._status_message("a1b2c3d4e5f60718")
    assert plain["csl"] == "ok"
    assert plain["csl_packages"] == 1
    assert "csl_names" not in plain

    fake.set_csl("none")
    missing = fake._status_message("a1b2c3d4e5f60718")
    assert missing["csl"] == "none"
    assert missing["csl_packages"] == 0
    assert missing["csl_names"] == []
    assert csl_warning(missing)

    fake.set_csl("ok", packages=2, names=["BB_Airbus", "BB_Boeing"])
    named = fake._status_message("a1b2c3d4e5f60718")
    assert named["csl"] == "ok"
    assert named["csl_packages"] == 2
    assert named["csl_names"] == ["BB_Airbus", "BB_Boeing"]
    assert csl_warning(named) is None


def test_app_warns_once(cfg):
    from ru_atc.app import App

    app = App(cfg, demo=True, no_voice=True)

    class Link:
        def __init__(self, status):
            self.status = status

    app.plugin_link = Link(_status(csl="none", csl_packages=0, csl_names=[]))
    app._note_csl()
    app._note_csl()
    warnings = []
    while True:
        try:
            kind, payload = app.ui_q.get_nowait()
        except queue.Empty:
            break
        if kind == "csl_warning":
            warnings.append(payload)
    assert len(warnings) == 1
    assert "Установка-CSL" in warnings[0]
    assert "статичн" in warnings[0]

    app._csl_warned = False
    app.plugin_link = Link(_status())
    app._note_csl()
    assert app.ui_q.empty()


def test_generic_obj_ships_its_texture():
    root = Path(__file__).resolve().parents[1]
    folder = root / "plugin" / "csl" / "fallback"
    obj = (folder / "generic.obj").read_text(encoding="utf-8")
    assert "TEXTURE fallback.png" in obj
    assert "POINT_COUNTS" in obj
    assert "TRIS" in obj
    texture = folder / "fallback.png"
    assert texture.is_file() and texture.stat().st_size > 0


def test_csl_wiki_page_is_linked():
    root = Path(__file__).resolve().parents[1]
    page = (root / "docs" / "wiki" / "Установка-CSL.md").read_text(encoding="utf-8")
    assert "BB_Boeing" in page and "BB_Airbus" in page
    assert "xsb_aircraft.txt" in page
    assert "LiveTraffic" in page and "xPilot" in page
    assert "related.txt" in page and "Doc8643.txt" in page
    side = (root / "docs" / "wiki" / "_Sidebar.md").read_text(encoding="utf-8")
    assert "[[Установка CSL]]" in side
