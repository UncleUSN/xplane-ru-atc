"""Правила механизации и огней: фаза и высота → цель кадра v1."""
from dataclasses import replace

import pytest
from jsonschema import Draft202012Validator

from ru_atc.traffic.kinematics import KinematicState
from ru_atc.traffic.pattern import ELEV_FT, STAND_1, uuee_local_plan
from ru_atc.traffic.pilot import (
    FLAPS_APPROACH,
    FLAPS_LANDING,
    FLAPS_TAKEOFF,
    LANDING_LIGHTS_FT,
    POSITIVE_CLIMB_FPM,
    REVERSE_UNTIL_KT,
    SPEEDBRAKE_DESCENT,
    Pilot,
    PilotPhase,
    presentation,
)
from ru_atc.traffic.plugin_link import load_schema
from ru_atc.traffic.performance import load_performance

SESSION = "a1b2c3d4e5f60718"


def _ground(gs=0.0):
    return KinematicState.parked(*STAND_1, 75, ELEV_FT) if gs == 0 else replace(
        KinematicState.parked(*STAND_1, 75, ELEV_FT), gs_kt=gs, ias_kt=gs,
    )


def _air(*, alt_ft, ias_kt=220, vs_fpm=0.0):
    return KinematicState.flying(
        55.97, 37.41, heading_deg=250, alt_ft=alt_ft, ias_kt=ias_kt,
        vs_fpm=vs_fpm, ground_ft=ELEV_FT,
    )


def test_gear_retracts_after_liftoff_with_positive_climb():
    rolling = presentation(PilotPhase.TAKEOFF, _ground(140))
    assert rolling.gear == 1
    still_low = presentation(
        PilotPhase.TAKEOFF, _air(alt_ft=ELEV_FT + 20, ias_kt=150, vs_fpm=POSITIVE_CLIMB_FPM - 1),
    )
    assert still_low.gear == 1
    climbing = presentation(
        PilotPhase.TAKEOFF, _air(alt_ft=ELEV_FT + 20, ias_kt=150, vs_fpm=POSITIVE_CLIMB_FPM),
    )
    assert climbing.gear == 0
    cruise = presentation(PilotPhase.CRUISE, _air(alt_ft=8000, vs_fpm=0))
    assert cruise.gear == 0
    descent = presentation(PilotPhase.DESCENT, _air(alt_ft=6000, vs_fpm=-1200))
    assert descent.gear == 0


def test_gear_extends_on_approach_and_stays_down_for_landing():
    approach = presentation(PilotPhase.APPROACH, _air(alt_ft=1800, ias_kt=140, vs_fpm=-700))
    assert approach.gear == 1
    rollout = presentation(PilotPhase.LANDING, _ground(80))
    assert rollout.gear == 1
    parked = presentation(PilotPhase.PARKED, _ground())
    assert parked.gear == 1


def test_flaps_follow_takeoff_climb_and_approach():
    lineup = presentation(PilotPhase.LINEUP, _ground())
    assert lineup.flaps == pytest.approx(FLAPS_TAKEOFF)
    assert lineup.slats == pytest.approx(FLAPS_TAKEOFF)
    low_climb = presentation(PilotPhase.CLIMB, _air(alt_ft=ELEV_FT + 400, vs_fpm=1500))
    assert low_climb.flaps == pytest.approx(FLAPS_TAKEOFF)
    high_climb = presentation(PilotPhase.CLIMB, _air(alt_ft=ELEV_FT + 1500, vs_fpm=1500))
    assert high_climb.flaps == 0
    fast = presentation(PilotPhase.APPROACH, _air(alt_ft=2500, ias_kt=180, vs_fpm=-700))
    assert fast.flaps == pytest.approx(FLAPS_APPROACH)
    slow = presentation(PilotPhase.APPROACH, _air(alt_ft=1200, ias_kt=140, vs_fpm=-700))
    assert slow.flaps == pytest.approx(FLAPS_LANDING)


