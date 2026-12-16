"""Маршрут руления: A*, односторонние рёбра, класс ширины, пересечение ВПП, hold short, выталкивание."""
import math
import time
from pathlib import Path

import pytest

from ru_atc.airspace import angle_diff, bearing_deg, destination, haversine_km
from ru_atc.navdata.cache import ensure_cache
from ru_atc.navdata.parse_apt import (
    AptRunway, AptStand, AptTaxiEdge, AptTaxiNode, AptTaxiZone, TaxiNetwork, parse_apt_file,
    parse_apt_text, width_fits,
)
from ru_atc.navdata.taxi_route import PUSHBACK_M, TaxiRouter, _same_runway
from tests.test_navdata import write_mini_xplane

ROOT = Path(__file__).resolve().parents[1]
FRAGMENT = Path(__file__).resolve().parent / "fixtures" / "uuee_apt_fragment.dat"

# Пороги мини-X-Plane (tests/test_navdata.py, Global Airports / Override).
ULLI_10L = (59.80000000, 30.20000000)
ULLI_28R = (59.80000000, 30.32000000)


def _node(node_id, lat, lon, name=""):
    return AptTaxiNode(node_id, lat, lon, "junc", name)


def _edge(start, end, name, *, oneway=False, kind="taxiway", width="", zones=()):
    return AptTaxiEdge(start, end, oneway, kind, width, name, list(zones))


def _zone(kind, *runways):
    return AptTaxiZone(kind, tuple(runways))


def _stand(lat, lon, heading, name="1"):
    return AptStand(lat, lon, heading, "gate", ("jets",), name)


def _runway(ident, lat, lon, heading):
    return AptRunway(ident, lat, lon, "", lat, lon, heading, 3000.0)


def _router(nodes, edges, stands, runways=(), **kwargs):
    return TaxiRouter(TaxiNetwork("TEST", nodes, edges, stands), runways, **kwargs)


def _shift(lat, lon, bearing, meters):
    return destination(lat, lon, bearing, meters / 1000.0)


def _chain(route):
    assert route.node_ids
    pairs = list(zip(route.node_ids, route.node_ids[1:]))
    assert [(link.start_id, link.end_id) for link in route.links] == pairs
    for link in route.links:
        if link.oneway:
            assert (link.start_id, link.end_id) == (link.edge.start_id, link.edge.end_id)


AIRPORTS = """
1 628 0 0 UUEE Sheremetyevo
1302 icao_id UUEE
100 60.00 2 0 0.25 1 2 1 06C 54.99000000 37.00000000 0 0 3 0 1 1 24C 55.02000000 37.00000000 0 0 3 0 1 1
1201 55.00000000 37.00000000 both 1
1201 55.00300000 37.00000000 junc 2
1201 55.00600000 37.00000000 both 3
1201 55.00900000 37.00000000 both 4
1202 1 2 twoway taxiway_e A
1202 2 3 twoway taxiway_e B
1202 3 4 twoway taxiway A
1204 departure 24C
1204 ils 24C
1202 4 3 oneway runway 06C/24C
1300 54.99980000 37.00010000 180.00 gate jets 1

1 590 0 0 UUDD Domodedovo
1302 icao_id UUDD
100 60.00 2 0 0.25 1 2 1 14R 55.40000000 37.90000000 0 0 3 0 1 1 32L 55.43000000 37.90000000 0 0 3 0 1 1
1201 55.41000000 37.90000000 both 1
1201 55.41300000 37.90000000 junc 2
1201 55.41600000 37.90000000 both 3
1201 55.41900000 37.90000000 both 4
1202 3 1 oneway taxiway_d CUT
1202 1 2 oneway taxiway_d C
1202 2 3 twoway taxiway_d D
1202 3 4 twoway taxiway D
1204 departure 14R
1300 55.40980000 37.90000000 0.00 gate jets 5

1 670 0 0 UUWW Vnukovo
1302 icao_id UUWW
100 60.00 2 0 0.25 1 2 1 06 55.59000000 37.26000000 0 0 3 0 1 1 24 55.62000000 37.26000000 0 0 3 0 1 1
1201 55.60000000 37.26000000 both 1
1201 55.60300000 37.26000000 junc 2
1201 55.60600000 37.26000000 both 3
1201 55.60900000 37.26000000 both 4
1201 55.61200000 37.26000000 both 5
1202 1 2 oneway taxiway M4
1202 2 3 twoway taxiway M4
1202 3 4 twoway taxiway M
1204 departure 24
1202 4 5 oneway taxiway Z
1300 55.59980000 37.26000000 0.00 misc props 2
1300 55.61220000 37.26000000 180.00 gate props 9

1 79 0 0 ULLI Pulkovo
1302 icao_id ULLI
100 60.00 2 0 0.25 1 2 1 10L 59.80000000 30.20000000 0 0 3 0 1 1 28R 59.80000000 30.32000000 0 0 3 0 1 1
100 60.00 2 0 0.25 1 2 1 01L 59.79000000 30.25000000 0 0 3 0 1 1 19R 59.83000000 30.25000000 0 0 3 0 1 1
1201 59.80000000 30.25000000 both 1
1201 59.80300000 30.25000000 junc 2
1201 59.80600000 30.25000000 junc 3
1201 59.80900000 30.25000000 both 4
1201 59.81200000 30.25000000 both 5
1202 1 4 twoway runway 01L/19R SHORTCUT
1202 1 2 twoway taxiway_e A
1202 2 3 twoway taxiway_e A
1204 arrival 01L,19R
1202 3 4 twoway taxiway_e B
1202 4 5 twoway taxiway B
1204 departure 28R
1300 59.79980000 30.25000000 0.00 gate jets 1
"""


def _airports():
    found = {item.icao: item for item in parse_apt_text(AIRPORTS)}
    assert set(found) == {"UUEE", "UUDD", "UUWW", "ULLI"}
    return found


def test_oneway_edge_is_not_taken_backwards():
    """Короткий обратный ход односторонний: путь идёт длинной двусторонней рулёжкой."""
    nodes = [
        _node(1, 55.000, 37.0), _node(2, 55.006, 37.0), _node(3, 55.003, 37.0), _node(4, 55.0033, 37.0),
    ]
    edges = [
        _edge(1, 2, "A"), _edge(2, 3, "A"),
        _edge(3, 1, "SHORT", oneway=True),
        _edge(3, 4, "HOT", zones=(_zone("departure", "24"),)),
    ]
    stand = _stand(54.9998, 37.0, 0.0)
    route = _router(nodes, edges, [stand], [_runway("24", 55.01, 37.0, 0.0)]).to_runway(stand, "24")
    assert route is not None
    _chain(route)
    assert route.node_ids == (1, 2, 3)
    assert route.taxiways == ("A",)
    assert "SHORT" not in route.taxiways
    assert route.hold_shorts[-1].node_id == 3 and route.hold_shorts[-1].role == "destination"


