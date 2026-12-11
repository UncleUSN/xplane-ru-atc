"""Сеть рулёжек и стоянки apt.dat: разбор 1201–1204 и 1300/1301, кэш, перекрытие сцены."""
import sqlite3
from pathlib import Path

import pytest
import yaml

from ru_atc.airspace import haversine_km
from ru_atc.navdata.cache import ensure_cache
from ru_atc.navdata.parse_apt import (
    TaxiNetwork,
    equipment_fits,
    parse_apt_file,
    parse_apt_text,
    width_fits,
    zones_match,
)
from ru_atc.navdata.sources import SCHEMA, scenery_apt_files, scenery_atc_files
from tests.test_navdata import write_mini_xplane

ROOT = Path(__file__).resolve().parents[1]
FRAGMENT = Path(__file__).resolve().parent / "fixtures" / "uuee_apt_fragment.dat"

# Пороги из шапки data/traffic/poc_uuee.yaml (ряд 100 того же apt.dat).
THR_06C = (55.96980833, 37.38690556)
THR_24C = (55.97802222, 37.44188611)


SNIPPET = """
1 630 0 0 UUEE Sheremetyevo
1301 D airline NOPE
1302 icao_id UUEE
1302 transition_alt 5000
100 60.00 2 0 0.25 1 2 1 06C 55.99000000 37.40000000 0 0 3 0 1 1 24C 55.96000000 37.43000000 0 0 3 0 1 1
54 11870 TWR OLD
1054 131500 TWR NEW
1200
1201 55.97000000 37.41000000 both 0 A_stop
1201 55.97100000 37.41100000 dest 1
1201 55.97200000 37.41200000 init 2 Hold Short
1201 55.97300000 37.41300000 junc 3
1201 55.97400000 37.41400000 both 0 DUP
1201 91.00000000 37.41000000 both 4 BAD
1201 55.97500000 37.41500000 nope 5 BAD
1202 0 1 twoway taxiway_a A
1205 55.97050000 37.41050000
1204 arrival 24C, 06C
1204 departure 24C
1202 1 2 oneway runway 06C/24C
1204 ils 06C,24C
1204 arrival 24C
1202 2 3 twoway taxiway B
1202 2 nope twoway taxiway C
1204 ils 06C
1206 0 3 twoway svc
1204 arrival 06C
1202 3 9 twoway taxiway_f DANGLING
1202 3 3 twoway taxiway LOOP
1300 55.96567131 37.39800704 75.00 tie_down jets|turboprops Aeroflot 1
1301 c airline sbi afl
1301 E cargo SDM
15 55.10000000 37.10000000 10.00 Old Ramp
1300 55.96248302 37.40004380 164.70 gate all 12
1300 55.96000000 37.39000000 360.00 hangar props|helos Hangar 2
1301 F military
1300 55.96100000 37.39100000 -10.00 misc Gate Without Equipment
1 100 0 0 ULLI Pulkovo
15 59.80000000 30.26000000 270.00 Startup Only
"""


def _uuee():
    airports = parse_apt_text(SNIPPET)
    assert [item.icao for item in airports] == ["UUEE", "ULLI"]
    return airports[0]


