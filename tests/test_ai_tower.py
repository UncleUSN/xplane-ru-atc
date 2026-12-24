"""Диспетчер → AI на вышке: исполнительный, взлёт, посадка, второй круг."""
from __future__ import annotations

import math
import threading
from dataclasses import replace

import pytest

from ru_atc.ai.ground import GroundAtc
from ru_atc.ai.phraseology import AiPilotRadio
from ru_atc.ai.tower import TowerAtc
from ru_atc.radio_bus import ROLE_AI, ROLE_ATC, RadioBus
from ru_atc.airspace import angle_diff, bearing_deg
from ru_atc.traffic.kinematics import KinematicState, load_performance
from ru_atc.traffic.manager import TrafficManager
from ru_atc.traffic.pattern import uuee_local_plan, uuee_pattern_plan
from ru_atc.traffic.pilot import (
    DH_AGL_FT,
    Clearance,
    Pilot,
    PilotEvent,
    PilotPhase,
)
from ru_atc.traffic.route import meters
from tests.test_controller import sim, tx

from conftest import make_ctl

TOWER_FREQ = 118.7
GROUND_FREQ = 121.8
TOWER = "Шереметьево-Старт"
GROUND = "Шереметьево-Руление"


def _perf():
    return load_performance().get("A320")


def _plan(*, ident: str, callsign: str, airline: str, mode_s: int, cifp: bool = False):
    base = uuee_pattern_plan() if cifp else uuee_local_plan()
    return replace(
        base,
        ident=ident,
        callsign=callsign,
        airline=airline,
        mode_s=mode_s,
        ready_s=0.0,
    )


def _pilot(plan, *, phase: PilotPhase = PilotPhase.PARKED) -> Pilot:
    return Pilot(plan, _perf(), phase=phase, auto_clear=False)


def _tower(*, auto: bool = False, ground=None) -> TowerAtc:
    clock = {"t": 0.0}

    def now():
        return clock["t"]

    bus = RadioBus(clock=now)
    atc = TowerAtc(
        bus,
        freq=TOWER_FREQ,
        station=TOWER,
        ground=ground,
        ground_freq=GROUND_FREQ,
        ground_station=GROUND,
        auto_respond=auto,
    )
    atc._clock = clock  # noqa: SLF001 — тестовые часы шины
    return atc


def _ground(bus: RadioBus) -> GroundAtc:
    atc = GroundAtc(bus, freq=GROUND_FREQ, station=GROUND, qnh=1013, auto_respond=False)
    atc.now = 0.0
    return atc


def _advance(atc: TowerAtc, seconds: float, *, dt: float = 1.0) -> None:
    left = float(seconds)
    while left > 1e-9:
        step = min(dt, left)
        clock = getattr(atc, "_clock", None)
        if clock is not None:
            clock["t"] = atc.now + step
        atc.tick(step)
        left -= step


def _until(atc: TowerAtc, pred, *, limit: float = 400.0, dt: float = 1.0) -> None:
    elapsed = 0.0
    while elapsed < limit:
        if pred():
            return
        _advance(atc, dt, dt=dt)
        elapsed += dt
    raise AssertionError("условие не наступило за отведённое время")


def _texts(atc: TowerAtc) -> list[str]:
    atc.drain_radio()
    return [item.text for item in atc.bus.journal()]


def _norm(text: str) -> str:
    return text.lower().replace("ё", "е")


def _hold_preliminary(pilot: Pilot) -> None:
    if pilot.phase is PilotPhase.PARKED:
        pilot.grant(Clearance.PUSHBACK)
        pilot.grant(Clearance.TAXI)
        while pilot.phase is PilotPhase.PARKED and pilot.t < 20:
            pilot.step(1.0)
    if Clearance.TAXI not in pilot._granted:
        pilot.grant(Clearance.TAXI)
    while pilot.waiting_for is not Clearance.LINEUP and pilot.t < 500:
        if pilot.phase is PilotPhase.PUSHBACK and pilot.waiting_for is Clearance.TAXI:
            pilot.grant(Clearance.TAXI)
        pilot.step(1.0)
    while pilot.state.gs_kt > 1.0 and pilot.t < 540:
        pilot.step(1.0)
    assert pilot.phase is PilotPhase.TAXI_OUT
    assert pilot.waiting_for is Clearance.LINEUP
    assert pilot.state.gs_kt < 1.5