def test_runway_along_is_forbidden_even_when_it_is_shorter():
    """Пустая ширина ребра runway не пускает вдоль полосы, хотя класс A на него «влезает»."""
    lat, lon = 55.0, 37.0
    along = _shift(lat, lon, 90, 500)
    hold = _shift(along[0], along[1], 0, 80)
    end = _shift(hold[0], hold[1], 0, 40)
    detour = _shift(lat, lon, 0, 800)
    apron = _shift(lat, lon, 180, 30)
    nodes = [
        _node(0, *apron), _node(1, lat, lon), _node(2, *along), _node(3, *detour),
        _node(4, *hold), _node(5, *end),
    ]
    edges = [
        _edge(0, 1, "A"),
        _edge(1, 2, "09/27", kind="runway"),
        _edge(2, 4, "B"),
        _edge(1, 3, "A"), _edge(3, 4, "A"),
        _edge(4, 5, "HOT", zones=(_zone("departure", "24C"),)),
    ]
    stand = _stand(*_shift(apron[0], apron[1], 180, 20), 0.0)
    route = _router(
        nodes, edges, [stand], [_runway("09", lat, lon, 90.0), _runway("24C", end[0], end[1], 60.0)],
    ).to_runway(stand, "24C", width="A")
    assert route is not None
    _chain(route)
    assert route.node_ids == (0, 1, 3, 4)
    assert route.taxiways == ("A",)
    assert all(link.kind != "runway" for link in route.links)
    assert route.phrase == "рулите к предварительному старту ВПП 24 центральная по Альфа"
    assert route.phrase_speech == (
        "рулите к предварительному старту вэ пэ пэ двадцать четыре центральная по альфа")


def test_short_aligned_crossing_beats_a_long_taxiway_detour():
    """40 м вдоль оси между Альфа и Браво — пересечение, не повод ехать километр по Z.

    Штраф есть, но он меньше такого объезда. Без Z то же ребро остаётся единственным проездом.
    """
    lat, lon = 55.0, 37.0
    n2 = _shift(lat, lon, 90, 300)
    n3 = _shift(n2[0], n2[1], 90, 40)
    n4 = _shift(n3[0], n3[1], 90, 300)
    end = _shift(n4[0], n4[1], 90, 40)
    far = _shift(lat, lon, 0, 700)
    nodes = [
        _node(1, lat, lon), _node(2, *n2), _node(3, *n3), _node(4, *n4), _node(5, *end), _node(6, *far),
    ]
    runway_edge = _edge(2, 3, "09/27", kind="runway")
    common = [
        _edge(1, 2, "A"),
        runway_edge,
        _edge(3, 4, "B"),
        _edge(4, 5, "HOT", zones=(_zone("departure", "24"),)),
    ]
    runways = [_runway("09", lat, lon, 90.0), _runway("24", end[0], end[1], 90.0)]
    stand = _stand(*_shift(lat, lon, 180, 20), 0.0)
    with_taxi = _router(
        nodes, common + [_edge(1, 6, "Z"), _edge(6, 3, "Z")], [stand], runways,
    ).to_runway(stand, "24")
    assert with_taxi is not None
    assert [link.kind for link in with_taxi.links].count("runway") == 1
    assert "Z" not in with_taxi.taxiways
    only_runway = _router(nodes, common, [stand], runways).to_runway(stand, "24")
    assert only_runway is not None
    assert [link.kind for link in only_runway.links].count("runway") == 1
    assert only_runway.taxiways == ("A", "B")


def test_two_runway_edges_in_a_row_are_not_a_crossing():
    """Два коротких куска осевой подряд — уже руление вдоль. Берётся объезд по рулёжке."""
    lat, lon = 55.0, 37.0
    n1 = _shift(lat, lon, 0, 400)
    n2 = _shift(n1[0], n1[1], 90, 40)
    n3 = _shift(n2[0], n2[1], 90, 40)
    stub = _shift(n2[0], n2[1], 0, 30)
    bend = _shift(n1[0], n1[1], 0, 250)
    hold = _shift(n3[0], n3[1], 90, 400)
    runway_end = _shift(hold[0], hold[1], 0, 40)
    nodes = [
        _node(1, lat, lon), _node(2, *n1), _node(3, *n2), _node(4, *n3),
        _node(5, *stub), _node(6, *bend), _node(7, *hold), _node(8, *runway_end),
    ]
    edges = [
        _edge(1, 2, "A"),
        _edge(2, 3, "09/27", kind="runway"),
        _edge(3, 4, "09/27", kind="runway"),
        _edge(3, 5, "STUB"),
        _edge(2, 6, "C"), _edge(6, 4, "C"),
        _edge(4, 7, "B"),
        _edge(7, 8, "HOT", zones=(_zone("departure", "24"),)),
    ]
    stand = _stand(*_shift(lat, lon, 180, 20), 0.0)
    route = _router(
        nodes, edges, [stand], [_runway("09", lat, lon, 90.0), _runway("24", runway_end[0], runway_end[1], 0.0)],
    ).to_runway(stand, "24")
    assert route is not None
    _chain(route)
    assert all(link.kind != "runway" for link in route.links)
    assert route.taxiways == ("A", "C", "B")
    assert route.node_ids[-1] == 7


def test_hold_short_end_follows_the_direction_of_travel():
    """Одна и та же зона 1204: с запада держим западный конец, с востока — восточный."""
    nodes = [
        _node(1, 55.0, 37.000), _node(2, 55.0, 37.005),
        _node(3, 55.0, 37.006), _node(4, 55.0, 37.011),
    ]
    edges = [
        _edge(1, 2, "A"),
        _edge(2, 3, "HOT", zones=(_zone("departure", "24C"), _zone("ils", "24C"))),
        _edge(3, 4, "B"),
    ]
    west = _stand(55.0, 36.9997, 90.0, "W")
    east = _stand(55.0, 37.0113, 270.0, "E")
    router = _router(nodes, edges, [west, east], [_runway("24C", 55.01, 37.0055, 360.0)])
    to_west = router.to_runway(west, "24C")
    to_east = router.to_runway(east, "24C")
    assert to_west is not None and to_east is not None
    assert to_west.node_ids == (1, 2)
    assert to_east.node_ids == (4, 3)
    assert to_west.hold_shorts[-1].node_id == 2
    assert to_east.hold_shorts[-1].node_id == 3
    assert all(link.name != "HOT" for link in to_west.links + to_east.links)
    assert to_west.phrase == "рулите к предварительному старту ВПП 24 центральная по Альфа"
    assert to_east.taxiways == ("B",)


def test_width_class_picks_a_wider_taxiway_or_fails():
    nodes = [
        _node(1, 55.0, 37.0), _node(2, 55.003, 37.0), _node(3, 55.006, 37.0),
        _node(4, 55.003, 37.008), _node(5, 55.0063, 37.0),
    ]
    edges = [
        _edge(1, 2, "C", width="C"), _edge(2, 3, "C", width="C"),
        _edge(1, 4, "E", width="E"), _edge(4, 3, "E", width="E"),
        _edge(3, 5, "HOT", zones=(_zone("departure", "24"),)),
    ]
    stand = _stand(54.9998, 37.0, 0.0)
    router = _router(nodes, edges, [stand], [_runway("24", 55.02, 37.0, 0.0)])
    narrow = router.to_runway(stand, "24", width="C")
    wide = router.to_runway(stand, "24", width="D")
    assert narrow is not None and narrow.taxiways == ("C",)
    assert wide is not None and wide.taxiways == ("E",)
    assert wide.distance_m > narrow.distance_m
    assert router.to_runway(stand, "24", width="F") is None


