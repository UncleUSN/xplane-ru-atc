"""Кинематика AI-борта: шаг, справочник типов, ветер, разбег и посадка.

Сеть и X-Plane не нужны. Часы — только счётчик шагов, кроме бюджета CPU.
"""
import json
import math
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from ru_atc.airspace import angle_diff, bearing_deg, destination, haversine_km
from ru_atc.model import MS_TO_KT, SimState
from ru_atc.traffic.kinematics import (
    GLIDESLOPE_DEG,
    SPEED_LIMIT_KT,
    STANDARD_RATE_DPS,
    AircraftKinematics,
    KinematicCommand,
    KinematicState,
    SpeedKind,
    SpeedSegment,
    Wind,
    air_turn_rate_dps,
    approach_altitude_ft,
    bank_from_rate_deg,
    climb_fpm_available,
    command_with_speed,
    glideslope_vs_fpm,
    ground_from_air,
    heading_for_track,
    headwind_kt,
    ias_from_tas,
    load_performance,
    scheduled_speed,
    tas_from_ias,
)
from ru_atc.traffic.performance import read_performance
from ru_atc.weather import KT_TO_MS, Weather

ROOT = Path(__file__).resolve().parents[1]
DT = 0.05
REQUIRED = ("A320", "B738", "A321", "SU95", "B77W", "E190")


def _catalog():
    return load_performance()


def _ship(icao, *, alt_ft=2000.0, ias_kt=200.0, heading=0.0, ground_ft=0.0, wind=None):
    perf = _catalog().get(icao)
    state = KinematicState.flying(
        55.0, 37.0, heading_deg=heading, alt_ft=alt_ft, ias_kt=ias_kt, ground_ft=ground_ft,
    )
    return AircraftKinematics(perf, state, wind or Wind.calm())


def _rollout(icao, wind=None):
    """Разбег до отрыва. Возвращает борт, дистанцию и время."""
    perf = _catalog().get(icao)
    state = KinematicState.parked(55.0, 37.0, 0.0, 0.0)
    craft = AircraftKinematics(perf, state, wind or Wind.calm())
    origin = (state.lat, state.lon)
    cmd = KinematicCommand(
        ias_kt=perf.v2_kt, alt_ft=3000.0, heading_deg=0.0, airborne=True,
    )
    elapsed = 0.0
    limit = 120.0
    while craft.state.on_ground and elapsed < limit:
        craft.step(DT, cmd)
        elapsed += DT
    dist_m = haversine_km(origin[0], origin[1], craft.state.lat, craft.state.lon) * 1000.0
    return craft, dist_m, elapsed


def _meters(a_lat, a_lon, b_lat, b_lon) -> float:
    return haversine_km(a_lat, a_lon, b_lat, b_lon) * 1000.0


def test_catalog_covers_central_russia_types():
    catalog = _catalog()
    codes = set(catalog.icaos())
    for code in REQUIRED:
        assert code in codes
    assert catalog.get("a320").icao == "A320"
    assert catalog.get("A320").vr_kt == pytest.approx(catalog.get("A320").v2_kt - 5.0)
    su95 = catalog.get("SU95")
    assert su95.ceiling_ft == 40000
    assert su95.max_ias_kt == 308
    assert catalog.get("B77W").taxi_kt < catalog.get("A320").taxi_kt
    assert catalog.get("AT76").v2_kt == catalog.get("AT72").v2_kt
    assert catalog.get("AT76").name != catalog.get("AT72").name
    assert catalog.get("A20N").takeoff_distance_m < catalog.get("A320").takeoff_distance_m
    fallback = catalog.get("ZZZ")
    assert fallback.fallback is True
    assert fallback.icao == "ZZZ"
    assert fallback.v2_kt == catalog.get("A320").v2_kt
    for code in codes:
        perf = catalog.get(code)
        assert perf.vr_kt <= perf.v2_kt
        assert perf.ground_accel_kt_s() > 1.0
        assert perf.brake_kt_s() > 1.0
        assert perf.taxi_slow_kt <= perf.taxi_kt


def test_bad_performance_file_is_russian(tmp_path):
    missing = tmp_path / "нет.yaml"
    with pytest.raises(ValueError, match="не читаются"):
        read_performance(missing)
    text = (ROOT / "data" / "traffic" / "performance.yaml").read_text(encoding="utf-8")
    broken = text.replace("v2_kt: 145", "v2_kt: нет", 1)
    path = tmp_path / "bad.yaml"
    path.write_text(broken, encoding="utf-8")
    with pytest.raises(ValueError, match="нужно число"):
        read_performance(path)


