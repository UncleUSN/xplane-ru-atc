"""Граничные случаи хотфикса: граф руления, уход, ось ВПП, игрок и тупик."""
from __future__ import annotations

import math
from dataclasses import replace

import pytest

from ru_atc.ai.live import LiveTrafficAtc
from ru_atc.ai.sequence import RunwaySequencer, strips_from_apt
from ru_atc.airspace import destination
from ru_atc.navdata.parse_apt import TaxiNetwork, parse_apt_file
from ru_atc.radio_bus import RadioBus
from ru_atc.traffic.kinematics import KinematicState, load_performance
from ru_atc.traffic.manager import TrafficManager
from ru_atc.traffic.pattern import uuee_local_plan
from ru_atc.traffic.pilot import Clearance, Pilot, PilotEvent, PilotPhase
from ru_atc.traffic.route import meters
from ru_atc.traffic.schedule import ScheduleGenerator
from ru_atc.traffic.separation import RunwayStrip, TrafficContact
from ru_atc.traffic.spawner import (
    TAXI_ARP_RADIUS_M,
    TrafficSpawner,
    back_taxi_has_room,
    distance_to_taxi_graph_m,
)
from ru_atc.traffic.stands import StandAllocator
from tests.test_live_traffic import GATEWAY, _airport


def _perf():
    return load_performance().get("A320")


def _plan(**kwargs):
    return replace(uuee_local_plan(), ready_s=0.0, **kwargs)


def _spawner(airport):
    manager = TrafficManager()
    stands = StandAllocator.from_airport(airport)
    schedule = ScheduleGenerator(airport.icao, seed=1, density_percent=0)
    spawner = TrafficSpawner(
        manager=manager, airport=airport, stands=stands, schedule=schedule, seed=1,
    )
    manager.attach_spawner(spawner)
    return manager, spawner


def test_airport_without_taxi_graph_does_not_despawn_nearby_taxi():
    apt = _airport("UUEE")
    bare = replace(apt, taxi_nodes=[], taxi_edges=[])
    manager, spawner = _spawner(bare)
    plan = _plan(ident="no-graph", callsign="AFL10", mode_s=1404010)
    state = KinematicState.parked(
        plan.stand.lat, plan.stand.lon, plan.stand.heading_deg, plan.elevation_ft,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.TAXI_OUT, state=state, auto_clear=True)
    manager.add(pilot)
    spawner._despawn_off_airport()
    assert [item.plan.ident for item in manager.pilots()] == ["no-graph"]

    far_lat, far_lon = destination(float(apt.lat), float(apt.lon), 90.0, 8.0)
    far = Pilot(
        _plan(ident="no-graph-far", callsign="AFL11", mode_s=1404011),
        _perf(),
        phase=PilotPhase.TAXI_IN,
        state=KinematicState.parked(far_lat, far_lon, 90.0, plan.elevation_ft),
        auto_clear=True,
    )
    manager.add(far)
    spawner._despawn_off_airport()
    left = {item.plan.ident for item in manager.pilots()}
    assert "no-graph" in left
    assert "no-graph-far" not in left
    assert TAXI_ARP_RADIUS_M == 5000.0


def test_second_go_around_without_parallel_marks_removal(airspace):
    base = airspace.airports["UUEE"]

    class OneRunway:
        icao = "UUEE"
        runways = (
            type("Rwy", (), {"id": "24C", "ident": "24C", "hdg": 243.0, "heading_true": 243.0})(),
            type("Rwy", (), {"id": "06C", "ident": "06C", "hdg": 63.0, "heading_true": 63.0})(),
        )

        def unit(self, name):
            return base.unit(name)

    seq = RunwaySequencer(strips=(
        RunwayStrip("24C", 55.9728, 37.4146, 243.0, length_m=3500.0),
    ))
    live = LiveTrafficAtc(RadioBus(), OneRunway(), sequencer=seq)
    plan = _plan(ident="ga-single", callsign="AFL12", mode_s=1404012)
    runway = plan.arrival_runway
    state = KinematicState.flying(
        runway.lat, runway.lon, heading_deg=runway.heading_deg,
        alt_ft=runway.elevation_ft + 1800.0, ias_kt=160.0, vs_fpm=400.0,
        ground_ft=plan.elevation_ft,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.CLIMB, state=state, auto_clear=True)
    pilot._ga_count = 2
    pilot._going_around = True
    pilot.events.append(PilotEvent.GO_AROUND)
    live.tower.add(pilot, arrival=True)
    live._recover_missed()
    assert pilot._remove_after_ga is False
    assert pilot._diverted_after_ga is False
    assert pilot.plan.arrival_runway.name == runway.name
    assert pilot._missed_recovered is True