def test_stand_joins_a_reachable_node_not_the_dead_end_in_front():
    nodes = [
        _node(1, 55.0003, 37.0),
        _node(2, 55.0, 37.002),
        _node(3, 55.004, 37.002),
        _node(4, 55.0043, 37.002),
    ]
    edges = [
        _edge(2, 3, "A"),
        _edge(3, 4, "HOT", zones=(_zone("departure", "24"),)),
    ]
    stand = _stand(55.0, 37.0, 90.0)
    route = _router(nodes, edges, [stand], [_runway("24", 55.01, 37.002, 0.0)]).to_runway(stand, "24")
    assert route is not None
    assert route.join_node_id == 2
    assert 1 not in route.node_ids
    assert route.pushback is None
    assert route.points[0].role == "stand"


def test_pushback_when_the_nose_points_away_from_the_node():
    lat, lon = 55.0, 37.0
    node = _shift(lat, lon, 180, 80)
    hold = _shift(node[0], node[1], 180, 400)
    end = _shift(hold[0], hold[1], 180, 40)
    nodes = [_node(1, *node), _node(2, *hold), _node(3, *end)]
    edges = [_edge(1, 2, "A"), _edge(2, 3, "HOT", zones=(_zone("departure", "24"),))]
    stand = _stand(lat, lon, 0.0)
    route = _router(nodes, edges, [stand], [_runway("24", end[0], end[1], 180.0)]).to_runway(stand, "24")
    assert route is not None and route.pushback is not None
    expected = _shift(lat, lon, 180, PUSHBACK_M)
    assert route.pushback.distance_m == pytest.approx(PUSHBACK_M)
    assert (route.pushback.lat, route.pushback.lon) == pytest.approx(expected)
    assert route.pushback.motion_heading == pytest.approx(180.0)
    assert route.pushback.nose_heading == pytest.approx(0.0)
    assert route.pushback.end_heading == pytest.approx(180.0, abs=1.0)
    assert [point.role for point in route.points[:2]] == ["stand", "pushback"]


def test_pushback_stops_at_a_node_that_lies_just_behind():
    lat, lon = 55.0, 37.0
    node = _shift(lat, lon, 180, 30)
    hold = _shift(node[0], node[1], 180, 400)
    end = _shift(hold[0], hold[1], 180, 40)
    nodes = [_node(1, *node), _node(2, *hold), _node(3, *end)]
    edges = [_edge(1, 2, "A"), _edge(2, 3, "HOT", zones=(_zone("departure", "24"),))]
    stand = _stand(lat, lon, 0.0)
    route = _router(nodes, edges, [stand], [_runway("24", end[0], end[1], 180.0)]).to_runway(stand, "24")
    assert route is not None and route.pushback is not None
    assert route.pushback.distance_m == pytest.approx(30.0, abs=0.5)
    assert haversine_km(route.pushback.lat, route.pushback.lon, node[0], node[1]) * 1000 < 1.0


def test_no_pushback_when_the_nose_already_points_at_the_node():
    lat, lon = 55.0, 37.0
    node = _shift(lat, lon, 180, 40)
    hold = _shift(node[0], node[1], 180, 400)
    end = _shift(hold[0], hold[1], 180, 40)
    nodes = [_node(1, *node), _node(2, *hold), _node(3, *end)]
    edges = [_edge(1, 2, "M4"), _edge(2, 3, "HOT", zones=(_zone("departure", "24"),))]
    stand = _stand(lat, lon, 180.0)
    route = _router(nodes, edges, [stand], [_runway("24", end[0], end[1], 180.0)]).to_runway(stand, "24")
    assert route is not None
    assert route.pushback is None
    assert [point.role for point in route.points[:2]] == ["stand", "taxi"]
    assert route.phrase.endswith("по Майк 4")
    assert route.phrase_speech.endswith("по майк четыре")


def test_inbound_avoids_the_arrival_runway_and_names_the_stand():
    nodes = [
        _node(1, 55.0, 37.0), _node(2, 55.003, 37.0), _node(3, 55.006, 37.0),
        _node(4, 55.0, 37.01), _node(6, 55.0064, 37.0),
    ]
    edges = [
        _edge(1, 3, "06/24", kind="runway"),
        _edge(1, 2, "A"), _edge(2, 3, "B"), _edge(3, 6, "B"),
    ]
    stand = _stand(55.0066, 37.0, 0.0, "12")
    route = _router(
        nodes, edges, [stand], [_runway("06", 55.0, 37.0, 60.0), _runway("24", 55.01, 37.0, 240.0)],
    ).to_stand(1, stand, arrival_runway="24")
    assert route is not None
    _chain(route)
    assert route.node_ids == (1, 2, 3, 6)
    assert all(link.kind != "runway" for link in route.links)
    assert route.taxiways == ("A", "B")
    assert route.pushback is None
    assert route.points[-1].role == "stand"
    assert route.phrase == "рулите на стоянку 12 по Альфа, Браво"
    assert route.phrase_speech == "рулите на стоянку двенадцать по альфа, браво"
    assert route.hold_shorts == ()


def test_unknown_stand_or_runway_has_no_route():
    nodes = [_node(1, 55.0, 37.0), _node(2, 55.003, 37.0)]
    edges = [_edge(1, 2, "A")]
    stand = _stand(54.9998, 37.0, 0.0, "1")
    router = _router(nodes, edges, [stand])
    assert router.to_runway("нет", "24") is None
    assert router.to_runway(stand, "24") is None
    assert router.to_runway(stand, "") is None
    assert router.to_stand(9, stand) is None