def test_parse_nodes_edges_zones_and_stands():
    apt = _uuee()
    assert apt.transition_alt_ft == 5000
    assert {item.kind: item.mhz for item in apt.comms} == {"tower": pytest.approx(131.5)}
    assert {rwy.ident for rwy in apt.runways} == {"06C", "24C"}

    assert [node.node_id for node in apt.taxi_nodes] == [0, 1, 2, 3]
    assert [node.usage for node in apt.taxi_nodes] == ["both", "dest", "init", "junc"]
    assert apt.taxi_nodes[0].name == "A_stop"
    assert apt.taxi_nodes[2].name == "Hold Short"
    assert apt.taxi_nodes[0].lat == pytest.approx(55.97)

    names = [edge.name for edge in apt.taxi_edges]
    assert names == ["A", "06C/24C", "B", "DANGLING", "LOOP"]
    alpha, runway, bravo = apt.taxi_edges[:3]
    assert alpha.oneway is False and alpha.kind == "taxiway" and alpha.width == "A"
    assert alpha.start_id == 0 and alpha.end_id == 1
    assert [(zone.kind, zone.runways) for zone in alpha.zones] == [
        ("arrival", ("24C", "06C")),
        ("departure", ("24C",)),
    ]
    assert runway.oneway is True and runway.kind == "runway" and runway.width == ""
    assert [(zone.kind, zone.runways) for zone in runway.zones] == [
        ("ils", ("06C", "24C")),
        ("arrival", ("24C",)),
    ]
    # 1204 после битого 1202 и после 1206 не прилипает к предыдущему ребру.
    assert bravo.zones == []
    assert bravo.width == "" and bravo.kind == "taxiway"
    assert apt.taxi_edges[3].width == "F" and apt.taxi_edges[3].end_id == 9

    assert [stand.name for stand in apt.stands] == [
        "Aeroflot 1", "12", "Hangar 2", "Gate Without Equipment"]
    gate = apt.stands[0]
    assert gate.ramp_type == "tie-down"
    assert gate.equipment == ("jets", "turboprops")
    assert gate.heading == pytest.approx(75.0)
    # Второй 1301 дополняет авиакомпании и переписывает класс и вид работ.
    assert gate.width == "E" and gate.operations == "cargo"
    assert gate.airlines == ("SBI", "AFL", "SDM")
    assert all("NOPE" not in stand.airlines for stand in apt.stands)
    assert apt.stands[1].equipment == ("all",) and apt.stands[1].width == ""
    assert apt.stands[2].ramp_type == "hangar" and apt.stands[2].width == "F"
    assert apt.stands[2].operations == "military" and apt.stands[2].heading == pytest.approx(0.0)
    assert apt.stands[3].equipment == () and apt.stands[3].heading == pytest.approx(350.0)
    assert "Old Ramp" not in {stand.name for stand in apt.stands}


def test_legacy_row_15_kept_when_airport_has_no_1300():
    airports = parse_apt_text(SNIPPET)
    ulli = airports[1]
    assert len(ulli.stands) == 1
    stand = ulli.stands[0]
    assert stand.name == "Startup Only" and stand.ramp_type == "misc"
    assert stand.heading == pytest.approx(270.0)
    assert stand.equipment == () and stand.width == ""


def test_network_direction_width_and_hot_zones():
    net = TaxiNetwork.from_airport(_uuee())
    assert [link.end_id for link in net.outgoing(0)] == [1]
    back = net.outgoing(1)
    assert {link.end_id for link in back} == {0, 2}
    to_hold = next(link for link in back if link.end_id == 2)
    assert to_hold.oneway and to_hold.kind == "runway" and to_hold.name == "06C/24C"
    assert zones_match(to_hold.zones, "06C", ("ils",))
    assert not zones_match(to_hold.zones, "06C", ("arrival",))
    # Одностороннее ребро с узла 2 обратно на 1 не едет.
    assert all(link.end_id != 1 for link in net.outgoing(2))
    assert net.outgoing(9) == []
    # С узла 3 двусторонняя «B» ведёт на 2. Петля и ребро в несуществующий узел 9 не едут.
    assert [link.end_id for link in net.outgoing(3)] == [2]
    assert any(edge.name == "DANGLING" for edge in net.edges)
    assert all(link.start_id != link.end_id for link in net.outgoing(3))

    alpha = net.edges[0]
    link = net.outgoing(0)[0]
    assert link.edge is alpha
    assert net.length_m(link) == pytest.approx(
        haversine_km(55.97, 37.41, 55.971, 37.411) * 1000.0)

    hot = net.active_edges("24C")
    assert [edge.name for edge in hot] == ["A", "06C/24C"]
    assert [edge.name for edge in net.active_edges("06C", ("arrival",))] == ["A"]
    assert net.nodes_named("Hold Short")[0].node_id == 2
    assert net.stand_named("12").equipment == ("all",)
    assert net.stand_named("нет") is None

    assert [stand.name for stand in net.stands_matching(width="C", equipment="jets", airline="SBI")] == [
        "Aeroflot 1", "12", "Gate Without Equipment"]
    # F не проходит в «Aeroflot 1» (предел E). Пустой предел и ангар F пропускают.
    assert [stand.name for stand in net.stands_matching(width="F")] == [
        "12", "Hangar 2", "Gate Without Equipment"]
    assert [stand.name for stand in net.stands_matching(equipment="helos")] == [
        "12", "Hangar 2", "Gate Without Equipment"]
    assert [stand.name for stand in net.stands_matching(airline="AFL")] == [
        "Aeroflot 1", "12", "Hangar 2", "Gate Without Equipment"]
    assert width_fits("D", "C") and not width_fits("C", "D")
    assert width_fits("", "F") and width_fits("C", "")
    assert equipment_fits(("all",), "helos") and not equipment_fits(("jets",), "props")
    assert equipment_fits((), "jets")


