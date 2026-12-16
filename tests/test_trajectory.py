"""Участки CIFP: геометрия, выбор схемы, глиссада и GeoJSON."""
import json
from pathlib import Path

import pytest

from ru_atc.airspace import bearing_deg, destination
from ru_atc.navdata.export_geojson import main as export_main
from ru_atc.navdata.parse_cifp import format_cifp_line, parse_cifp_line, parse_cifp_text
from ru_atc.navdata.synthetic_cifp import render_bundle
from ru_atc.navdata.trajectory import (
    FixBook,
    RunwayEnd,
    altitude_aim,
    assemble_flight,
    build_tagged,
    bundled_cifp_dir,
    export_procedure,
    load_airport,
    norm_runway,
    select_approach,
    select_sid,
    speed_limits,
)
from ru_atc.navdata.parse_cifp import ProcedureLeg
from ru_atc.traffic.kinematics import GLIDESLOPE_DEG, approach_altitude_ft
from ru_atc.traffic.route import meters

ROOT = Path(__file__).resolve().parents[1]
AIRPORTS = ("UUEE", "UUDD", "UUWW", "ULLI")


def _leg(**kwargs) -> ProcedureLeg:
    base = dict(
        airport="TEST", kind="sid", ident="T1", route_type="4",
        transition="RW09", runway="09", seq=10, fix="", path_term="TF",
    )
    base.update(kwargs)
    return ProcedureLeg(**base)


def _book(**points) -> FixBook:
    book = FixBook()
    for name, (lat, lon) in points.items():
        book.add(name, lat, lon, replace=True)
    return book


def _runway(ident="09", lat=55.0, lon=37.0, heading=90.0, elev=600.0) -> dict:
    end = RunwayEnd("TEST", ident, lat, lon, heading, elev)
    return {("TEST", ident): end}


def test_cifp_columns_roundtrip_and_continuation_is_skipped():
    line = format_cifp_line(
        airport="UUEE", kind="sid", ident="TOK1A", route_type="4", transition="RW24C",
        seq=20, fix="KUSIP", path_term="CF", fix_region="UU", description="EY  ",
        turn="R", course_deg=255, course_true=True, arc_radius_nm=2.5,
        alt_desc="+", alt1_ft=5000, alt2_ft=7000, speed_kt=210, speed_desc="-",
        vertical_angle_deg=-3.0, center_fix="OCENT", center_region="UU",
    )
    assert len(line) == 132
    assert line[47:49] == "CF"
    assert line[70:74] == "T255"
    assert line[82] == "+"
    assert line[84:89] == "FL050"
    assert line[99:102] == "210"
    assert line[102:106] == "-300"
    assert line[106:111] == "OCENT"
    leg = parse_cifp_line(line)
    assert leg is not None
    assert (leg.airport, leg.kind, leg.ident, leg.runway, leg.fix, leg.path_term) == (
        "UUEE", "sid", "TOK1A", "24C", "KUSIP", "CF")
    assert leg.course_true and leg.course_deg == pytest.approx(255)
    assert leg.arc_radius_nm == pytest.approx(2.5)
    assert leg.alt_desc == "+" and leg.alt1_ft == pytest.approx(5000)
    assert leg.alt2_ft == pytest.approx(7000)
    assert leg.speed_kt == pytest.approx(210) and leg.speed_desc == "-"
    assert leg.vertical_angle_deg == pytest.approx(-3)
    assert leg.center_fix == "OCENT" and leg.turn == "R"
    assert not leg.missed_point
    level = format_cifp_line(
        airport="UUEE", kind="approach", ident="I24C", route_type="I",
        seq=30, fix="RW24C", path_term="CF", description="G  M", alt1_ft=18000,
    )
    parsed = parse_cifp_line(level)
    assert parsed is not None and parsed.alt1_ft == pytest.approx(18000)
    assert parsed.missed_point
    continued = list(line)
    continued[38] = "2"
    assert parse_cifp_text("".join(continued) + "\nSHORT\n") == []