def test_four_airports_stand_to_runway():
    airports = _airports()

    uuee = TaxiRouter.from_airport(airports["UUEE"]).to_runway("1", "24C")
    assert uuee is not None
    _chain(uuee)
    assert uuee.node_ids == (1, 2, 3)
    assert uuee.taxiways == ("A", "B")
    assert uuee.hold_shorts[-1].node_id == 3 and uuee.hold_shorts[-1].runway == "24C"
    assert all(link.kind != "runway" for link in uuee.links)
    assert uuee.pushback is not None and uuee.pushback.nose_heading == pytest.approx(180.0)
    assert uuee.pushback.motion_heading == pytest.approx(0.0)
    assert uuee.phrase == "рулите к предварительному старту ВПП 24 центральная по Альфа, Браво"
    assert uuee.phrase_speech == (
        "рулите к предварительному старту вэ пэ пэ двадцать четыре центральная по альфа, браво")
    # 06C — другой конец. Зона 24C его предварительным не становится:
    # у 06C своей зоны нет, держим ближайший к её порогу узел и на осевую не выезжаем.
    opposite = TaxiRouter.from_airport(airports["UUEE"]).to_runway("1", "06C")
    assert opposite is not None and opposite.node_ids[-1] == 1
    assert all(link.kind != "runway" for link in opposite.links)
    assert TaxiRouter.from_airport(airports["UUEE"]).to_runway("1", "24C", width="F") is None

    uddd = TaxiRouter.from_airport(airports["UUDD"]).to_runway("5", "14R", width="C")
    assert uddd is not None
    _chain(uddd)
    assert uddd.node_ids == (1, 2, 3)
    assert uddd.taxiways == ("C", "D")
    assert "CUT" not in uddd.taxiways
    assert uddd.hold_shorts[-1].node_id == 3
    assert TaxiRouter.from_airport(airports["UUDD"]).to_runway("5", "14R", width="E") is None

    uuww = TaxiRouter.from_airport(airports["UUWW"])
    forward = uuww.to_runway("2", "24")
    assert forward is not None
    _chain(forward)
    assert forward.node_ids == (1, 2, 3)
    assert forward.taxiways == ("M4",)
    assert forward.phrase.endswith("по Майк 4")
    assert forward.phrase_speech.endswith("по майк четыре")
    assert uuww.to_runway("9", "24") is None

    ulli = TaxiRouter.from_airport(airports["ULLI"]).to_runway("1", "28R")
    assert ulli is not None
    _chain(ulli)
    # Узел 1 сидит на ребре runway SHORTCUT, поэтому подвод — со следующего узла рулёжки.
    assert ulli.node_ids == (2, 3, 4)
    assert ulli.taxiways == ("A", "B")
    assert all(link.kind != "runway" for link in ulli.links)
    crossing = [item for item in ulli.hold_shorts if item.role == "crossing"]
    assert len(crossing) == 1 and crossing[0].node_id == 2 and crossing[0].runway == "01L"
    assert ulli.hold_shorts[-1].node_id == 4 and ulli.hold_shorts[-1].role == "destination"
    assert ulli.phrase == (
        "рулите к предварительному старту ВПП 28 правая по Альфа, "
        "перед ВПП 01 левая ожидать, Браво")
    assert ulli.phrase_speech == (
        "рулите к предварительному старту вэ пэ пэ двадцать восемь правая по альфа, "
        "перед вэ пэ пэ ноль один левая ожидать, браво")


def test_uuee_fragment_joins_the_named_stop():
    """Фрагмент apt.dat: один узел 06C/24C_stop у порога 24C, рёбер нет."""
    airport = list(parse_apt_file(FRAGMENT))[0]
    router = TaxiRouter.from_airport(airport)
    stop = router.network.nodes_named("06C/24C_stop")[0]
    for name in ("1", "12"):
        route = router.to_runway(name, "24C")
        assert route is not None
        assert route.node_ids == (stop.node_id,)
        assert route.join_node_id == stop.node_id
        assert route.links == () and route.taxiways == ()
        assert route.hold_shorts[-1].role == "destination"
        assert route.phrase == "рулите к предварительному старту ВПП 24 центральная"
        assert route.phrase_speech == (
            "рулите к предварительному старту вэ пэ пэ двадцать четыре центральная")
        stand = router.network.stand_named(name)
        bearing = bearing_deg(stand.lat, stand.lon, stop.lat, stop.lon)
        if angle_diff(stand.heading, bearing) > 90.0:
            assert route.pushback is not None
        else:
            assert route.pushback is None
    assert router.to_runway("1", "27L") is None


def test_sample_cache_routes_for_uuee_uudd_uuww_ulli(tmp_path):
    """Учебное дерево X-Plane: UUEE из перекрытия, ULLI/UUDD/UUWW из Global Airports."""
    write_mini_xplane(tmp_path)
    cache, _rebuilt, _sources = ensure_cache(tmp_path, tmp_path / "cache" / "nav.sqlite")

    def runways_of(icao):
        rows = []
        for row in cache.runways(icao):
            rows.append(AptRunway(
                row["ident"], row["lat"], row["lon"], row["opposite"] or "",
                0.0, 0.0, row["heading_true"] or 0.0, row["length_m"] or 0.0))
        return rows

    uuee_net = cache.taxi_network("UUEE")
    uuee = TaxiRouter(uuee_net, runways_of("UUEE"))
    # В учебном UUEE оба узла лежат на ребре runway 7↔8, подводить стоянку некуда.
    assert uuee.to_runway("1", "24C", width="C") is None
    assert uuee.to_runway("12", "06C") is None
    assert uuee.to_runway("1", "24C", width="E") is None

    ulli_net = cache.taxi_network("ULLI")
    ulli = TaxiRouter(ulli_net, runways_of("ULLI"))

    def closest(lat, lon):
        return min(ulli_net.nodes.values(), key=lambda node: haversine_km(node.lat, node.lon, lat, lon)).node_id

    to_28 = ulli.to_runway("1", "28R")
    to_10 = ulli.to_runway("1", "10L")
    assert to_28 is not None and to_28.node_ids[-1] == closest(*ULLI_28R) == 1
    assert to_10 is not None and to_10.node_ids[-1] == closest(*ULLI_10L) == 0
    assert all(link.kind != "runway" for link in to_28.links + to_10.links)

    uddd_net = cache.taxi_network("UUDD")
    node0 = next(node for node in uddd_net.nodes.values() if node.node_id == 0)
    uddd = TaxiRouter(uddd_net, [_runway("14R", node0.lat, node0.lon, 140.0)])
    uddd_route = uddd.to_runway("1", "14R")
    assert uddd_route is not None
    _chain(uddd_route)
    assert uddd_route.node_ids[-1] == 0
    assert all(width_fits(link.width, "") for link in uddd_route.links)
    limited = uddd.to_runway("1", "14R", width="C")
    if limited is not None:
        assert all(width_fits(link.width, "C") for link in limited.links)

    uuww_net = cache.taxi_network("UUWW")
    node1 = next(node for node in uuww_net.nodes.values() if node.node_id == 1)
    uuww = TaxiRouter(uuww_net, [_runway("24", node1.lat, node1.lon, 240.0)])
    uuww_route = uuww.to_runway("2", "24")
    assert uuww_route is not None
    _chain(uuww_route)
    # Узлы 0 и 1 стоят ближе 80 м друг к другу, поэтому оба годятся как предварительный.
    assert uuww_route.node_ids[-1] in (0, 1)
    assert uuww_route.stand_name == "2"
    assert all(link.kind != "runway" for link in uuww_route.links)
    cache.close()


def test_opposite_runway_end_is_not_the_hold_short():
    """Зона 06C ближе стоянки, но вылет с 24C кончается у зоны 24C, не у противоположного конца."""
    lat, lon = 55.0, 37.0
    north = _shift(lat, lon, 0, 200)
    north_end = _shift(north[0], north[1], 0, 40)
    south = _shift(lat, lon, 180, 800)
    south_end = _shift(south[0], south[1], 180, 40)
    nodes = [
        _node(1, lat, lon), _node(2, *north), _node(3, *north_end),
        _node(4, *south), _node(5, *south_end),
    ]
    edges = [
        _edge(1, 2, "N"),
        _edge(2, 3, "HOT06", zones=(_zone("departure", "06C"),)),
        _edge(1, 4, "S"),
        _edge(4, 5, "HOT24", zones=(_zone("departure", "24C"),)),
    ]
    stand = _stand(*_shift(lat, lon, 180, 20), 0.0)
    router = _router(nodes, edges, [stand], [
        _runway("06C", north_end[0], north_end[1], 0.0),
        _runway("24C", south_end[0], south_end[1], 180.0),
    ])
    to_24 = router.to_runway(stand, "24C")
    to_06 = router.to_runway(stand, "06C")
    assert to_24 is not None and to_06 is not None
    assert to_24.node_ids[-1] == 4 and to_24.taxiways == ("S",)
    assert to_06.node_ids[-1] == 2 and to_06.taxiways == ("N",)
    assert to_24.hold_shorts[-1].runway == "24C"
    assert to_06.hold_shorts[-1].runway == "06C"