def test_second_go_around_diverts_to_parallel_and_third_removes(airspace):
    apt = _airport("UUEE")
    seq = RunwaySequencer(strips=strips_from_apt(apt))
    live = LiveTrafficAtc(
        RadioBus(), airspace.airports["UUEE"], sequencer=seq,
    )
    plan = _plan(ident="ga-par", callsign="AFL13", mode_s=1404013)
    runway = plan.arrival_runway
    state = KinematicState.flying(
        runway.lat, runway.lon, heading_deg=runway.heading_deg,
        alt_ft=runway.elevation_ft + 1800.0, ias_kt=160.0, vs_fpm=400.0,
        ground_ft=plan.elevation_ft,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.CLIMB, state=state, auto_clear=True)
    pilot._ga_count = 2
    pilot._going_around = True
    pilot.events.append(PilotEvent.GO_AROUND)
    live.tower.add(pilot, arrival=True)
    live._recover_missed()
    assert pilot._diverted_after_ga is True
    assert pilot.plan.arrival_runway.name != runway.name
    assert pilot._remove_after_ga is False

    pilot._ga_count = 3
    pilot._missed_recovered = False
    pilot._remove_after_ga = False
    live._recover_missed()
    assert pilot._remove_after_ga is True


def test_threshold_go_around_only_after_axis_and_off_axis_does_not_land():
    plan = _plan(ident="axis", callsign="AFL14", mode_s=1404014)
    runway = plan.arrival_runway
    right = (runway.heading_deg + 90.0) % 360.0

    def place(along_km, cross_m, agl):
        if along_km >= 0.0:
            lat, lon = destination(runway.lat, runway.lon, runway.heading_deg, along_km)
        else:
            lat, lon = destination(
                runway.lat, runway.lon, (runway.heading_deg + 180.0) % 360.0, -along_km,
            )
        lat, lon = destination(lat, lon, right, cross_m / 1000.0)
        return KinematicState.flying(
            lat, lon, heading_deg=runway.heading_deg,
            alt_ft=runway.elevation_ft + agl, ias_kt=140.0, vs_fpm=-300.0,
            ground_ft=plan.elevation_ft,
        )

    on_axis = Pilot(plan, _perf(), phase=PilotPhase.APPROACH, state=place(0.3, 0.0, 250.0), auto_clear=True)
    on_axis._was_on_final = True
    on_axis.step(1.0)
    assert PilotEvent.GO_AROUND in on_axis.events
    assert on_axis._ga_reason == "порог пройден без посадки"

    drifted = Pilot(plan, _perf(), phase=PilotPhase.APPROACH, state=place(0.3, 300.0, 250.0), auto_clear=True)
    drifted._was_on_final = True
    drifted.step(1.0)
    assert PilotEvent.GO_AROUND in drifted.events

    never_axis = Pilot(
        plan, _perf(), phase=PilotPhase.APPROACH, state=place(-0.4, 400.0, 40.0), auto_clear=True,
    )
    never_axis.step(1.0)
    assert PilotEvent.GO_AROUND in never_axis.events
    landed = False
    for _ in range(20):
        never_axis.step(1.0)
        if never_axis.phase is PilotPhase.LANDING or (
            never_axis.state.on_ground and never_axis.phase is not PilotPhase.CLIMB
        ):
            landed = True
            break
        if never_axis.phase is PilotPhase.CLIMB:
            break
    assert not landed
    assert never_axis.phase is PilotPhase.CLIMB


def test_early_approach_keeps_star_beyond_22_km():
    plan = _plan(ident="star-far", callsign="AFL15", mode_s=1404015)
    runway = plan.arrival_runway
    lat, lon = destination(runway.lat, runway.lon, (runway.heading_deg + 180.0) % 360.0, 30.0)
    state = KinematicState.flying(
        lat, lon, heading_deg=runway.heading_deg, alt_ft=8000.0, ias_kt=250.0,
        vs_fpm=-800.0, ground_ft=plan.elevation_ft,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.DESCENT, state=state, auto_clear=True)
    pilot.clear_approach()
    target = pilot.plan.descent[0]
    before = meters(pilot.state.lat, pilot.state.lon, target.lat, target.lon)
    for _ in range(20):
        pilot.step(1.0)
    after = meters(pilot.state.lat, pilot.state.lon, target.lat, target.lon)
    assert pilot.phase is PilotPhase.DESCENT
    assert pilot.atc.established is False
    assert after < before - 500.0
    assert pilot.state.alt_ft < 7900.0


