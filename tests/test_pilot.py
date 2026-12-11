"""Фазы AI-пилота: переходы, старт в воздухе, огни и кадр v1.

Сеть не нужна. Часы рейса — аргумент ``step``, не стенка.
"""
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from ru_atc.airspace import angle_diff, bearing_deg, destination
from ru_atc.app import parse_args
from ru_atc.traffic.kinematics import (
    KinematicState,
    SpeedSegment,
    Wind,
    load_performance,
    scheduled_speed,
)
from ru_atc.traffic.manager import TrafficManager, run_headless
from ru_atc.traffic.pattern import (
    ELEV_FT,
    RUNWAY_HDG,
    STAND_1,
    STAND_12,
    describe_pattern,
    uuee_local_plan,
)
from ru_atc.traffic.pilot import (
    PHASE_ORDER,
    Chase,
    Clearance,
    Pilot,
    PilotEvent,
    PilotPhase,
    presentation,
    with_taxi_routes,
)
from ru_atc.traffic.plugin_link import PluginLink, load_constants, load_schema
from ru_atc.traffic.route import GroundRoute, RoutePoint, meters
from tests.fakes.fake_plugin import FakePlugin

ROOT = Path(__file__).resolve().parents[1]
SESSION = "a1b2c3d4e5f60718"
FLAPS = 0.4


def _perf(plan):
    return load_performance().get(plan.icao_type)


def _duration(pilot: Pilot, phase: PilotPhase) -> float:
    index = pilot.phases.index(phase)
    start = pilot.phase_at[index]
    end = pilot.phase_at[index + 1] if index + 1 < len(pilot.phase_at) else pilot.t
    return end - start


def test_headless_uuee_visits_every_phase_and_is_deterministic():
    plan = uuee_local_plan()
    perf = _perf(plan)
    pilot = Pilot(plan, perf, auto_clear=True)
    saw_takeoff_flaps = False
    saw_flaps_up = False
    saw_gear_up = False
    while pilot.phase is not PilotPhase.ARRIVED and pilot.t < 2400:
        pilot.step(1.0)
        state = pilot.state
        surf = pilot.surfaces
        cmd = pilot.last_command
        agl = state.alt_ft - state.ground_ft
        assert not (cmd.alt_ft is not None and cmd.vs_fpm is not None)
        assert surf.lights.beacon and surf.lights.nav
        assert surf.spoilers == 0 and surf.reverse == 0
        if pilot.phase is PilotPhase.TAKEOFF and state.on_ground:
            assert surf.gear == 1
            assert surf.flaps == pytest.approx(FLAPS)
            assert surf.lights.strobe and surf.lights.landing and not surf.lights.taxi
            assert cmd.ias_kt == perf.v2_kt
            assert cmd.vs_fpm is None and cmd.alt_ft is not None
        if pilot.phase is PilotPhase.CLIMB and agl < 900:
            assert surf.flaps == pytest.approx(FLAPS)
            saw_takeoff_flaps = True
        if pilot.phase is PilotPhase.CLIMB and agl > 1200:
            assert surf.flaps == 0
            assert surf.gear == 0
            saw_flaps_up = True
            saw_gear_up = True
        if pilot.phase in (PilotPhase.CLIMB, PilotPhase.CRUISE, PilotPhase.DESCENT):
            assert cmd.vs_fpm is None and cmd.alt_ft is not None
            assert cmd.ias_kt is not None and cmd.ias_kt <= 250
        if pilot.phase is PilotPhase.CRUISE:
            assert cmd.ias_kt == scheduled_speed(perf, SpeedSegment.CRUISE, state.alt_ft).knots
            assert surf.gear == 0 and surf.flaps == 0
            assert surf.lights.landing and surf.lights.strobe and not surf.lights.taxi
        if pilot.phase is PilotPhase.APPROACH:
            assert cmd.vs_fpm is not None and cmd.alt_ft is None
            assert cmd.ias_kt == perf.vref_kt
            assert surf.gear == 1 and surf.flaps >= 0.5
            assert surf.lights.landing and surf.lights.strobe
        if pilot.phase in (PilotPhase.PARKED, PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT,
                           PilotPhase.LINEUP, PilotPhase.LANDING, PilotPhase.TAXI_IN):
            assert cmd.alt_ft is None and cmd.vs_fpm is None
            assert cmd.airborne is False

    assert pilot.phases == list(PHASE_ORDER)
    assert pilot.events == [
        PilotEvent.READY_FOR_PUSHBACK,
        PilotEvent.PUSHBACK_COMPLETE,
        PilotEvent.READY_TO_TAXI,
        PilotEvent.HOLDING_SHORT,
        PilotEvent.LINED_UP,
        PilotEvent.AIRBORNE,
        PilotEvent.LEVEL_CRUISE,
        PilotEvent.APPROACHING,
        PilotEvent.LANDED,
        PilotEvent.ON_STAND,
    ]
    assert saw_takeoff_flaps and saw_flaps_up and saw_gear_up
    assert pilot.state.on_ground
    assert pilot.state.gs_kt < 2
    assert meters(pilot.state.lat, pilot.state.lon, STAND_12[0], STAND_12[1]) < 40
    assert pilot.state.alt_ft == pytest.approx(ELEV_FT)
    assert 1600 < pilot.liftoff_m < 2800
    assert pilot.approach_heading_error < 25
    assert pilot.lineup_forced is False
    assert pilot.min_agl >= -1
    assert pilot.max_alt < plan.cruise_alt_ft + 500
    assert _duration(pilot, PilotPhase.CRUISE) > 60
    assert _duration(pilot, PilotPhase.APPROACH) > 60
    assert "UUEE" in describe_pattern(plan) and "AFL901" in describe_pattern(plan)

    again = run_headless(plan)
    assert again.phases == pilot.phases
    assert again.events == pilot.events
    assert again.t == pilot.t
    assert again.state.lat == pilot.state.lat
    assert again.state.lon == pilot.state.lon
    assert again.state.alt_ft == pilot.state.alt_ft
    assert again.state.heading_deg == pilot.state.heading_deg
    assert again.state.gs_kt == pilot.state.gs_kt


