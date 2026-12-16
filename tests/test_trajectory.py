"""Участки CIFP: геометрия, выбор схемы, глиссада и GeoJSON."""
import json
from pathlib import Path

import pytest

from ru_atc.airspace import bearing_deg, destination
from ru_atc.navdata.export_geojson import main as export_main
from ru_atc.navdata.parse_cifp import (
    CifpRunway,
    format_cifp_line,
    parse_cifp_line,
    parse_cifp_records,
    parse_cifp_text,
    parse_rwy_line,
)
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
    runway_ends_from_records,
    _along_m,
    resolve_variation,
    select_approach,
    select_sid,
    select_star,
    speed_limits,
    variation_from_nav,
    variation_from_runways,
)
from ru_atc.navdata.sources import collect_sources
from ru_atc.traffic.pilot import Chase
from ru_atc.traffic.route import RoutePoint
from ru_atc.navdata.parse_cifp import ProcedureLeg
from ru_atc.traffic.kinematics import GLIDESLOPE_DEG, approach_altitude_ft
from ru_atc.traffic.pattern import limit_local_route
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
    assert leg.fly_over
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
    start = (55.10, 37.0)
    # Луч на восток пересекает меридиан севернее FIX. Курс CF на юг — перехват до точки.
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
    threshold = next(point for point in path.points if point.role == "threshold")
    rollout = next(point for point in path.points if point.role == "rollout")
    anchor = runway.elevation_ft + runway.tch_ft
    assert flare.name == "flare"
    assert flare.alt_ft == pytest.approx(628 + 80, abs=1)
    assert threshold.alt_ft == pytest.approx(anchor, abs=1)
    ahead = bearing_deg(runway.lat, runway.lon, rollout.lat, rollout.lon)
    assert ahead == pytest.approx(runway.heading_deg, abs=1.0)
    assert rollout.alt_ft == pytest.approx(runway.elevation_ft, abs=1)
    assert meters(runway.lat, runway.lon, rollout.lat, rollout.lon) == pytest.approx(1500, abs=30)
    for point in path.points:
        if point.role not in ("final", "gate", "flare"):
            continue
        dist = meters(point.lat, point.lon, runway.lat, runway.lon)
        if point.role == "flare":
            assert point.alt_ft == pytest.approx(runway.elevation_ft + 80, abs=1)
            continue
        assert point.alt_ft == pytest.approx(approach_altitude_ft(dist, anchor), abs=2)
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


def _xp(*fields: str) -> str:
    """Строка SID: с хвостом. Лишние поля после спецификации не должны ломать разбор."""
    return "SID:" + ",".join(fields) + ",EXTRA,TAIL;\n"


def test_xplane_cifp_line_units_trailing_fields_and_unknown_leg():
    fields = [""] * 38
    fields[0] = "020"
    fields[1] = "4"
    fields[2] = "S24C "
    fields[3] = "RW24B"
    fields[4] = "KUSIP"
    fields[5] = "UU"
    fields[8] = "EY  "
    fields[9] = "R"
    fields[11] = "CF"
    fields[17] = "002500"
    fields[18] = "1650"
    fields[19] = "0125"
    fields[20] = "2550"
    fields[21] = "0040"
    fields[22] = "+"
    fields[23] = "FL050"
    fields[24] = "FL070"
    fields[26] = "-"
    fields[27] = "210"
    fields[28] = "-300"
    fields[30] = "OCENT"
    fields[31] = "UU"
    leg = parse_cifp_line(_xp(*fields), "UUEE")
    assert leg is not None
    assert leg.runway == ""  # RW24B — не один конец
    assert leg.transition == "RW24B"
    assert leg.fly_over and leg.turn == "R"
    assert leg.arc_radius_nm == pytest.approx(2.5)
    assert leg.theta_deg == pytest.approx(165.0) and not leg.theta_true
    assert leg.rho_nm == pytest.approx(12.5)
    assert leg.course_deg == pytest.approx(255.0) and not leg.course_true
    assert leg.distance_nm == pytest.approx(4.0)
    assert leg.alt1_ft == pytest.approx(5000) and leg.alt2_ft == pytest.approx(7000)
    assert leg.speed_kt == pytest.approx(210) and leg.speed_desc == "-"
    assert leg.vertical_angle_deg == pytest.approx(-3.0)
    assert leg.center_fix == "OCENT"
    fields[11] = "ZZ"
    unknown = parse_cifp_line(_xp(*fields), "UUEE")
    assert unknown is not None and unknown.path_term == "ZZ"
    assert parse_cifp_line("HSID:010,4,H1,RW24C,FIX,UU,,,,,,,,,,IF;\n", "UUEE") is None
    assert parse_cifp_line("NOT A RECORD\n", "UUEE") is None
    short = parse_cifp_line("APPCH:010,I,I24C,RW24C,FAF,UU,P,I,G  M,,,CF;\n", "UUEE")
    assert short is not None and short.kind == "approach" and short.path_term == "CF"
    assert short.missed_point and not short.fly_over
    end_marker = parse_cifp_line(
        "SID:010,4,S1,RW24C,FIX,UU,P,C,EB  ,,,TF;\n", "UUEE")
    assert end_marker is not None and not end_marker.fly_over
    rwy = parse_rwy_line("RWY:RW24C,+0000,      ,00050, ,    , ,   ;N55480880,E037263078,2550;\n")
    assert rwy is not None and rwy.ident == "24C"
    assert rwy.tch_ft == pytest.approx(50)
    assert rwy.lat == pytest.approx(55 + 48 / 60 + 8.80 / 3600)
    assert rwy.lon == pytest.approx(37 + 26 / 60 + 30.78 / 3600)
    assert rwy.bearing_deg == pytest.approx(255.0) and not rwy.bearing_true
    from ru_atc.navdata.parse_cifp import CifpRunway
    other_lat, other_lon = destination(rwy.lat, rwy.lon, 266.0, 4.0)
    other = CifpRunway("06C", other_lat, other_lon, 75.0, False, 50.0)
    var = variation_from_runways((rwy, other))
    assert var is not None
    true = bearing_deg(rwy.lat, rwy.lon, other.lat, other.lon)
    assert var == pytest.approx((true - 255.0 + 180) % 360 - 180, abs=0.05)


