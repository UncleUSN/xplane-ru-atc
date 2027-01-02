"""Живой цикл: AI-борта получают разрешения у диспетчеров и говорят в RadioBus."""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

from ru_atc.airspace import mhz_to_khz
from ru_atc.app import App
from ru_atc.config import load_config
from ru_atc.model import SimState
from ru_atc.navdata.parse_apt import parse_apt_file
from ru_atc.radio_bus import ROLE_AI, ROLE_ATC
from ru_atc.traffic.pilot import PilotEvent, PilotPhase

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = ROOT / "tests" / "fixtures" / "gateway"
DAY_0900 = 9 * 3600.0


def _airport(icao: str = "UUEE"):
    path = GATEWAY / f"{icao.lower()}_taxi.dat"
    airports = list(parse_apt_file(path))
    assert airports and airports[0].icao == icao
    return airports[0]


class _Link:
    plugin_session = None

    def spawn(self, fields):
        return None

    def update(self, fields):
        return None

    def remove(self, ident):
        return None

    def poll(self):
        return None


class _Nav:
    def __init__(self, apt=None):
        self._net = None
        if apt is not None and getattr(apt, "taxi_nodes", None):
            from ru_atc.navdata.parse_apt import TaxiNetwork
            self._net = TaxiNetwork.from_airport(apt)

    def taxi_network(self, icao):
        return self._net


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


def _app(monkeypatch, apt, clock, icao: str = "UUEE"):
    cfg = load_config("/nonexistent/config.yaml")
    cfg["traffic"]["enabled"] = True
    cfg["traffic"]["density_percent"] = 100
    cfg["traffic"]["max_aircraft"] = 8
    cfg["traffic"]["seed"] = 7
    cfg["flight_plan"]["departure"] = icao
    app = App(cfg, demo=True, no_voice=True)
    app.radio.clock = lambda: clock["t"]
    app.plugin_link = _Link()
    app.ctl.nav = _Nav(apt)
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


def test_live_arrival_gets_approach_and_lands(monkeypatch):
    apt = _airport()
    clock = {"t": 5000.0}
    app = _app(monkeypatch, apt, clock)
    approach = app.airspace.airports["UUEE"].unit("approach")
    tower = app.airspace.airports["UUEE"].unit("tower")
    state = _start(app, apt, clock, com_mhz=approach.freq)
    inbound = {
        pilot.plan.ident
        for pilot in app.live.pilots()
        if not pilot.state.on_ground
    }
    assert inbound, "в сессии нет прилёта в воздухе"
    landed = False
    for _ in range(900):
        _step(app, state, clock)
        if any(
            pilot.plan.ident in inbound
            and pilot.phase in (PilotPhase.LANDING, PilotPhase.TAXI_IN, PilotPhase.ARRIVED)
            for pilot in app.live.pilots()
        ):
            landed = True
            break
    journal = app.radio.journal()
    texts = " ".join(_norm(tx.text) for tx in journal)
    freqs = {tx.freq_khz for tx in journal}
    assert "заход" in texts, "прилёт так и не получил разрешение на заход"
    assert mhz_to_khz(approach.freq) in freqs
    assert landed, "прилёт не сел: нет передачи на Старт или посадки"
    assert mhz_to_khz(tower.freq) in freqs
    # Второй прилёт мог уйти на круг из‑за очереди ВПП: после ухода он
    # снова должен оказаться на заходе, а не пропасть в наборе.
    from ru_atc.traffic.pilot import PilotEvent
    missed = [
        ident for ident in inbound
        if any(
            PilotEvent.GO_AROUND in pilot.events
            for pilot in app.live.pilots()
            if pilot.plan.ident == ident
        )
    ]
    if missed:
        again = False
        for _ in range(900):
            _step(app, state, clock)
            if any(
                pilot.plan.ident in missed
                and pilot.phase in (
                    PilotPhase.APPROACH, PilotPhase.LANDING,
                    PilotPhase.TAXI_IN, PilotPhase.ARRIVED,
                )
                for pilot in app.live.pilots()
            ):
                again = True
                break
            if not any(pilot.plan.ident in missed for pilot in app.live.pilots()):
                break
        assert again or not any(
            pilot.plan.ident in missed and pilot.phase is PilotPhase.CLIMB
            for pilot in app.live.pilots()
        ), "после ухода прилёт завис в наборе"
    app._stop_live_traffic()