def test_wind_triangle_and_web_api_units():
    assert MS_TO_KT * KT_TO_MS == pytest.approx(1.0, abs=1e-5)
    assert headwind_kt(Wind(360, 20), 0) == pytest.approx(20.0, abs=0.01)
    assert headwind_kt(Wind(0, 20), 180) == pytest.approx(-20.0, abs=0.01)
    gs, track = ground_from_air(0.0, 200.0, Wind(360, 20))
    assert gs == pytest.approx(180.0, abs=0.05)
    assert track == pytest.approx(0.0, abs=0.05)
    gs, track = ground_from_air(0.0, 200.0, Wind(90, 20))
    assert track == pytest.approx(360.0 - math.degrees(math.atan2(20, 200)), abs=0.05)
    assert gs == pytest.approx(math.hypot(200, 20), abs=0.05)
    heading = heading_for_track(0.0, 200.0, Wind(90, 30))
    assert heading == pytest.approx(math.degrees(math.asin(30 / 200)), abs=0.05)
    gs, track = ground_from_air(heading, 200.0, Wind(90, 30))
    assert track == pytest.approx(0.0, abs=0.05)
    assert tas_from_ias(200, 0) == pytest.approx(200.0, abs=0.5)
    assert ias_from_tas(450, 35000) == pytest.approx(250, abs=25)

    sim = SimState(wind_dir=240, wind_kt=12)
    assert Wind.from_sim(sim).speed_kt == 12
    assert Wind.from_sim(sim).direction_deg == 240
    metar = Weather(wind_dir=240, wind_ms=5)
    assert Wind.from_weather(metar).speed_kt == pytest.approx(5 * MS_TO_KT)
    assert Wind.from_weather(Weather(wind_ms=8)).speed_kt == 0.0
    assert Wind.from_weather(Weather(wind_dir=180, wind_gust_ms=20)).speed_kt == 0.0


def test_schedule_respects_250_below_ten_thousand():
    a320 = _catalog().get("A320")
    heavy = _catalog().get("B77W")
    atr = _catalog().get("AT72")
    low = scheduled_speed(a320, SpeedSegment.CLIMB, 2000)
    assert low.kind is SpeedKind.IAS
    assert low.knots == pytest.approx(a320.initial_climb_ias_kt)
    mid = scheduled_speed(a320, SpeedSegment.CLIMB, 8000)
    assert mid.knots == pytest.approx(SPEED_LIMIT_KT)
    assert scheduled_speed(heavy, SpeedSegment.CLIMB, 8000).knots == pytest.approx(SPEED_LIMIT_KT)
    high = scheduled_speed(a320, SpeedSegment.CLIMB, 18000)
    assert high.knots == pytest.approx(a320.climb_ias_kt)
    bled = scheduled_speed(a320, SpeedSegment.CLIMB, 36000)
    assert bled.knots < a320.climb_ias_kt - 20
    cruise = scheduled_speed(a320, SpeedSegment.CRUISE, 35000)
    assert 210 < cruise.knots < 280
    assert scheduled_speed(a320, "approach", 3000).knots == pytest.approx(a320.vref_kt)
    taxi = scheduled_speed(a320, SpeedSegment.TAXI, 0)
    assert taxi.kind is SpeedKind.GS and taxi.knots == pytest.approx(20)
    assert scheduled_speed(heavy, SpeedSegment.TAXI, 0).knots == pytest.approx(15)
    assert scheduled_speed(atr, SpeedSegment.CLIMB, 8000).knots == pytest.approx(atr.climb_ias_kt)
    assert scheduled_speed(a320, SpeedSegment.DESCENT, 4000).knots <= SPEED_LIMIT_KT
    assert scheduled_speed(a320, SpeedSegment.PUSHBACK, 0).knots == pytest.approx(a320.pushback_kt)


def test_takeoff_distance_matches_published_figures():
    for code in _catalog().icaos():
        craft, dist_m, elapsed = _rollout(code)
        perf = craft.performance
        assert craft.state.on_ground is False, code
        assert craft.state.ias_kt == pytest.approx(perf.v2_kt, abs=2.0)
        assert craft.state.pitch_deg > 1.0
        assert craft.state.alt_ft > 0.0
        assert dist_m == pytest.approx(perf.takeoff_distance_m, rel=0.04), (code, dist_m, elapsed)
        assert 20.0 < elapsed < 100.0
        assert angle_diff(craft.state.heading_deg, 0.0) < 0.2


def test_headwind_shortens_roll_and_tailwind_lengthens_it():
    _, calm, _ = _rollout("A320")
    _, into, _ = _rollout("A320", Wind(360, 20))
    _, tail, _ = _rollout("A320", Wind(180, 10))
    assert into < calm * 0.85
    assert into > calm * 0.6
    assert tail > calm * 1.05