def test_rw24b_all_and_nothing_matches():
    book = _book(RW24L=(55.97, 37.41), RW24R=(55.96, 37.42), EAST=(55.97, 37.8))
    both = [
        _leg(ident="BOTH", route_type="4", transition="RW24B", runway="", fix="RW24L", path_term="IF"),
        _leg(ident="BOTH", seq=20, route_type="6", transition="ENRT", fix="EAST", path_term="TF"),
    ]
    exact = [
        _leg(ident="LEFT", route_type="4", transition="RW24L", runway="24L", fix="RW24L", path_term="IF"),
        _leg(ident="LEFT", seq=20, route_type="6", transition="ENRT", fix="EAST", path_term="TF"),
    ]
    everywhere = [
        _leg(ident="ANY", route_type="4", transition="ALL", runway="", fix="RW24L", path_term="IF"),
        _leg(ident="ANY", seq=20, route_type="6", transition="ENRT", fix="EAST", path_term="TF"),
    ]
    origin = (55.97, 37.41)
    assert select_sid(both, "24L", book, 90, origin)[0] == "BOTH"
    assert select_sid(both, "24R", book, 90, origin)[0] == "BOTH"
    assert select_sid(both, "24C", book, 90, origin) is None
    assert select_sid(both + exact, "24L", book, 90, origin)[0] == "LEFT"
    assert select_sid(everywhere, "06C", book, 90, origin)[0] == "ANY"
    bare = [
        _leg(ident="NUM", route_type="4", transition="RW24", runway="", fix="RW24L", path_term="IF"),
        _leg(ident="NUM", seq=20, route_type="6", transition="ENRT", fix="EAST", path_term="TF"),
    ]
    assert select_sid(bare, "24C", book, 90, origin)[0] == "NUM"
    empty = assemble_flight(
        departure_airport="TEST", arrival_airport="TEST",
        departure_runway="24C", arrival_runway="24C",
        departure_legs=both, arrival_legs=[], fixes=book,
        runways=_runway("24C"),
    )
    assert empty.climb == () and empty.approach == ()
    assert empty.sid_name == ""


def test_magnetic_variation_sign_and_true_flag():
    book = _book(FIX=(55.0, 37.2))
    west, _notes = build_tagged(
        [(_leg(fix="FIX", path_term="CF", course_deg=90, course_true=False), "runway")],
        book, elevation_ft=600, origin=(55.0, 37.0), mag_var_deg=-10,
    )
    inbound = bearing_deg(west[-2].lat, west[-2].lon, west[-1].lat, west[-1].lon)
    assert inbound == pytest.approx(80, abs=1.5)
    marked, _notes = build_tagged(
        [(_leg(fix="FIX", path_term="CF", course_deg=90, course_true=True), "runway")],
        book, elevation_ft=600, origin=(55.05, 37.0), mag_var_deg=-10,
    )
    straight = bearing_deg(marked[-2].lat, marked[-2].lon, marked[-1].lat, marked[-1].lon)
    assert straight == pytest.approx(90, abs=1.5)