def test_altitude_and_speed_constraints():
    above = _leg(alt_desc="+", alt1_ft=5000, speed_kt=250, speed_desc="-")
    assert altitude_aim(above) == (5000, 5000, None)
    assert speed_limits(above) == (250, None)
    between = _leg(alt_desc="B", alt1_ft=10000, alt2_ft=6000)
    aim, low, high = altitude_aim(between)
    assert aim == pytest.approx(8000) and low == 6000 and high == 10000
    below = _leg(alt_desc="-", alt1_ft=4000, speed_kt=180, speed_desc="+")
    assert altitude_aim(below) == (4000, None, 4000)
    assert speed_limits(below) == (None, 180)
    book = _book(A=(55.0, 37.0), B=(55.0, 37.2))
    points, _notes = build_tagged(
        [(above, "runway"), (_leg(seq=20, fix="B", path_term="TF", alt_desc="-", alt1_ft=4000), "runway")],
        book, elevation_ft=600, origin=(55.0, 37.0),
    )
    # Первый участок без точки не рисуется: ограничения висят на TF.
    capped = points[-1]
    assert capped.alt_ft == pytest.approx(4000)
    assert capped.alt_max_ft == pytest.approx(4000)


def test_tf_cf_df_and_direct_paths():
    book = _book(WEST=(55.0, 37.0), EAST=(55.0, 37.3), NORTH=(55.2, 37.15))
    points, notes = build_tagged(
        [(_leg(fix="WEST", path_term="IF"), "runway"),
         (_leg(seq=20, fix="EAST", path_term="TF"), "runway")],
        book, elevation_ft=600,
    )
    assert notes == []
    assert points[0].name == "WEST" and points[-1].name == "EAST"
    assert not points[-1].simplified
    track = bearing_deg(points[0].lat, points[0].lon, points[-1].lat, points[-1].lon)
    assert track == pytest.approx(90, abs=1.0)

    cf, _ = build_tagged(
        [(_leg(fix="NORTH", path_term="IF"), "runway"),
         (_leg(seq=20, fix="EAST", path_term="CF", course_deg=90, course_true=True), "runway")],
        book, elevation_ft=600,
    )
    assert cf[-1].name == "EAST"
    inbound = bearing_deg(cf[-2].lat, cf[-2].lon, cf[-1].lat, cf[-1].lon)
    assert inbound == pytest.approx(90, abs=1.0)

    df, _ = build_tagged(
        [(_leg(fix="WEST", path_term="IF"), "runway"),
         (_leg(seq=20, fix="NORTH", path_term="DF"), "runway")],
        book, elevation_ft=600,
    )
    assert df[-1].name == "NORTH"
    assert meters(df[-1].lat, df[-1].lon, 55.2, 37.15) < 1


def test_magnetic_course_is_shifted_by_variation():
    book = _book(FIX=(55.0, 37.2))
    points, _notes = build_tagged(
        [(_leg(fix="FIX", path_term="CF", course_deg=90, course_true=False), "runway")],
        book, elevation_ft=600, origin=(55.0, 37.0), mag_var_deg=10,
    )
    inbound = bearing_deg(points[-2].lat, points[-2].lon, points[-1].lat, points[-1].lon)
    assert inbound == pytest.approx(100, abs=1.5)


def test_ca_and_va_end_at_the_altitude_along_the_course():
    start = (55.0, 37.0)
    for term in ("CA", "VA"):
        leg = _leg(path_term=term, course_deg=90, course_true=True, alt1_ft=2600)
        points, notes = build_tagged(
            [(leg, "runway")], _book(), elevation_ft=600, origin=start, course_deg=90,
        )
        assert notes == []
        assert len(points) == 1
        assert points[0].alt_ft == pytest.approx(2600)
        assert points[0].path_term == term
        # 2000 футов по 500 фут/м.миля — 4 м. мили на восток.
        expected = destination(start[0], start[1], 90, 4 * 1.852)
        assert meters(points[0].lat, points[0].lon, expected[0], expected[1]) < 80
        assert bearing_deg(start[0], start[1], points[0].lat, points[0].lon) == pytest.approx(90, abs=1)


def test_vi_intercepts_the_next_course():
    start = (55.0, 37.0)
    # Луч на восток пересекает меридиан точки FIX, курс CF — на юг.
    fix = (55.05, 37.1)
    book = _book(FIX=fix)
    points, notes = build_tagged(
        [
            (_leg(path_term="VI", course_deg=90, course_true=True), "runway"),
            (_leg(seq=20, fix="FIX", path_term="CF", course_deg=180, course_true=True), "runway"),
        ],
        book, elevation_ft=600, origin=start, course_deg=90,
    )
    assert notes == []
    vi = points[0]
    assert vi.path_term == "VI"
    assert vi.lat == pytest.approx(start[0], abs=0.002)
    assert vi.lon == pytest.approx(fix[1], abs=0.002)
    assert points[-1].name == "FIX"