def _airborne_started(pilot: Pilot) -> bool:
    return (not pilot.state.on_ground) or pilot.phase in (
        PilotPhase.TAKEOFF, PilotPhase.CLIMB,
    )


def _lateral_m(pilot: Pilot) -> float:
    runway = pilot.plan.arrival_runway
    dist = meters(pilot.state.lat, pilot.state.lon, runway.lat, runway.lon)
    bearing = bearing_deg(runway.lat, runway.lon, pilot.state.lat, pilot.state.lon)
    along = angle_diff(bearing, runway.heading_deg)
    if along > 90.0:
        return 0.0
    return abs(dist * math.sin(math.radians(along)))


def test_without_clearance_does_not_line_up_or_take_off():
    plan = _plan(ident="tw-wait", callsign="AFL1234", airline="AFL", mode_s=1402001)
    pilot = _pilot(plan, phase=PilotPhase.TAXI_OUT)
    _hold_preliminary(pilot)
    frozen = (pilot.state.lat, pilot.state.lon)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C")
    _advance(atc, 20)
    assert pilot.phase is PilotPhase.TAXI_OUT
    assert pilot.waiting_for is Clearance.LINEUP
    assert Clearance.LINEUP not in pilot._granted
    assert meters(frozen[0], frozen[1], pilot.state.lat, pilot.state.lon) < 8
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "на предварительном" in blob
    assert "исполнительн" in blob
    assert "занимайте исполнительный" not in blob
    assert "взлет разрешаю" not in blob
    reqs = [item for item in texts if "разрешите исполнительный" in _norm(item)]
    assert len(reqs) == 1
    atc.issue_standby("tw-wait")
    _advance(atc, 12)
    assert pilot.phase is PilotPhase.TAXI_OUT
    texts = _texts(atc)
    reqs = [item for item in texts if "разрешите исполнительный" in _norm(item)]
    assert len(reqs) == 1
    assert any("ожидайте" in _norm(item) for item in texts)


def test_takeoff_without_lineup_does_not_enter_runway():
    plan = _plan(ident="tw-noline", callsign="SBI25", airline="SBI", mode_s=1402002)
    pilot = _pilot(plan, phase=PilotPhase.TAXI_OUT)
    _hold_preliminary(pilot)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C")
    _until(atc, lambda: atc.flight("tw-noline").pending_request == "ready_preliminary")
    with pytest.raises(ValueError, match="исполнительный"):
        atc.issue_takeoff("tw-noline")
    _advance(atc, 12)
    assert pilot.phase is PilotPhase.TAXI_OUT
    assert Clearance.TAKEOFF not in pilot._granted
    assert not atc.flight("tw-noline").takeoff_cleared
    assert not _airborne_started(pilot)
    texts = _texts(atc)
    assert "взлет разрешаю" not in " ".join(_norm(item) for item in texts)
    atc.issue_lineup("tw-noline")
    _until(atc, lambda: PilotEvent.LINED_UP in pilot.events, limit=200)
    _until(atc, lambda: atc.flight("tw-noline").pending_request == "ready_executive", limit=40)
    atc.issue_takeoff("tw-noline")
    _until(atc, lambda: not pilot.state.on_ground, limit=120)