def test_uuee_fragment_matches_scenario_points():
    """Координаты фрагмента — те же, что сценарий снял с apt.dat пакета 89298."""
    scenario = yaml.safe_load((ROOT / "data" / "traffic" / "poc_uuee.yaml").read_text(encoding="utf-8"))
    airports = list(parse_apt_file(FRAGMENT))
    assert len(airports) == 1
    apt = airports[0]
    assert apt.icao == "UUEE" and apt.elev_ft == pytest.approx(scenario["elevation_ft"])
    by_ident = {rwy.ident: rwy for rwy in apt.runways}
    assert (by_ident["24C"].lat, by_ident["24C"].lon) == pytest.approx(THR_24C)
    assert (by_ident["06C"].lat, by_ident["06C"].lon) == pytest.approx(THR_06C)

    net = TaxiNetwork.from_airport(apt)
    hold = net.nodes_named("06C/24C_stop")
    assert len(hold) == 1 and hold[0].node_id == 7
    taxi = next(item for item in scenario["aircraft"] if item["role"] == "taxi")
    parked = next(item for item in scenario["aircraft"] if item["role"] == "parked")
    end = taxi["points"][-1]
    assert (hold[0].lat, hold[0].lon) == pytest.approx((end["lat"], end["lon"]))
    start = taxi["points"][0]
    stand_1 = net.stand_named("1")
    assert stand_1.ramp_type == "tie-down"
    assert (stand_1.lat, stand_1.lon, stand_1.heading) == pytest.approx(
        (start["lat"], start["lon"], start["heading"]))
    park = parked["points"][0]
    stand_12 = net.stand_named("12")
    assert stand_12.ramp_type == "gate"
    assert (stand_12.lat, stand_12.lon, stand_12.heading) == pytest.approx(
        (park["lat"], park["lon"], park["heading"]))


def test_cache_keeps_four_airports_and_custom_scenery_wins(tmp_path):
    write_mini_xplane(tmp_path)
    cache, rebuilt, _sources = ensure_cache(tmp_path, tmp_path / "cache" / "nav.sqlite")
    assert rebuilt
    assert cache.db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()["value"] == SCHEMA == "2"

    uuee = cache.taxi_network("uuee")
    assert uuee is not None
    assert uuee.nodes_named("FROM_GLOBAL") == []
    assert uuee.stand_named("DISABLED_STAND") is None
    assert uuee.stand_named("FROM_GLOBAL") is None
    hold = uuee.nodes_named("06C/24C_stop")
    assert len(hold) == 1
    assert (hold[0].lat, hold[0].lon) == pytest.approx((55.97787828, 37.44093867))
    assert [link.end_id for link in uuee.outgoing(8)] == [7]
    assert {link.name for link in uuee.outgoing(7)} == {"A", "06C/24C"}
    runway = next(link for link in uuee.outgoing(7) if link.kind == "runway")
    assert runway.oneway and runway.end_id == 8
    assert [edge.name for edge in uuee.active_edges("24C")] == ["A", "06C/24C"]
    assert [edge.kind for edge in uuee.active_edges("06C", ("arrival",))] == ["runway"]
    stand_1 = uuee.stand_named("1")
    stand_12 = uuee.stand_named("12")
    assert stand_1.ramp_type == "tie-down" and stand_1.heading == pytest.approx(75.0)
    assert stand_12.width == "C" and stand_12.airlines == ("AFL",) and stand_12.operations == "airline"
    assert [stand.name for stand in uuee.stands_matching(width="E", airline="AFL")] == ["1"]

    ulli = cache.taxi_network("ULLI")
    assert [edge.name for edge in ulli.edges] == ["A"] and ulli.edges[0].width == ""
    assert ulli.stand_named("1").airlines == ("SDM",) and ulli.stand_named("1").width == "E"
    uddd = cache.taxi_network("UUDD")
    assert uddd.edges[0].width == "B" and uddd.edges[0].oneway is False
    assert uddd.stand_named("1").equipment == ("jets", "turboprops")
    uuww = cache.taxi_network("UUWW")
    assert uuww.edges[0].oneway is True and uuww.edges[0].width == "C"
    assert uuww.stand_named("2").operations == "general_aviation"
    assert cache.taxi_network("ZZZZ") is None
    cache.close()


