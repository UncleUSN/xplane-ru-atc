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
from ru_atc.navdata.sources import SCHEMA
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