def test_ils_zone_at_the_far_end_does_not_replace_the_departure_hold():
    """Зона ILS у противоположного конца не обрывает маршрут: предварительный — у порога 24C."""
    lat, lon = 55.0, 37.0
    near = _shift(lat, lon, 0, 180)
    near_end = _shift(near[0], near[1], 0, 40)
    far = _shift(lat, lon, 180, 900)
    far_end = _shift(far[0], far[1], 180, 40)
    nodes = [
        _node(1, lat, lon), _node(2, *near), _node(3, *near_end),
        _node(4, *far), _node(5, *far_end),
    ]
    edges = [
        _edge(1, 2, "A"),
        _edge(2, 3, "A", zones=(_zone("ils", "24C"),)),
        _edge(3, 4, "B"),
        _edge(4, 5, "DEP", zones=(_zone("departure", "24C"),)),
    ]
    stand = _stand(*_shift(lat, lon, 180, 15), 0.0)
    route = _router(
        nodes, edges, [stand], [_runway("24C", far_end[0], far_end[1], 180.0)],
    ).to_runway(stand, "24C")
    assert route is not None
    _chain(route)
    assert route.node_ids[-1] == 4
    assert "DEP" not in route.taxiways
    assert route.taxiways == ("A", "B")
    assert route.distance_m < 5000


def test_runway_node_is_not_a_hold_short_without_a_zone():
    """Без 1204 предварительный — узел рулёжки у порога, а не первый узел осевой."""
    lat, lon = 55.0, 37.0
    cross = _shift(lat, lon, 90, 400)
    along = _shift(cross[0], cross[1], 90, 700)
    thr = _shift(along[0], along[1], 90, 40)
    side = _shift(along[0], along[1], 0, 70)
    parallel = _shift(lat, lon, 0, 250)
    nodes = [
        _node(1, lat, lon), _node(2, *cross), _node(3, *along), _node(4, *side),
        _node(5, *parallel),
    ]
    edges = [
        _edge(1, 2, "A"),
        _edge(2, 3, "09/27", kind="runway"),
        _edge(1, 5, "P"),
        _edge(5, 4, "P"),
        _edge(4, 3, "B"),
    ]
    stand = _stand(*_shift(lat, lon, 270, 20), 90.0)
    route = _router(
        nodes, edges, [stand], [_runway("09", lat, lon, 90.0), _runway("27", thr[0], thr[1], 270.0)],
    ).to_runway(stand, "27")
    assert route is not None
    _chain(route)
    assert all(link.kind != "runway" for link in route.links)
    assert route.node_ids[-1] == 4
    assert 2 not in route.node_ids
    assert route.taxiways == ("P",)


def test_second_crossing_after_short_taxiway_segments():
    """Узлы рулёжки ближе 100 м не оставляют борт «на полосе»: второе пересечение берётся."""
    lat, lon = 55.0, 37.0
    a = (lat, lon)
    b = _shift(*a, 90, 80)
    c = _shift(*b, 90, 40)
    d = _shift(*c, 90, 40)
    e = _shift(*d, 90, 40)
    f = _shift(*e, 90, 40)
    g = _shift(*f, 90, 200)
    end = _shift(*g, 90, 40)
    far = _shift(*a, 0, 1600)
    far2 = _shift(*g, 0, 1600)
    nodes = [
        _node(1, *a), _node(2, *b), _node(3, *c), _node(4, *d), _node(5, *e),
        _node(6, *f), _node(7, *g), _node(8, *end), _node(9, *far), _node(10, *far2),
    ]
    edges = [
        _edge(1, 2, "A"),
        _edge(2, 3, "09/27", kind="runway"),
        _edge(3, 4, "B"),
        _edge(4, 5, "B"),
        _edge(5, 6, "01/19", kind="runway"),
        _edge(6, 7, "C"),
        _edge(7, 8, "HOT", zones=(_zone("departure", "24"),)),
        _edge(1, 9, "Z"), _edge(9, 10, "Z"), _edge(10, 7, "Z"),
    ]
    stand = _stand(*_shift(*a, 270, 25), 90.0)
    route = _router(nodes, edges, [stand], [
        # Оси 09 и 01 смотрят на север, рёбра идут на восток: это пересечение, не проезд вдоль.
        _runway("09", a[0], a[1], 0.0),
        _runway("01", e[0], e[1], 0.0),
        _runway("24", end[0], end[1], 90.0),
    ]).to_runway(stand, "24")
    assert route is not None
    _chain(route)
    assert route.join_node_id == 1
    assert [link.kind for link in route.links].count("runway") == 2
    assert "Z" not in route.taxiways
    crossings = [item for item in route.hold_shorts if item.role == "crossing"]
    assert [item.node_id for item in crossings] == [2, 5]
    assert route.hold_shorts[-1].node_id == 7 and route.hold_shorts[-1].role == "destination"
    assert route.phrase == (
        "рулите к предварительному старту ВПП 24 по Альфа, "
        "перед ВПП 09 ожидать, Браво, перед ВПП 01 ожидать, Чарли")


def test_stand_joins_the_nearest_node_not_one_closer_to_the_runway():
    """Прямая до дальнего узла короче пути по графу, но подвод остаётся к ближайшему."""
    lat, lon = 55.0, 37.0
    near = _shift(lat, lon, 90, 30)
    far = _shift(lat, lon, 90, 160)
    hold = _shift(far[0], far[1], 90, 40)
    nodes = [_node(1, *near), _node(2, *far), _node(3, *hold)]
    edges = [
        _edge(1, 2, "A"),
        _edge(2, 3, "HOT", zones=(_zone("departure", "24"),)),
    ]
    stand = _stand(lat, lon, 90.0)
    route = _router(nodes, edges, [stand], [_runway("24", hold[0], hold[1], 90.0)]).to_runway(stand, "24")
    assert route is not None
    assert route.join_node_id == 1
    assert route.node_ids[0] == 1
    assert route.pushback is None
    assert route.distance_m < 1000
    assert route.taxiways == ("A",)


def test_dead_end_inside_the_join_radius_does_not_hide_the_network():
    """Тупик в 40 м не отменяет рулёжку в 250 м: она уже за пределом 200 м, но достижима."""
    lat, lon = 55.0, 37.0
    dead = _shift(lat, lon, 0, 40)
    real = _shift(lat, lon, 180, 250)
    hold = _shift(real[0], real[1], 180, 300)
    end = _shift(hold[0], hold[1], 180, 40)
    nodes = [_node(1, *dead), _node(2, *real), _node(3, *hold), _node(4, *end)]
    edges = [
        _edge(2, 3, "A"),
        _edge(3, 4, "HOT", zones=(_zone("departure", "24"),)),
    ]
    stand = _stand(lat, lon, 180.0)
    route = _router(nodes, edges, [stand], [_runway("24", end[0], end[1], 180.0)]).to_runway(stand, "24")
    assert route is not None
    assert route.join_node_id == 2
    assert 1 not in route.node_ids
    assert route.taxiways == ("A",)
    assert route.distance_m < 2000