def test_departure_preliminary_lineup_then_takeoff():
    plan = _plan(ident="tw-dep", callsign="AFL1234", airline="AFL", mode_s=1402003)
    pilot = _pilot(plan, phase=PilotPhase.TAXI_OUT)
    _hold_preliminary(pilot)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C")
    _until(atc, lambda: atc.flight("tw-dep").pending_request == "ready_preliminary")
    atc.drain_radio()
    journal = atc.bus.journal()
    assert journal[0].role == ROLE_AI
    req = next(i for i, item in enumerate(journal) if "на предварительном" in _norm(item.text))
    atc.issue_lineup("tw-dep")
    _until(atc, lambda: pilot.phase is PilotPhase.LINEUP, limit=80)
    _until(atc, lambda: PilotEvent.LINED_UP in pilot.events, limit=180)
    _until(atc, lambda: atc.flight("tw-dep").pending_request == "ready_executive", limit=40)
    assert pilot.phase is PilotPhase.LINEUP
    assert pilot.state.on_ground
    _advance(atc, 8)
    assert pilot.phase is PilotPhase.LINEUP
    assert pilot.state.gs_kt < 6.0
    atc.issue_takeoff("tw-dep")
    _until(atc, lambda: not pilot.state.on_ground, limit=120)
    assert PilotEvent.AIRBORNE in pilot.events
    assert pilot.phase in (PilotPhase.TAKEOFF, PilotPhase.CLIMB)
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "занимайте исполнительный старт" in blob
    assert "занимаю исполнительный старт" in blob
    assert "к взлету готов" in blob
    assert "взлет разрешаю" in blob
    assert "взлетаю" in blob
    atc.drain_radio()
    texts = [item.text for item in atc.bus.journal()]
    roles = [item.role for item in atc.bus.journal()]
    lineup_atc = next(i for i, text in enumerate(texts) if "занимайте исполнительный" in _norm(text))
    lineup_rb = next(i for i, text in enumerate(texts) if "занимаю исполнительный" in _norm(text))
    takeoff_req = next(i for i, text in enumerate(texts) if "к взлету готов" in _norm(text))
    takeoff_atc = next(i for i, text in enumerate(texts) if "взлет разрешаю" in _norm(text))
    takeoff_rb = next(i for i, text in enumerate(texts) if "взлетаю" in _norm(text))
    assert req < lineup_atc < lineup_rb
    assert takeoff_req < takeoff_atc < takeoff_rb
    assert roles[lineup_atc] == ROLE_ATC
    assert roles[lineup_rb] == ROLE_AI
    readback = atc.flight("tw-dep").last_readback
    assert readback is not None
    assert readback.contains_keys(("впп", "взлет", "Аэрофлот 1234"))


def test_vacate_is_not_reported_while_still_on_centerline():
    plan = _plan(ident="tw-vac", callsign="SBI25", airline="SBI", mode_s=1402022)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C", arrival=True)
    _until(atc, lambda: atc.flight("tw-vac").requested_landing, limit=20)
    atc.issue_landing("tw-vac")
    _until(atc, lambda: pilot.phase is PilotPhase.TAXI_IN, limit=400)
    if _lateral_m(pilot) < 55.0:
        assert not atc.flight("tw-vac").reported_vacated
        with pytest.raises(ValueError, match="не освобождена"):
            atc.issue_contact_ground("tw-vac")
    _until(atc, lambda: atc.flight("tw-vac").reported_vacated, limit=200)
    assert _lateral_m(pilot) >= 55.0 or pilot.phase is PilotPhase.ARRIVED


def test_decision_height_uses_runway_elevation_if_ground_missing():
    plan = _plan(ident="tw-gnd0", callsign="AFL1234", airline="AFL", mode_s=1402023)
    base = _pilot(plan, phase=PilotPhase.APPROACH)
    state = base.state
    raw = KinematicState.flying(
        state.lat, state.lon, heading_deg=state.heading_deg, alt_ft=state.alt_ft,
        ias_kt=state.ias_kt, vs_fpm=state.vs_fpm, ground_ft=0.0,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.APPROACH, state=raw, auto_clear=False)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C", arrival=True)
    _until(atc, lambda: atc.flight("tw-gnd0").requested_landing, limit=20)
    atc.issue_continue("tw-gnd0")
    _until(atc, lambda: PilotEvent.GO_AROUND in pilot.events, limit=500)
    floor = plan.arrival_runway.elevation_ft
    assert pilot.state.alt_ft >= floor + DH_AGL_FT - 30
    assert PilotEvent.LANDED not in pilot.events
    assert pilot.phase is PilotPhase.CLIMB


