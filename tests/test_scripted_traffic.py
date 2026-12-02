"""Сценарий UUEE: интерполяция точек и кадры протокола v1 на фейковом плагине."""
import math
import queue
from pathlib import Path

import pytest
import yaml

from ru_atc.airspace import angle_diff, bearing_deg, destination, haversine_km
from ru_atc.app import parse_args
from ru_atc.traffic.plugin_link import PluginLink, load_constants
from ru_atc.traffic.scripted import (
    describe,
    load_scenario,
    poc_scenario_path,
    sample_aircraft,
)
from tests.fakes.fake_plugin import FakePlugin

ROOT = Path(__file__).resolve().parents[1]

# apt.dat шлюза X-Plane, пакет 89298: ряд 1, ряд 100 (порог 24C), ряд 1300.
ELEV_FT = 628.0
THR_24C = (55.97802222, 37.44188611)
HOLD_24C = (55.97787828, 37.44093867)  # узел 1201 «06C/24C_stop»
STAND_1 = (55.96567131, 37.39800704)
STAND_12 = (55.96248302, 37.40004380)


class ManualClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _by_role(scenario, role):
    found = [item for item in scenario.aircraft if item.role == role]
    assert len(found) == 1
    return found[0]


def test_poc_file_uses_apt_dat_points():
    scenario = load_scenario(poc_scenario_path())
    assert scenario.airport == "UUEE"
    assert scenario.elevation_ft == ELEV_FT
    assert scenario.hz == 10
    assert [item.role for item in scenario.aircraft] == ["taxi", "approach", "parked"]
    text = describe(scenario)
    assert "SBI738" in text and "AFL320" in text and "SDM738" in text
    assert "стоянки 1" in text and "24C" in text and "стоянке 12" in text

    taxi = _by_role(scenario, "taxi")
    approach = _by_role(scenario, "approach")
    parked = _by_role(scenario, "parked")
    assert (taxi.icao_type, taxi.callsign, taxi.airline) == ("B738", "SBI738", "SBI")
    assert (approach.icao_type, approach.callsign) == ("A320", "AFL320")
    assert parked.callsign == "SDM738"
    assert len({item.mode_s for item in scenario.aircraft}) == 3

    start = sample_aircraft(taxi, 0)
    assert start.lat == pytest.approx(STAND_1[0], abs=1e-8)
    assert start.lon == pytest.approx(STAND_1[1], abs=1e-8)
    assert start.alt_ft == ELEV_FT
    assert start.gs_kt == 0
    assert start.on_ground is True
    assert start.gear == 1
    assert start.lights.taxi is False
    assert start.lights.beacon is True
    assert start.heading == pytest.approx(75.0, abs=1e-6)

    end = sample_aircraft(taxi, scenario.duration_s)
    assert end.lat == pytest.approx(HOLD_24C[0], abs=1e-8)
    assert end.lon == pytest.approx(HOLD_24C[1], abs=1e-8)
    assert end.on_ground is True
    assert end.gs_kt == 0
    assert end.lights.taxi is True
    assert haversine_km(end.lat, end.lon, *THR_24C) < 0.08

    touch = sample_aircraft(approach, 78.92)
    assert touch.lat == pytest.approx(THR_24C[0], abs=1e-8)
    assert touch.lon == pytest.approx(THR_24C[1], abs=1e-8)
    assert touch.on_ground is True
    assert touch.alt_ft == ELEV_FT

    gate = sample_aircraft(parked, 0)
    assert gate.lat == pytest.approx(STAND_12[0], abs=1e-8)
    assert gate.lon == pytest.approx(STAND_12[1], abs=1e-8)
    assert gate.heading == pytest.approx(164.7, abs=1e-6)
    assert gate.gs_kt == 0


