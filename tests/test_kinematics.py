"""Кинематика AI-борта: шаг, справочник типов, ветер, разбег и посадка.

Сеть и X-Plane не нужны. Часы — только счётчик шагов, кроме бюджета CPU.
"""
import math
from pathlib import Path

import pytest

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