def test_inbound_crosses_the_arrival_runway_instead_of_failing():
    """Полосу прибытия нельзя занять вдоль, но короткий переход на другую сторону разрешён."""
    lat, lon = 55.0, 37.0
    far_side = _shift(lat, lon, 90, 45)
    onward = _shift(far_side[0], far_side[1], 90, 180)
    stand_at = _shift(onward[0], onward[1], 90, 25)
    nodes = [_node(1, lat, lon), _node(2, *far_side), _node(3, *onward)]
    edges = [
        _edge(1, 2, "06/24", kind="runway"),
        _edge(2, 3, "A"),
    ]
    stand = _stand(*stand_at, 270.0, "G4")
    route = _router(nodes, edges, [stand], [
        _runway("06", lat, lon, 0.0),
        _runway("24", onward[0], onward[1], 180.0),
    ]).to_stand(1, stand, arrival_runway="24")
    assert route is not None
    _chain(route)
    assert [link.kind for link in route.links] == ["runway", "taxiway"]
    assert route.taxiways == ("A",)
    assert route.points[-1].role == "stand"
    assert route.phrase == "рулите на стоянку G4 по Альфа"
    assert "г" in route.phrase_speech and "четыре" in route.phrase_speech
    assert route.phrase_speech.startswith("рулите на стоянку")


def test_route_on_a_uuee_sized_graph_stays_fast():
    """Сетка порядка UUEE/UUDD: тысячи узлов, односторонний проезд, класс ширины, без езды вдоль ВПП."""
    rows, cols = 40, 80
    step = 55.0
    origin_lat, origin_lon = 55.0, 37.0
    runway_row = 20
    wide_row = runway_row - 2

    def at(row, col):
        return _shift(*_shift(origin_lat, origin_lon, 0, row * step), 90, col * step)

    def nid(row, col):
        return row * cols + col

    nodes = [_node(nid(row, col), *at(row, col)) for row in range(rows) for col in range(cols)]
    edges = []
    for row in range(rows):
        for col in range(cols):
            here = nid(row, col)
            if col + 1 < cols:
                if row == wide_row and col == 2:
                    continue
                if row == runway_row:
                    edges.append(_edge(here, nid(row, col + 1), "06C/24C", kind="runway"))
                else:
                    # Узкая рулёжка прямо у полосы короче не становится: класс D на неё не влезает.
                    width = "C" if row == runway_row - 1 else "E"
                    edges.append(_edge(here, nid(row, col + 1), "A", width=width))
            if row + 1 < rows:
                if col == 1:
                    # Только на юг: вылетать на север по этому ряду нельзя.
                    edges.append(_edge(nid(row + 1, col), here, "B", oneway=True, width="E"))
                else:
                    edges.append(_edge(here, nid(row + 1, col), "B", width="E"))
    hold_col = cols - 2
    edges.append(_edge(
        nid(runway_row - 1, hold_col), nid(runway_row, hold_col), "HOT",
        zones=(_zone("departure", "24C"), _zone("ils", "24C")),
    ))
    # Зона ILS у западного порога лежит на пути и не должна оборвать маршрут.
    edges.append(_edge(
        nid(wide_row, 2), nid(wide_row, 3), "A",
        zones=(_zone("ils", "24C"),),
    ))
    thr = at(runway_row, cols - 1)
    start = at(1, 1)
    stand = _stand(*_shift(start[0], start[1], 180, 20), 0.0)
    router = _router(nodes, edges, [stand], [
        _runway("06C", at(runway_row, 0)[0], at(runway_row, 0)[1], 270.0),
        _runway("24C", thr[0], thr[1], 90.0),
    ])
    started = time.perf_counter()
    route = router.to_runway(stand, "24C", width="D")
    elapsed = time.perf_counter() - started
    assert route is not None
    _chain(route)
    assert elapsed < 1.5
    assert route.hold_shorts[-1].role == "destination"
    assert route.hold_shorts[-1].node_id == nid(runway_row - 1, hold_col)
    assert all(link.kind != "runway" for link in route.links)
    assert all(width_fits(link.width, "D") for link in route.links)
    assert route.distance_m < 20000
    assert route.phrase.startswith("рулите к предварительному старту ВПП 24 центральная по ")
    assert "альфа" in route.phrase_speech


def test_hold_stays_on_the_taxiway_when_the_runway_edge_is_also_hot():
    """Зона 1204 на осевой не делает предварительным дальний узел полосы.

    Ближе к порогу есть рулёжка с той же зоной. Путь через осевую короче,
    но заканчивается на рулёжном конце у порога, не на осевой.
    """
    lat, lon = 55.0, 37.0
    threshold = (lat, lon)
    rwy_near = _shift(lat, lon, 180, 80)
    rwy_far = _shift(lat, lon, 180, 800)
    taxi_near = _shift(rwy_near[0], rwy_near[1], 90, 110)
    taxi_far = _shift(rwy_far[0], rwy_far[1], 90, 110)
    bend = _shift(taxi_far[0], taxi_far[1], 90, 400)
    stand_at = _shift(taxi_far[0], taxi_far[1], 180, 30)
    nodes = [
        _node(1, *rwy_far), _node(2, *rwy_near), _node(3, *taxi_far), _node(4, *taxi_near),
        _node(5, *bend), _node(6, *stand_at),
    ]
    edges = [
        _edge(1, 2, "06/24", kind="runway", zones=(_zone("departure", "24"),)),
        _edge(1, 3, "G4", zones=(_zone("departure", "24"),)),
        _edge(2, 4, "G5", zones=(_zone("departure", "24"),)),
        _edge(6, 3, "A"),
        _edge(3, 5, "B"), _edge(5, 4, "B"),
    ]
    opposite = _shift(lat, lon, 180, 3500)
    stand = _stand(*stand_at, 0.0)
    route = _router(nodes, edges, [stand], [
        _runway("24", threshold[0], threshold[1], 0.0),
        _runway("06", opposite[0], opposite[1], 180.0),
    ]).to_runway(stand, "24")
    assert route is not None
    _chain(route)
    assert route.node_ids[-1] == 4
    assert 1 not in route.node_ids and 2 not in route.node_ids
    assert all(link.kind != "runway" for link in route.links)