def test_taxi_stays_on_the_ground_and_turns_inside_a_radius():
    perf = _catalog().get("A320")
    state = KinematicState.parked(55.0, 37.0, 0.0, 628.0)
    craft = AircraftKinematics(perf, state, Wind(90, 25))
    origin = (state.lat, state.lon)
    hold = KinematicCommand(gs_kt=0.0, alt_ft=5000.0, airborne=False, heading_deg=0.0)
    for _ in range(int(20 / DT)):
        craft.step(DT, hold)
    assert craft.state.on_ground is True
    assert craft.state.gs_kt == pytest.approx(0.0, abs=0.05)
    assert craft.state.ias_kt == pytest.approx(0.0, abs=0.5)  # боковой, не встречный
    assert _meters(origin[0], origin[1], craft.state.lat, craft.state.lon) < 1.0

    craft.wind = Wind.calm()
    taxi = KinematicCommand(gs_kt=perf.taxi_kt, heading_deg=0.0, airborne=False)
    for _ in range(int(15 / DT)):
        craft.step(DT, taxi)
    assert craft.state.on_ground is True
    assert craft.state.alt_ft == pytest.approx(628.0)
    assert craft.state.gs_kt == pytest.approx(perf.taxi_kt, abs=0.4)
    assert abs(craft.state.pitch_deg) < 0.5
    assert abs(craft.state.roll_deg) < 0.5

    turn = KinematicCommand(gs_kt=10.0, heading_deg=90.0, airborne=False)
    saw_nose = False
    for _ in range(int(12 / DT)):
        craft.step(DT, turn)
        if craft.state.nose_wheel_deg > 15.0:
            saw_nose = True
        assert abs(craft.state.roll_deg) < 1.0
    assert saw_nose
    assert angle_diff(craft.state.heading_deg, 90.0) < 1.0


def test_standard_rate_turn_and_bank_from_that_rate():
    craft = _ship("A320", alt_ft=2000, ias_kt=160)
    cmd = KinematicCommand(heading_deg=90.0, ias_kt=160.0)
    craft.step(5.0, cmd)
    tas = tas_from_ias(160.0, craft.state.alt_ft)
    expect = bank_from_rate_deg(STANDARD_RATE_DPS, tas)
    assert 15.0 < expect < 27.0
    assert craft.state.roll_deg == pytest.approx(expect, abs=0.4)
    assert craft.state.heading_deg == pytest.approx(5.0 * STANDARD_RATE_DPS, abs=0.3)
    craft.step(25.0, cmd)
    assert craft.state.heading_deg == pytest.approx(90.0, abs=0.3)
    # Курс уже пойман на последнем куске, крен выравнивается следом.
    craft.step(2.0, cmd)
    assert craft.state.heading_deg == pytest.approx(90.0, abs=0.3)
    assert abs(craft.state.roll_deg) < 1.0

    left = _ship("B738", alt_ft=2000, ias_kt=160, heading=10)
    left.step(5.0, KinematicCommand(heading_deg=280.0, ias_kt=160.0))
    assert left.state.roll_deg < -15.0
    assert air_turn_rate_dps(160, low=True) == pytest.approx(STANDARD_RATE_DPS)


def test_fast_turn_is_limited_by_bank():
    craft = _ship("A320", alt_ft=20000, ias_kt=290)
    rate = air_turn_rate_dps(tas_from_ias(290, 20000), low=False)
    assert rate < STANDARD_RATE_DPS - 0.5
    before = craft.state.heading_deg
    craft.step(10.0, KinematicCommand(heading_deg=90.0, ias_kt=290.0, alt_ft=20000.0))
    turned = (craft.state.heading_deg - before) % 360.0
    assert turned == pytest.approx(rate * 10.0, abs=1.5)
    assert craft.state.roll_deg == pytest.approx(30.0, abs=1.2)


def test_climb_levels_off_and_does_not_cross_the_ceiling():
    craft, _, _ = _rollout("A320")
    alt0 = craft.state.alt_ft
    elapsed = 0.0
    while craft.state.alt_ft < 9900 and elapsed < 800:
        speed = scheduled_speed(craft.performance, SpeedSegment.CLIMB, craft.state.alt_ft)
        craft.step(0.1, command_with_speed(speed, alt_ft=10000.0, heading_deg=0.0, airborne=True))
        elapsed += 0.1
        assert craft.state.alt_ft < craft.performance.ceiling_ft
    roc = (craft.state.alt_ft - alt0) / (elapsed / 60.0)
    assert 1000 < roc < 2800
    assert craft.state.pitch_deg > 1.0
    for _ in range(300):
        speed = scheduled_speed(craft.performance, SpeedSegment.CLIMB, craft.state.alt_ft)
        craft.step(0.1, command_with_speed(speed, alt_ft=10000.0, heading_deg=0.0, airborne=True))
    assert craft.state.alt_ft == pytest.approx(10000.0, abs=80)
    assert abs(craft.state.vs_fpm) < 400

    perf = _catalog().get("A320")
    high = AircraftKinematics(
        perf,
        KinematicState.flying(55.0, 37.0, heading_deg=90, alt_ft=perf.ceiling_ft + 400, ias_kt=250),
    )
    high.step(150.0, KinematicCommand(ias_kt=250, alt_ft=perf.ceiling_ft + 5000, heading_deg=90))
    assert high.state.alt_ft <= perf.ceiling_ft + 40


