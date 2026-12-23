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
    SPEEDBRAKE_DESCENT_FPM,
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


def test_ground_phases_hold_and_go_around_keep_matching_surfaces():
    parked = presentation(PilotPhase.PARKED, _ground())
    arrived = presentation(PilotPhase.ARRIVED, _ground())
    for surf in (parked, arrived):
        assert surf.gear == 1 and surf.flaps == 0
        assert surf.spoilers == 0 and surf.reverse == 0
        assert surf.lights.beacon and surf.lights.nav
        assert surf.lights.taxi is False and surf.lights.strobe is False
        assert surf.lights.landing is False

    push = presentation(PilotPhase.PUSHBACK, _ground(3))
    taxi_in = presentation(PilotPhase.TAXI_IN, _ground(15))
    for surf in (push, taxi_in):
        assert surf.gear == 1
        assert surf.lights.taxi and surf.lights.beacon and surf.lights.nav
        assert surf.lights.strobe is False and surf.lights.landing is False

    plan = uuee_local_plan()
    perf = load_performance().get(plan.icao_type)
    taxi = Pilot(plan, perf, phase=PilotPhase.TAXI_OUT, auto_clear=False)
    taxi.step(2)
    held_lights = taxi.surfaces.lights
    taxi.set_ground_hold(True)
    taxi.step(3)
    assert taxi.phase is PilotPhase.TAXI_OUT
    assert taxi.surfaces.gear == 1
    assert taxi.surfaces.lights == held_lights
    assert taxi.surfaces.lights.taxi and taxi.surfaces.lights.strobe is False

    lineup = Pilot(plan, perf, phase=PilotPhase.LINEUP, auto_clear=False)
    lineup.set_ground_hold(True)
    lineup.step(2)
    assert lineup.phase is PilotPhase.LINEUP
    assert lineup.surfaces.gear == 1
    assert lineup.surfaces.lights.strobe and lineup.surfaces.lights.landing
    assert lineup.surfaces.lights.taxi is False

    approach = Pilot(plan, perf, phase=PilotPhase.APPROACH)
    assert approach.surfaces.gear == 1 and approach.surfaces.flaps == FLAPS_LANDING
    assert approach.go_around() is True
    gone = approach.surfaces
    assert approach.phase is PilotPhase.CLIMB
    assert gone.gear == 0
    assert gone.spoilers == 0 and gone.reverse == 0
    assert gone.lights.strobe and gone.lights.landing
    approach.step(1)
    assert approach.surfaces.gear == 0
    assert approach.state.on_ground is False


def test_light_and_surface_thresholds_are_strict():
    below = presentation(PilotPhase.CRUISE, _air(alt_ft=LANDING_LIGHTS_FT - 0.1, vs_fpm=0))
    at = presentation(PilotPhase.CRUISE, _air(alt_ft=LANDING_LIGHTS_FT, vs_fpm=0))
    above = presentation(PilotPhase.CRUISE, _air(alt_ft=LANDING_LIGHTS_FT + 0.1, vs_fpm=0))
    assert below.lights.landing is True
    assert at.lights.landing is False and above.lights.landing is False
    assert at.lights.strobe and above.lights.strobe

    gentle = presentation(PilotPhase.DESCENT, _air(alt_ft=7000, vs_fpm=SPEEDBRAKE_DESCENT_FPM + 0.1))
    steep = presentation(PilotPhase.DESCENT, _air(alt_ft=7000, vs_fpm=SPEEDBRAKE_DESCENT_FPM))
    assert gentle.speedbrakes == 0
    assert steep.speedbrakes == pytest.approx(SPEEDBRAKE_DESCENT)
    assert steep.spoilers == 0 and steep.gear == 0

    at_taxi = presentation(PilotPhase.LANDING, _ground(REVERSE_UNTIL_KT))
    above_taxi = presentation(PilotPhase.LANDING, _ground(REVERSE_UNTIL_KT + 0.1))
    below_taxi = presentation(PilotPhase.LANDING, _ground(REVERSE_UNTIL_KT - 0.1))
    assert at_taxi.reverse == 0 and above_taxi.reverse == 1
    assert below_taxi.reverse == 0
    assert below_taxi.lights.taxi and below_taxi.lights.strobe is False
    assert at_taxi.spoilers == 1 and above_taxi.spoilers == 1

    airborne_landing = presentation(
        PilotPhase.LANDING, _air(alt_ft=ELEV_FT + 10, ias_kt=130, vs_fpm=-200),
    )
    assert airborne_landing.gear == 1
    assert airborne_landing.flaps == pytest.approx(FLAPS_LANDING)
    assert airborne_landing.spoilers == 0 and airborne_landing.reverse == 0
    assert airborne_landing.lights.strobe and airborne_landing.lights.landing


def test_protocol_frames_of_every_phase_stay_in_schema_range():
    plan = uuee_local_plan()
    perf = load_performance().get(plan.icao_type)
    validator = Draft202012Validator(load_schema())
    for phase in PilotPhase:
        pilot = Pilot(plan, perf, phase=phase)
        for spawn in (True, False):
            body = pilot.protocol_fields(spawn=spawn)
            for key in ("gear", "flaps", "spoilers", "speedbrakes", "slats", "reverse"):
                assert 0.0 <= body[key] <= 1.0
            packet = {"v": 1, "op": "spawn" if spawn else "update", "seq": 1, "session": SESSION, **body}
            if not spawn:
                for key in ("icao_type", "callsign", "airline", "mode_s"):
                    packet.pop(key, None)
            assert list(validator.iter_errors(packet)) == []


def test_schema_rejects_out_of_range_ratios_and_accepts_omitted_surfaces():
    validator = Draft202012Validator(load_schema())
    update = {
        "v": 1, "op": "update", "seq": 5, "session": SESSION, "id": "sbi213",
        "lat": 55.99, "lon": 37.45, "alt_ft": 4000, "heading": 265,
    }
    assert list(validator.iter_errors(update)) == []
    for extra in ({"gear": 1.5}, {"gear": -0.1}, {"flaps": 2}, {"spoilers": 1.01}, {"reverse": True}):
        assert list(validator.iter_errors({**update, **extra}))
    spawn = {
        "v": 1, "op": "spawn", "seq": 2, "session": SESSION, "id": "sbi213",
        "icao_type": "B738", "callsign": "SBI213",
        "lat": 55.97, "lon": 37.41, "alt_ft": 630, "heading": 263,
    }
    assert list(validator.iter_errors(spawn)) == []
    assert list(validator.iter_errors({**spawn, "gear": 1.5}))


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