def test_go_around_rejected_after_touchdown():
    plan = _plan(ident="tw-roll", callsign="PBD6105", airline="PBD", mode_s=1402024)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C", arrival=True)
    _until(atc, lambda: atc.flight("tw-roll").requested_landing, limit=20)
    atc.issue_landing("tw-roll")
    _until(atc, lambda: PilotEvent.LANDED in pilot.events, limit=400)
    with pytest.raises(ValueError, match="на земле"):
        atc.issue_go_around("tw-roll")
    assert pilot.phase is PilotPhase.LANDING
    texts = _texts(atc)
    assert "уходите на второй круг" not in " ".join(_norm(item) for item in texts)


def test_handoff_does_not_double_step_with_ground():
    plan = _plan(ident="tw-dbl", callsign="SBI25", airline="SBI", mode_s=1402025)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    clock = {"t": 0.0}
    bus = RadioBus(clock=lambda: clock["t"])
    ground = GroundAtc(bus, freq=GROUND_FREQ, station=GROUND, qnh=1013)
    atc = TowerAtc(
        bus, freq=TOWER_FREQ, station=TOWER, ground=ground,
        ground_freq=GROUND_FREQ, ground_station=GROUND, auto_respond=True,
    )
    atc._clock = clock  # noqa: SLF001
    atc.add(pilot, runway="24C", arrival=True)
    _until(atc, lambda: atc.flight("tw-dbl").ground_checked_in, limit=700)
    assert "tw-dbl" in ground.flights
    route_before = tuple((pt.lat, pt.lon, pt.name) for pt in pilot.plan.taxi_in.points)
    t0 = pilot.t
    clock["t"] = atc.now + 1.0
    atc.tick(1.0)
    ground.now = atc.now
    ground.tick(1.0)
    assert pilot.t == pytest.approx(t0 + 1.0)
    route_after = tuple((pt.lat, pt.lon, pt.name) for pt in pilot.plan.taxi_in.points)
    assert route_after == route_before
    assert len(ground.flights) == 1


def test_lineup_does_not_start_takeoff_roll():
    plan = _plan(ident="tw-line", callsign="PBD6105", airline="PBD", mode_s=1402004)
    pilot = _pilot(plan, phase=PilotPhase.TAXI_OUT)
    _hold_preliminary(pilot)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C")
    _until(atc, lambda: atc.flight("tw-line").requested_lineup)
    atc.issue_lineup("tw-line")
    _until(atc, lambda: PilotEvent.LINED_UP in pilot.events, limit=200)
    _advance(atc, 15)
    assert pilot.phase is PilotPhase.LINEUP
    assert pilot.state.on_ground
    assert Clearance.TAKEOFF not in pilot._granted
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "на исполнительном" in blob
    assert "взлет разрешаю" not in blob