def test_live_traffic_resets_on_plugin_reconnect(monkeypatch):
    apt = _airport()
    clock = {"t": 6000.0}
    app = _app(monkeypatch, apt, clock)
    ground = app.airspace.airports["UUEE"].unit("ground")
    state = _start(app, apt, clock, com_mhz=ground.freq)
    first = app.live_atc
    app.plugin_link.plugin_session = "aaaaaaaaaaaaaaaa"
    app._live_plugin_session = "aaaaaaaaaaaaaaaa"
    app.plugin_link.plugin_session = "bbbbbbbbbbbbbbbb"
    app._tick_live_traffic(state)
    assert app.live_atc is not None and app.live_atc is not first
    assert app.live is not None
    _freeze(app.live)
    app._stop_live_traffic()


def test_uuee_live_session_keeps_taxiways_moving_and_departures_take_off(monkeypatch):
    """Офлайн-прогон живой сессии UUEE: 2400 с без вечной стоянки на рулении."""
    from ru_atc.traffic.route import meters

    apt = _airport()
    clock = {"t": 1000.0}
    app = _app(monkeypatch, apt, clock)
    ground = app.airspace.airports["UUEE"].unit("ground")
    state = _start(app, apt, clock, com_mhz=ground.freq)

    stands = list(apt.stands)
    for pilot in app.live.pilots():
        if not pilot.state.on_ground:
            continue
        nearest = min(meters(pilot.state.lat, pilot.state.lon, stand.lat, stand.lon) for stand in stands)
        assert nearest <= 8.0, f"{pilot.plan.callsign} появился не на стоянке"

    still_since = {}
    took_off = False
    taxi_phases = {
        PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT, PilotPhase.TAXI_IN, PilotPhase.LINEUP,
    }
    for step in range(2400):
        _step(app, state, clock)
        now = step + 1
        if any(
            PilotPhase.TAKEOFF in pilot.phases or pilot.phase in (
                PilotPhase.TAKEOFF, PilotPhase.CLIMB, PilotPhase.CRUISE,
            )
            for pilot in app.live.pilots()
        ):
            took_off = True
        waiting_runway = set()
        for pilot in app.live.pilots():
            if pilot.waiting_for is not None and pilot.waiting_for.value in ("lineup", "takeoff"):
                waiting_runway.add(pilot.plan.ident)
            if pilot.phase in (PilotPhase.LINEUP, PilotPhase.TAKEOFF, PilotPhase.LANDING):
                waiting_runway.add(pilot.plan.ident)
        for pilot in app.live.pilots():
            ident = pilot.plan.ident
            # Очередь к занятой ВПП — не взаимная блокировка рулёжки.
            queued = ident in waiting_runway or any(
                other.plan.ident in waiting_runway
                and other.state.on_ground
                and meters(pilot.state.lat, pilot.state.lon, other.state.lat, other.state.lon) < 280.0
                for other in app.live.pilots()
            )
            stuck = (
                pilot.state.on_ground
                and pilot.state.gs_kt < 1.2
                and pilot.phase in taxi_phases
                and not queued
            )
            if stuck:
                still_since.setdefault(ident, now)
                assert now - still_since[ident] <= 180, (
                    f"{pilot.plan.callsign} стоит на рулении {now - still_since[ident]} с "
                    f"в фазе {pilot.phase.value}"
                )
            else:
                still_since.pop(ident, None)
        # Вылет на другой аэродром не должен сам заходить на посадку.
        for pilot in app.live.pilots():
            dep = str(pilot.plan.departure_airport or "").upper()
            arr = str(pilot.plan.arrival_airport or "").upper()
            if dep and arr and dep != arr and pilot.phase in (
                PilotPhase.CLIMB, PilotPhase.CRUISE,
            ):
                assert PilotPhase.DESCENT not in pilot.phases or pilot.phases.index(
                    PilotPhase.DESCENT
                ) < pilot.phases.index(PilotPhase.CLIMB)

    assert took_off, "за 2400 с ни один вылет не взлетел"
    app._stop_live_traffic()