def test_spoilers_on_touchdown_and_speedbrakes_in_steep_descent():
    cruise = presentation(PilotPhase.CRUISE, _air(alt_ft=8000, vs_fpm=0))
    assert cruise.spoilers == 0 and cruise.speedbrakes == 0
    gentle = presentation(PilotPhase.DESCENT, _air(alt_ft=7000, vs_fpm=-800))
    assert gentle.speedbrakes == 0
    steep = presentation(PilotPhase.DESCENT, _air(alt_ft=7000, vs_fpm=-1200))
    assert steep.speedbrakes == pytest.approx(SPEEDBRAKE_DESCENT)
    assert steep.spoilers == 0
    touchdown = presentation(PilotPhase.LANDING, _ground(90))
    assert touchdown.spoilers == 1 and touchdown.speedbrakes == 1
    taxi = presentation(PilotPhase.TAXI_IN, _ground(15))
    assert taxi.spoilers == 0 and taxi.speedbrakes == 0


def test_reverse_after_touchdown_until_taxi_speed():
    fast = presentation(PilotPhase.LANDING, _ground(REVERSE_UNTIL_KT + 5))
    assert fast.reverse == 1
    slow = presentation(PilotPhase.LANDING, _ground(REVERSE_UNTIL_KT))
    assert slow.reverse == 0
    airborne = presentation(PilotPhase.LANDING, _air(alt_ft=ELEV_FT + 10, ias_kt=130, vs_fpm=-200))
    assert airborne.reverse == 0
    taxi = presentation(PilotPhase.TAXI_IN, _ground(18))
    assert taxi.reverse == 0


def test_lights_match_phase_and_altitude():
    parked = presentation(PilotPhase.PARKED, _ground())
    assert parked.lights.beacon and parked.lights.nav
    assert parked.lights.taxi is False and parked.lights.strobe is False
    assert parked.lights.landing is False

    taxi = presentation(PilotPhase.TAXI_OUT, _ground(12))
    assert taxi.lights.taxi and taxi.lights.beacon and taxi.lights.nav
    assert taxi.lights.strobe is False and taxi.lights.landing is False

    lineup = presentation(PilotPhase.LINEUP, _ground())
    assert lineup.lights.strobe and lineup.lights.landing
    assert lineup.lights.taxi is False

    high = presentation(PilotPhase.CRUISE, _air(alt_ft=LANDING_LIGHTS_FT + 500, vs_fpm=0))
    low = presentation(PilotPhase.CRUISE, _air(alt_ft=LANDING_LIGHTS_FT - 500, vs_fpm=0))
    assert high.lights.landing is False and high.lights.strobe
    assert low.lights.landing is True and low.lights.strobe
    assert high.lights.taxi is False

    rollout = presentation(PilotPhase.LANDING, _ground(80))
    assert rollout.lights.strobe and rollout.lights.landing
    slow = presentation(PilotPhase.LANDING, _ground(20))
    assert slow.lights.taxi and slow.lights.strobe is False


def test_protocol_frame_carries_surface_targets():
    plan = uuee_local_plan()
    perf = load_performance().get(plan.icao_type)
    validator = Draft202012Validator(load_schema())
    landing = Pilot(plan, perf, phase=PilotPhase.LANDING)
    body = landing.protocol_fields(spawn=True)
    assert body["gear"] == 1
    assert body["spoilers"] == 1
    assert body["speedbrakes"] == 1
    assert body["reverse"] == 1
    assert body["lights"]["strobe"] is True
    packet = {"v": 1, "op": "spawn", "seq": 1, "session": SESSION, **body}
    assert list(validator.iter_errors(packet)) == []

    descent = Pilot(plan, perf, phase=PilotPhase.DESCENT)
    air = descent.protocol_fields(spawn=False)
    assert air["gear"] == 0
    assert "spoilers" in air and "speedbrakes" in air and "reverse" in air
    update = {"v": 1, "op": "update", "seq": 2, "session": SESSION, **air}
    for key in ("icao_type", "callsign", "airline", "mode_s"):
        update.pop(key, None)
    assert list(validator.iter_errors(update)) == []
