"""Живой цикл: AI-борта получают разрешения у диспетчеров и говорят в RadioBus."""
from __future__ import annotations

import logging
from pathlib import Path

from ru_atc.airspace import mhz_to_khz
from ru_atc.app import App
from ru_atc.config import load_config
from ru_atc.model import SimState
from ru_atc.navdata.parse_apt import parse_apt_file
from ru_atc.radio_bus import ROLE_AI, ROLE_ATC
from ru_atc.traffic.pilot import PilotPhase

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = ROOT / "tests" / "fixtures" / "gateway"
DAY_0900 = 9 * 3600.0


def _airport(icao: str = "UUEE"):
    path = GATEWAY / f"{icao.lower()}_taxi.dat"
    airports = list(parse_apt_file(path))
    assert airports and airports[0].icao == icao
    return airports[0]


class _Link:
    def spawn(self, fields):
        return None

    def update(self, fields):
        return None

    def remove(self, ident):
        return None

    def poll(self):
        return None


class _Nav:
    def taxi_network(self, icao):
        return None


def _player(apt, *, com_mhz: float, t: float = 0.0) -> SimState:
    state = SimState()
    state.t = t
    state.connected = True
    state.lat = float(apt.lat)
    state.lon = float(apt.lon)
    state.alt_msl_ft = float(apt.elev_ft)
    state.agl_ft = 0.0
    state.on_ground = True
    state.local_time_sec = DAY_0900
    state.com1_khz = mhz_to_khz(com_mhz)
    state.listen_com1 = True
    state.qnh_hpa = 1013.25
    return state


def _freeze(manager) -> None:
    manager._stop.set()
    thread = manager._thread
    manager._thread = None
    if thread is not None:
        thread.join(timeout=2.0)
    manager._stop.clear()


def _app(monkeypatch, apt, clock):
    cfg = load_config("/nonexistent/config.yaml")
    cfg["traffic"]["enabled"] = True
    cfg["traffic"]["density_percent"] = 100
    cfg["traffic"]["max_aircraft"] = 8
    cfg["traffic"]["seed"] = 7
    cfg["flight_plan"]["departure"] = "UUEE"
    app = App(cfg, demo=True, no_voice=True)
    app.radio.clock = lambda: clock["t"]
    app.plugin_link = _Link()
    app.ctl.nav = _Nav()
    monkeypatch.setattr(
        "ru_atc.traffic.spawner.airport_from_nav",
        lambda nav, icao: apt,
    )
    return app


def _start(app, apt, clock, *, com_mhz: float):
    state = _player(apt, com_mhz=com_mhz, t=clock["t"])
    app._maybe_start_live_traffic(state)
    assert app.live is not None
    assert app.live_atc is not None and app.live_atc.ready
    _freeze(app.live)
    return state


def _step(app, state, clock, *, dt: float = 1.0) -> None:
    clock["t"] += dt
    state.t = clock["t"]
    app.radio.set_player_from_sim(state)
    app.live.tick(dt)
    app._tick_live_traffic(state)
    app.radio.tick(clock["t"])


def _norm(text: str) -> str:
    return str(text or "").lower().replace("ё", "е")