def test_continue_approach_then_landing_vacate_and_ground_handoff():
    plan = _plan(ident="tw-arr", callsign="SBI25", airline="SBI", mode_s=1402005)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    bus_clock = {"t": 0.0}
    bus = RadioBus(clock=lambda: bus_clock["t"])
    ground = GroundAtc(bus, freq=GROUND_FREQ, station=GROUND, qnh=1013)
    atc = TowerAtc(
        bus, freq=TOWER_FREQ, station=TOWER, ground=ground,
        ground_freq=GROUND_FREQ, ground_station=GROUND, auto_respond=False,
    )
    atc._clock = bus_clock  # noqa: SLF001
    atc.add(pilot, runway="24C", arrival=True)
    _until(atc, lambda: atc.flight("tw-arr").pending_request == "request_landing", limit=20)
    atc.issue_continue("tw-arr")
    _advance(atc, 8)
    assert atc.flight("tw-arr").continue_cleared
    assert not atc.flight("tw-arr").landing_cleared
    assert Clearance.LANDING not in pilot._granted
    assert pilot.phase is PilotPhase.APPROACH
    assert pilot.state.on_ground is False
    atc.issue_landing("tw-arr")
    _until(atc, lambda: PilotEvent.LANDED in pilot.events, limit=400)
    assert pilot.state.on_ground
    _until(atc, lambda: atc.flight("tw-arr").reported_vacated, limit=200)
    assert _lateral_m(pilot) >= 55.0
    atc.issue_contact_ground("tw-arr")
    atc.drain_radio()
    flight = atc.flight("tw-arr")
    assert flight.handed_off
    assert flight.radio.freq == pytest.approx(GROUND_FREQ)
    assert "tw-arr" in ground.flights
    texts = [item.text for item in bus.journal()]
    blob = " ".join(_norm(item) for item in texts)
    assert "на посадочном" in blob
    assert "к посадке готов" in blob
    assert "продолжайте заход" in blob
    assert "продолжаю заход" in blob
    assert "посадку разрешаю" in blob
    assert "посадку разрешили" in blob
    assert "освободил" in blob
    assert "работайте с шереметьево-руление" in blob
    assert "работаю с шереметьево-руление" in blob
    freqs = [item.freq_khz for item in bus.journal()]
    vacated = next(i for i, text in enumerate(texts) if "освободил" in _norm(text))
    contact = next(i for i, text in enumerate(texts) if "работайте с" in _norm(text))
    contact_rb = next(i for i, text in enumerate(texts) if "работаю с" in _norm(text))
    ground_in = next(
        i for i, text in enumerate(texts)
        if "шереметьево-руление" in _norm(text) and "на связи" in _norm(text)
    )
    assert vacated < contact < contact_rb < ground_in
    assert freqs[vacated] == 118700
    assert freqs[contact] == 118700
    assert freqs[ground_in] == 121800
    land_req = next(i for i, text in enumerate(texts) if "к посадке готов" in _norm(text))
    land_atc = next(i for i, text in enumerate(texts) if "посадку разрешаю" in _norm(text))
    assert land_req < land_atc


def test_landing_without_clearance_goes_around_at_decision_height():
    plan = _plan(ident="tw-dh", callsign="AFL1234", airline="AFL", mode_s=1402006)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C", arrival=True)
    _until(atc, lambda: atc.flight("tw-dh").requested_landing, limit=20)
    atc.issue_continue("tw-dh")
    start_agl = pilot.state.alt_ft - pilot.state.ground_ft
    assert start_agl > DH_AGL_FT + 200
    _until(atc, lambda: PilotEvent.GO_AROUND in pilot.events, limit=500)
    assert pilot.phase is PilotPhase.CLIMB
    assert pilot.state.on_ground is False
    assert PilotEvent.LANDED not in pilot.events
    _advance(atc, 20)
    assert pilot.state.alt_ft > plan.elevation_ft + DH_AGL_FT
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "продолжайте заход" in blob
    assert "ухожу на второй круг" in blob
    assert "посадку разрешаю" not in blob
    reports = [item for item in texts if "ухожу на второй круг" in _norm(item)]
    assert len(reports) == 1


def test_go_around_after_continue_approach():
    plan = _plan(ident="tw-cga", callsign="AFL1234", airline="AFL", mode_s=1402021)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C", arrival=True)
    _until(atc, lambda: atc.flight("tw-cga").requested_landing, limit=20)
    atc.issue_continue("tw-cga")
    alt0 = pilot.state.alt_ft
    _advance(atc, 12)
    assert pilot.phase is PilotPhase.APPROACH
    assert pilot.state.alt_ft < alt0 - 40
    atc.issue_go_around("tw-cga")
    assert PilotEvent.GO_AROUND in pilot.events
    assert pilot.phase is PilotPhase.CLIMB
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "продолжайте заход" in blob
    assert "уходите на второй круг" in blob
    reports = [item for item in texts if "ухожу на второй круг" in _norm(item)]
    assert len(reports) == 1


