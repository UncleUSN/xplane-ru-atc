"""Сценарий UUEE: интерполяция точек и кадры протокола v1 на фейковом плагине."""
import math
from pathlib import Path

import pytest
import yaml

from ru_atc.airspace import bearing_deg, haversine_km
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
    assert "Сценарий UUEE" in (ROOT / "ru_atc" / "ui.py").read_text(encoding="utf-8")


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