def test_schema_change_rebuilds_cache(tmp_path):
    write_mini_xplane(tmp_path)
    path = tmp_path / "cache" / "nav.sqlite"
    cache, rebuilt, _sources = ensure_cache(tmp_path, path)
    assert rebuilt
    cache.close()
    db = sqlite3.connect(path)
    db.execute("UPDATE meta SET value='1' WHERE key='schema'")
    db.commit()
    db.close()
    again, rebuilt_again, _sources = ensure_cache(tmp_path, path)
    assert rebuilt_again
    row = again.db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
    assert row["value"] == "2"
    assert again.taxi_network("UUEE").nodes_named("06C/24C_stop")
    same, third, _sources = ensure_cache(tmp_path, path)
    assert third is False
    same.close()
    again.close()


def test_malformed_rows_keep_runways_frequencies_and_valid_graph():
    """Битая строка пропускается и не переносит зону, ВПП или частоту на соседа."""
    airports = parse_apt_text("""
1 630 0 0 UUMB Bad Rows
1302 icao_id UUMB
100 60.00 2 0 0.25 1 2 1 06C 55.10000000 37.10000000 0 0 3 0 1 1 24C 55.20000000 37.20000000 0 0 3 0 1 1
54 11870 TWR OLD
1054 131500 TWR NEW
# это комментарий, не ребро
not a row
1201
1201 nan 37.0 both 1
1201 55.0 inf both 2
1201 91 37 both 3
1201 55.0 37.0 end 4
1201 55.0 37.0 both xx
1201 55.0 37.0 both 5 Good
1202
1202 5 nope twoway taxiway Z
1204 arrival 24C
1202 5 5 twoway taxiway_g LOOP
1204 ils 06C/24C
1204 arrival
1204 runway 24C
1206 5 5 twoway svc
1204 arrival 06C
1201\t55.30\t37.30\tjunc\t6\tTab Node
1202 5 6 twoway taxiway_a Alpha
1204 arrival 16L,NOPE,16C,16R,34L
1300
1300 55 37 90 dock jets Nowhere
1301 C airline NOPE
15 not-a-stand
1300 55.4 37.4 45.0 gate jets Real
1301 D airline AFL
""")
    assert len(airports) == 1
    apt = airports[0]
    assert {rwy.ident for rwy in apt.runways} == {"06C", "24C"}
    assert {item.kind: item.mhz for item in apt.comms} == {"tower": pytest.approx(131.5)}
    assert [(node.node_id, node.name) for node in apt.taxi_nodes] == [(5, "Good"), (6, "Tab Node")]
    assert len(apt.taxi_edges) == 1
    edge = apt.taxi_edges[0]
    assert edge.name == "Alpha" and edge.width == "A" and edge.oneway is False
    assert [(zone.kind, zone.runways) for zone in edge.zones] == [
        ("arrival", ("16L", "16C", "16R", "34L")),
    ]
    assert [stand.name for stand in apt.stands] == ["Real"]
    assert apt.stands[0].width == "D" and apt.stands[0].airlines == ("AFL",)
    assert "NOPE" not in apt.stands[0].airlines