def test_go_around_on_tower_command():
    plan = _plan(ident="tw-ga", callsign="PBD6105", airline="PBD", mode_s=1402007)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C", arrival=True)
    _until(atc, lambda: atc.flight("tw-ga").requested_landing, limit=20)
    atc.issue_landing("tw-ga")
    _advance(atc, 6)
    assert pilot.phase is PilotPhase.APPROACH
    atc.issue_go_around("tw-ga")
    assert PilotEvent.GO_AROUND in pilot.events
    assert pilot.phase is PilotPhase.CLIMB
    _advance(atc, 15)
    assert pilot.state.on_ground is False
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "уходите на второй круг" in blob
    assert "ухожу на второй круг" in blob
    atc.drain_radio()
    texts = [item.text for item in atc.bus.journal()]
    cmd = next(i for i, text in enumerate(texts) if "уходите на второй круг" in _norm(text))
    rb = next(i for i, text in enumerate(texts) if "ухожу на второй круг" in _norm(text))
    assert cmd < rb
    reports = [item for item in texts if "ухожу на второй круг" in _norm(item)]
    assert len(reports) == 1


def test_cifp_go_around_uses_published_missed_approach():
    plan = _plan(
        ident="tw-cifp", callsign="AFL1234", airline="AFL", mode_s=1402008, cifp=True,
    )
    assert plan.missed
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C", arrival=True)
    _advance(atc, 4)
    atc.issue_go_around("tw-cifp")
    assert pilot.phase is PilotPhase.CLIMB
    for _ in range(80):
        _advance(atc, 1.0)
    assert pilot.phase is PilotPhase.CLIMB
    assert pilot.state.on_ground is False
    missed_alt = plan.missed[-1].alt_ft
    assert missed_alt is not None
    assert pilot.state.alt_ft > plan.elevation_ft + 400


def test_radio_order_request_then_tower_then_readback():
    plan = _plan(ident="tw-radio", callsign="AFL1234", airline="AFL", mode_s=1402009)
    pilot = _pilot(plan, phase=PilotPhase.TAXI_OUT)
    _hold_preliminary(pilot)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C")
    _until(atc, lambda: atc.flight("tw-radio").pending_request == "ready_preliminary")
    atc.issue_lineup("tw-radio")
    texts = _texts(atc)
    req = next(i for i, text in enumerate(texts) if "на предварительном" in _norm(text))
    clear = next(i for i, text in enumerate(texts) if "занимайте исполнительный" in _norm(text))
    readback = next(i for i, text in enumerate(texts) if "занимаю исполнительный" in _norm(text))
    assert req < clear < readback
    journal = atc.bus.journal()
    assert journal[req].role == ROLE_AI
    assert journal[clear].role == ROLE_ATC
    assert journal[readback].role == ROLE_AI
    assert journal[req].freq_khz == 118700


def test_auto_respond_departure_and_arrival_radio_order():
    dep_plan = _plan(ident="tw-auto-d", callsign="AFL1234", airline="AFL", mode_s=1402010)
    dep = _pilot(dep_plan, phase=PilotPhase.TAXI_OUT)
    _hold_preliminary(dep)
    atc = _tower(auto=True)
    atc.add(dep, runway="24C")
    _until(atc, lambda: not dep.state.on_ground, limit=300)
    texts = _texts(atc)
    req = next(i for i, text in enumerate(texts) if "на предварительном" in _norm(text))
    lineup = next(i for i, text in enumerate(texts) if "занимайте исполнительный" in _norm(text))
    ready = next(i for i, text in enumerate(texts) if "к взлету готов" in _norm(text))
    takeoff = next(i for i, text in enumerate(texts) if "взлет разрешаю" in _norm(text))
    assert req < lineup < ready < takeoff

    arr_plan = _plan(ident="tw-auto-a", callsign="SBI25", airline="SBI", mode_s=1402011)
    arr = _pilot(arr_plan, phase=PilotPhase.APPROACH)
    land = _tower(auto=True)
    land.add(arr, runway="24C", arrival=True)
    _until(land, lambda: PilotEvent.LANDED in arr.events, limit=400)
    _until(land, lambda: land.flight("tw-auto-a").ground_checked_in, limit=240)
    texts = _texts(land)
    req = next(i for i, text in enumerate(texts) if "к посадке готов" in _norm(text))
    clear = next(i for i, text in enumerate(texts) if "посадку разрешаю" in _norm(text))
    vacated = next(i for i, text in enumerate(texts) if "освободил" in _norm(text))
    contact = next(i for i, text in enumerate(texts) if "работайте с" in _norm(text))
    assert req < clear < vacated < contact