def test_linear_motion_and_stepped_flags():
    scenario = load_scenario(poc_scenario_path())
    taxi = _by_role(scenario, "taxi")
    approach = _by_role(scenario, "approach")
    parked = _by_role(scenario, "parked")

    # Длинная прямая РД: курс не уползает к следующему повороту, шаг ровный.
    headings = []
    steps = []
    prev = sample_aircraft(taxi, 30)
    for second in range(31, 180):
        pose = sample_aircraft(taxi, second)
        headings.append(pose.heading)
        steps.append(haversine_km(prev.lat, prev.lon, pose.lat, pose.lon) * 1000.0)
        assert pose.alt_ft == ELEV_FT
        assert pose.on_ground is True
        assert pose.gear == 1
        assert pose.lights.taxi is True
        prev = pose
    assert max(headings) - min(headings) < 0.05
    assert headings[0] == pytest.approx(74.8, abs=0.5)
    assert max(steps) - min(steps) < 0.05
    assert steps[0] == pytest.approx(20 * 1852 / 3600, rel=0.02)

    # Рулёжные огни включаются в точке t=4, не посередине паузы.
    assert sample_aircraft(taxi, 3.9).lights.taxi is False
    assert sample_aircraft(taxi, 4).lights.taxi is True

    high = sample_aircraft(approach, 0)
    short = sample_aircraft(approach, 50)
    landed = sample_aircraft(approach, 200)
    assert high.on_ground is False and high.gear == 0 and high.lights.landing is False
    assert high.lights.strobe is True
    assert high.alt_ft == pytest.approx(ELEV_FT + 3 * math.tan(math.radians(3)) * 6076.12, abs=0.2)
    assert short.alt_ft < high.alt_ft
    assert short.gear == 1 and short.lights.landing is True and short.on_ground is False
    assert sample_aircraft(approach, 35.9).gear == 0
    assert sample_aircraft(approach, 36).gear == 1
    assert sample_aircraft(approach, 78.9).on_ground is False
    assert landed.on_ground is True and landed.gs_kt == 0 and landed.alt_ft == ELEV_FT
    assert landed.lights.landing is False and landed.lights.strobe is False
    assert landed.flaps == 0

    still = sample_aircraft(parked, 0)
    later = sample_aircraft(parked, 400)
    assert (later.lat, later.lon, later.heading, later.gs_kt) == (
        still.lat, still.lon, still.heading, still.gs_kt,
    )


def test_still_segment_turns_heading_the_short_way(tmp_path):
    path = tmp_path / "turn.yaml"
    path.write_text(
        """
hz: 10
aircraft:
  - id: turn01
    icao_type: B738
    callsign: TURN01
    points:
      - {t_s: 0, lat: 55.0, lon: 37.0, alt_ft: 628, gs_kt: 0, heading: 350,
         on_ground: true, gear: 0, lights: {taxi: false, landing: false, beacon: false, strobe: true, nav: true}}
      - {t_s: 10, lat: 55.0, lon: 37.0, alt_ft: 1628, gs_kt: 100, heading: 10,
         on_ground: false, gear: 1, lights: {taxi: true, landing: true, beacon: true, strobe: false, nav: false}}
""",
        encoding="utf-8",
    )
    aircraft = load_scenario(path).aircraft[0]
    mid = sample_aircraft(aircraft, 5)
    assert mid.heading == pytest.approx(0.0, abs=1e-6)
    assert mid.alt_ft == pytest.approx(1128)
    assert mid.gs_kt == pytest.approx(50)
    assert mid.lat == pytest.approx(55.0)
    # Флаги левой точки, пока время правой не наступило.
    assert mid.gear == 0 and mid.on_ground is True
    assert mid.lights.taxi is False and mid.lights.strobe is True and mid.lights.nav is True
    done = sample_aircraft(aircraft, 10)
    assert done.heading == pytest.approx(10.0, abs=1e-6)
    assert done.gear == 1 and done.on_ground is False
    assert done.lights.taxi is True and done.lights.landing is True and done.lights.nav is False