def test_phrase_puts_the_taxiway_before_a_hold_on_an_unnamed_edge():
    lat, lon = 55.0, 37.0
    n2 = _shift(lat, lon, 90, 200)
    n3 = _shift(n2[0], n2[1], 90, 80)
    n4 = _shift(n3[0], n3[1], 90, 250)
    end = _shift(n4[0], n4[1], 90, 40)
    nodes = [_node(1, lat, lon), _node(2, *n2), _node(3, *n3), _node(4, *n4), _node(5, *end)]
    edges = [
        _edge(1, 2, ""),
        _edge(2, 3, "", zones=(_zone("arrival", "10L"),)),
        _edge(3, 4, "B"),
        _edge(4, 5, "HOT", zones=(_zone("departure", "28L"),)),
    ]
    stand = _stand(*_shift(lat, lon, 270, 20), 90.0)
    route = _router(nodes, edges, [stand], [
        _runway("10L", n2[0], n2[1], 100.0),
        _runway("28L", end[0], end[1], 280.0),
    ]).to_runway(stand, "28L")
    assert route is not None
    assert route.phrase == (
        "рулите к предварительному старту ВПП 28 левая по Браво, "
        "перед ВПП 10 левая ожидать, Браво")
    assert route.phrase.index("по Браво") < route.phrase.index("перед ВПП 10")


def test_stand_does_not_join_a_centerline_node_that_has_a_taxiway_spur():
    """Осевая с одним односторонним выездом — не подвод, даже если она ближе.

    Как узел 75 в ULLI: рёбра 74–75 и 75–76 это ВПП, 75→68 это рулёжка.
    Узел на полотне без ребра runway тоже не подвод.
    """
    lat, lon = 55.0, 37.0
    center = _shift(lat, lon, 0, 80)
    center_south = _shift(center[0], center[1], 180, 400)
    center_north = _shift(center[0], center[1], 0, 400)
    spur = _shift(center[0], center[1], 0, 500)
    on_pavement = _shift(lat, lon, 0, 120)
    on_pavement = _shift(on_pavement[0], on_pavement[1], 90, 20)
    taxi = _shift(lat, lon, 180, 450)
    hold = _shift(taxi[0], taxi[1], 180, 300)
    end = _shift(hold[0], hold[1], 180, 40)
    opposite = _shift(lat, lon, 0, 3000)
    nodes = [
        _node(74, *center_south), _node(75, *center), _node(76, *center_north),
        _node(68, *spur), _node(99, *on_pavement),
        _node(12, *taxi), _node(13, *hold), _node(14, *end),
    ]
    edges = [
        _edge(74, 75, "10L/28R", kind="runway"),
        _edge(75, 76, "10L/28R", kind="runway"),
        _edge(75, 68, "B4", oneway=True),
        _edge(99, 68, "B4"),
        _edge(12, 13, "A"),
        _edge(13, 14, "HOT", zones=(_zone("departure", "10L"),)),
    ]
    stand = _stand(lat, lon, 180.0, "407")
    route = _router(nodes, edges, [stand], [
        _runway("10L", lat, lon, 0.0),
        AptRunway("28R", opposite[0], opposite[1], "10L", lat, lon, 180.0, 3000.0),
    ]).to_runway(stand, "10L")
    assert route is not None
    assert route.join_node_id == 12
    assert 75 not in route.node_ids and 99 not in route.node_ids
    assert all(link.kind != "runway" for link in route.links)


def test_ulli_does_not_taxi_along_10l_between_b10_and_b3():
    """Стоянка 301 к 10R не занимает осевую 77→76: рядом есть рулёжка почти той же длины.

    Штраф на этом куске (Браво 10 и Браво 3) больше короткого объезда и меньше
    объезда восточного торца, которым пользуются стоянки 400-й серии.
    """
    apt = list(parse_apt_file(Path(__file__).resolve().parent / "fixtures" / "gateway" / "ulli_taxi.dat"))[0]
    router = TaxiRouter.from_airport(apt)
    along = 0
    for stand in apt.stands:
        if not stand.name.startswith("301"):
            continue
        for runway in ("10R", "28L"):
            route = router.to_runway(stand, runway)
            assert route is not None
            assert not any(link.kind == "runway" and {link.start_id, link.end_id} == {76, 77}
                           for link in route.links)
            along += 1
    assert along > 0
    sample = router.to_runway("301", "10R")
    assert all(link.kind != "runway" for link in sample.links)


def test_ulli_destination_runway_is_not_a_crossing():
    """К 10L зона 10L/28R — не пересечение и не две точки 62 и 58."""
    apt = list(parse_apt_file(Path(__file__).resolve().parent / "fixtures" / "gateway" / "ulli_taxi.dat"))[0]
    router = TaxiRouter.from_airport(apt)
    names = [str(n) for n in range(400, 406)] + ["411", "412", "413", "415", "417", "419", "420",
                                                  "421", "422", "423", "424"]
    seen = 0
    for name in names:
        route = router.to_runway(name, "10L")
        assert route is not None, name
        crossings = [item for item in route.hold_shorts if item.role == "crossing"]
        assert not any(item.runway in ("10L", "28R") for item in crossings), (
            name, [(item.node_id, item.runway) for item in crossings])
        runways = [item.runway for item in crossings]
        assert len(runways) == len(set(runways))
        seen += 1
    assert seen == len(names)


def test_ulli_stands_407_410_join_off_the_10l_centerline():
    """Узел 75 на 10L/28R имеет выезд B4, но стоянки 407–410 идут на узел 12."""
    apt = list(parse_apt_file(Path(__file__).resolve().parent / "fixtures" / "gateway" / "ulli_taxi.dat"))[0]
    router = TaxiRouter.from_airport(apt)
    for name in ("407", "408", "409", "410"):
        for runway in ("10L", "28R", "10R", "28L"):
            route = router.to_runway(name, runway)
            assert route is not None, (name, runway)
            assert route.join_node_id != 75, (name, runway, route.join_node_id)
            assert route.node_ids[0] not in router._runway_nodes
            # 11 — тупик: единственное ребро 11↔12 длиной больше километра.
            # Подвод к нему удлиняет каждый маршрут 410, хотя 12 в той же группе.
            assert route.join_node_id == 12, (name, runway, route.join_node_id)


# Длины на 0ef4bb5. 407→10L тогда начинался на узле 75 (осевая, без выталкивания).
# Вне полосы короткий переход 77↔76 даёт 3510 м: это +31% и выталкивание 50 м,
# а не объезд торца (5483 м). Остальные укладываются в +30%.
_ULLI_REASONABLE_M = {
    ("410", "10L"): 2798 * 1.30,
    ("407", "10L"): 3520,
    ("408", "10L"): 3600,
    ("409", "10L"): 3650,
    ("407", "28L"): 3499 * 1.30,
    ("400", "10R"): 5414 * 1.30,
}


def test_ulli_short_crossing_is_not_replaced_by_the_east_end():
    """77↔76 между Браво 10 и Браво 3 — пересечение со штрафом, не объезд торца.

    410 и 407 к 10L раньше начинались на узле 75. Теперь подвод вне полосы,
    но короткий переход через 10L остаётся дешевле восточного торца.
    """
    apt = list(parse_apt_file(Path(__file__).resolve().parent / "fixtures" / "gateway" / "ulli_taxi.dat"))[0]
    router = TaxiRouter.from_airport(apt)
    for (stand, runway), baseline in _ULLI_REASONABLE_M.items():
        route = router.to_runway(stand, runway)
        assert route is not None
        assert route.distance_m <= baseline, (stand, runway, route.distance_m, baseline)
        assert route.join_node_id != 75
        assert 75 not in route.node_ids
        assert any({link.start_id, link.end_id} == {76, 77} for link in route.links)
    arrival = router.to_stand(66, "400", arrival_runway="10L")
    assert arrival is not None
    assert arrival.distance_m <= 599 * 1.30
    assert {link.start_id for link in arrival.links} & {76, 77}
    assert not arrival.phrase.rstrip().endswith("ожидать")