def test_player_hold_clears_after_twelve_seconds_and_survives_alternating_motion(airspace):
    class Sep:
        def __init__(self):
            self.holds = {"ai1": ("player", "gap")}
            self.yielded = ""
            self.cleared = False

        def current_holds(self):
            return dict(self.holds)

        def wait_seconds(self, ident):
            return 60.0

        def set_player_yield(self, ident):
            self.yielded = ident

        def grant_priority(self, winner, yielder):
            return None

        def clear_player_yield(self):
            self.cleared = True
            self.yielded = ""

    def contact(gs):
        return TrafficContact(
            ident="player", lat=55.97, lon=37.41, heading_deg=60.0,
            gs_kt=gs, on_ground=True, alt_ft=628.0, is_player=True,
        )

    live = LiveTrafficAtc(RadioBus(), airspace.airports["UUEE"])
    live.separation = Sep()
    live.set_player_motion(contact(0.0), taxi_cleared=True)
    live._resolve_player_priority(50.0)
    assert live.player_hold_said is True

    live.separation.holds = {}
    for _ in range(11):
        live._resolve_player_priority(1.0)
        assert live.player_hold_said is True
        assert live.separation.yielded == "ai1"
    live._resolve_player_priority(1.0)
    assert live.player_hold_said is False
    assert live.ground.player_release is True

    live = LiveTrafficAtc(RadioBus(), airspace.airports["UUEE"])
    live.separation = Sep()
    live.set_player_motion(contact(0.0), taxi_cleared=True)
    live._resolve_player_priority(50.0)
    live.set_player_motion(contact(8.0), taxi_cleared=True)
    live._resolve_player_priority(1.0)
    assert live.player_hold_said is False
    assert live.separation.yielded == ""
    live.set_player_motion(contact(0.0), taxi_cleared=True)
    live._resolve_player_priority(1.0)
    assert live.player_hold_said is False
    live._resolve_player_priority(50.0)
    assert live.player_hold_said is True
    assert live.separation.yielded == "ai1"


def test_pushback_does_not_leave_dead_end_stand():
    apt = next(item for item in parse_apt_file(GATEWAY / "uuee_taxi.dat") if item.icao == "UUEE")
    network = TaxiNetwork.from_airport(apt)
    blocked = next(
        stand for stand in apt.stands
        if not back_taxi_has_room(network, stand.lat, stand.lon, stand.heading)
    )
    plan = _plan(ident="dead-end", callsign="AFL16", mode_s=1404016)
    state = KinematicState.parked(blocked.lat, blocked.lon, blocked.heading, plan.elevation_ft)
    pilot = Pilot(plan, _perf(), phase=PilotPhase.PUSHBACK, state=state, auto_clear=False)
    pilot.taxi_network = network
    pilot.back_taxi = True
    before = distance_to_taxi_graph_m(network, pilot.state.lat, pilot.state.lon)
    origin = (pilot.state.lat, pilot.state.lon)
    for _ in range(8):
        pilot.step(1.0)
    moved = meters(origin[0], origin[1], pilot.state.lat, pilot.state.lon)
    after = distance_to_taxi_graph_m(network, pilot.state.lat, pilot.state.lon)
    assert pilot.back_taxi is False
    assert pilot.give_way_hold is True
    assert moved < 3.0
    assert after <= before + 5.0


def test_go_around_starts_circuit_below_1400_ft_agl():
    plan = _plan(ident="low-ga", callsign="AFL17", mode_s=1404017)
    runway = plan.arrival_runway
    back = (runway.heading_deg + 180.0) % 360.0
    lat, lon = destination(runway.lat, runway.lon, runway.heading_deg, 2.0)
    state = KinematicState.flying(
        lat, lon, heading_deg=runway.heading_deg,
        alt_ft=runway.elevation_ft + 900.0, ias_kt=160.0, vs_fpm=200.0,
        ground_ft=plan.elevation_ft,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.APPROACH, state=state, auto_clear=True)
    assert pilot.go_around("ВПП занята")
    pilot._rejoin_leg = "climb"
    start = (pilot.state.lat, pilot.state.lon)
    for _ in range(120):
        pilot.step(1.0)
        if getattr(pilot, "_rejoin_leg", "") not in ("", "climb"):
            break
    assert pilot._rejoin_leg not in ("", "climb")
    flown = meters(start[0], start[1], pilot.state.lat, pilot.state.lon)
    assert flown < 25000.0