def test_airborne_start_is_coherent_and_can_finish():
    plan = uuee_local_plan()
    perf = _perf(plan)
    for phase in PHASE_ORDER:
        pilot = Pilot(plan, perf, phase=phase)
        state = pilot.state
        surf = pilot.surfaces
        if phase in (PilotPhase.CLIMB, PilotPhase.CRUISE, PilotPhase.DESCENT, PilotPhase.APPROACH):
            assert state.on_ground is False
            assert state.alt_ft > plan.elevation_ft
        if phase in (PilotPhase.PARKED, PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT, PilotPhase.LINEUP,
                     PilotPhase.TAKEOFF, PilotPhase.LANDING, PilotPhase.TAXI_IN, PilotPhase.ARRIVED):
            assert state.on_ground is True
            assert state.alt_ft == pytest.approx(plan.elevation_ft)
        assert 0 <= surf.gear <= 1
        assert 0 <= surf.flaps <= 1
        pilot.step(2.0)
        assert pilot.phase is phase or PHASE_ORDER.index(pilot.phase) >= PHASE_ORDER.index(phase)

    cruise = Pilot(plan, perf, phase=PilotPhase.CRUISE)
    assert cruise.state.ias_kt == pytest.approx(scheduled_speed(perf, SpeedSegment.CRUISE, 4000).knots)
    assert cruise.state.vs_fpm == pytest.approx(0, abs=1)
    assert cruise.surfaces.gear == 0 and cruise.surfaces.flaps == 0
    finished = run_headless(plan, phase=PilotPhase.CRUISE)
    assert finished.phase is PilotPhase.ARRIVED
    assert finished.phases[0] is PilotPhase.CRUISE
    assert PilotPhase.PARKED not in finished.phases
    assert PilotPhase.APPROACH in finished.phases
    assert meters(finished.state.lat, finished.state.lon, STAND_12[0], STAND_12[1]) < 40

    approach = Pilot(plan, perf, phase=PilotPhase.APPROACH)
    assert approach.state.on_ground is False
    assert approach.surfaces.gear == 1
    assert approach.surfaces.flaps == 1
    assert approach.state.ias_kt == pytest.approx(perf.vref_kt)
    assert approach.state.vs_fpm < 0
    landed = run_headless(plan, phase=PilotPhase.APPROACH, max_s=800)
    assert landed.phase is PilotPhase.ARRIVED
    assert landed.state.on_ground