def test_rf_arc_keeps_radius_and_turn_direction():
    center = (55.0, 37.0)
    radius_km = 2 * 1.852
    start = destination(center[0], center[1], 0, radius_km)
    end = destination(center[0], center[1], 90, radius_km)
    book = _book(START=start, END=end, CENT=center)
    points, notes = build_tagged(
        [
            (_leg(fix="START", path_term="IF"), "runway"),
            (_leg(seq=20, fix="END", path_term="RF", turn="R", center_fix="CENT",
                  arc_radius_nm=2.0), "runway"),
        ],
        book, elevation_ft=600,
    )
    assert notes == []
    arc = [point for point in points if point.role == "arc" or point.name == "END"]
    assert len(arc) >= 4
    radius_m = radius_km * 1000
    for point in arc:
        assert meters(point.lat, point.lon, center[0], center[1]) == pytest.approx(radius_m, abs=40)
    # Правый разворот с севера на восток проходит северо-восток, не запад.
    middle = arc[len(arc) // 2]
    assert middle.lat > center[0]
    assert middle.lon > center[1]
    assert points[-1].name == "END"
    assert not points[-1].simplified


def test_hold_is_simplified_to_a_fix_and_a_missing_fix_does_not_raise():
    book = _book(HOLD=(55.1, 37.1))
    points, notes = build_tagged(
        [(_leg(fix="HOLD", path_term="HM"), "runway"),
         (_leg(seq=20, fix="NONE", path_term="TF"), "runway")],
        book, elevation_ft=600, origin=(55.0, 37.0),
    )
    assert any("ожидание" in note for note in notes)
    assert any("NONE" in note for note in notes)
    assert points[-1].simplified
    assert points[-1].name == "HOLD"


def test_sid_follows_runway_and_flight_direction():
    book = _book(RW24C=(55.97, 37.41), NORTH=(56.2, 37.41), EAST=(55.97, 37.8))
    legs = [
        _leg(ident="N1", route_type="4", transition="RW24C", runway="24C",
             fix="RW24C", path_term="IF"),
        _leg(ident="N1", seq=20, route_type="6", transition="NTH", fix="NORTH", path_term="TF"),
        _leg(ident="E1", route_type="4", transition="RW24C", runway="24C",
             fix="RW24C", path_term="IF"),
        _leg(ident="E1", seq=20, route_type="6", transition="EST", fix="EAST", path_term="TF"),
        _leg(ident="S6", route_type="4", transition="RW06C", runway="06C",
             fix="RW24C", path_term="IF"),
    ]
    origin = (55.97, 37.41)
    east = select_sid(legs, "24C", book, 90, origin)
    north_pick = select_sid(legs, "24C", book, 0, origin)
    assert east is not None and east[0] == "E1"
    assert north_pick is not None and north_pick[0] == "N1"
    assert select_sid(legs, "06C", book, 90, origin)[0] == "S6"


def test_ils_is_preferred_and_final_is_a_three_degree_path_with_flare():
    runway = RunwayEnd("UUEE", "24C", 55.978, 37.442, 255.0, 628.0)
    book = _book(FAF=destination(55.978, 37.442, 75.0, 12), RW24C=(55.978, 37.442))
    ils = [
        _leg(airport="UUEE", kind="approach", ident="I24C", route_type="I", transition="", runway="",
             fix="FAF", path_term="IF", alt1_ft=2700),
        _leg(airport="UUEE", kind="approach", ident="I24C", route_type="I", transition="", runway="",
             seq=20, fix="RW24C", path_term="CF", course_deg=255, course_true=True,
             description="G  M", vertical_angle_deg=-2.5),
        _leg(airport="UUEE", kind="approach", ident="I24C", route_type="Z", transition="", runway="",
             seq=10, path_term="VA", course_deg=255, course_true=True, alt1_ft=3000, alt_desc="+"),
    ]
    vor = [
        _leg(airport="UUEE", kind="approach", ident="V24C", route_type="V", transition="", runway="",
             fix="FAF", path_term="IF"),
        _leg(airport="UUEE", kind="approach", ident="V24C", route_type="V", transition="", runway="",
             seq=20, fix="RW24C", path_term="CF"),
    ]
    chosen = select_approach(ils + vor, "24C", book, None, (runway.lat, runway.lon))
    assert chosen is not None and chosen[0] == "I24C"
    assert chosen[3] and chosen[3][0].path_term == "VA"
    path = export_procedure(
        airport="UUEE", kind="approach", runway="24C", legs=ils, fixes=book,
        runways={("UUEE", "24C"): runway},
    )
    flare = next(point for point in path.points if point.role == "flare")
    threshold = path.points[-1]
    assert flare.name == "flare"
    assert flare.alt_ft == pytest.approx(628 + 80, abs=1)
    assert threshold.role == "threshold"
    assert threshold.alt_ft == pytest.approx(628)
    for point in path.points:
        if point.role not in ("final", "gate", "flare"):
            continue
        dist = meters(point.lat, point.lon, runway.lat, runway.lon)
        if point.role == "flare":
            assert point.alt_ft == pytest.approx(runway.elevation_ft + 80, abs=1)
            continue
        assert point.alt_ft == pytest.approx(approach_altitude_ft(dist, runway.elevation_ft), abs=2)
    assert any("3" in note for note in path.notes)
    assert path.missed and path.missed[-1].alt_ft == pytest.approx(3000)
    assert GLIDESLOPE_DEG == 3


def test_every_runway_of_the_four_airports_builds():
    folder = bundled_cifp_dir()
    for icao in AIRPORTS:
        legs, book, runways = load_airport(
            icao, folder / f"{icao}.dat",
            fix_paths=[folder / "fixes.dat"],
            runway_table=folder / "runways.txt",
        )
        assert runways, icao
        for (airport, ident), end in runways.items():
            for kind in ("sid", "star", "approach"):
                path = export_procedure(
                    airport=airport, kind=kind, runway=ident, legs=legs,
                    fixes=book, runways=runways, direction_deg=end.heading_deg,
                )
                assert len(path.points) >= 2, (airport, ident, kind)
                assert all(abs(point.lat) <= 90 and abs(point.lon) <= 180 for point in path.points)
            approach = export_procedure(
                airport=airport, kind="approach", runway=ident, legs=legs,
                fixes=book, runways=runways,
            )
            assert any(point.role == "flare" for point in approach.points)
            assert approach.missed


def test_bundled_files_match_the_generator_and_feed_a_flight():
    folder = bundled_cifp_dir()
    for name, text in render_bundle().items():
        assert (folder / name).read_text(encoding="utf-8") == text
    legs, book, runways = load_airport(
        "UUEE", folder / "UUEE.dat",
        fix_paths=[folder / "fixes.dat"], runway_table=folder / "runways.txt",
    )
    end = runways[("UUEE", "24C")]
    downwind = book.resolve("W24C")
    outbound = bearing_deg(end.lat, end.lon, downwind[0], downwind[1])
    flight = assemble_flight(
        departure_airport="UUEE", arrival_airport="UUEE",
        departure_runway="24C", arrival_runway="24C",
        departure_legs=legs, arrival_legs=legs, fixes=book, runways=runways,
        outbound_deg=outbound,
    )
    assert flight.sid_name == "S24C"
    assert flight.star_name == "T24C"
    assert flight.approach_name == "I24C"
    assert [point.name for point in flight.climb] == ["RW24C", "C24C", "D24C"]
    assert [point.name for point in flight.cruise] == ["X24C", "W24C"]
    assert flight.climb[1].ias_kt == pytest.approx(210)
    assert flight.climb[1].alt_ft == pytest.approx(2500)
    assert any(point.name == "flare" for point in flight.approach)
    assert flight.missed and flight.missed[-1].alt_ft == pytest.approx(3000)
    straight = select_sid(legs, "24C", book, end.heading_deg, (end.lat, end.lon))
    assert straight is not None and any(row.fix == "E24C" for _role, rows in straight[1] for row in rows)


def test_geojson_export_writes_a_feature_collection(tmp_path):
    out = tmp_path / "uuee_24c_ils.geojson"
    code = export_main([
        "--airport", "UUEE", "--runway", "24C", "--kind", "approach",
        "--out", str(out),
    ])
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["type"] == "FeatureCollection"
    roles = [feature["properties"].get("role") for feature in payload["features"]]
    assert "path" in roles and "flare" in roles and "missed" in roles
    line = next(feature for feature in payload["features"] if feature["geometry"]["type"] == "LineString"
                and feature["properties"]["role"] == "path")
    lon, lat = line["geometry"]["coordinates"][0]
    assert 36 < lon < 39 and 55 < lat < 57
    assert len(line["geometry"]["coordinates"]) >= 2
    sid = tmp_path / "sid.geojson"
    assert export_main(["--airport", "UUEE", "--runway", "06L", "--kind", "sid", "--out", str(sid)]) == 0
    sid_payload = json.loads(sid.read_text(encoding="utf-8"))
    assert any(feature["properties"].get("path_term") == "RF" for feature in sid_payload["features"])
    assert export_main(["--airport", "ZZZZ", "--runway", "01", "--kind", "sid", "--out", str(tmp_path / "no.json")]) == 2
    assert norm_runway("rw6") == "06"