def test_glideslope_landing_and_rollout():
    for code in ("A320", "B738", "SU95", "E190", "B77W", "AT72"):
        perf = _catalog().get(code)
        thr = (56.0, 38.0)
        distance_m = 8000.0
        lat, lon = destination(thr[0], thr[1], 180.0, distance_m / 1000.0)
        alt = approach_altitude_ft(distance_m, 0.0, GLIDESLOPE_DEG)
        state = KinematicState.flying(lat, lon, heading_deg=0.0, alt_ft=alt, ias_kt=perf.vref_kt)
        craft = AircraftKinematics(perf, state, Wind.calm())
        last_vs = 0.0
        elapsed = 0.0
        while craft.state.on_ground is False and elapsed < 160:
            vs = glideslope_vs_fpm(max(craft.state.gs_kt, perf.vref_kt * 0.9))
            craft.step(DT, KinematicCommand(
                ias_kt=perf.vref_kt, vs_fpm=vs, lat=thr[0], lon=thr[1], airborne=True,
            ))
            if not craft.state.on_ground:
                last_vs = craft.state.vs_fpm
            elapsed += DT
        assert craft.state.on_ground is True, code
        assert craft.state.ias_kt == pytest.approx(perf.vref_kt, abs=8.0)
        assert -450 < last_vs < -40
        along = _along(thr, (craft.state.lat, craft.state.lon), 0.0)
        assert -250 < along < 1100, (code, along, elapsed)
        touch = (craft.state.lat, craft.state.lon)
        stop = KinematicCommand(gs_kt=0.0, airborne=False, heading_deg=0.0)
        for _ in range(int(90 / DT)):
            craft.step(DT, stop)
            if craft.state.gs_kt < 1.0:
                break
        roll = _meters(touch[0], touch[1], craft.state.lat, craft.state.lon)
        assert craft.state.gs_kt < 2.0
        assert perf.landing_distance_m * 0.7 < roll < perf.landing_distance_m * 1.35, (code, roll)


def test_go_around_climbs_away():
    craft = _ship("A321", alt_ft=200, ias_kt=150, ground_ft=0)
    craft.state.vs_fpm = -700
    craft.step(25.0, KinematicCommand(ias_kt=160, alt_ft=3000, heading_deg=0, airborne=True))
    assert craft.state.on_ground is False
    assert craft.state.alt_ft > 400
    assert craft.state.vs_fpm > 200


def test_crosswind_holds_track_toward_a_point():
    wind = Wind(90, 30)
    craft = _ship("SU95", alt_ft=3000, ias_kt=200, wind=wind)
    point = destination(55.0, 37.0, 0.0, 40.0)
    cmd = KinematicCommand(ias_kt=200, alt_ft=3000, lat=point[0], lon=point[1], airborne=True)
    craft.step(12.0, cmd)
    assert 5.0 < craft.state.heading_deg < 14.0
    mark = (craft.state.lat, craft.state.lon)
    craft.step(15.0, cmd)
    track = bearing_deg(mark[0], mark[1], craft.state.lat, craft.state.lon)
    assert angle_diff(track, 0.0) < 2.0
    gs, _ = ground_from_air(craft.state.heading_deg, tas_from_ias(200, 3000), wind)
    assert craft.state.gs_kt == pytest.approx(gs, abs=1.0)


def test_headwind_cuts_groundspeed_in_the_air():
    craft = _ship("E190", alt_ft=4000.0, ias_kt=180, wind=Wind(360, 25))
    craft.step(2.0, KinematicCommand(ias_kt=180, alt_ft=4000, heading_deg=0))
    tas = tas_from_ias(180, craft.state.alt_ft)
    assert craft.state.gs_kt == pytest.approx(tas - 25, abs=1.5)
    assert angle_diff(craft.state.track_deg, 0.0) < 1.0