def test_crlf_file_parses_names_direction_and_zone(tmp_path):
    body = (
        "I\r\n"
        "1200 Version - data cycle 2413, build 1, metadata AptXP1200.\r\n"
        "\r\n"
        "1 10 0 0 UUCR Crlf Field\r\n"
        "# комментарий не ребро\r\n"
        "1201 55.0 37.0 both 0\r\n"
        "1201 55.1 37.1 junc 1 Hold Short\r\n"
        "1202 0 1 oneway taxiway_a A\r\n"
        "1204 arrival 24C, 06C\r\n"
        "1300 55.2 37.2 90.00 gate jets Gate 1\r\n"
        "15 55.3 37.3 10.00 Old Ramp\r\n"
        "1301 C airline AFL\r\n"
        "99\r\n"
    )
    path = tmp_path / "apt.dat"
    path.write_bytes(body.encode("utf-8"))
    airports = list(parse_apt_file(path))
    assert len(airports) == 1
    apt = airports[0]
    assert apt.icao == "UUCR" and apt.name == "Crlf Field"
    assert apt.taxi_nodes[0].name == "" and apt.taxi_nodes[1].name == "Hold Short"
    net = TaxiNetwork.from_airport(apt)
    assert [link.end_id for link in net.outgoing(0)] == [1]
    assert net.outgoing(1) == []
    assert [edge.name for edge in net.active_edges("24C")] == ["A"]
    assert [edge.name for edge in net.active_edges("06C", ("arrival",))] == ["A"]
    assert "Old Ramp" not in {stand.name for stand in apt.stands}
    gate = apt.stands[0]
    assert gate.name == "Gate 1" and gate.width == "C" and gate.airlines == ("AFL",)
    assert "\r" not in gate.name and "\r" not in apt.taxi_nodes[1].name


def test_missing_names_stay_empty_and_do_not_eat_the_previous_field():
    apt = parse_apt_text("""
1 10 0 0 UUNM Missing Names
1201 55.0 -122.3 both 0
1201 55.1 -122.4 dest 1
1202 0 1 twoway taxiway
1202 1 0 oneway taxiway_f
1300 55.2 -122.5 90.00 gate all
1300 55.3 -122.6 270 tie-down props
15 55.4 -122.7 15.50 A8 Run Up
1 10 0 0 UULEG Legacy Only
15 59.8 30.2 270.00 A8 Run Up
1301 E airline AFL
""")
    named, legacy = apt
    assert [node.name for node in named.taxi_nodes] == ["", ""]
    bare, limited = named.taxi_edges
    assert bare.name == "" and bare.width == "" and bare.oneway is False
    assert limited.name == "" and limited.width == "F" and limited.oneway is True
    assert [stand.name for stand in named.stands] == ["", ""]
    assert named.stands[0].equipment == ("all",) and named.stands[0].lon == pytest.approx(-122.5)
    assert named.stands[1].equipment == ("props",) and named.stands[1].ramp_type == "tie-down"
    assert "A8 Run Up" not in {stand.name for stand in named.stands}
    net = TaxiNetwork.from_airport(named)
    assert net.nodes_named("")[0].node_id == 0
    assert net.stand_named("").equipment == ("all",)
    assert [link.end_id for link in net.outgoing(0)] == [1]
    # Двустороннее ребро возвращает на 1→0, одностороннее taxiway_f едет туда же.
    backs = net.outgoing(1)
    assert [link.end_id for link in backs] == [0, 0]
    assert [link.oneway for link in backs] == [False, True]
    assert [link.width for link in backs] == ["", "F"]
    assert legacy.stands[0].name == "A8 Run Up"
    assert legacy.stands[0].width == "" and legacy.stands[0].airlines == ()
    assert legacy.stands[0].heading == pytest.approx(270.0)