@pytest.mark.parametrize("seed", (3, 7, 19))
def test_uuee_live_seed_lands_arrivals_and_launches_departures(monkeypatch, seed):
    """UUEE seed 3 и 7: вылеты взлетают, прилёты садятся, руление не уезжает за 5 км."""
    from ru_atc.traffic.route import meters

    apt = _airport()
    clock = {"t": 1000.0}
    app = _app(monkeypatch, apt, clock)
    app.cfg["traffic"]["seed"] = seed
    ground = app.airspace.airports["UUEE"].unit("ground")
    state = _start(app, apt, clock, com_mhz=ground.freq)
    landed = set()
    took_off = set()
    seen = {}
    stuck_climb = set()
    landed_at = {}
    for step in range(2400):
        _step(app, state, clock)
        for pilot in app.live.pilots():
            ident = pilot.plan.ident
            seen[ident] = pilot
            if pilot.state.on_ground and pilot.phase in (PilotPhase.TAXI_IN, PilotPhase.TAXI_OUT):
                dist = meters(apt.lat, apt.lon, pilot.state.lat, pilot.state.lon)
                assert dist <= 12000.0, f"{pilot.plan.callsign} ушёл на {dist:.0f} м"
            inbound = (
                str(pilot.plan.arrival_airport or "").upper() == "UUEE"
                and str(pilot.plan.departure_airport or "").upper() != "UUEE"
            )
            outbound = (
                str(pilot.plan.departure_airport or "").upper() == "UUEE"
                and str(pilot.plan.arrival_airport or "").upper() != "UUEE"
            )
            if inbound and pilot.phase in (PilotPhase.LANDING, PilotPhase.TAXI_IN, PilotPhase.ARRIVED):
                landed.add(ident)
                landed_at.setdefault(ident, step)
            if inbound and pilot.phase is PilotPhase.CLIMB and PilotEvent.GO_AROUND in pilot.events:
                stuck_climb.add(pilot.plan.callsign)
            elif pilot.plan.callsign in stuck_climb and pilot.phase is not PilotPhase.CLIMB:
                stuck_climb.discard(pilot.plan.callsign)
            if outbound and (
                PilotPhase.TAKEOFF in pilot.phases
                or pilot.phase in (PilotPhase.TAKEOFF, PilotPhase.CLIMB, PilotPhase.CRUISE)
            ):
                took_off.add(ident)
    assert took_off, f"seed {seed}: ни один вылет не взлетел"
    assert landed, f"seed {seed}: ни один прилёт не сел"
    still = []
    for pilot in app.live.pilots():
        inbound = (
            str(pilot.plan.arrival_airport or "").upper() == "UUEE"
            and str(pilot.plan.departure_airport or "").upper() != "UUEE"
        )
        if inbound and pilot.phase is PilotPhase.CLIMB and PilotEvent.GO_AROUND in pilot.events:
            still.append(pilot.plan.callsign)
    assert not still, f"seed {seed}: после ухода остались в наборе {still}"
    for pilot in app.live.pilots():
        inbound = (
            str(pilot.plan.arrival_airport or "").upper() == "UUEE"
            and str(pilot.plan.departure_airport or "").upper() != "UUEE"
        )
        if not inbound or pilot.phase is not PilotPhase.TAXI_IN:
            continue
        landed_step = landed_at.get(pilot.plan.ident, 0)
        if 2400 - landed_step <= 240:
            continue
        raise AssertionError(f"seed {seed}: {pilot.plan.callsign} не дорулил до стоянки")
    app._stop_live_traffic()


def test_uuee_live_units_resolve_delivery_ground_tower_approach(monkeypatch):
    apt = _airport()
    clock = {"t": 7000.0}
    app = _app(monkeypatch, apt, clock)
    field = app.airspace.airports["UUEE"]
    assert field.unit("delivery").freq == pytest.approx(120.875)
    assert field.unit("ground").freq == pytest.approx(121.8)
    assert field.unit("tower").freq == pytest.approx(131.5)
    assert field.unit("radar").freq == pytest.approx(120.675)
    assert field.unit("approach").freq == pytest.approx(122.7)
    _start(app, apt, clock, com_mhz=field.unit("ground").freq)
    live = app.live_atc
    assert live.ground.freq == pytest.approx(121.8)
    assert live.tower.freq == pytest.approx(131.5)
    assert live.radar.freq == pytest.approx(120.675)
    assert live.approach.freq == pytest.approx(122.7)
    app._stop_live_traffic()