def test_speed_limit_lives_in_the_schedule_not_the_phase():
    plan = uuee_local_plan()
    perf = _perf(plan)
    high = replace(
        plan,
        cruise_alt_ft=18000,
        climb=(
            replace(plan.climb[0], alt_ft=12000),
            replace(plan.climb[1], alt_ft=18000),
        ),
    )
    pilot = Pilot(high, perf, phase=PilotPhase.CLIMB)
    pilot.step(0.5)
    scheduled = scheduled_speed(perf, SpeedSegment.CLIMB, pilot.state.alt_ft)
    assert pilot.last_command.ias_kt == pytest.approx(scheduled.knots)
    assert pilot.last_command.ias_kt > 250
    assert pilot.last_command.vs_fpm is None
    assert pilot.last_command.alt_ft == 18000
    low = replace(
        plan,
        climb=(replace(plan.climb[0], alt_ft=8000), replace(plan.climb[1], alt_ft=9000)),
    )
    slow = Pilot(low, perf, phase=PilotPhase.CLIMB)
    slow.step(0.5)
    assert slow.last_command.ias_kt == pytest.approx(
        scheduled_speed(perf, SpeedSegment.CLIMB, slow.state.alt_ft).knots,
    )
    assert slow.last_command.ias_kt <= 250


def test_lights_follow_altitude_not_only_the_phase_name():
    high = KinematicState.flying(55.97, 37.41, heading_deg=250, alt_ft=12000, ias_kt=280, ground_ft=ELEV_FT)
    low = KinematicState.flying(55.97, 37.41, heading_deg=250, alt_ft=8000, ias_kt=250, ground_ft=ELEV_FT)
    above = presentation(PilotPhase.CRUISE, high)
    below = presentation(PilotPhase.CRUISE, low)
    assert above.lights.landing is False
    assert below.lights.landing is True
    assert above.lights.strobe and below.lights.strobe
    assert above.gear == 0 and above.flaps == 0
    parked = presentation(PilotPhase.PARKED, KinematicState.parked(*STAND_1, 75, ELEV_FT))
    assert parked.gear == 1 and parked.flaps == 0
    assert parked.lights.beacon and parked.lights.nav
    assert parked.lights.taxi is False and parked.lights.strobe is False


def test_clearance_gates_and_pushback_does_not_reverse():
    plan = uuee_local_plan()
    perf = _perf(plan)
    held = Pilot(plan, perf, auto_clear=False)
    held.step(5)
    assert held.phase is PilotPhase.PARKED
    assert held.state.gs_kt == 0
    assert PilotEvent.READY_FOR_PUSHBACK in held.events
    held.grant(Clearance.PUSHBACK)
    held.step(1)
    assert held.phase is PilotPhase.PUSHBACK

    push = Pilot(plan, perf, phase=PilotPhase.PUSHBACK, auto_clear=False)
    origin = (push.state.lat, push.state.lon)
    target = plan.pushback.points[0]
    before = meters(origin[0], origin[1], target.lat, target.lon)
    push.step(8)
    assert push.state.gs_kt >= 0
    assert push.phase is PilotPhase.PUSHBACK
    after = meters(push.state.lat, push.state.lon, target.lat, target.lon)
    assert after < before
    bearing = bearing_deg(origin[0], origin[1], target.lat, target.lon)
    assert angle_diff(push.state.heading_deg, bearing) < 25
    assert angle_diff(bearing, plan.stand.heading_deg) > 90

    no_push = replace(plan, pushback=GroundRoute(()))
    straight = Pilot(no_push, perf, auto_clear=True)
    while straight.phase is not PilotPhase.TAXI_OUT and straight.t < 20:
        straight.step(1)
    assert straight.phases == [PilotPhase.PARKED, PilotPhase.TAXI_OUT]
    assert PilotEvent.READY_TO_TAXI in straight.events