def test_oneway_runs_only_from_start_node_to_end_node():
    apt = parse_apt_text("""
1 10 0 0 UUOW Direction
1201 55.0 37.0 both 0
1201 55.01 37.01 junc 1
1201 55.02 37.02 junc 2
1202 0 1 ONEWAY taxiway Alpha
1202 1 2 Twoway taxiway_b Bravo
1202 0 2 oneway runway 09/27
""")[0]
    alpha, bravo, runway = apt.taxi_edges
    assert alpha.oneway is True and alpha.name == "Alpha"
    assert bravo.oneway is False and bravo.width == "B" and bravo.name == "Bravo"
    assert runway.oneway is True and runway.kind == "runway" and runway.name == "09/27"
    net = TaxiNetwork.from_airport(apt)
    assert {link.end_id for link in net.outgoing(0)} == {1, 2}
    assert all(link.oneway for link in net.outgoing(0))
    assert [link.end_id for link in net.outgoing(1)] == [2]
    assert net.outgoing(1)[0].oneway is False
    assert [link.end_id for link in net.outgoing(2)] == [1]
    runway_link = next(link for link in net.outgoing(0) if link.kind == "runway")
    assert runway_link.end_id == 2 and runway_link.oneway
    assert all(link.end_id != 0 for link in net.outgoing(2))


def test_hot_zone_spans_several_edges_and_does_not_leak():
    """Одна и та же 1204 на нескольких рёбрах — одна зона. Чужое ребро в неё не входит.

    1203 и 1205 между 1202 и 1204 зону не переносят. Узел 1201 её закрывает:
    следующий 1204 к предыдущему ребру не клеится. Четыре конца ВПП читаются все.
    """
    apt = parse_apt_text("""
1 10 0 0 UUZX Zones
1201 55.00 37.00 both 0
1201 55.01 37.01 junc 1
1201 55.02 37.02 junc 2
1201 55.03 37.03 junc 3
1201 55.04 37.04 dest 4
1201 55.05 37.05 both 5
1202 0 1 twoway taxiway_c A
1205 55.005 37.005 55.006 37.006
1204 arrival 24C, 06C
1204 ils 24C,06C,25L,07R
1202 1 2 twoway taxiway_c A
1203 55.015 37.015
1204 arrival 24C,06C
1202 2 3 twoway taxiway B
1201 55.06 37.06 junc 6
1204 arrival 06C
1202 3 4 oneway taxiway_d A
1204 arrival 24C
1204 departure 06C
1202 4 5 twoway taxiway C
""")[0]
    first, second, gap, third, clear = apt.taxi_edges
    assert [(zone.kind, zone.runways) for zone in first.zones] == [
        ("arrival", ("24C", "06C")),
        ("ils", ("24C", "06C", "25L", "07R")),
    ]
    assert [(zone.kind, zone.runways) for zone in second.zones] == [
        ("arrival", ("24C", "06C")),
    ]
    assert gap.name == "B" and gap.zones == []
    assert [(zone.kind, zone.runways) for zone in third.zones] == [
        ("arrival", ("24C",)),
        ("departure", ("06C",)),
    ]
    assert clear.name == "C" and clear.zones == []
    net = TaxiNetwork.from_airport(apt)
    assert [edge.name for edge in net.active_edges("24C", ("arrival",))] == ["A", "A", "A"]
    assert [edge.start_id for edge in net.active_edges("06C", ("arrival",))] == [0, 1]
    assert [edge.name for edge in net.active_edges("06C", ("departure",))] == ["A"]
    assert [edge.start_id for edge in net.active_edges("25L", ("ils",))] == [0]
    assert net.active_edges("07R") == [first]
    # Одностороннее третье «A» в зону прибытия 24C входит, обратно по нему не едут.
    assert third.oneway is True
    assert all(link.end_id != 3 for link in net.outgoing(4))