def test_pose_fits_protocol_ranges_and_steps_match():
    craft = _ship("B738", alt_ft=5000, ias_kt=220, heading=350)
    craft.step(1.0, KinematicCommand(heading_deg=20, ias_kt=220, alt_ft=5000))
    pose = craft.state.pose_fields()
    for key in ("lat", "lon", "alt_ft", "heading", "on_ground"):
        assert key in pose
    assert -90 <= pose["lat"] <= 90
    assert -180 <= pose["lon"] <= 180
    assert 0 <= pose["heading"] <= 360
    assert -90 <= pose["pitch"] <= 90
    assert -180 <= pose["roll"] <= 180
    assert 0 <= pose["gs_kt"] <= 2500
    assert -30000 <= pose["vs_fpm"] <= 30000
    assert pose["on_ground"] is False
    other = _ship("B738", alt_ft=5000, ias_kt=220, heading=350)
    other.step(1.0, KinematicCommand(heading_deg=20, ias_kt=220, alt_ft=5000))
    assert other.state.lat == craft.state.lat
    assert other.state.heading_deg == craft.state.heading_deg
    assert other.state.roll_deg == craft.state.roll_deg
    parked = KinematicState.parked(1, 2, 400, 100)
    assert parked.heading_deg == pytest.approx(40.0)
    assert parked.pose_fields()["gs_kt"] == 0.0


def test_hold_command_does_not_drift_speed_or_heading():
    craft = _ship("A319", alt_ft=8000, ias_kt=210, heading=275)
    craft.step(20.0, KinematicCommand())
    assert craft.state.ias_kt == pytest.approx(210, abs=0.5)
    assert angle_diff(craft.state.heading_deg, 275) < 0.2
    assert craft.state.alt_ft == pytest.approx(8000, abs=30)
    before = (craft.state.lat, craft.state.lon)
    craft.step(0.0, KinematicCommand(heading_deg=10))
    assert (craft.state.lat, craft.state.lon) == before
    with pytest.raises(ValueError, match="dt"):
        craft.step(float("nan"), KinematicCommand())
    with pytest.raises(ValueError, match="180"):
        craft.step(181.0, KinematicCommand())


def test_bank_and_turn_rate_follow_the_coordinated_formula():
    """tan φ = ω V / g. Выше предела крена темп меньше стандартных 3°/с."""
    phi = bank_from_rate_deg(STANDARD_RATE_DPS, 160)
    omega = math.radians(STANDARD_RATE_DPS)
    speed = 160.0 / MS_TO_KT
    assert phi == pytest.approx(math.degrees(math.atan(omega * speed / 9.80665)), abs=0.02)
    assert 15 < phi < 25
    assert air_turn_rate_dps(160, low=True) == pytest.approx(STANDARD_RATE_DPS)
    capped = air_turn_rate_dps(450, low=False)
    assert capped < STANDARD_RATE_DPS - 1
    assert bank_from_rate_deg(capped, 450) == pytest.approx(30.0, abs=0.05)
    assert bank_from_rate_deg(air_turn_rate_dps(220, low=True), 220) == pytest.approx(25.0, abs=0.05)
    assert bank_from_rate_deg(-STANDARD_RATE_DPS, 180) < 0


def test_climb_tapers_toward_the_ceiling():
    a320 = _catalog().get("A320")
    sea = climb_fpm_available(a320, 0)
    fl150 = climb_fpm_available(a320, 15000)
    fl300 = climb_fpm_available(a320, 30000)
    assert sea == pytest.approx(a320.climb_fpm)
    assert fl300 < fl150 < sea
    # Колонка APD «Climb to FL150» — 2000 фут/мин. Одна степень спада держится рядом.
    assert 1600 < fl150 < 2300
    assert climb_fpm_available(a320, a320.ceiling_ft) == 0
    assert climb_fpm_available(a320, a320.ceiling_ft + 100) == 0
    for code in ("B738", "B77W", "E190", "AT72"):
        perf = _catalog().get(code)
        assert climb_fpm_available(perf, 0) == pytest.approx(perf.climb_fpm)
        assert climb_fpm_available(perf, perf.ceiling_ft * 0.7) < perf.climb_fpm
        assert climb_fpm_available(perf, perf.ceiling_ft) == 0


def test_every_type_stays_within_250_below_fl100():
    for code in _catalog().icaos():
        perf = _catalog().get(code)
        for alt in (1500, 8000, 9999):
            for seg in (SpeedSegment.CLIMB, SpeedSegment.DESCENT, SpeedSegment.CRUISE):
                speed = scheduled_speed(perf, seg, alt)
                assert speed.kind is SpeedKind.IAS
                assert speed.knots <= SPEED_LIMIT_KT + 1e-6, (code, seg, alt, speed.knots)
    a320 = _catalog().get("A320")
    assert scheduled_speed(a320, SpeedSegment.CLIMB, 10000).knots == pytest.approx(a320.climb_ias_kt)
    # Ниже FL100 DESCENT ещё режется терминальной скоростью, не только 250.
    a333 = _catalog().get("A333")
    assert scheduled_speed(a333, SpeedSegment.DESCENT, 8000).knots == pytest.approx(a333.terminal_ias_kt)
    assert scheduled_speed(a333, SpeedSegment.DESCENT, 18000).knots > SPEED_LIMIT_KT