def test_live_tick_ai_requests_clearances_and_speaks_on_atc_freqs(monkeypatch, caplog):
    apt = _airport()
    clock = {"t": 1000.0}
    app = _app(monkeypatch, apt, clock)
    ground = app.airspace.airports["UUEE"].unit("ground")
    tower = app.airspace.airports["UUEE"].unit("tower")
    radar = app.airspace.airports["UUEE"].unit("radar")
    approach = app.airspace.airports["UUEE"].unit("approach")
    state = _start(app, apt, clock, com_mhz=ground.freq)
    caplog.set_level(logging.INFO, logger="ru_atc")

    moved = False
    for _ in range(240):
        _step(app, state, clock)
        if any(
            pilot.phase in (PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT, PilotPhase.LINEUP)
            for pilot in app.live.pilots()
        ):
            moved = True
            break
    assert moved, "AI-борта так и не ушли со стоянки через диспетчера"

    journal = app.radio.journal()
    assert journal, "живая сессия не положила ни одной реплики в RadioBus"
    freqs = {tx.freq_khz for tx in journal}
    assert mhz_to_khz(ground.freq) in freqs
    texts = " ".join(_norm(tx.text) for tx in journal)
    assert "буксир" in texts or "рулен" in texts or "запуск" in texts

    heard = app.radio.heard_ai()
    assert heard, "на частоте руления игрок должен слышать AI"
    assert all(tx.role == ROLE_AI for tx in heard)
    app._tick_radio(state)
    assert any(record.getMessage().startswith("AI [") for record in caplog.records)

    # Пока крутим дальше, на старте и круге тоже должны появиться реплики
    # либо вылета, либо уже висящего в воздухе прилёта.
    air_freqs = {mhz_to_khz(unit.freq) for unit in (tower, radar, approach) if unit}
    for _ in range(900):
        _step(app, state, clock)
        journal = app.radio.journal()
        freqs = {tx.freq_khz for tx in journal}
        phases = {pilot.phase for pilot in app.live.pilots()}
        if freqs & air_freqs and (
            phases & {
                PilotPhase.LINEUP, PilotPhase.TAKEOFF, PilotPhase.CLIMB,
                PilotPhase.APPROACH, PilotPhase.LANDING, PilotPhase.TAXI_IN,
            }
        ):
            break
    journal = app.radio.journal()
    freqs = {tx.freq_khz for tx in journal}
    assert freqs & air_freqs, "нет реплик на частотах Старта/Круга/Подхода"
    assert any(tx.role in (ROLE_AI, ROLE_ATC) for tx in journal)
    app._stop_live_traffic()


def test_live_traffic_does_not_freeze_when_player_holds_ptt(monkeypatch):
    apt = _airport()
    clock = {"t": 2000.0}
    app = _app(monkeypatch, apt, clock)
    ground = app.airspace.airports["UUEE"].unit("ground")
    state = _start(app, apt, clock, com_mhz=ground.freq)
    app.radio.set_ptt(True)
    for _ in range(8):
        _step(app, state, clock)
    parked = [
        pilot for pilot in app.live.pilots()
        if pilot.phase is PilotPhase.PARKED
    ]
    app.radio.set_ptt(False)
    moved = False
    for _ in range(240):
        _step(app, state, clock)
        if any(
            pilot.phase in (PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT, PilotPhase.LINEUP)
            for pilot in app.live.pilots()
        ):
            moved = True
            break
    assert moved, "после отпускания тангенты AI так и остались на стоянке"
    app._stop_live_traffic()


def test_live_atc_reset_on_stop_and_airport_change(monkeypatch):
    apt = _airport()
    clock = {"t": 3000.0}
    app = _app(monkeypatch, apt, clock)
    ground = app.airspace.airports["UUEE"].unit("ground")
    _start(app, apt, clock, com_mhz=ground.freq)
    first = app.live_atc
    assert first is not None and first.ground is not None
    app._stop_live_traffic()
    assert app.live is None and app.live_atc is None

    state = _player(apt, com_mhz=ground.freq, t=clock["t"])
    app._maybe_start_live_traffic(state)
    assert app.live_atc is not None and app.live_atc is not first
    _freeze(app.live)

    app.cfg["flight_plan"]["departure"] = "UUDD"
    app.ctl.dep = app.airspace.airports["UUDD"]
    app._tick_live_traffic(state)
    # UUDD в фикстуре может не стартовать без apt.dat — главное, старый контур снят.
    if app.live is None:
        assert app.live_atc is None
    else:
        assert app._live_icao == "UUDD"
        app._stop_live_traffic()


def test_missing_ground_unit_falls_back_and_keeps_moving(monkeypatch):
    apt = _airport()
    clock = {"t": 4000.0}
    app = _app(monkeypatch, apt, clock)
    field = app.airspace.airports["UUEE"]
    field.units.pop("ground", None)
    tower = field.unit("tower")
    state = _start(app, apt, clock, com_mhz=tower.freq)
    assert app.live_atc.ground is not None
    assert abs(app.live_atc.ground.freq - tower.freq) < 0.02
    moved = False
    for _ in range(240):
        _step(app, state, clock)
        if any(
            pilot.phase in (PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT, PilotPhase.LINEUP)
            for pilot in app.live.pilots()
        ):
            moved = True
            break
    assert moved
    app._stop_live_traffic()