def test_requests_are_not_repeated_while_waiting():
    plan = _plan(ident="tw-once", callsign="AFL1234", airline="AFL", mode_s=1402012)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    atc = _tower(auto=False)
    atc.add(pilot, runway="24C", arrival=True)
    _advance(atc, 25)
    texts = _texts(atc)
    reqs = [item for item in texts if "к посадке готов" in _norm(item)]
    checks = [item for item in texts if "на посадочном" in _norm(item)]
    assert len(reqs) == 1
    assert len(checks) == 1
    atc.issue_standby("tw-once")
    _advance(atc, 15)
    texts = _texts(atc)
    reqs = [item for item in texts if "к посадке готов" in _norm(item)]
    assert len(reqs) == 1


def test_unknown_ident_and_negative_dt_and_duplicate_add():
    plan = _plan(ident="tw-edge", callsign="AFL1234", airline="AFL", mode_s=1402013)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    atc = _tower()
    atc.add(pilot, runway="24C")
    with pytest.raises(KeyError, match="не на связи"):
        atc.issue_landing("missing")
    with pytest.raises(ValueError, match="отрицательный"):
        atc.tick(-1.0)
    with pytest.raises(ValueError, match="уже на связи"):
        atc.add(pilot, runway="24C")
    atc.remove("tw-edge")
    with pytest.raises(KeyError):
        atc.flight("tw-edge")


def test_two_aircraft_request_independently():
    first = _pilot(
        _plan(ident="tw-one", callsign="AFL1234", airline="AFL", mode_s=1402014),
        phase=PilotPhase.APPROACH,
    )
    second = _pilot(
        _plan(ident="tw-two", callsign="SBI25", airline="SBI", mode_s=1402015),
        phase=PilotPhase.APPROACH,
    )
    atc = _tower()
    atc.add(first, runway="24C", arrival=True)
    atc.add(second, runway="24C", arrival=True)
    _advance(atc, 6)
    texts = _texts(atc)
    blob = " ".join(texts)
    assert "Аэрофлот 1234" in blob
    assert "Сибирь 25" in blob
    assert atc.flight("tw-one").pending_request == "request_landing"
    assert atc.flight("tw-two").pending_request == "request_landing"
    assert first.phase is PilotPhase.APPROACH
    assert second.phase is PilotPhase.APPROACH


def test_reuse_radio_keeps_callsign_and_switches_frequency():
    plan = _plan(ident="tw-freq", callsign="AFL1234", airline="AFL", mode_s=1402016)
    pilot = _pilot(plan, phase=PilotPhase.TAXI_OUT)
    _hold_preliminary(pilot)
    radio = AiPilotRadio("AFL1234", airline="AFL")
    radio.tune(GROUND_FREQ)
    atc = _tower()
    flight = atc.add(pilot, runway="24C", radio=radio)
    assert flight.radio is radio
    assert radio.freq == pytest.approx(TOWER_FREQ)
    _until(atc, lambda: flight.pending_request == "ready_preliminary")
    texts = _texts(atc)
    assert all(
        item.freq_khz == 118700
        for item in atc.bus.journal()
        if "Аэрофлот" in item.text or "предварительн" in _norm(item.text)
    )
    assert any("Аэрофлот 1234" in item for item in texts)


def test_handoff_without_ground_still_switches_frequency():
    plan = _plan(ident="tw-nognd", callsign="SBI25", airline="SBI", mode_s=1402017)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    atc = _tower(auto=True)
    atc.add(pilot, runway="24C", arrival=True)
    _until(atc, lambda: atc.flight("tw-nognd").ground_checked_in, limit=700)
    assert atc.flight("tw-nognd").handed_off
    assert atc.flight("tw-nognd").radio.freq == pytest.approx(GROUND_FREQ)
    texts = _texts(atc)
    assert any("работайте с" in _norm(item) for item in texts)