def test_ca_distance_follows_climb_gradient_not_a_fixed_length():
    start = (55.0, 37.0)
    leg = _leg(path_term="CA", course_deg=90, course_true=True, alt1_ft=2600)

    def gradient(_alt: float) -> float:
        return 1000.0

    points, notes = build_tagged(
        [(leg, "runway")], _book(), elevation_ft=600, origin=start, course_deg=90,
        climb_gradient=gradient,
    )
    assert notes == []
    # 2000 футов по 1000 фут/м.миля — 2 м. мили, не прежние 4 и не константа.
    expected = destination(start[0], start[1], 90, 2 * 1.852)
    assert meters(points[0].lat, points[0].lon, expected[0], expected[1]) < 80
    already, _ = build_tagged(
        [(_leg(path_term="VA", course_deg=90, course_true=True, alt1_ft=600), "runway")],
        _book(), elevation_ft=600, origin=start, course_deg=90, climb_gradient=gradient,
    )
    assert meters(already[0].lat, already[0].lon, start[0], start[1]) < 30


def test_df_starts_at_the_current_position_after_ca():
    start = (55.0, 37.0)
    side = destination(55.0, 37.08, 0, 5.0)
    book = _book(SIDE=side)
    points, _notes = build_tagged(
        [
            (_leg(path_term="CA", course_deg=90, course_true=True, alt1_ft=1600), "runway"),
            (_leg(seq=20, fix="SIDE", path_term="DF"), "runway"),
        ],
        book, elevation_ft=600, origin=start, course_deg=90,
    )
    ca, direct = points[0], points[-1]
    assert meters(ca.lat, ca.lon, start[0], start[1]) > 1500
    assert direct.name == "SIDE"
    track = bearing_deg(ca.lat, ca.lon, direct.lat, direct.lon)
    want = bearing_deg(ca.lat, ca.lon, side[0], side[1])
    assert track == pytest.approx(want, abs=1.0)


def test_vi_does_not_intercept_past_the_fix():
    # Луч на восток встречает курс «на юг» уже южнее точки: это не перехват участка.
    start = (55.0, 37.0)
    fix = (55.05, 37.1)
    book = _book(FIX=fix)
    points, notes = build_tagged(
        [
            (_leg(path_term="VI", course_deg=90, course_true=True), "runway"),
            (_leg(seq=20, fix="FIX", path_term="CF", course_deg=180, course_true=True), "runway"),
        ],
        book, elevation_ft=600, origin=start, course_deg=90,
    )
    assert any("перехват" in note for note in notes)
    assert points[0].lon > fix[1]


