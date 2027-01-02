"""Прилёты, радиус руления, повторный заход и приоритет на рулении."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from ru_atc.ai.ground import GroundAtc
from ru_atc.ai.sequence import ROLE_ARRIVAL, ROLE_DEPARTURE, RunwaySequencer, SequenceAircraft
from ru_atc.ai.taxi_priority import TaxiActor, pick_priority
from ru_atc.airspace import destination
from ru_atc.radio_bus import RadioBus
from ru_atc.traffic.kinematics import KinematicState, load_performance
from ru_atc.traffic.manager import TrafficManager
from ru_atc.traffic.pattern import uuee_local_plan
from ru_atc.traffic.pilot import Clearance, Pilot, PilotEvent, PilotPhase
from ru_atc.traffic.route import GroundRoute, RoutePoint, meters
from ru_atc.traffic.separation import RunwayStrip, Separation, TrafficContact
from ru_atc.traffic.spawner import TAXI_RADIUS_M
from tests.test_controller import sim, tx

from conftest import make_ctl

ROOT = Path(__file__).resolve().parents[1]


def _perf():
    return load_performance().get("A320")


def _plan(**kwargs):
    plan = uuee_local_plan()
    return replace(plan, ready_s=0.0, **kwargs)


def test_taxi_radius_constant_is_off_graph_limit():
    assert TAXI_RADIUS_M == 1000.0


def test_off_airport_taxi_is_detected():
    plan = _plan(ident="far-taxi", callsign="AFL1", airline="AFL", mode_s=1404001)
    far_lat, far_lon = destination(plan.arrival_stand.lat, plan.arrival_stand.lon, 90.0, 8.0)
    route = GroundRoute((
        RoutePoint(far_lat, far_lon, "far"),
        RoutePoint(plan.arrival_stand.lat, plan.arrival_stand.lon, "stand"),
    ))
    plan = replace(plan, taxi_in=route)
    state = KinematicState(
        lat=far_lat, lon=far_lon, alt_ft=plan.elevation_ft, heading_deg=90.0,
        ias_kt=0.0, gs_kt=0.0, vs_fpm=0.0, on_ground=True,
        ground_ft=plan.elevation_ft, track_deg=90.0,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.TAXI_IN, state=state, auto_clear=True)
    dist = meters(plan.arrival_stand.lat, plan.arrival_stand.lon, pilot.state.lat, pilot.state.lon)
    assert dist > TAXI_RADIUS_M


def test_go_around_then_returns_to_approach():
    plan = _plan(ident="ga-back", callsign="AFL2", airline="AFL", mode_s=1404002)
    runway = plan.arrival_runway
    back = (runway.heading_deg + 180.0) % 360.0
    lat, lon = destination(runway.lat, runway.lon, back, 2.0)
    state = KinematicState.flying(
        lat, lon, heading_deg=runway.heading_deg, alt_ft=runway.elevation_ft + 180.0,
        ias_kt=140.0, vs_fpm=-400.0, ground_ft=plan.elevation_ft,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.APPROACH, state=state, auto_clear=False)
    pilot.step(1.0)
    assert PilotEvent.GO_AROUND in pilot.events
    assert pilot.phase is PilotPhase.CLIMB
    for _ in range(240):
        pilot.step(1.0)
        agl = pilot.state.alt_ft - pilot.state.ground_ft
        if agl >= 800.0 and pilot._chase.done:
            break
    pilot.clear_approach()
    pilot.grant(Clearance.LANDING)
    landed_or_approach = False
    for _ in range(1400):
        pilot.step(1.0)
        if pilot.phase in (PilotPhase.APPROACH, PilotPhase.LANDING) or pilot.state.on_ground:
            landed_or_approach = True
            break
    assert landed_or_approach, "после ухода борт так и не вернулся на заход"
    assert pilot.phase is not PilotPhase.CLIMB
    assert pilot.state.alt_ft < runway.elevation_ft + 2800.0 or pilot.phase is PilotPhase.APPROACH


def test_returning_arrival_blocks_departure_lineup():
    seq = RunwaySequencer(strips=(
        RunwayStrip("24C", 55.97, 37.41, 243.0, length_m=3500.0),
    ))
    seq.observe(SequenceAircraft(
        ident="dep", callsign="DEP1", lat=55.97, lon=37.41, heading_deg=243.0,
        on_ground=True, runway="24C", role=ROLE_DEPARTURE, stage="hold", requested=True,
    ))
    seq.join_departure("dep", runway="24C")
    seq.observe(SequenceAircraft(
        ident="arr", callsign="ARR1", lat=55.99, lon=37.45, heading_deg=243.0,
        on_ground=False, runway="24C", role=ROLE_ARRIVAL, stage="approach",
        requested=False, alt_ft=3000.0,
    ))
    # Прилёт после ухода ещё в 8 км: исполнительный вылету не даём.
    arr = seq.aircraft("arr")
    assert arr is not None
    seq._aircraft["arr"].distance_m = 8000.0
    seq._aircraft["arr"].role = ROLE_ARRIVAL
    seq._aircraft["arr"].on_ground = False
    assert seq.may_lineup("dep", "24C") is False


def test_priority_arrival_before_departure_and_seed_tie():
    arrival = TaxiActor(
        ident="arr", callsign="ARR", arrival=True, lat=0, lon=0, gs_kt=0,
        remaining_m=400.0, can_pass_if_other_waits=True,
    )
    departure = TaxiActor(
        ident="dep", callsign="DEP", arrival=False, lat=0, lon=0, gs_kt=0,
        remaining_m=100.0, can_pass_if_other_waits=True,
    )
    winner = pick_priority([arrival, departure], seed=7)
    assert winner is not None and winner.ident == "arr"
    left = TaxiActor(
        ident="aaa", callsign="A", arrival=False, lat=0, lon=0, gs_kt=0,
        remaining_m=200.0, can_pass_if_other_waits=True,
    )
    right = TaxiActor(
        ident="bbb", callsign="B", arrival=False, lat=0, lon=0, gs_kt=0,
        remaining_m=200.0, can_pass_if_other_waits=True,
    )
    first = pick_priority([left, right], seed=11)
    second = pick_priority([left, right], seed=11)
    assert first is not None and second is not None
    assert first.ident == second.ident


def _head_on_pair():
    left = (56.4030, 38.2000)
    right = destination(left[0], left[1], 90.0, 0.28)
    plan_l = _plan(ident="left", callsign="AFL311", airline="AFL", mode_s=1404311)
    plan_r = _plan(ident="right", callsign="AFL312", airline="AFL", mode_s=1404312)
    plan_l = replace(
        plan_l,
        stand=replace(plan_l.stand, lat=left[0], lon=left[1], heading_deg=90.0),
        pushback=GroundRoute(()),
        taxi_out=GroundRoute((
            RoutePoint(left[0], left[1], "l0"),
            RoutePoint(right[0], right[1], "l1"),
        )),
    )
    plan_r = replace(
        plan_r,
        stand=replace(plan_r.stand, lat=right[0], lon=right[1], heading_deg=270.0),
        pushback=GroundRoute(()),
        taxi_out=GroundRoute((
            RoutePoint(right[0], right[1], "r0"),
            RoutePoint(left[0], left[1], "r1"),
        )),
    )
    a = Pilot(plan_l, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    b = Pilot(plan_r, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    return a, b


def test_head_on_ground_atc_issues_pass_once():
    a, b = _head_on_pair()
    clock = {"t": 0.0}
    bus = RadioBus(clock=lambda: clock["t"])
    atc = GroundAtc(bus, auto_respond=True, clock_start=0.0)
    sep = Separation()
    atc.separation = sep
    atc.session_seed = 7
    manager = TrafficManager(separation=None)
    manager.separation = sep
    manager.add(a)
    manager.add(b)
    atc.add(a, runway="24C")
    atc.add(b, runway="24C")
    a.grant(Clearance.TAXI)
    b.grant(Clearance.TAXI)
    said = 0
    for _ in range(40):
        clock["t"] += 1.0
        manager.tick(1.0)
        atc.now = clock["t"]
        atc.after_traffic(1.0)
        texts = [tx.text for tx in bus.journal()]
        said = sum(1 for text in texts if "пропустите" in text.lower())
        if said:
            break
    assert said == 1
    for _ in range(8):
        clock["t"] += 1.0
        manager.tick(1.0)
        atc.now = clock["t"]
        atc.after_traffic(1.0)
    texts = [tx.text for tx in bus.journal()]
    assert 1 <= sum(1 for text in texts if "пропустите" in text.lower()) <= 2


def test_player_idle_yields_to_ai_then_continues(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    ground = sim(ctl, "ground")
    hold = ctl.issue_traffic_hold(ground, "Сибирь 1689")
    assert hold is not None
    assert "ожидайте на месте" in hold.display
    assert "пропустите" in hold.display
    again = ctl.issue_traffic_hold(ground, "Сибирь 1689")
    assert again is None
    go = ctl.issue_traffic_continue(ground)
    assert go is not None
    assert "продолжайте руление" in go.display


def test_player_moving_keeps_priority():
    from ru_atc.ai.taxi_priority import player_keeps_priority
    assert player_keeps_priority(gs_kt=8.0, taxi_cleared=True, pushback_cleared=False)
    assert not player_keeps_priority(gs_kt=0.0, taxi_cleared=True, pushback_cleared=False)
    assert not player_keeps_priority(gs_kt=0.0, taxi_cleared=False, pushback_cleared=False)


def test_three_aircraft_cycle_picks_one_winner():
    actors = [
        TaxiActor("a", "A", True, 0, 0, 0, 100, True),
        TaxiActor("b", "B", False, 0, 0, 0, 200, True),
        TaxiActor("c", "C", False, 0, 0, 0, 300, False),
    ]
    winner = pick_priority(actors, seed=3)
    assert winner is not None
    assert winner.ident == "a"


def test_deadlock_groups_finds_cycles_and_ignores_chains():
    from ru_atc.ai.taxi_priority import deadlock_groups

    pair = deadlock_groups({"a": "b", "b": "a"})
    assert len(pair) == 1
    assert set(pair[0]) == {"a", "b"}

    ring = deadlock_groups({"a": "b", "b": "c", "c": "a", "d": "a"})
    assert len(ring) == 1
    assert set(ring[0]) == {"a", "b", "c"}

    chain = deadlock_groups({"a": "b", "b": "c"})
    assert chain == []


def test_can_pass_prefers_aircraft_with_room():
    tight = TaxiActor("tight", "T", False, 0, 0, 0, 80, False)
    room = TaxiActor("room", "R", False, 0, 0, 0, 400, True)
    winner = pick_priority([tight, room], seed=1)
    assert winner is not None and winner.ident == "room"


def test_player_airborne_is_not_told_to_hold(cfg, airspace):
    from ru_atc.ai.live import LiveTrafficAtc
    from ru_atc.radio_bus import RadioBus
    from ru_atc.traffic.separation import TrafficContact

    class Sep:
        def __init__(self):
            self.yielded = ""
            self.cleared = False

        def current_holds(self):
            return {"ai1": ("player", "gap")}

        def wait_seconds(self, ident):
            return 60.0

        def set_player_yield(self, ident):
            self.yielded = ident

        def grant_priority(self, winner, yielder):
            return None

        def clear_player_yield(self):
            self.cleared = True

    live = LiveTrafficAtc(RadioBus(), airspace.airports["UUEE"])
    live.separation = Sep()
    airborne = TrafficContact(
        ident="player", lat=55.97, lon=37.41, heading_deg=60.0,
        gs_kt=0.0, on_ground=False, alt_ft=3000.0, is_player=True,
    )
    live.set_player_motion(airborne)
    live._resolve_player_priority(50.0)
    assert live.player_hold_said is False
    assert live.separation.yielded == ""

    ground = TrafficContact(
        ident="player", lat=55.97, lon=37.41, heading_deg=60.0,
        gs_kt=0.0, on_ground=True, alt_ft=628.0, is_player=True,
    )
    live.set_player_motion(ground)
    live._resolve_player_priority(50.0)
    assert live.player_hold_said is True
    assert live.player_hold_for == "ai1"
    assert live.separation.yielded == "ai1"

    moving = TrafficContact(
        ident="player", lat=55.97, lon=37.41, heading_deg=60.0,
        gs_kt=8.0, on_ground=True, alt_ft=628.0, is_player=True,
    )
    live.set_player_motion(moving, taxi_cleared=True)
    live._resolve_player_priority(1.0)
    assert live.ground.player_release is True
    assert live.separation.cleared is True


def test_airborne_player_hold_phrase_is_silent(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    state = sim(ctl, "ground")
    state.on_ground = False
    assert ctl.issue_traffic_hold(state, "Сибирь 1689") is None


def test_go_around_without_ils_or_missed_returns_to_approach():
    plan = _plan(ident="ga-noils", callsign="AFL9", airline="AFL", mode_s=1404009)
    plan = replace(plan, missed=(), approach_name="")
    runway = plan.arrival_runway
    back = (runway.heading_deg + 180.0) % 360.0
    lat, lon = destination(runway.lat, runway.lon, back, 2.0)
    state = KinematicState.flying(
        lat, lon, heading_deg=runway.heading_deg, alt_ft=runway.elevation_ft + 180.0,
        ias_kt=140.0, vs_fpm=-400.0, ground_ft=plan.elevation_ft,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.APPROACH, state=state, auto_clear=False)
    pilot.step(1.0)
    assert PilotEvent.GO_AROUND in pilot.events
    assert pilot._ga_reason
    pilot.clear_approach()
    pilot.grant(Clearance.LANDING)
    max_cross = 0.0
    intercept_m = None
    returned = False
    for _ in range(1600):
        pilot.step(1.0)
        # Поперечное от оси по местной проекции.
        from ru_atc.airspace import bearing_deg
        dist = meters(pilot.state.lat, pilot.state.lon, runway.lat, runway.lon)
        brg = bearing_deg(runway.lat, runway.lon, pilot.state.lat, pilot.state.lon)
        import math
        delta = (brg - ((runway.heading_deg + 180.0) % 360.0) + 180.0) % 360.0 - 180.0
        cross = abs(dist * math.sin(math.radians(delta)))
        if cross > max_cross:
            max_cross = cross
        if pilot.atc.established and intercept_m is None:
            intercept_m = dist
        if pilot.phase in (PilotPhase.APPROACH, PilotPhase.LANDING) or pilot.state.on_ground:
            returned = True
            if intercept_m is None:
                intercept_m = dist
            break
    assert returned, "без ILS и схемы ухода борт не вернулся на заход"
    assert max_cross >= 2500.0, f"круг не ушёл в сторону, поперечное {max_cross:.0f} м"
    assert intercept_m is not None and intercept_m >= 8.0 * 1852.0 - 1200.0