def test_thread_safety_tick_and_issue():
    plan = _plan(ident="tw-thr", callsign="AFL1234", airline="AFL", mode_s=1402018)
    pilot = _pilot(plan, phase=PilotPhase.TAXI_OUT)
    _hold_preliminary(pilot)
    atc = _tower()
    atc.add(pilot, runway="24C")
    errors: list[BaseException] = []

    def ticker():
        try:
            for _ in range(40):
                clock = getattr(atc, "_clock", None)
                if clock is not None:
                    clock["t"] = atc.now + 0.25
                atc.tick(0.25)
        except BaseException as exc:  # noqa: BLE001 — ловим гонку в тесте
            errors.append(exc)

    def issuer():
        try:
            for _ in range(20):
                try:
                    atc.flight("tw-thr")
                    if atc.flight("tw-thr").requested_lineup and not atc.flight("tw-thr").lineup_cleared:
                        atc.issue_lineup("tw-thr")
                except KeyError:
                    pass
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=ticker), threading.Thread(target=issuer)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=8)
    assert not errors
    assert "tw-thr" in atc.flights


def test_after_traffic_does_not_step_pilots_twice():
    plan = _plan(ident="tw-mgr", callsign="AFL1234", airline="AFL", mode_s=1402019)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    manager = TrafficManager()
    manager.add(pilot)
    atc = _tower()
    atc.add(pilot, runway="24C", arrival=True)
    t0 = pilot.t
    manager.tick(1.0)
    clock = getattr(atc, "_clock", None)
    if clock is not None:
        clock["t"] = atc.now + 1.0
    atc.after_traffic(1.0)
    assert pilot.t == pytest.approx(t0 + 1.0)
    assert atc.flight("tw-mgr").requested_landing


def test_player_controller_cycle_still_clears_takeoff(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    tower = sim(ctl, "tower")
    ctl.update(tower)
    ctl.flags["clearance"] = True
    ctl.flags["taxi"] = True
    reply = tx(ctl.on_pilot("Шереметьево-Старт, Аэрофлот 1234, на предварительном, разрешите исполнительный", tower))
    assert reply
    blob = " ".join(item.display for item in reply)
    assert "исполнительный" in _norm(blob)


def test_ground_then_tower_handoff_at_preliminary():
    plan = _plan(ident="tw-gnd", callsign="AFL1234", airline="AFL", mode_s=1402020)
    pilot = _pilot(plan)
    clock = {"t": 0.0}
    bus = RadioBus(clock=lambda: clock["t"])
    ground = GroundAtc(bus, freq=GROUND_FREQ, station=GROUND, qnh=1013, auto_respond=True)
    ground._clock = clock  # noqa: SLF001
    ground.add(pilot, runway="24C")
    elapsed = 0.0
    while elapsed < 500 and pilot.waiting_for is not Clearance.LINEUP:
        clock["t"] = ground.now + 1.0
        ground.tick(1.0)
        elapsed += 1.0
    ground.drain_radio()
    assert pilot.waiting_for is Clearance.LINEUP
    radio = ground.flight("tw-gnd").radio
    ground.remove("tw-gnd")
    atc = TowerAtc(
        bus, freq=TOWER_FREQ, station=TOWER, ground_freq=GROUND_FREQ, ground_station=GROUND,
    )
    atc.now = ground.now
    atc._clock = clock  # noqa: SLF001
    atc.add(pilot, runway="24C", radio=radio)
    _until(atc, lambda: atc.flight("tw-gnd").requested_lineup, limit=10)
    atc.issue_lineup("tw-gnd")
    _until(atc, lambda: PilotEvent.LINED_UP in pilot.events, limit=200)
    atc.issue_takeoff("tw-gnd")
    _until(atc, lambda: not pilot.state.on_ground, limit=120)
    texts = [item.text for item in bus.journal()]
    blob = " ".join(_norm(item) for item in texts)
    assert "рулите к предварительному" in blob
    assert "занимайте исполнительный" in blob
    assert "взлет разрешаю" in blob