def test_moving_heading_follows_the_track(tmp_path):
    path = tmp_path / "east.yaml"
    path.write_text(
        """
hz: 5
aircraft:
  - id: east01
    icao_type: A320
    callsign: EAST01
    points:
      - {t_s: 0, lat: 0, lon: 0, alt_ft: 1000, gs_kt: 100, heading: 0, on_ground: false, gear: 0}
      - {t_s: 10, lat: 0, lon: 1, alt_ft: 2000, gs_kt: 100, heading: 90, on_ground: false, gear: 1}
""",
        encoding="utf-8",
    )
    aircraft = load_scenario(path).aircraft[0]
    mid = sample_aircraft(aircraft, 5)
    track = bearing_deg(0, 0, 0, 1)
    assert mid.heading == pytest.approx(track, abs=1e-6)
    assert mid.heading == pytest.approx(90, abs=0.1)
    assert mid.lon == pytest.approx(0.5, abs=1e-6)
    assert mid.alt_ft == pytest.approx(1500)
    assert mid.gear == 0
    assert sample_aircraft(aircraft, 10).gear == 1


def test_scenario_rejects_bad_points(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text(
        """
aircraft:
  - id: bad id
    icao_type: B738
    callsign: BAD
    points:
      - {t_s: 0, lat: 1, lon: 2, alt_ft: 3, gs_kt: 0, heading: 0, on_ground: true}
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="id"):
        load_scenario(path)


def test_cli_flag():
    args = parse_args(["--traffic-poc", "--no-voice", "--console"])
    assert args.traffic_poc is True
    assert args.no_voice is True
    assert args.console is True
    assert parse_args([]).traffic_poc is False
    ui = (ROOT / "ru_atc" / "ui.py").read_text(encoding="utf-8")
    assert 'label="Сценарий UUEE", command=app.start_traffic_poc' in ui
    assert parse_args(["--no-voice"]).traffic_poc is False


def _handshake(link, fake):
    for _ in range(8):
        link.poll()
        fake.poll()
        if link.up and link.tcas == "owned":
            return
    raise AssertionError(f"нет рукопожатия, up={link.up} tcas={link.tcas}")


def _pump(link, fake, traffic, clock, seconds, step=0.5):
    count = int(round(seconds / step))
    for _ in range(count):
        clock.advance(step)
        traffic.tick()
        link.poll()
        fake.poll()


def _no_protocol_time(fake):
    for message in fake.inbox:
        assert "t_s" not in message
        for item in message.get("msgs") or []:
            assert "t_s" not in item


def test_poc_runs_on_fake_plugin():
    constants = load_constants()
    clock = ManualClock()
    fake = FakePlugin(clock=clock, timeout_s=constants["heartbeat_timeout_s"])
    fake.start()
    link = PluginLink(
        plugin_port=fake.port,
        listen_port=0,
        clock=clock,
        hello_interval_s=1.0,
        heartbeat_interval_s=1.0,
        timeout_s=constants["heartbeat_timeout_s"],
    )
    link.start(background=False)
    try:
        _handshake(link, fake)
        scenario = load_scenario(poc_scenario_path())
        from ru_atc.traffic.scripted import ScriptedTraffic

        traffic = ScriptedTraffic(link, scenario, clock=clock)
        traffic.tick()
        link.poll()
        fake.poll()
        assert set(fake.aircraft) == {"poc-taxi", "poc-app", "poc-park"}
        assert fake.rejects == []
        assert link.errors == []
        _no_protocol_time(fake)

        taxi = fake.aircraft["poc-taxi"]
        assert taxi["callsign"] == "SBI738"
        assert taxi["icao_type"] == "B738"
        assert taxi["mode_s"] == 5117381
        assert taxi["on_ground"] is True
        assert taxi["gear"] == 1
        assert taxi["lat"] == pytest.approx(STAND_1[0], abs=1e-6)

        app = fake.aircraft["poc-app"]
        assert app["on_ground"] is False
        assert app["gear"] == 0
        assert app["lights"]["landing"] is False
        assert app["lights"]["strobe"] is True
        assert app["alt_ft"] == pytest.approx(1583.3, abs=0.2)

        park = fake.aircraft["poc-park"]
        assert park["lat"] == pytest.approx(STAND_12[0], abs=1e-6)
        assert park["gs_kt"] == 0

        _pump(link, fake, traffic, clock, 40)
        assert traffic.elapsed() == pytest.approx(40.0, abs=0.01)
        taxi_pose = sample_aircraft(_by_role(scenario, "taxi"), traffic.elapsed())
        app_pose = sample_aircraft(_by_role(scenario, "approach"), traffic.elapsed())
        park_pose = sample_aircraft(_by_role(scenario, "parked"), traffic.elapsed())
        got_taxi = fake.aircraft["poc-taxi"]
        got_app = fake.aircraft["poc-app"]
        got_park = fake.aircraft["poc-park"]
        assert got_taxi["lon"] > STAND_1[1]
        assert got_taxi["lat"] == pytest.approx(taxi_pose.lat, abs=1e-6)
        assert got_taxi["lon"] == pytest.approx(taxi_pose.lon, abs=1e-6)
        assert got_taxi["gear"] == 1
        assert got_taxi["lights"]["taxi"] is True
        assert got_app["alt_ft"] < app["alt_ft"]
        assert got_app["alt_ft"] == pytest.approx(app_pose.alt_ft, abs=1e-4)
        assert got_app["gear"] == 1
        assert got_app["lights"]["landing"] is True
        assert got_app["on_ground"] is False
        assert got_park["lat"] == pytest.approx(park_pose.lat, abs=1e-8)
        assert got_park["lon"] == pytest.approx(park_pose.lon, abs=1e-8)
        assert fake.rejects == []
        assert link.errors == []
        assert link.csl == "ok"
        line = traffic.status_text()
        assert line is not None
        assert "csl: ok" in line
        assert "poc-taxi" in line and "poc-app" in line and "poc-park" in line
        assert traffic.status_text() is None

        traffic.seek(scenario.duration_s)
        traffic.tick()
        link.poll()
        fake.poll()
        finished_taxi = fake.aircraft["poc-taxi"]
        finished_app = fake.aircraft["poc-app"]
        assert finished_taxi["lat"] == pytest.approx(HOLD_24C[0], abs=1e-6)
        assert finished_taxi["lon"] == pytest.approx(HOLD_24C[1], abs=1e-6)
        assert finished_taxi["gs_kt"] == 0
        assert finished_taxi["on_ground"] is True
        assert finished_app["on_ground"] is True
        assert finished_app["gs_kt"] == 0
        assert finished_app["alt_ft"] == pytest.approx(ELEV_FT, abs=1e-6)
        assert finished_app["lat"] == pytest.approx(55.97694955, abs=1e-6)
        assert fake.aircraft["poc-park"]["lat"] == pytest.approx(STAND_12[0], abs=1e-6)
        assert fake.rejects == []
        assert link.csl == "ok"
        raw = yaml.safe_load(poc_scenario_path().read_text(encoding="utf-8"))
        assert raw["aircraft"][1]["points"][3]["lat"] == pytest.approx(THR_24C[0])
    finally:
        link.close()
        fake.close()


def _short(a: float, b: float) -> float:
    return abs((b - a + 180.0) % 360.0 - 180.0)


def test_sample_outside_the_span_holds_the_ends():
    scenario = load_scenario(poc_scenario_path())
    taxi = _by_role(scenario, "taxi")
    first, last = taxi.points[0], taxi.points[-1]
    before = sample_aircraft(taxi, -5)
    after = sample_aircraft(taxi, last.t_s + 30)
    assert (before.lat, before.lon, before.heading, before.alt_ft) == (
        first.lat, first.lon, first.heading, first.alt_ft,
    )
    assert (after.lat, after.lon, after.heading, after.alt_ft, after.gs_kt) == (
        last.lat, last.lon, last.heading, last.alt_ft, last.gs_kt,
    )
    node = taxi.points[5]
    pose = sample_aircraft(taxi, node.t_s)
    assert pose.lat == pytest.approx(node.lat, abs=1e-9)
    assert pose.lon == pytest.approx(node.lon, abs=1e-9)
    assert pose.alt_ft == pytest.approx(node.alt_ft, abs=1e-6)


def test_taxi_motion_has_no_position_or_heading_jumps():
    scenario = load_scenario(poc_scenario_path())
    taxi = _by_role(scenario, "taxi")
    prev = sample_aircraft(taxi, taxi.points[0].t_s)
    max_turn = 0.0
    t = taxi.points[0].t_s
    while t < taxi.points[-1].t_s - 1e-9:
        t = min(taxi.points[-1].t_s, t + 0.1)
        pose = sample_aircraft(taxi, t)
        step = haversine_km(prev.lat, prev.lon, pose.lat, pose.lon) * 1000.0
        turn = _short(prev.heading, pose.heading)
        # 20 уз — около метра за 0,1 с. Скачок курса на узле был до 90°.
        assert step < 3.0
        assert pose.alt_ft == ELEV_FT
        assert turn < 8.0
        max_turn = max(max_turn, turn)
        prev = pose
    assert max_turn > 1.0
    corner = taxi.points[3]
    arrive = bearing_deg(taxi.points[2].lat, taxi.points[2].lon, corner.lat, corner.lon)
    leave = bearing_deg(corner.lat, corner.lon, taxi.points[4].lat, taxi.points[4].lon)
    mid = sample_aircraft(taxi, corner.t_s)
    delta = (leave - arrive + 180.0) % 360.0 - 180.0
    assert angle_diff(mid.heading, (arrive + delta * 0.5) % 360.0) < 0.05
    assert mid.lat == pytest.approx(corner.lat, abs=1e-9)
    assert _short(arrive, leave) > 45.0


def test_moving_corner_turns_through_north_the_short_way(tmp_path):
    lat1, lon1 = 55.0, 37.0
    lat2, lon2 = destination(lat1, lon1, 350.0, 0.4)
    lat3, lon3 = destination(lat2, lon2, 10.0, 0.4)
    path = tmp_path / "north.yaml"
    path.write_text(
        f"""
hz: 10
aircraft:
  - id: north1
    icao_type: B738
    callsign: NORTH1
    points:
      - {{t_s: 0, lat: {lat1}, lon: {lon1}, alt_ft: 628, gs_kt: 20, heading: 350, on_ground: true}}
      - {{t_s: 20, lat: {lat2}, lon: {lon2}, alt_ft: 700, gs_kt: 20, heading: 350, on_ground: true}}
      - {{t_s: 40, lat: {lat3}, lon: {lon3}, alt_ft: 800, gs_kt: 20, heading: 10, on_ground: false}}
""",
        encoding="utf-8",
    )
    aircraft = load_scenario(path).aircraft[0]
    assert angle_diff(sample_aircraft(aircraft, 10).heading, 350.0) < 0.2
    assert angle_diff(sample_aircraft(aircraft, 20).heading, 0.0) < 0.2
    assert angle_diff(sample_aircraft(aircraft, 24).heading, 10.0) < 0.5
    prev = sample_aircraft(aircraft, 16)
    for step in range(1, 81):
        pose = sample_aircraft(aircraft, 16 + step * 0.1)
        assert _short(prev.heading, pose.heading) < 8.0
        assert angle_diff(pose.heading, 180.0) > 90.0
        assert abs(pose.alt_ft - prev.alt_ft) < 2.0
        assert 628.0 <= pose.alt_ft <= 800.0
        prev = pose
    assert sample_aircraft(aircraft, -1).heading == pytest.approx(350.0, abs=1e-6)
    assert sample_aircraft(aircraft, 50).heading == pytest.approx(10.0, abs=1e-6)
    assert sample_aircraft(aircraft, 20).on_ground is True
    assert sample_aircraft(aircraft, 40).on_ground is False


def test_approach_tracks_runway_24c():
    scenario = load_scenario(poc_scenario_path())
    approach = _by_role(scenario, "approach")
    taxi = _by_role(scenario, "taxi")
    parked = _by_role(scenario, "parked")
    opposite = (55.96980833, 37.38690556)
    runway = bearing_deg(*THR_24C, *opposite)
    assert runway == pytest.approx(255.07, abs=0.05)
    start = sample_aircraft(approach, 0)
    assert start.heading == pytest.approx(runway, abs=0.2)
    assert haversine_km(start.lat, start.lon, *THR_24C) / 1.852 == pytest.approx(3.0, abs=0.02)
    inbound = bearing_deg(*THR_24C, start.lat, start.lon)
    assert _short(inbound, (runway + 180.0) % 360.0) < 0.2
    pose = sample_aircraft(approach, 36)
    dist_m = haversine_km(pose.lat, pose.lon, *THR_24C) * 1000.0
    glide = dist_m * math.tan(math.radians(3.0)) * 3.280839895
    assert pose.alt_ft - ELEV_FT == pytest.approx(glide, abs=1.0)
    prev = start
    t = 0.0
    while t < 78.9 - 1e-9:
        t = min(78.9, t + 0.1)
        pose = sample_aircraft(approach, t)
        assert pose.alt_ft <= prev.alt_ft + 0.05
        assert abs(pose.alt_ft - prev.alt_ft) < 2.0
        assert _short(prev.heading, pose.heading) < 1.0
        step = haversine_km(prev.lat, prev.lon, pose.lat, pose.lon) * 1000.0
        assert step < 15.0
        prev = pose
    rollout = sample_aircraft(approach, 100)
    assert rollout.on_ground is True
    assert rollout.heading == pytest.approx(runway, abs=0.2)
    assert _cross_track_m(rollout.lat, rollout.lon, opposite, THR_24C) < 1.0
    stands = haversine_km(taxi.points[0].lat, taxi.points[0].lon, parked.points[0].lat, parked.points[0].lon)
    to_thr = haversine_km(taxi.points[0].lat, taxi.points[0].lon, *THR_24C)
    assert 0.2 < stands < 0.8
    assert 2.0 < to_thr < 5.0


def _cross_track_m(lat, lon, a, b) -> float:
    lat0 = (a[0] + b[0]) / 2.0
    def xy(la, lo):
        return (
            (lo - a[1]) * 111_320.0 * math.cos(math.radians(lat0)),
            (la - a[0]) * 111_320.0,
        )
    px, py = xy(lat, lon)
    bx, by = xy(*b)
    length2 = bx * bx + by * by
    t = max(0.0, min(1.0, (px * bx + py * by) / length2))
    return math.hypot(px - t * bx, py - t * by)


def test_equal_times_rejected(tmp_path):
    path = tmp_path / "eq.yaml"
    path.write_text(
        """
hz: 10
aircraft:
  - id: eq01
    icao_type: B738
    callsign: EQ01
    points:
      - {t_s: 1, lat: 55, lon: 37, alt_ft: 1, gs_kt: 0, heading: 0, on_ground: true}
      - {t_s: 1, lat: 56, lon: 38, alt_ft: 2, gs_kt: 0, heading: 10, on_ground: true}
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="время"):
        load_scenario(path)


def test_bom_and_windows_separators(tmp_path):
    body = (
        "hz: 10\n"
        "aircraft:\n"
        "  - id: bom01\n"
        "    icao_type: B738\n"
        "    callsign: BOM01\n"
        "    note: стоянка\n"
        "    points:\n"
        "      - {t_s: 0, lat: 55, lon: 37, alt_ft: 628, gs_kt: 0, heading: 10, on_ground: true}\n"
    )
    path = tmp_path / "bom.yaml"
    path.write_bytes(b"\xef\xbb\xbf" + body.encode("utf-8"))
    assert load_scenario(path).aircraft[0].note == "стоянка"
    windows = str(path).replace("/", "\\")
    assert "\\" in windows
    assert load_scenario(windows).aircraft[0].callsign == "BOM01"
    bad = tmp_path / "cp1251.yaml"
    bad.write_bytes("стоянка: да\n".encode("cp1251"))
    with pytest.raises(ValueError, match="UTF-8"):
        load_scenario(bad)


def _ops(fake):
    found = []
    for message in fake.inbox:
        if message.get("op") == "batch":
            found.extend(item.get("op") for item in message.get("msgs") or [])
        else:
            found.append(message.get("op"))
    return found


def test_close_removes_and_busy_tcas_does_not_pile_updates():
    constants = load_constants()
    clock = ManualClock()
    fake = FakePlugin(clock=clock, timeout_s=constants["heartbeat_timeout_s"])
    fake.start()
    link = PluginLink(
        plugin_port=fake.port,
        listen_port=0,
        clock=clock,
        hello_interval_s=1.0,
        heartbeat_interval_s=1.0,
        timeout_s=constants["heartbeat_timeout_s"],
    )
    link.start(background=False)
    try:
        _handshake(link, fake)
        scenario = load_scenario(poc_scenario_path())
        from ru_atc.traffic.scripted import ScriptedTraffic

        traffic = ScriptedTraffic(link, scenario, clock=clock)
        traffic.tick()
        link.poll()
        fake.poll()
        assert set(fake.aircraft) == {"poc-taxi", "poc-app", "poc-park"}
        _pump(link, fake, traffic, clock, 5, step=0.1)
        parked_before = fake.aircraft["poc-park"]["lat"]
        fake.set_tcas("busy", "LiveTraffic")
        link.poll()
        assert link.tcas == "busy"
        assert "poc-taxi" not in fake.aircraft
        for _ in range(40):
            clock.advance(0.1)
            traffic.tick()
            link.poll()
        assert len(link._queue) <= 3
        assert link.desired_ids
        clock.advance(1.0)
        traffic.tick()
        fake.poll()
        link.poll()
        fake.poll()
        assert link.tcas == "owned"
        assert set(fake.aircraft) == {"poc-taxi", "poc-app", "poc-park"}
        assert fake.rejects == []
        later = sample_aircraft(_by_role(scenario, "taxi"), traffic.elapsed())
        assert fake.aircraft["poc-taxi"]["lon"] == pytest.approx(later.lon, abs=1e-5)
        assert fake.aircraft["poc-park"]["lat"] == pytest.approx(parked_before, abs=1e-6)
        traffic.seek(scenario.duration_s + 5)
        traffic.tick()
        link.poll()
        fake.poll()
        assert fake.aircraft["poc-taxi"]["gs_kt"] == 0
        assert "poc-taxi" in fake.aircraft
        traffic.close()
        assert traffic.tick() is None
        link.poll()
        fake.poll()
        assert fake.aircraft == {}
        assert "remove" in _ops(fake)
        link.close()
        fake.poll()
        assert "bye" in _ops(fake)
        assert fake.link == "idle"
    finally:
        link.close()
        fake.close()


def test_missing_plugin_and_navdata_leave_the_dispatcher(cfg, monkeypatch):
    from ru_atc.app import App

    app = App(cfg, demo=True, no_voice=True, traffic_poc=False)
    freq = app.ctl.dep.unit("delivery").freq
    assert app.scripted is None
    assert cfg["traffic"]["enabled"] is False

    def boom(*_args, **_kwargs):
        raise OSError("навигации нет")

    monkeypatch.setattr("ru_atc.navdata.service.prepare_navdata", boom)
    app._load_navdata()
    assert app.ctl.dep.unit("delivery").freq == freq

    def drain():
        items = []
        while True:
            try:
                items.append(app.ui_q.get_nowait())
            except queue.Empty:
                return items

    notes = drain()
    assert any(kind == "info" and "yaml" in text for kind, text in notes)
    app.plugin_link = None
    app._start_plugin_link = lambda: None
    app.start_traffic_poc()
    assert app.scripted is None
    assert cfg["traffic"]["enabled"] is True
    hints = drain()
    assert any(kind == "hint_text" and "сокет" in text for kind, text in hints)
    assert app.ctl.dep.unit("delivery").freq == freq