def test_ground_turn_stays_outside_the_published_radius():
    for code, gs in (("A320", 10.0), ("B77W", 12.0), ("AT72", 8.0), ("E190", 10.0)):
        perf = _catalog().get(code)
        state = KinematicState.parked(55.0, 37.0, 0.0, 600.0)
        state.gs_kt = gs
        craft = AircraftKinematics(perf, state)
        cmd = KinematicCommand(gs_kt=gs, heading_deg=180.0, airborne=False)
        origin = None
        for _ in range(int(40 / DT)):
            before = craft.state.heading_deg
            craft.step(DT, cmd)
            if origin is None and abs(angle_diff(craft.state.heading_deg, before)) > 0.15:
                origin = (craft.state.lat, craft.state.lon, craft.state.heading_deg)
            elif origin is not None and abs(angle_diff(craft.state.heading_deg, origin[2])) >= 12:
                dist = _meters(origin[0], origin[1], craft.state.lat, craft.state.lon)
                half = math.radians(abs(angle_diff(craft.state.heading_deg, origin[2]))) / 2.0
                radius = (dist / 2.0) / math.sin(half)
                assert radius >= perf.min_turn_radius_m * 0.98, (code, radius, perf.min_turn_radius_m)
                break
        else:
            raise AssertionError(code)
        assert abs(craft.state.roll_deg) < 1.0
        assert craft.state.on_ground is True


def test_flying_accepts_an_arbitrary_airborne_state():
    wind = Wind(90, 30)
    state = KinematicState.flying(
        55.4, 37.9, heading_deg=-20, alt_ft=35000, ias_kt=247,
        vs_fpm=-1200, ground_ft=628, wind=wind,
    )
    assert state.on_ground is False
    assert state.heading_deg == pytest.approx(340.0)
    assert state.alt_ft == 35000
    assert state.ias_kt == 247
    assert state.vs_fpm == -1200
    tas = tas_from_ias(247, 35000)
    gs, track = ground_from_air(340.0, tas, wind)
    assert state.gs_kt == pytest.approx(gs)
    assert state.track_deg == pytest.approx(track)
    other = Wind(270, 40)
    craft = AircraftKinematics(_catalog().get("A320"), state, other)
    gs2, track2 = ground_from_air(340.0, tas, other)
    assert craft.state.gs_kt == pytest.approx(gs2)
    assert craft.state.track_deg == pytest.approx(track2)
    assert craft.state.vs_fpm == -1200

    low = KinematicState.flying(55, 37, heading_deg=0, alt_ft=629, ias_kt=160, ground_ft=628, vs_fpm=0)
    hold = AircraftKinematics(_catalog().get("A320"), low)
    hold.step(2.0, KinematicCommand(ias_kt=160, alt_ft=629, heading_deg=0))
    assert hold.state.on_ground is False
    assert hold.state.alt_ft == pytest.approx(629, abs=5)

    with pytest.raises(ValueError, match="выше земли"):
        KinematicState.flying(55, 37, heading_deg=0, alt_ft=628, ias_kt=200, ground_ft=628)
    with pytest.raises(ValueError, match="конечн"):
        KinematicState.flying(55, 37, heading_deg=0, alt_ft=float("nan"), ias_kt=200)
    with pytest.raises(ValueError, match="отрицательн"):
        KinematicState.flying(55, 37, heading_deg=0, alt_ft=5000, ias_kt=-10)


def test_airborne_spawn_levels_off_and_stays_stable():
    """Крейсер, набор и снижение с произвольной вертикалью сходятся и не расходятся."""
    cases = (
        ("A320", 35000, 0.0, 270.0),
        ("B77W", 39000, 1600.0, 90.0),
        ("SU95", 28000, -1800.0, 15.0),
        ("AT72", 16000, -900.0, 200.0),
    )
    for code, alt, vs0, hdg in cases:
        perf = _catalog().get(code)
        ias = min(scheduled_speed(perf, SpeedSegment.CRUISE, alt).knots, perf.max_ias_kt)
        state = KinematicState.flying(
            56.1, 38.2, heading_deg=hdg, alt_ft=alt, ias_kt=ias, vs_fpm=vs0, ground_ft=500,
        )
        craft = AircraftKinematics(perf, state, Wind(240, 25))
        cmd = KinematicCommand(ias_kt=ias, alt_ft=alt, heading_deg=hdg)
        peak = trough = alt
        for _ in range(int(120 / DT)):
            craft.step(DT, cmd)
            peak = max(peak, craft.state.alt_ft)
            trough = min(trough, craft.state.alt_ft)
            assert craft.state.on_ground is False, code
            assert math.isfinite(craft.state.lat) and math.isfinite(craft.state.alt_ft)
        assert craft.state.alt_ft == pytest.approx(alt, abs=80), code
        assert abs(craft.state.vs_fpm) < 80, code
        assert craft.state.ias_kt == pytest.approx(ias, abs=1.5), code
        assert angle_diff(craft.state.heading_deg, hdg) < 0.5, code
        assert alt - 400 < trough <= peak < alt + 400, (code, trough, peak)
        assert abs(craft.state.roll_deg) < 1.0
        assert -8.0 <= craft.state.pitch_deg <= 18.0