def test_row_15_yields_to_any_1300_and_does_not_swallow_1301():
    airports = parse_apt_text("""
1 10 0 0 UUBOTH Both Formats
15 55.90 37.90 1.00 Before
1300 55.10 37.10 90.00 gate jets New Gate
15 55.80 37.80 2.00 Between
1301 D airline AFL SBI
15 55.70 37.70 3.00 After
1300 this line is not a stand
15 55.60 37.60 4.00 After Bad
1 10 0 0 UUBAD Broken 1300
1300 not-a-coordinate
15 55.20 37.20 10.00 Should Drop
1 10 0 0 UULO Legacy Only
15 59.80 30.20 180.00 Startup Only
1301 C airline AFL
""")
    both, bad, legacy = airports
    assert [stand.name for stand in both.stands] == ["New Gate"]
    gate = both.stands[0]
    assert gate.width == "D" and gate.operations == "airline"
    assert gate.airlines == ("AFL", "SBI") and gate.equipment == ("jets",)
    assert bad.stands == []
    assert [stand.name for stand in legacy.stands] == ["Startup Only"]
    assert legacy.stands[0].width == "" and legacy.stands[0].airlines == ()
    assert legacy.stands[0].ramp_type == "misc"


def test_disabled_backslash_packs_and_empty_graph_replace_whole_airport(tmp_path):
    """Выключенный пакет не перекрывает аэропорт, даже если он первый в ini.

    Пустой граф верхнего пакета стирает нижний вместе с частотами и ВПП.
    Обратные слэши в пути пакета читаются так же, как прямые.
    """
    write_mini_xplane(tmp_path)
    disabled = tmp_path / "Custom Scenery" / "Disabled Pack" / "Earth nav data" / "apt.dat"
    text = disabled.read_text(encoding="utf-8")
    text = text.replace(
        "1054 119000 TWR\n",
        "1054 119000 TWR\n1050 128300 ATIS DISABLED\n",
    )
    text = text.replace(
        "99\n",
        "1 10 0 0 UUDX Only Disabled\n1300 55 37 1 gate all ONLY_DISABLED\n99\n",
    )
    disabled.write_text(text, encoding="utf-8")
    atc_body = "A\n1000\nATCFILE\n\nCONTROLLER\nNAME DISABLED\nFACILITY_ID UUDX\nROLE twr\nICAO UUDX\nFREQ 11900\nCONTROLLER_END\n"
    (disabled.parent / "atc.dat").write_text(atc_body, encoding="utf-8")

    empty = tmp_path / "Custom Scenery" / "Empty Graph" / "Earth nav data"
    empty.mkdir(parents=True)
    (empty / "apt.dat").write_text("""I
1200 Version - data cycle 2413, build 20241123, metadata AptXP1200.

1 630 0 0 UUEE Sheremetyevo
1302 icao_id UUEE
100 60.00 2 0 0.25 1 2 1 06C 55.11111111 37.22222222 0.00 0.00 3 0 1 1 24C 55.33333333 37.44444444 0.00 0.00 3 0 1 1
1054 132250 TWR EMPTY
1050 129000 ATIS EMPTY
99
""", encoding="utf-8")

    named = tmp_path / "Custom Scenery" / "Pack DISABLED In Name" / "Earth nav data"
    named.mkdir(parents=True)
    (named / "apt.dat").write_text("""I
1200 Version - data cycle 2413, build 20241123, metadata AptXP1200.

1 10 0 0 UUNO Name Has Disabled
1300 55.5 37.5 90.00 gate all KEEP
99
""", encoding="utf-8")
    (named / "atc.dat").write_text(
        "A\n1000\nATCFILE\n\nCONTROLLER\nNAME KEPT\nFACILITY_ID UUNO\nROLE twr\nICAO UUNO\nFREQ 11810\nCONTROLLER_END\n",
        encoding="utf-8")

    override = tmp_path / "Custom Scenery" / "Override UUEE" / "Earth nav data" / "apt.dat"
    extra = """
1 80 0 0 UUMM Multi
1302 icao_id UUMM
1201 55.00000000 37.00000000 both 0
1201 55.01000000 37.01000000 junc 1
1201 55.02000000 37.02000000 junc 2
1201 55.03000000 37.03000000 dest 3
1202 0 1 oneway taxiway_a
1205 55.00500000 37.00500000
1204 arrival 24C,06C
1204 ils 24C,06C,25L,07R
1202 1 2 twoway taxiway_b B
1204 arrival 24C
1202 2 3 twoway taxiway C
1300 55.04000000 37.04000000 90.00 gate jets
15 55.05000000 37.05000000 10.00 Old Ramp
1301 C airline AFL
"""
    override.write_text(override.read_text(encoding="utf-8").replace("\n99\n", extra + "99\n"), encoding="utf-8")

    def _win(path: str) -> str:
        return path.replace("/", "\\")

    ini = tmp_path / "Custom Scenery" / "scenery_packs.ini"
    ini.write_text("\n".join([
        "I",
        "1000 Version",
        "SCENERY_PACK_DISABLED " + _win("Custom Scenery/Disabled Pack/"),
        'SCENERY_PACK "' + _win("Custom Scenery/Empty Graph/") + '"',
        'SCENERY_PACK "' + _win("Custom Scenery/Pack DISABLED In Name/") + '"',
        "SCENERY_PACK " + _win("Custom Scenery/Override UUEE/"),
        "SCENERY_PACK " + _win("Global Scenery/Global Airports/"),
    ]) + "\n", encoding="utf-8")
    assert "Custom Scenery\\Empty Graph\\" in ini.read_text(encoding="utf-8")

    labels = [label for label, _path in scenery_apt_files(tmp_path)[0]]
    assert any(label.endswith("Empty Graph") or label.endswith("Empty Graph/") for label in labels)
    assert any("DISABLED In Name" in label for label in labels)
    assert not any(label.endswith("Disabled Pack") or "Disabled Pack" in label for label in labels)
    atc_names = [path.parent.parent.name for path in scenery_atc_files(tmp_path)]
    assert atc_names == ["Pack DISABLED In Name"]

    cache_file = tmp_path / "cache" / "nav.sqlite"
    cache, rebuilt, _sources = ensure_cache(tmp_path, cache_file)
    assert rebuilt and cache_file.is_file()
    assert tmp_path.resolve() in cache_file.resolve().parents
    assert cache.db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()["value"] == "2"

    uuee = cache.taxi_network("UUEE")
    assert uuee is not None
    assert uuee.nodes == {} and uuee.edges == [] and uuee.stands == []
    assert cache.airport("UUDX") is None and cache.taxi_network("UUDX") is None
    assert cache.taxi_network("UUNO").stand_named("KEEP").ramp_type == "gate"
    freqs = cache.frequencies("UUEE")
    assert set(freqs) == {"tower", "atis"}
    assert freqs["tower"][0][0] == pytest.approx(132.250)
    assert freqs["atis"][0][0] == pytest.approx(129.0)
    assert cache.atis_icao(129000) == "UUEE"
    assert cache.atis_icao(128300) is None
    runways = {row["ident"]: row for row in cache.runways("UUEE")}
    assert set(runways) == {"06C", "24C"}
    assert runways["06C"]["lat"] == pytest.approx(55.11111111)
    assert runways["24C"]["lon"] == pytest.approx(37.44444444)
    assert cache.frequencies("ULLI")["tower"][0][0] == pytest.approx(118.7)
    assert cache.taxi_network("UUDD").edges[0].width == "B"

    multi = cache.taxi_network("UUMM")
    assert multi.nodes[0].name == "" and multi.nodes[1].name == ""
    assert [link.end_id for link in multi.outgoing(0)] == [1]
    assert multi.outgoing(0)[0].oneway is True and multi.outgoing(0)[0].width == "A"
    assert multi.outgoing(0)[0].name == ""
    assert [link.end_id for link in multi.outgoing(1)] == [2]
    assert all(link.end_id != 0 for link in multi.outgoing(1))
    assert [edge.start_id for edge in multi.active_edges("24C", ("arrival",))] == [0, 1]
    assert [edge.name for edge in multi.active_edges("06C", ("arrival",))] == [""]
    assert [zone.runways for zone in multi.edges[0].zones if zone.kind == "ils"] == [
        ("24C", "06C", "25L", "07R"),
    ]
    stand = multi.stands[0]
    assert stand.name == "" and stand.width == "C" and stand.airlines == ("AFL",)
    assert all(item.name != "Old Ramp" for item in multi.stands)
    cache.close()