def test_hold_short_stops_until_lineup_and_ground_hold_freezes_taxi():
    plan = uuee_local_plan()
    perf = _perf(plan)
    pilot = Pilot(plan, perf, phase=PilotPhase.TAXI_OUT, auto_clear=False)
    moved = False
    while pilot.t < 40 and pilot.state.gs_kt < 8:
        pilot.step(1)
    assert pilot.state.gs_kt >= 8
    pilot.set_ground_hold(True)
    for _ in range(40):
        pilot.step(1)
        if pilot.state.gs_kt < 1:
            break
    assert pilot.phase is PilotPhase.TAXI_OUT
    frozen = (pilot.state.lat, pilot.state.lon)
    for _ in range(8):
        pilot.step(1)
    assert meters(frozen[0], frozen[1], pilot.state.lat, pilot.state.lon) < 5
    assert pilot.state.gs_kt < 1
    pilot.set_ground_hold(False)
    while pilot.waiting_for is not Clearance.LINEUP and pilot.t < 500:
        pilot.step(1)
        moved = True
    assert moved
    assert pilot.phase is PilotPhase.TAXI_OUT
    assert PilotEvent.HOLDING_SHORT in pilot.events
    while pilot.state.gs_kt > 1 and pilot.t < 520:
        pilot.step(1)
    assert pilot.phase is PilotPhase.TAXI_OUT
    assert pilot.waiting_for is Clearance.LINEUP
    assert pilot.state.gs_kt < 1.5
    pilot.grant(Clearance.LINEUP)
    while pilot.phase is PilotPhase.TAXI_OUT and pilot.t < 600:
        pilot.step(1)
    assert pilot.phase is PilotPhase.LINEUP


def test_intermediate_hold_waits_for_release():
    plan = uuee_local_plan()
    perf = _perf(plan)
    here = RoutePoint(STAND_1[0], STAND_1[1], "hold")
    nxt_lat, nxt_lon = destination(here.lat, here.lon, 90, 0.25)
    route = GroundRoute((here, RoutePoint(nxt_lat, nxt_lon, "next")), (here,))
    short = replace(plan, pushback=GroundRoute(()), taxi_out=route)
    pilot = Pilot(short, perf, phase=PilotPhase.TAXI_OUT, auto_clear=False)
    for _ in range(6):
        pilot.step(1)
    assert pilot.phase is PilotPhase.TAXI_OUT
    assert pilot.waiting_for is Clearance.HOLD
    assert PilotEvent.HOLDING_SHORT in pilot.events
    frozen = (pilot.state.lat, pilot.state.lon)
    pilot.step(3)
    assert meters(frozen[0], frozen[1], pilot.state.lat, pilot.state.lon) < 8
    pilot.release_hold()
    pilot.step(4)
    assert pilot.waiting_for is None
    assert pilot.phase is PilotPhase.TAXI_OUT
    assert pilot.state.gs_kt > 2


def test_go_around_climbs_and_retracts_the_gear():
    plan = uuee_local_plan()
    perf = _perf(plan)
    pilot = Pilot(plan, perf, phase=PilotPhase.APPROACH)
    alt = pilot.state.alt_ft
    assert pilot.surfaces.gear == 1
    assert pilot.go_around() is True
    pilot.step(1)
    assert pilot.phase is PilotPhase.CLIMB
    assert PilotEvent.GO_AROUND in pilot.events
    assert pilot.surfaces.gear == 0
    assert pilot.state.on_ground is False
    for _ in range(40):
        pilot.step(1)
    assert pilot.state.alt_ft > alt + 400
    assert pilot.state.on_ground is False
    assert pilot.go_around() is False
    rollout = Pilot(plan, perf, phase=PilotPhase.LANDING)
    assert rollout.go_around() is False