def test_pair_does_not_reverse_yield_while_first_pass_is_active():
    from ru_atc.ai.ground import GroundAtc
    from ru_atc.traffic.separation import Separation

    left = (56.4030, 38.2000)
    right = destination(left[0], left[1], 90.0, 0.28)
    plan_l = _plan(ident="left", callsign="AFL311", airline="AFL", mode_s=1404311)
    plan_r = _plan(ident="right", callsign="AFL312", airline="AFL", mode_s=1404312)
    plan_l = replace(
        plan_l,
        stand=replace(plan_l.stand, lat=left[0], lon=left[1], heading_deg=90.0),
        pushback=__import__("ru_atc.traffic.route", fromlist=["GroundRoute"]).GroundRoute(()),
        taxi_out=__import__("ru_atc.traffic.route", fromlist=["GroundRoute"]).GroundRoute((
            __import__("ru_atc.traffic.route", fromlist=["RoutePoint"]).RoutePoint(left[0], left[1], "l0"),
            __import__("ru_atc.traffic.route", fromlist=["RoutePoint"]).RoutePoint(right[0], right[1], "l1"),
        )),
    )
    plan_r = replace(
        plan_r,
        stand=replace(plan_r.stand, lat=right[0], lon=right[1], heading_deg=270.0),
        pushback=__import__("ru_atc.traffic.route", fromlist=["GroundRoute"]).GroundRoute(()),
        taxi_out=__import__("ru_atc.traffic.route", fromlist=["GroundRoute"]).GroundRoute((
            __import__("ru_atc.traffic.route", fromlist=["RoutePoint"]).RoutePoint(right[0], right[1], "r0"),
            __import__("ru_atc.traffic.route", fromlist=["RoutePoint"]).RoutePoint(left[0], left[1], "r1"),
        )),
    )
    a = Pilot(plan_l, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    b = Pilot(plan_r, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    clock = {"t": 0.0}
    bus = RadioBus(clock=lambda: clock["t"])
    atc = GroundAtc(bus, auto_respond=True, clock_start=0.0)
    sep = Separation()
    atc.separation = sep
    atc.session_seed = 7
    manager = TrafficManager()
    manager.separation = sep
    manager.add(a)
    manager.add(b)
    atc.add(a, runway="24C")
    atc.add(b, runway="24C")
    a.grant(Clearance.TAXI)
    b.grant(Clearance.TAXI)
    seen = []
    mutual_s = 0
    worst_mutual = 0
    for _ in range(220):
        clock["t"] += 1.0
        manager.tick(1.0)
        atc.now = clock["t"]
        atc.after_traffic(1.0)
        if a.give_way_hold and b.give_way_hold:
            mutual_s += 1
            worst_mutual = max(worst_mutual, mutual_s)
        else:
            mutual_s = 0
        pair = atc._pair_yield.get(("left", "right"))
        if pair is not None:
            if not seen or seen[-1] != pair[0]:
                seen.append(pair[0])
    assert worst_mutual <= 3
    assert len(seen) <= 1


def test_player_hold_is_not_repeated_right_after_continue(airspace):
    from ru_atc.traffic.separation import TrafficContact

    class Sep:
        def __init__(self):
            self.holds = {"ai1": ("player", "gap")}
            self.yielded = ""

        def current_holds(self):
            return dict(self.holds)

        def wait_seconds(self, ident):
            return 60.0

        def set_player_yield(self, ident):
            self.yielded = ident

        def grant_priority(self, winner, yielder):
            return None

        def clear_player_yield(self):
            self.yielded = ""

        def player_yielding_to(self):
            return self.yielded

    live = LiveTrafficAtc(RadioBus(), airspace.airports["UUEE"])
    live.separation = Sep()
    still = TrafficContact(
        ident="player", lat=55.97, lon=37.41, heading_deg=60.0,
        gs_kt=0.0, on_ground=True, alt_ft=628.0, is_player=True,
    )
    live.set_player_motion(still, taxi_cleared=True)
    live._resolve_player_priority(50.0)
    assert live.player_hold_said is True
    live.separation.holds = {}
    for _ in range(12):
        live._resolve_player_priority(1.0)
    assert live.player_hold_said is False
    live.ground.player_release = False
    live.separation.holds = {"ai1": ("player", "gap")}
    live._resolve_player_priority(1.0)
    assert live.player_hold_said is False
    assert live.ground.player_hold_for == ""
    live._resolve_player_priority(45.0)
    assert live.player_hold_said is True


def test_divert_shifts_approach_points_onto_new_runway_axis():
    from ru_atc.traffic.pilot import Runway
    from ru_atc.traffic.route import RoutePoint

    old = Runway("10R", 59.799917, 30.218333, 104.0, 79.0, 67.0)
    new = Runway("10L", 59.809744, 30.245403, 104.0, 79.0, 67.0)
    back = (old.heading_deg + 180.0) % 360.0
    lat, lon = destination(old.lat, old.lon, back, 8.0)
    points = (RoutePoint(lat, lon, "faf", 1200.0), RoutePoint(old.lat, old.lon, "10R", 146.0))
    shifted = LiveTrafficAtc._shift_to_runway(points, old, new)
    assert shifted[-1].lat == pytest.approx(new.lat)
    assert shifted[-1].lon == pytest.approx(new.lon)
    # Точка на старой оси остаётся на оси новой полосы.
    from ru_atc.airspace import bearing_deg
    dist = meters(new.lat, new.lon, shifted[0].lat, shifted[0].lon)
    brg = bearing_deg(new.lat, new.lon, shifted[0].lat, shifted[0].lon)
    delta = (brg - ((new.heading_deg + 180.0) % 360.0) + 180.0) % 360.0 - 180.0
    xtk = abs(dist * math.sin(math.radians(delta)))
    assert xtk < 30.0
    assert shifted[0].alt_ft == 1200.0


def test_threshold_crossing_at_tch_67_is_not_a_go_around():
    plan = _plan(ident="tch67", callsign="AFL18", mode_s=1404018)
    runway = replace(plan.arrival_runway, tch_ft=67.0)
    plan = replace(plan, arrival_runway=runway)
    lat, lon = destination(runway.lat, runway.lon, runway.heading_deg, 0.05)
    state = KinematicState.flying(
        lat, lon, heading_deg=runway.heading_deg,
        alt_ft=runway.elevation_ft + 70.0, ias_kt=135.0, vs_fpm=-200.0,
        ground_ft=plan.elevation_ft,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.APPROACH, state=state, auto_clear=True)
    pilot._was_on_final = True
    pilot.step(1.0)
    assert PilotEvent.GO_AROUND not in pilot.events
    assert pilot._threshold_pass_limit_ft() == pytest.approx(97.0)


def test_rejoin_captures_final_inside_14_km_when_on_axis():
    plan = _plan(ident="rejoin-near", callsign="AFL19", mode_s=1404019)
    runway = plan.arrival_runway
    back = (runway.heading_deg + 180.0) % 360.0
    lat, lon = destination(runway.lat, runway.lon, back, 10.0)
    slope = runway.elevation_ft + 50.0 + 10.0 * 1000.0 * 0.0524 * 3.28084
    state = KinematicState.flying(
        lat, lon, heading_deg=runway.heading_deg,
        alt_ft=slope, ias_kt=160.0, vs_fpm=-500.0,
        ground_ft=plan.elevation_ft,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.CLIMB, state=state, auto_clear=True)
    pilot._going_around = True
    pilot._rejoin_leg = "final"
    pilot._missed = ()
    pilot.atc.approach_cleared = True
    pilot._fly_missed_rejoin(1.0)
    assert pilot.atc.established is True
    assert pilot.phase is PilotPhase.APPROACH
    assert pilot._localizer()[0] < 8.0 * 1852.0


def test_intercept_heading_corrects_cross_track_above_150_m():
    plan = _plan(ident="xtk", callsign="AFL20", mode_s=1404020)
    pilot = Pilot(plan, _perf(), phase=PilotPhase.APPROACH, auto_clear=True)
    heading = pilot._ils_intercept_heading(368.0)
    assert heading != pytest.approx(plan.arrival_runway.heading_deg)
    assert pilot._ils_intercept_heading(40.0) == pytest.approx(plan.arrival_runway.heading_deg)