def test_airborne_spawn_on_star_levels_at_the_flight_level():
    perf = _catalog().get("A321")
    target = 9000.0
    state = KinematicState.flying(
        55.8, 37.6, heading_deg=40, alt_ft=18000, ias_kt=250, vs_fpm=-1500, ground_ft=400,
    )
    craft = AircraftKinematics(perf, state, Wind(180, 20))
    lowest = 18000.0
    for _ in range(int(520 / 0.1)):
        speed = scheduled_speed(perf, SpeedSegment.DESCENT, craft.state.alt_ft)
        craft.step(0.1, command_with_speed(speed, alt_ft=target, heading_deg=110, airborne=True))
        lowest = min(lowest, craft.state.alt_ft)
        assert craft.state.on_ground is False
        assert abs(craft.state.roll_deg) <= 30.5
    want = scheduled_speed(perf, SpeedSegment.DESCENT, target).knots
    assert craft.state.alt_ft == pytest.approx(target, abs=80)
    assert lowest > target - 100
    assert abs(craft.state.vs_fpm) < 80
    assert craft.state.ias_kt == pytest.approx(want, abs=2)
    assert want <= SPEED_LIMIT_KT
    assert angle_diff(craft.state.heading_deg, 110) < 1.0


def test_airborne_spawn_on_glideslope_lands_in_the_flare():
    perf = _catalog().get("B738")
    ground = 628.0
    thr = (56.2, 38.4)
    distance_m = 12000.0
    lat, lon = destination(thr[0], thr[1], 180.0, distance_m / 1000.0)
    alt = approach_altitude_ft(distance_m, ground)
    wind = Wind(90, 15)
    vs = glideslope_vs_fpm(tas_from_ias(perf.vref_kt, alt))
    state = KinematicState.flying(
        lat, lon, heading_deg=0.0, alt_ft=alt, ias_kt=perf.vref_kt,
        vs_fpm=vs, ground_ft=ground, wind=wind,
    )
    craft = AircraftKinematics(perf, state, wind)
    assert craft.state.on_ground is False
    assert craft.state.vs_fpm == pytest.approx(vs)
    last_vs = vs
    elapsed = 0.0
    while craft.state.on_ground is False and elapsed < 220:
        cmd_vs = glideslope_vs_fpm(max(craft.state.gs_kt, perf.vref_kt * 0.9))
        craft.step(DT, KinematicCommand(
            ias_kt=perf.vref_kt, vs_fpm=cmd_vs, lat=thr[0], lon=thr[1], airborne=True,
        ))
        if not craft.state.on_ground:
            last_vs = craft.state.vs_fpm
        elapsed += DT
    assert craft.state.on_ground is True
    assert -450 < last_vs < -40
    along = _along(thr, (craft.state.lat, craft.state.lon), 0.0)
    assert -250 < along < 1200, along
    assert craft.state.ias_kt == pytest.approx(perf.vref_kt, abs=8)


def test_absurd_speed_does_not_teleport():
    state = KinematicState.flying(55, 37, heading_deg=0, alt_ft=10000, ias_kt=220, vs_fpm=25000)
    assert state.pose_fields()["vs_fpm"] == 25000
    state.vs_fpm = 1e9
    state.gs_kt = 9000
    pose = state.pose_fields()
    assert pose["vs_fpm"] == 30000
    assert pose["gs_kt"] == 2500
    craft = AircraftKinematics(_catalog().get("A320"), state)
    craft.state.vs_fpm = 1e9
    craft.state.ias_kt = 1e9
    lat = craft.state.lat
    craft.step(0.1, KinematicCommand(ias_kt=220, alt_ft=10000, heading_deg=0))
    assert craft.state.alt_ft < 11000
    assert abs(craft.state.vs_fpm) <= 30000
    assert craft.state.ias_kt <= craft.performance.max_ias_kt
    assert abs(craft.state.lat - lat) < 0.05
    assert -90 <= craft.state.lat <= 90