def test_chase_switches_after_the_fix_instead_of_turning_back():
    start = RoutePoint(55.97, 37.40, "a")
    nxt_lat, nxt_lon = destination(start.lat, start.lon, 255, 5.0)
    nxt = RoutePoint(nxt_lat, nxt_lon, "b")
    chase = Chase((start, nxt), capture_m=400, pass_m=1500)
    past_lat, past_lon = destination(start.lat, start.lon, 255, 0.25)
    chase.observe(past_lat, past_lon, gs=140, track=255)
    assert chase.index == 1
    assert chase.current().name == "b"
    back = bearing_deg(past_lat, past_lon, start.lat, start.lon)
    ahead = bearing_deg(past_lat, past_lon, nxt.lat, nxt.lon)
    assert angle_diff(back, 255) > 90
    assert angle_diff(ahead, 255) < 30

    hold = RoutePoint(55.0, 37.0, "hold")
    after_lat, after_lon = destination(55.0, 37.0, 90, 0.2)
    ground = Chase((hold, RoutePoint(after_lat, after_lon, "next")), (hold,), capture_m=30, pass_m=50)
    near_lat, near_lon = destination(55.0, 37.0, 270, 0.01)
    ground.observe(near_lat, near_lon, gs=5, track=90)
    assert ground.holding and ground.index == 0
    ground.release()
    assert ground.holding is False and ground.index == 1


def test_taxi_route_adapter_keeps_points_and_hold_shorts():
    plan = uuee_local_plan()
    departure = SimpleNamespace(
        points=[
            SimpleNamespace(lat=STAND_1[0], lon=STAND_1[1], role="stand"),
            SimpleNamespace(lat=STAND_1[0] + 0.0003, lon=STAND_1[1], role="pushback"),
            SimpleNamespace(lat=55.970, lon=37.420, role="taxi"),
            SimpleNamespace(lat=55.978, lon=37.441, role="hold"),
        ],
        hold_shorts=[SimpleNamespace(lat=55.978, lon=37.441, runway="24C")],
        pushback=SimpleNamespace(lat=STAND_1[0] + 0.0003, lon=STAND_1[1], distance_m=40),
    )
    arrival = SimpleNamespace(
        points=[
            SimpleNamespace(lat=55.975, lon=37.430, role="taxi"),
            SimpleNamespace(lat=STAND_12[0], lon=STAND_12[1], role="stand"),
        ],
        hold_shorts=(),
    )
    wired = with_taxi_routes(plan, departure=departure, arrival=arrival)
    assert [point.name for point in wired.taxi_out.points] == ["taxi", "hold"]
    assert len(wired.taxi_out.hold_shorts) == 1
    assert wired.taxi_out.hold_shorts[0].lat == pytest.approx(55.978)
    assert wired.pushback.points[0].name == "pushback"
    assert [point.name for point in wired.taxi_in.points] == ["taxi", "stand"]
    assert wired.climb == plan.climb
    assert wired.approach == plan.approach
    assert with_taxi_routes(plan) is plan


def test_bad_start_and_bad_step_are_rejected():
    plan = uuee_local_plan()
    perf = _perf(plan)
    ground = KinematicState.parked(STAND_1[0], STAND_1[1], 75, ELEV_FT)
    with pytest.raises(ValueError, match="крейсер"):
        Pilot(plan, perf, phase=PilotPhase.CRUISE, state=ground)
    flying = KinematicState.flying(
        55.99, 37.50, heading_deg=255, alt_ft=3000, ias_kt=200, ground_ft=ELEV_FT,
    )
    with pytest.raises(ValueError, match="руление"):
        Pilot(plan, perf, phase=PilotPhase.TAXI_OUT, state=flying)
    pilot = Pilot(plan, perf)
    with pytest.raises(ValueError, match="dt"):
        pilot.step(float("nan"))
    with pytest.raises(ValueError, match="30"):
        pilot.step(31)
    with pytest.raises(ValueError, match="id"):
        replace(plan, ident="плохой id")