def test_rf_left_turn_bulges_to_the_left():
    center = (55.0, 37.0)
    radius_km = 2 * 1.852
    start = destination(center[0], center[1], 0, radius_km)
    end = destination(center[0], center[1], 270, radius_km)
    book = _book(START=start, END=end, CENT=center)
    points, notes = build_tagged(
        [
            (_leg(fix="START", path_term="IF"), "runway"),
            (_leg(seq=20, fix="END", path_term="RF", turn="L", center_fix="CENT",
                  arc_radius_nm=2.0), "runway"),
        ],
        book, elevation_ft=600,
    )
    assert notes == []
    arc = [point for point in points if point.role == "arc" or point.name == "END"]
    middle = arc[len(arc) // 2]
    assert middle.lat > center[0]
    assert middle.lon < center[1]


def test_glide_slope_and_mandatory_speed_constraints():
    glide, low, high = altitude_aim(_leg(alt_desc="G", alt1_ft=2000, alt2_ft=2100))
    assert glide == pytest.approx(2000) and low is None and high is None
    above, floor, _cap = altitude_aim(_leg(alt_desc="H", alt1_ft=1800, alt2_ft=2000))
    assert above == pytest.approx(1800) and floor == pytest.approx(1800)
    intercept, _, _ = altitude_aim(_leg(alt_desc="I", alt1_ft=3000, alt2_ft=2500))
    assert intercept == pytest.approx(3000)
    window, wlow, whigh = altitude_aim(_leg(alt_desc="J", alt1_ft=2500, alt2_ft=3000))
    assert window == pytest.approx(2500) and wlow == pytest.approx(2500) and whigh is None
    on_angle, alow, _ = altitude_aim(_leg(alt_desc="V", alt1_ft=4000, alt2_ft=4500))
    assert on_angle == pytest.approx(4500) and alow == pytest.approx(4000)
    below_angle, _, ahigh = altitude_aim(_leg(alt_desc="Y", alt1_ft=5000, alt2_ft=4200))
    assert below_angle == pytest.approx(4200) and ahigh == pytest.approx(5000)
    assert speed_limits(_leg(speed_kt=210)) == (210, 210)
    assert speed_limits(_leg(speed_kt=180, speed_desc="@")) == (180, 180)


def test_fly_over_is_not_captured_early():
    start = (55.0, 37.0)
    over = destination(55.0, 37.0, 90, 2.0)
    after = destination(55.0, 37.0, 90, 4.0)
    book = _book(OVER=over, AFTER=after)
    points, _notes = build_tagged(
        [
            (_leg(fix="OVER", path_term="IF", description="EY  "), "runway"),
            (_leg(seq=20, fix="AFTER", path_term="TF"), "runway"),
        ],
        book, elevation_ft=600,
    )
    assert points[0].fly_over and points[0].route().fly_over
    fly = points[0].route()
    nxt = points[-1].route()
    chase = Chase((fly, nxt), capture_m=550.0, pass_m=1600.0)
    early = destination(over[0], over[1], 270, 0.4)
    chase.observe(early[0], early[1], 200.0, 90.0)
    assert chase.index == 0
    close = destination(over[0], over[1], 270, 0.05)
    chase.observe(close[0], close[1], 200.0, 90.0)
    assert chase.index == 1
    by = RoutePoint(over[0], over[1], "by")
    cut = Chase((by, nxt), capture_m=550.0, pass_m=1600.0)
    cut.observe(early[0], early[1], 200.0, 90.0)
    assert cut.index == 1


def test_single_dat_and_both_cifp_folders(tmp_path):
    # Один файл формата X-Plane: пороги из RWY:, без apt.dat.
    lat = "N55000000"
    lon = "E037000000"
    far_lat = "N55010000"
    far_lon = "E037050000"
    sid = (
        "SID:010,4,S24C ,RW24C,RW24C,UU,P,C,E   , ,   ,IF,,,,,,,,,,,,,,,,,,,,,;\n"
        "SID:020,4,S24C ,RW24C,D24C ,UU,P,C,E   , ,   ,TF,,,,,,,,,,,,,,,,,,,,,;\n"
        f"RWY:RW24C,+0000,      ,00055, ,    , ,   ;{lat},{lon},2550;\n"
        "RWY:RW06C,+0000,      ,00055, ,    , ,   ;N54590000,E036540000,0750;\n"
    )
    cifp = tmp_path / "UUEE.dat"
    cifp.write_text(sid, encoding="utf-8")
    fixes = tmp_path / "fixes.dat"
    # Координаты точек совпадают с порогом и точкой впереди, в формате earth_fix.
    dlat = 55 + 1 / 60
    dlon = 37 + 5 / 60
    fixes.write_text(
        "I\n"
        f" 55.00000000  37.00000000  RW24C UUEE UU RW24C\n"
        f" {dlat:.8f}  {dlon:.8f}  D24C  UUEE UU D24C\n"
        "99\n",
        encoding="utf-8",
    )
    # Точки в файле не совпадут с порогом из RWY, если я ошибся в секундах.
    # Порог индексируется из RWY, точка D24C — из fixes.
    out = tmp_path / "sid.geojson"
    code = export_main([
        "--airport", "UUEE", "--runway", "24C", "--kind", "sid",
        "--cifp", str(cifp), "--fixes", str(fixes), "--out", str(out),
    ])
    assert code == 0, out
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["type"] == "FeatureCollection"
    assert payload["features"]
    ends = runway_ends_from_records("UUEE", [parse_rwy_line(line) for line in sid.splitlines() if line.startswith("RWY:")], 600)
    assert ("UUEE", "24C") in ends
    assert ends[("UUEE", "24C")].tch_ft == pytest.approx(55)

    root = tmp_path / "XP"
    default = root / "Resources" / "default data" / "CIFP"
    custom = root / "Custom Data" / "CIFP"
    default.mkdir(parents=True)
    (default / "UUEE.dat").write_text(sid, encoding="utf-8")
    bare = collect_sources(root)
    assert bare.cifp_dirs and bare.cifp_dirs[0] == default
    custom.mkdir(parents=True)
    (custom / "ULLI.dat").write_text("SID:010,4,S1,ALL,FIX,UL,,,,,,,,,,TF;\n", encoding="utf-8")
    over = collect_sources(root)
    assert over.cifp_dirs and over.cifp_dirs[0] == custom
    # Папка CIFP как аргумент, не корень сима.
    folder_out = tmp_path / "from-dir.geojson"
    assert export_main([
        "--airport", "UUEE", "--runway", "24C", "--kind", "sid",
        "--cifp", str(default), "--fixes", str(fixes), "--out", str(folder_out),
    ]) == 0
    via_root = tmp_path / "from-xplane.geojson"
    assert export_main([
        "--airport", "UUEE", "--runway", "24C", "--kind", "sid",
        "--xplane", str(root), "--fixes", str(fixes), "--out", str(via_root),
    ]) == 2
    # В корне есть только Custom Data/CIFP (ULLI), файла UUEE там нет — это не падение.
    (custom / "UUEE.dat").write_text(sid, encoding="utf-8")
    assert export_main([
        "--airport", "UUEE", "--runway", "24C", "--kind", "sid",
        "--xplane", str(root), "--fixes", str(fixes), "--out", str(via_root),
    ]) == 0


def test_type5_star_with_runway_or_all_is_selected_once():
    """Живой STAR: тип 5, переход RW24C или ALL. Раньше тип 5 не был переходом ВПП."""
    text = (
        "STAR:010,5,BEMA2E,ALL,ENTRY,UU,,,,,,TF;\n"
        "STAR:020,5,BEMA2E,RW24C,FAF24,UU,,,,,,TF;\n"
        "STAR:010,5,OTHR2A,RW06L,OTHER,UU,,,,,,TF;\n"
    )
    legs, _records = parse_cifp_records(text, "UUEE")
    book = _book(ENTRY=(56.2, 37.4), FAF24=(55.99, 37.50), OTHER=(55.9, 37.2))
    chosen = select_star(legs, "24C", book, None, (55.97, 37.41))
    assert chosen is not None and chosen[0] == "BEMA2E"
    roles = [role for role, _rows in chosen[1]]
    fixes = [leg.fix for _role, rows in chosen[1] for leg in rows]
    assert roles == ["common", "runway"]
    assert fixes == ["ENTRY", "FAF24"]
    assert fixes.count("FAF24") == 1
    only_all, _ = parse_cifp_records("STAR:010,5,ALL1A,ALL,ENTRY,UU,,,,,,TF;\n", "UUEE")
    picked = select_star(only_all, "06C", book, None, (55.97, 37.41))
    assert picked is not None and picked[0] == "ALL1A"
    assert [leg.fix for _role, rows in picked[1] for leg in rows] == ["ENTRY"]


def test_type5_sid_runway_transition_is_not_built_twice():
    """UUWW: ``SID:010,5,RILP3A,RW01``. Тип 5 — переход ВПП и не общая часть."""
    text = (
        "SID:010,5,RILP3A,RW01,RW01,UU,,,,,,IF;\n"
        "SID:020,5,RILP3A,RW01,LIKNI,UU,,,,,,TF;\n"
        "SID:030,5,RILP3A,RW01,RILPO,UU,,,,,,TF;\n"
    )
    legs, _records = parse_cifp_records(text, "UUWW")
    book = _book(
        RW01=(55.5866, 37.2576),
        LIKNI=(55.70, 37.30),
        RILPO=(55.85, 37.40),
    )
    chosen = select_sid(legs, "01", book, 20, (55.5866, 37.2576))
    assert chosen is not None and chosen[0] == "RILP3A"
    assert [role for role, _rows in chosen[1]] == ["runway"]
    names = [leg.fix for _role, rows in chosen[1] for leg in rows]
    assert names.count("LIKNI") == 1 and names.count("RILPO") == 1
    end = RunwayEnd("UUWW", "01", 55.5866, 37.2576, 20.0, 685.0)
    path = export_procedure(
        airport="UUWW", kind="sid", runway="01", legs=legs, fixes=book,
        runways={("UUWW", "01"): end}, direction_deg=20,
    )
    drawn = [point.name for point in path.points if point.name]
    assert drawn.count("LIKNI") == 1 and drawn.count("RILPO") == 1


def test_sid_without_enroute_follows_the_direction_not_the_alphabet():
    """UUEE 24C и UUDD 14C: нет перехода в район, раньше всегда побеждало первое имя."""
    text = (
        "SID:010,5,AMGA3H,RW14C,SOUTH,UU,,,,,,TF;\n"
        "SID:010,5,ZULU1A,RW14C,NORTH,UU,,,,,,TF;\n"
    )
    legs, _records = parse_cifp_records(text, "UUDD")
    origin = (55.41, 37.91)
    book = _book(SOUTH=(55.00, 37.91), NORTH=(55.90, 37.91))
    north = select_sid(legs, "14C", book, 0, origin)
    south = select_sid(legs, "14C", book, 180, origin)
    assert north is not None and north[0] == "ZULU1A"
    assert south is not None and south[0] == "AMGA3H"


def test_zero_runway_bearing_is_not_variation_and_vor_or_region_is():
    """``RWY`` с курсом 0000 не даёт −34°. Берём VOR, иначе +11 для Москвы."""
    zero = CifpRunway("14", 55.4246, 37.9118, 0.0, False, 50.0)
    other = CifpRunway("32", 55.3964, 37.9458, 0.0, False, 50.0)
    assert variation_from_runways((zero, other)) is None
    nav = Path(__file__).parent / "_uudd_vor.dat"
    try:
        nav.write_text(
            "3  55.41000000  37.90000000  600  11370  130  11.000  SVO ENRT UU SHEREMETYEVO\n",
            encoding="utf-8",
        )
        assert variation_from_nav([nav], 55.41, 37.90) == pytest.approx(11.0)
        assert resolve_variation(
            (zero, other), lat=55.41, lon=37.90, icao="UUDD", nav_paths=[nav],
        ) == pytest.approx(11.0)
    finally:
        nav.unlink(missing_ok=True)
    assert resolve_variation((zero, other), lat=55.97, lon=37.41, icao="UUEE") == pytest.approx(11.0)
    assert resolve_variation((), lat=59.80, lon=30.26, icao="ULLI") == pytest.approx(11.0)
    # Курс локатора: магнитный 255 × 360 + истинный 266 → склонение +11.
    ils = Path(__file__).parent / "_uuee_ils.dat"
    try:
        ils.write_text(
            "4  55.97000000  37.41000000  620  11030  25  92066.000 ISVO UUEE UU 24C ILS\n",
            encoding="utf-8",
        )
        assert variation_from_nav([ils], 55.97, 37.41) == pytest.approx(11.0, abs=0.05)
    finally:
        ils.unlink(missing_ok=True)


def test_missed_cf_near_the_threshold_does_not_go_backwards():
    """WNK в 284 м сбоку от порога 01 не ставит точку ухода позади ВПП."""
    heading = 10.0
    thr = (55.60, 37.26)
    fix = destination(thr[0], thr[1], heading + 90.0, 0.284)
    book = _book(WNK=fix)
    points, _notes = build_tagged(
        [(_leg(fix="WNK", path_term="CF", course_deg=40, course_true=True), "missed")],
        book, elevation_ft=685, origin=thr, course_deg=heading,
    )
    assert points
    for point in points:
        assert _along_m(thr, heading, (point.lat, point.lon)) >= -50.0
    assert _along_m(thr, heading, (points[0].lat, points[0].lon)) > 1000.0
    track = bearing_deg(thr[0], thr[1], points[0].lat, points[0].lon)
    assert angle_diff_ok(track, heading)


def angle_diff_ok(left: float, right: float) -> bool:
    return abs((left - right + 180) % 360 - 180) < 25.0


def test_type4_and_type6_stay_split_when_type5_all_is_present():
    """Обычные тип 4 (ВПП) и тип 6 (район) не склеиваются с типом 5 ALL."""
    text = (
        "SID:010,4,TOK1A,RW24C,RW24C,UU,,,,,,IF;\n"
        "SID:020,4,TOK1A,RW24C,C24C,UU,,,,,,TF;\n"
        "SID:010,5,TOK1A,ALL,D24C,UU,,,,,,TF;\n"
        "SID:010,6,TOK1A,EAST,E24C,UU,,,,,,TF;\n"
        "SID:010,6,TOK1A,NORTH,N24C,UU,,,,,,TF;\n"
        "SID:010,4,OTHER,RW06C,RW06C,UU,,,,,,IF;\n"
    )
    legs, _records = parse_cifp_records(text, "UUEE")
    origin = (55.97, 37.41)
    book = _book(
        RW24C=origin, C24C=(55.99, 37.45), D24C=(56.05, 37.55),
        E24C=(55.97, 37.90), N24C=(56.30, 37.41), RW06C=(55.96, 37.30),
    )
    east = select_sid(legs, "24C", book, 90, origin)
    north = select_sid(legs, "24C", book, 0, origin)
    assert east is not None and east[0] == "TOK1A"
    assert [role for role, _rows in east[1]] == ["runway", "common", "enroute"]
    assert [leg.fix for _role, rows in east[1] for leg in rows] == ["RW24C", "C24C", "D24C", "E24C"]
    assert north is not None
    assert [leg.fix for _role, rows in north[1] for leg in rows][-1] == "N24C"
    assert select_sid(legs, "06C", book, 270, origin)[0] == "OTHER"
    star = (
        "STAR:010,4,TUL1A,EAST,ENTRY,UU,,,,,,TF;\n"
        "STAR:010,5,TUL1A,ALL,BASE,UU,,,,,,TF;\n"
        "STAR:010,6,TUL1A,RW24C,FAF,UU,,,,,,TF;\n"
    )
    star_legs, _ = parse_cifp_records(star, "UUEE")
    book.add("ENTRY", 56.10, 37.80, replace=True)
    book.add("BASE", 56.00, 37.50, replace=True)
    book.add("FAF", 55.99, 37.48, replace=True)
    chosen = select_star(star_legs, "24C", book, 90, origin)
    assert chosen is not None and chosen[0] == "TUL1A"
    assert [role for role, _rows in chosen[1]] == ["enroute", "common", "runway"]
    assert [leg.fix for _role, rows in chosen[1] for leg in rows] == ["ENTRY", "BASE", "FAF"]


def test_sid_ending_on_the_runway_does_not_look_north():
    """Последняя точка на пороге даёт пеленг 0. Такая схема не побеждает уход на восток."""
    text = (
        "SID:010,5,STUB1A,RW24C,RW24C,UU,,,,,,IF;\n"
        "SID:010,5,EAST1A,RW24C,EAST,UU,,,,,,TF;\n"
    )
    legs, _ = parse_cifp_records(text, "UUEE")
    origin = (55.97, 37.41)
    book = _book(RW24C=origin, EAST=(55.97, 37.80))
    picked = select_sid(legs, "24C", book, 90, origin)
    assert picked is not None and picked[0] == "EAST1A"
    north = select_sid(legs, "24C", book, 0, origin)
    assert north is not None and north[0] == "EAST1A"


def test_missed_cf_with_a_reciprocal_course_stays_ahead():
    heading = 255.0
    thr = (55.978, 37.442)
    fix = destination(thr[0], thr[1], heading + 180.0, 0.4)
    book = _book(BACK=fix)
    points, _notes = build_tagged(
        [(_leg(fix="BACK", path_term="CF", course_deg=(heading + 180.0) % 360.0, course_true=True), "missed")],
        book, elevation_ft=628, origin=thr, course_deg=heading,
    )
    assert len(points) >= 2
    previous = -1.0
    for point in points:
        along = _along_m(thr, heading, (point.lat, point.lon))
        assert along > 500.0
        assert along + 30.0 >= previous
        previous = along
    ahead = destination(thr[0], thr[1], heading, 5.0)
    book.add("AHEAD", ahead[0], ahead[1], replace=True)
    direct, _ = build_tagged(
        [(_leg(fix="AHEAD", path_term="CF", course_deg=heading, course_true=True), "missed")],
        book, elevation_ft=628, origin=thr, course_deg=heading,
    )
    assert direct[-1].name == "AHEAD"
    assert meters(direct[-1].lat, direct[-1].lon, ahead[0], ahead[1]) < 50


def test_star_without_enroute_follows_the_arrival_direction():
    """UUEE: нет перехода в район, STAR берётся по пеленгу на вход, не по алфавиту.

    Ожидаемые сектора: ROMT3E север и северо-восток, DIMG3E восток,
    OLOP3E юго-восток, BUKU3E юг и юго-запад, DIPO3E запад, NAMI3E северо-запад.
    Точка на пороге пеленг не даёт.
    """
    origin = (55.972, 37.415)
    sectors = (
        ("ROMT3E", 22.0),
        ("DIMG3E", 90.0),
        ("OLOP3E", 135.0),
        ("BUKU3E", 202.0),
        ("DIPO3E", 270.0),
        ("NAMI3E", 315.0),
    )
    lines = []
    book = _book(RW24C=origin)
    for ident, bearing in sectors:
        lat, lon = destination(origin[0], origin[1], bearing, 40.0)
        fix = ident[:5]
        book.add(fix, lat, lon, replace=True)
        lines.append(f"STAR:010,5,{ident},RW24C,RW24C,UU,,,,,,IF;\n")
        lines.append(f"STAR:020,5,{ident},RW24C,{fix},UU,,,,,,TF;\n")
    legs, _records = parse_cifp_records("".join(lines), "UUEE")
    expect = {
        0: "ROMT3E", 45: "ROMT3E", 90: "DIMG3E", 135: "OLOP3E",
        180: "BUKU3E", 225: "BUKU3E", 270: "DIPO3E", 315: "NAMI3E",
    }
    for direction, ident in expect.items():
        chosen = select_star(legs, "24C", book, direction, origin)
        assert chosen is not None and chosen[0] == ident, direction
    # Два перехода в район одной схемы. Первый фикс — порог, пеленг берётся со следующей точки.
    twin = (
        "STAR:010,1,ONE1A,EAST,RW24C,UU,,,,,,IF;\n"
        "STAR:020,1,ONE1A,EAST,EASTF,UU,,,,,,TF;\n"
        "STAR:010,1,ONE1A,NORTH,RW24C,UU,,,,,,IF;\n"
        "STAR:020,1,ONE1A,NORTH,NRTHF,UU,,,,,,TF;\n"
        "STAR:010,3,ONE1A,RW24C,FAF,UU,,,,,,TF;\n"
    )
    twin_legs, _ = parse_cifp_records(twin, "UUEE")
    book.add("EASTF", *destination(origin[0], origin[1], 90, 30), replace=True)
    book.add("NRTHF", *destination(origin[0], origin[1], 0, 30), replace=True)
    book.add("FAF", *destination(origin[0], origin[1], 70, 12), replace=True)
    east = select_star(twin_legs, "24C", book, 90, origin)
    north = select_star(twin_legs, "24C", book, 0, origin)
    assert east is not None and [leg.fix for _role, rows in east[1] for leg in rows][:2] == ["RW24C", "EASTF"]
    assert north is not None and [leg.fix for _role, rows in north[1] for leg in rows][:2] == ["RW24C", "NRTHF"]


def test_later_missed_fixes_stay_on_their_published_positions():
    """После первого участка ухода CF и TF кончаются на опубликованной точке.

    Разворот обратно к полю нормален. Имя точки не пропадает.
    """
    heading = 10.0
    thr = (55.60, 37.26)
    beside = destination(thr[0], thr[1], heading + 90.0, 0.284)
    back = destination(thr[0], thr[1], heading + 180.0, 20.0)
    side = destination(thr[0], thr[1], heading + 40.0, 15.0)
    book = _book(WNK=beside, LO=back, BEMAS=side)
    points, _notes = build_tagged(
        [
            (_leg(fix="WNK", path_term="CF", course_deg=40, course_true=True), "missed"),
            (_leg(seq=20, fix="LO", path_term="CF", course_deg=(heading + 180.0) % 360.0,
                  course_true=True), "missed"),
            (_leg(seq=30, fix="BEMAS", path_term="TF"), "missed"),
        ],
        book, elevation_ft=685, origin=thr, course_deg=heading,
    )
    direct = destination(thr[0], thr[1], heading, 8.0)
    over = destination(thr[0], thr[1], heading + 180.0, 8.0)
    book.add("AHEAD", direct[0], direct[1], replace=True)
    book.add("FIELD", over[0], over[1], replace=True)
    turned, _notes = build_tagged(
        [
            (_leg(fix="AHEAD", path_term="CF", course_deg=heading, course_true=True), "missed"),
            (_leg(seq=20, fix="FIELD", path_term="DF"), "missed"),
            (_leg(seq=30, fix="LO", path_term="TF"), "missed"),
        ],
        book, elevation_ft=685, origin=thr, course_deg=heading,
    )
    named = {point.name: point for point in points if point.name}
    assert "LO" in named and "BEMAS" in named
    assert meters(named["LO"].lat, named["LO"].lon, back[0], back[1]) < 50
    assert meters(named["BEMAS"].lat, named["BEMAS"].lon, side[0], side[1]) < 50
    assert _along_m(thr, heading, (points[0].lat, points[0].lon)) > 1000.0
    assert _along_m(thr, heading, (named["LO"].lat, named["LO"].lon)) < 0.0
    turned_named = {point.name: point for point in turned if point.name}
    assert meters(turned_named["AHEAD"].lat, turned_named["AHEAD"].lon, direct[0], direct[1]) < 50
    assert meters(turned_named["FIELD"].lat, turned_named["FIELD"].lon, over[0], over[1]) < 50
    assert meters(turned_named["LO"].lat, turned_named["LO"].lon, back[0], back[1]) < 50
    assert _along_m(thr, heading, (turned_named["FIELD"].lat, turned_named["FIELD"].lon)) < 0.0


def test_pattern_cuts_a_sid_that_leaves_the_field():
    near = RoutePoint(55.972, 37.415, "near", 2500)
    far_lat, far_lon = destination(55.972, 37.415, 180, 168)
    far = RoutePoint(far_lat, far_lon, "EMGAS", 27000)
    kept = limit_local_route((near, far), 55.972, 37.415)
    assert [point.name for point in kept] == ["near"]