def test_non_finite_command_does_not_poison_the_state():
    craft = _ship("A319", alt_ft=6000, ias_kt=210, heading=40)
    before = (craft.state.lat, craft.state.alt_ft, craft.state.heading_deg, craft.state.ias_kt, craft.state.vs_fpm)
    with pytest.raises(ValueError, match="конечн"):
        craft.step(0.1, KinematicCommand(heading_deg=float("nan")))
    with pytest.raises(ValueError, match="конечн"):
        craft.step(0.1, KinematicCommand(ias_kt=float("inf"), alt_ft=6000))
    with pytest.raises(ValueError, match="широта"):
        craft.step(0.1, KinematicCommand(lat=120, lon=37))
    assert (craft.state.lat, craft.state.alt_ft, craft.state.heading_deg, craft.state.ias_kt, craft.state.vs_fpm) == before


def test_airborne_steps_are_deterministic():
    def once(pieces):
        state = KinematicState.flying(
            55, 37, heading_deg=15, alt_ft=8000, ias_kt=220, vs_fpm=400,
        )
        craft = AircraftKinematics(_catalog().get("A319"), state, Wind(300, 18))
        cmd = KinematicCommand(ias_kt=230, alt_ft=9000, heading_deg=80)
        for dt in pieces:
            craft.step(dt, cmd)
        s = craft.state
        return (s.lat, s.lon, s.alt_ft, s.heading_deg, s.ias_kt, s.vs_fpm, s.roll_deg, s.gs_kt, s.pitch_deg)

    whole = once([2.0])
    assert whole == once([2.0])
    chunks = once([0.1] * 20)
    for left, right in zip(whole, chunks):
        assert left == pytest.approx(right, abs=1e-9)


def test_pose_fields_match_protocol_v1_schema():
    schema = json.loads((ROOT / "plugin" / "protocol" / "v1" / "envelope.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    session = "a1b2c3d4e5f60718"
    craft = _ship("A320", alt_ft=12000, ias_kt=250, heading=350, wind=Wind(90, 20))
    craft.step(3.0, KinematicCommand(heading_deg=20, ias_kt=250, alt_ft=12000))
    ground = KinematicState.parked(55.97, 37.41, 263, 628)
    taxi = AircraftKinematics(_catalog().get("B738"), ground)
    taxi.step(5.0, KinematicCommand(gs_kt=15, heading_deg=270, airborne=False))
    spawned = KinematicState.flying(
        55.5, 37.2, heading_deg=90, alt_ft=7000, ias_kt=180, vs_fpm=-800, ground_ft=600,
        wind=Wind(30, 12),
    )
    airborne = AircraftKinematics(_catalog().get("SU95"), spawned, Wind(30, 12))
    for pose in (craft.state.pose_fields(), taxi.state.pose_fields(), airborne.state.pose_fields()):
        update = {"v": 1, "op": "update", "seq": 1, "session": session, "id": "sbi213", **pose}
        spawn = {
            "v": 1, "op": "spawn", "seq": 1, "session": session, "id": "sbi213",
            "icao_type": "A320", "callsign": "AFL100", **pose,
        }
        assert list(validator.iter_errors(update)) == []
        assert list(validator.iter_errors(spawn)) == []
        assert {"lat", "lon", "alt_ft", "heading", "pitch", "roll", "gs_kt", "vs_fpm", "on_ground", "nose_wheel_deg"} <= set(pose)


def test_fifty_aircraft_at_20_hz_fit_in_the_cpu_budget():
    import time

    catalog = _catalog()
    codes = [code for code in catalog.icaos() for _ in range(3)][:50]
    assert len(codes) == 50
    wind = Wind(240, 15)
    fleet = []
    for index, code in enumerate(codes):
        fleet.append(_ship(code, alt_ft=4000 + index, ias_kt=200, heading=index * 7, wind=wind))
    cmd = KinematicCommand(ias_kt=220, alt_ft=6000, heading_deg=40)
    started = time.perf_counter()
    for _ in range(40):  # 2 с симуляции на 20 Гц
        for craft in fleet:
            craft.step(DT, cmd)
    elapsed = time.perf_counter() - started
    assert sum(craft.state.alt_ft for craft in fleet) > 0
    assert elapsed < 1.0, f"50 бортов × 20 Гц × 2 с заняли {elapsed:.3f} с"


def _along(threshold, point, runway_hdg: float) -> float:
    dist = _meters(threshold[0], threshold[1], point[0], point[1])
    brg = bearing_deg(threshold[0], threshold[1], point[0], point[1])
    if angle_diff(brg, runway_hdg) <= 90:
        return dist
    return -dist