def test_pattern_menu_and_packets_on_the_fake_plugin():
    args = parse_args(["--traffic-pattern", "--no-voice"])
    assert args.traffic_pattern is True
    assert args.traffic_poc is False
    assert parse_args([]).traffic_pattern is False
    ui = (ROOT / "ru_atc" / "ui.py").read_text(encoding="utf-8")
    assert 'label="Рейс UUEE", command=app.start_traffic_pattern' in ui

    plan = uuee_local_plan()
    perf = _perf(plan)
    validator = Draft202012Validator(load_schema())
    parked = Pilot(plan, perf, auto_clear=True)
    spawn = parked.protocol_fields(spawn=True)
    update = parked.protocol_fields(spawn=False)
    assert "t_s" not in spawn and "t_s" not in update
    assert spawn["gear"] == 1 and spawn["flaps"] == 0
    assert set(spawn["lights"]) == {"taxi", "landing", "beacon", "strobe", "nav"}
    for op, fields in (("spawn", spawn), ("update", update)):
        body = {"v": 1, "op": op, "seq": 1, "session": SESSION, **fields}
        if op == "update":
            for key in ("icao_type", "callsign", "airline", "mode_s"):
                body.pop(key, None)
        assert list(validator.iter_errors(body)) == []

    cruise_plan = replace(plan, ident="pattern-cruise", callsign="AFL902", mode_s=1400902)
    cruise = Pilot(cruise_plan, perf, phase=PilotPhase.CRUISE)
    air = cruise.protocol_fields(spawn=True)
    assert air["on_ground"] is False
    assert air["gear"] == 0 and air["flaps"] == 0
    assert air["alt_ft"] == pytest.approx(4000, abs=1)
    assert "t_s" not in air
    air_body = {"v": 1, "op": "spawn", "seq": 2, "session": SESSION, **air}
    assert list(validator.iter_errors(air_body)) == []

    clock = _Clock()
    constants = load_constants()
    fake = FakePlugin(clock=clock, timeout_s=constants["heartbeat_timeout_s"])
    fake.start()
    link = PluginLink(
        plugin_port=fake.port, listen_port=0, clock=clock,
        hello_interval_s=1.0, heartbeat_interval_s=1.0,
        timeout_s=constants["heartbeat_timeout_s"],
    )
    link.start(background=False)
    try:
        _handshake(link, fake, clock)
        manager = TrafficManager(link, wind=Wind.calm())
        manager.add(parked)
        manager.add(cruise)
        wind = Wind(270, 18)
        manager.set_wind(wind)
        manager.tick(1.0)
        link.poll()
        fake.poll()
        assert set(fake.aircraft) == {"pattern-uuee", "pattern-cruise"}
        assert fake.rejects == []
        assert link.errors == []
        ground = fake.aircraft["pattern-uuee"]
        assert ground["callsign"] == "AFL901"
        assert ground["icao_type"] == "A320"
        assert ground["on_ground"] is True
        assert ground["gear"] == 1
        assert ground["lights"]["beacon"] is True
        assert "t_s" not in ground
        air_ac = fake.aircraft["pattern-cruise"]
        assert air_ac["on_ground"] is False
        assert air_ac["gear"] == 0
        assert air_ac["flaps"] == 0
        assert air_ac["lights"]["strobe"] is True
        assert air_ac["alt_ft"] == pytest.approx(4000, abs=1)
        for pilot in manager.pilots():
            assert pilot.kinematics.wind.speed_kt == 18
            assert pilot.kinematics.wind.direction_deg == 270
        manager.remove("pattern-cruise")
        link.poll()
        fake.poll()
        assert "pattern-cruise" not in fake.aircraft
        assert "pattern-uuee" in fake.aircraft
        manager.close()
        link.poll()
        fake.poll()
        assert fake.aircraft == {}
        assert fake.rejects == []
    finally:
        link.close()
        fake.close()


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _handshake(link, fake, clock) -> None:
    for _ in range(8):
        link.poll()
        fake.poll()
        clock.advance(0.2)
        if link.up and link.tcas == "owned":
            return
    raise AssertionError(f"нет рукопожатия, up={link.up} tcas={link.tcas}")