def test_ulli_crossing_hold_follows_the_actual_entry():
    """К 10R/28L одна точка перед 10L, и не узел 62, если путь по Браво 10 уходит от оси."""
    apt = list(parse_apt_file(Path(__file__).resolve().parent / "fixtures" / "gateway" / "ulli_taxi.dat"))[0]
    router = TaxiRouter.from_airport(apt)
    for stand in ("400", "413"):
        for runway in ("10R", "28L"):
            route = router.to_runway(stand, runway)
            assert route is not None, (stand, runway)
            crossings = [item for item in route.hold_shorts
                         if item.role == "crossing" and item.runway in ("10L", "28R")]
            assert len(crossings) == 1, (stand, runway, [(c.node_id, c.runway) for c in crossings])
            assert crossings[0].node_id != 62
            assert route.phrase.count("перед ВПП 10 левая ожидать") == 1
            assert not route.phrase.rstrip().endswith("ожидать")
            hold_at = route.phrase.index("перед ВПП 10 левая ожидать")
            assert "Браво" in route.phrase[hold_at:] or "Альфа" in route.phrase[hold_at:]


def test_gateway_arrival_hold_is_one_crossing_and_names_a_taxiway():
    """Сход с ВПП: одно и то же пересечение не повторяется, фраза не кончается на «ожидать»."""
    folder = Path(__file__).resolve().parent / "fixtures" / "gateway"
    for path in sorted(folder.glob("*_taxi.dat")):
        apt = list(parse_apt_file(path))[0]
        router = TaxiRouter.from_airport(apt)
        exits = set()
        for edge in router.network.edges:
            if edge.kind != "runway":
                continue
            for node_id in (edge.start_id, edge.end_id):
                for link in router.network.outgoing(node_id):
                    if link.kind != "runway":
                        exits.add(link.end_id)
        checked = 0
        for start in sorted(exits):
            for stand in apt.stands:
                route = router.to_stand(start, stand.name)
                if route is None:
                    continue
                checked += 1
                seen = []
                for hold in route.hold_shorts:
                    if hold.role != "crossing":
                        continue
                    assert not any(_same_runway(hold.runway, prev) for prev in seen), (
                        path.name, start, stand.name, hold.runway, route.phrase)
                    seen.append(hold.runway)
                if "ожидать" in route.phrase:
                    assert not route.phrase.rstrip().endswith("ожидать"), (
                        path.name, start, stand.name, route.phrase)
        assert checked > 0, path.name


def test_stand_does_not_join_a_runway_only_node():
    lat, lon = 55.0, 37.0
    center = _shift(lat, lon, 0, 40)
    center_2 = _shift(center[0], center[1], 0, 400)
    taxi = _shift(lat, lon, 180, 250)
    hold = _shift(taxi[0], taxi[1], 180, 300)
    end = _shift(hold[0], hold[1], 180, 40)
    nodes = [
        _node(1, *center), _node(2, *center_2), _node(3, *taxi), _node(4, *hold), _node(5, *end),
    ]
    edges = [
        _edge(1, 2, "06/24", kind="runway"),
        _edge(3, 4, "A"),
        _edge(4, 5, "HOT", zones=(_zone("departure", "24"),)),
    ]
    stand = _stand(lat, lon, 180.0)
    route = _router(nodes, edges, [stand], [
        _runway("24", end[0], end[1], 180.0),
    ]).to_runway(stand, "24")
    assert route is not None
    assert route.join_node_id == 3
    assert 1 not in route.node_ids


def test_blast_pad_length_is_not_a_runway_ident_and_heading_faces_the_roll():
    """Ряд 100 UUWW: 43 и 76 — длина КПБ, не концы 01 и 06. Курс смотрит вдоль разбега."""
    apt = parse_apt_text("""
1 670 0 0 UUWW Vnukovo
1302 icao_id UUWW
100 45.00 1 1 0.25 1 3 0 01  55.58656389  037.25760833    0   43 3 1 0 0 19  55.61178889  037.27688333    0   46 3 2 1 0
100 60.05 1 0 0.25 1 3 0 06  55.58645278  037.23866389    0   76 3 2 1 0 24  55.59805000  037.29025833    0   79 3 2 1 0
""")[0]
    by = {rwy.ident: rwy for rwy in apt.runways}
    assert set(by) == {"01", "19", "06", "24"}
    for ident, opposite in (("01", "19"), ("06", "24")):
        rwy = by[ident]
        other = by[opposite]
        assert 2000 < rwy.length_m < 5000
        along = bearing_deg(rwy.lat, rwy.lon, other.lat, other.lon)
        assert angle_diff(rwy.heading_true, along) < 1.0
        assert angle_diff(rwy.heading_true, int(ident) * 10) < 40


def _offset_from_axis(lat, lon, threshold, opposite):
    north = (lat - threshold[0]) * 111320.0
    east = (lon - threshold[1]) * 111320.0 * math.cos(math.radians(threshold[0]))
    ax = (opposite[1] - threshold[1]) * 111320.0 * math.cos(math.radians(threshold[0]))
    ay = (opposite[0] - threshold[0]) * 111320.0
    length = math.hypot(ax, ay) or 1.0
    along = (east * ax + north * ay) / length
    cross = abs(east * ay - north * ax) / length
    return along, cross


def test_gateway_extracts_hold_short_of_the_near_threshold():
    """Выгрузки шлюза: каждый борт к каждому концу стоит на рулёжке у своего порога."""
    folder = Path(__file__).resolve().parent / "fixtures" / "gateway"
    files = sorted(folder.glob("*_taxi.dat"))
    assert [path.name for path in files] == [
        "ulli_taxi.dat", "uudd_taxi.dat", "uuee_taxi.dat", "uuww_taxi.dat"]
    checked = 0
    for path in files:
        apt = list(parse_apt_file(path))[0]
        router = TaxiRouter.from_airport(apt)
        by = {rwy.ident: rwy for rwy in apt.runways}
        for stand in apt.stands:
            for rwy in apt.runways:
                route = router.to_runway(stand, rwy.ident)
                assert route is not None, (apt.icao, stand.name, rwy.ident)
                end = route.node_ids[-1]
                assert not router._on_this_runway(end, rwy.ident), (apt.icao, stand.name, rwy.ident, end)
                node = router.network.nodes[end]
                other = by[rwy.opposite]
                _along, cross = _offset_from_axis(
                    node.lat, node.lon, (rwy.lat, rwy.lon), (other.lat, other.lon))
                dist_thr = haversine_km(node.lat, node.lon, rwy.lat, rwy.lon) * 1000.0
                dist_opp = haversine_km(node.lat, node.lon, other.lat, other.lon) * 1000.0
                assert 60.0 <= cross <= 300.0, (apt.icao, stand.name, rwy.ident, end, cross)
                assert dist_thr < dist_opp, (apt.icao, stand.name, rwy.ident, end, dist_thr, dist_opp)
                checked += 1
    assert checked == 1302 + 168 + 906 + 700
