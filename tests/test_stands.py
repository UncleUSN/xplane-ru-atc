"""Назначение стоянок: конфликты, класс ВС, YAML терминалов и ряд 1301."""
from dataclasses import replace
from pathlib import Path

import pytest

from ru_atc.navdata.parse_apt import AptStand, parse_apt_file, parse_apt_text
from ru_atc.traffic.manager import TrafficManager
from ru_atc.traffic.pattern import uuee_local_plan
from ru_atc.traffic.pilot import Pilot, PilotPhase, Stand
from ru_atc.traffic.performance import load_performance
from ru_atc.traffic.separation import TrafficContact
from ru_atc.traffic.stands import (
    BASE_AIRPORTS,
    StandAllocator,
    aircraft_equipment,
    aircraft_width_code,
    as_pilot_stand,
    load_stand_overrides,
    read_stand_overrides,
    validate_stand_overrides_dir,
)

ROOT = Path(__file__).resolve().parents[1]
STANDS = ROOT / "data" / "traffic" / "stands"
GATEWAY = ROOT / "tests" / "fixtures" / "gateway"

SNIPPET = """
1 630 0 0 UUEE Sheremetyevo
1302 icao_id UUEE
1300 55.97000000 37.41000000 90.00 gate jets Narrow C
1301 C airline
1300 55.97020000 37.41020000 90.00 gate heavy|jets Wide E
1301 E airline
1300 55.97040000 37.41040000 90.00 gate jets AFL only
1301 C airline AFL
1300 55.97060000 37.41060000 90.00 tie_down jets Common
1301 C airline
1300 55.97080000 37.41080000 90.00 hangar jets Hangar
1301 C airline
1300 55.97100000 37.41100000 90.00 gate jets Cargo
1301 C cargo
"""


def _apt(icao: str):
    path = GATEWAY / f"{icao.lower()}_taxi.dat"
    airports = list(parse_apt_file(path))
    assert airports and airports[0].icao == icao
    return airports[0]


def _snippet_stands():
    return parse_apt_text(SNIPPET)[0].stands


def _stand(name, lat, lon, *, width="C", ramp="gate", equipment=("jets",),
           airlines=(), operations="airline"):
    return AptStand(lat, lon, 90.0, ramp, tuple(equipment), name, width, operations, tuple(airlines))


def test_width_and_equipment_from_performance():
    assert aircraft_width_code("A320") == "C"
    assert aircraft_width_code("B77W") == "E"
    assert aircraft_width_code("B763") == "D"
    assert aircraft_width_code("AT72") == "C"
    assert aircraft_equipment("A320") == "jets"
    assert aircraft_equipment("B77W") == "heavy"
    assert aircraft_equipment("AT76") == "turboprops"


def test_yaml_files_are_valid_and_cover_four_airports():
    loaded = validate_stand_overrides_dir(STANDS)
    assert {item.icao for item in loaded} == set(BASE_AIRPORTS)
    for icao in BASE_AIRPORTS:
        item = load_stand_overrides(icao)
        assert item is not None
        assert item.icao == icao
        assert item.terminals
        assert item.rules
    uuee = load_stand_overrides("UUEE")
    assert set(uuee.terminals) >= {"B", "C", "D", "F"}
    afl = next(rule for rule in uuee.rules if "AFL" in rule.airlines)
    assert set(afl.terminals) >= {"B", "C"}


def test_missing_yaml_name_is_skipped(tmp_path):
    text = (STANDS / "UUEE.yaml").read_text(encoding="utf-8")
    path = tmp_path / "UUEE.yaml"
    path.write_text(text + "\nexclude:\n  names: [NO_SUCH_STAND_42]\n", encoding="utf-8")
    overrides = read_stand_overrides(path)
    apt = _apt("UUEE")
    allocator = StandAllocator.from_airport(apt, overrides, load_overrides=False)
    stand = allocator.assign_arrival("afl1", airline="AFL", icao_type="A320")
    assert stand is not None
    assert allocator.terminal_of(stand) in {"B", "C"}


def test_bad_stands_yaml_is_russian(tmp_path):
    missing = tmp_path / "нет.yaml"
    with pytest.raises(ValueError, match="не читается"):
        read_stand_overrides(missing)
    path = tmp_path / "UUEE.yaml"
    path.write_text("icao: UUEE\nterminals: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="terminals"):
        read_stand_overrides(path)
    path.write_text(
        "icao: UUDD\nterminals:\n  B:\n    names: [1]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="не совпадает"):
        read_stand_overrides(path)
    path.write_text(
        "icao: UUEE\nterminals:\n  B:\n    names: [1]\n"
        "rules:\n  - airlines: [AFL]\n    terminals: [Z]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="терминал"):
        read_stand_overrides(path)


def test_aeroflot_uuee_gets_terminal_b_or_c():
    apt = _apt("UUEE")
    allocator = StandAllocator.from_airport(apt)
    stand = allocator.assign_arrival("afl901", airline="AFL", icao_type="A320")
    assert stand is not None
    assert allocator.terminal_of(stand) in {"B", "C"}
    assert stand.width in {"C", "D", "E", "F", ""}
    # Узкий A320 не должен сразу занять широкофюзеляжный E/F, если есть класс C.
    assert stand.width in {"C", ""}


def test_rossiya_and_pobeda_follow_uuee_overrides():
    apt = _apt("UUEE")
    allocator = StandAllocator.from_airport(apt)
    rossiya = allocator.assign_departure("sdm1", airline="SDM", icao_type="B738")
    assert rossiya is not None
    assert allocator.terminal_of(rossiya) == "B"
    pobeda = allocator.assign_departure("pbd1", airline="PBD", icao_type="B738")
    assert pobeda is not None
    assert allocator.terminal_of(pobeda) == "D"


def test_override_beats_apt_airline_then_common():
    stands = _snippet_stands()
    overrides = read_stand_overrides(STANDS / "UUEE.yaml")
    # В сниппете нет терминальных номеров UUEE: правило Аэрофлота пустое,
    # поэтому побеждает код AFL из 1301.
    allocator = StandAllocator.from_stands("UUEE", stands, overrides, load_overrides=False)
    picked = allocator.pick(airline="AFL", icao_type="A320")
    assert picked is not None and picked.name == "AFL only"

    plain = StandAllocator.from_stands("UUEE", stands, None, load_overrides=False)
    sbi = plain.pick(airline="SBI", icao_type="A320")
    assert sbi is not None
    assert sbi.name in {"Narrow C", "Common"}
    assert "AFL" not in sbi.airlines

    # Ручное имя важнее 1301: AFL садится на Narrow C, хотя код AFL у другой стоянки.
    forced = replace(
        overrides,
        terminals={"B": overrides.terminals["B"].__class__(
            "B", names=("Narrow C",),
        )},
        rules=overrides.rules[:1],
    )
    manual = StandAllocator.from_stands("UUEE", stands, forced, load_overrides=False)
    chosen = manual.pick(airline="AFL", icao_type="A320")
    assert chosen is not None and chosen.name == "Narrow C"


def test_fallback_when_profile_stands_are_taken():
    stands = [
        _stand("AFL only", 55.97, 37.41, airlines=("AFL",)),
        _stand("Common", 55.971, 37.411),
    ]
    allocator = StandAllocator.from_stands("UUEE", stands, None, load_overrides=False)
    first = allocator.assign_arrival("afl1", airline="AFL", icao_type="A320")
    assert first is not None and first.name == "AFL only"
    second = allocator.assign_arrival("afl2", airline="AFL", icao_type="A320")
    assert second is not None and second.name == "Common"
    third = allocator.assign_arrival("afl3", airline="AFL", icao_type="A320")
    assert third is None


def test_ai_aircraft_do_not_share_a_stand():
    apt = _apt("UUEE")
    allocator = StandAllocator.from_airport(apt)
    first = allocator.assign_departure("dep1", airline="AFL", icao_type="A320")
    second = allocator.assign_departure("dep2", airline="AFL", icao_type="A320")
    assert first is not None and second is not None
    assert (first.lat, first.lon) != (second.lat, second.lon)
    assert allocator.holder(first) == "dep1"
    assert allocator.holder(second) == "dep2"


def test_arrival_reservation_blocks_other_ai():
    stands = [
        _stand("12", 55.96248302, 37.40004380),
        _stand("13", 55.96255542, 37.40086573),
    ]
    allocator = StandAllocator.from_stands("UUEE", stands, None, load_overrides=False)
    reserved = allocator.assign_arrival("arr1", airline="SBI", icao_type="A320")
    assert reserved is not None
    other = allocator.assign_departure("dep1", airline="SBI", icao_type="A320")
    assert other is not None
    assert other.name != reserved.name
    allocator.release_departure("dep1")
    # Бронь прилёта держится, пока борт не сняли.
    again = allocator.pick(airline="SBI", icao_type="A320")
    assert again is not None and again.name != reserved.name


def test_departure_releases_stand_after_pushback():
    plan = uuee_local_plan()
    perf = load_performance().get(plan.icao_type)
    stands = [
        AptStand(plan.stand.lat, plan.stand.lon, plan.stand.heading_deg, "tie-down",
                 ("jets",), plan.stand.name, "C", "airline", ()),
        AptStand(plan.arrival_stand.lat, plan.arrival_stand.lon, plan.arrival_stand.heading_deg,
                 "gate", ("jets",), plan.arrival_stand.name, "C", "airline", ()),
        _stand("99", plan.stand.lat + 0.01, plan.stand.lon + 0.01),
    ]
    allocator = StandAllocator.from_stands("UUEE", stands, None, load_overrides=False)
    manager = TrafficManager(stand_allocator=allocator)
    pilot = Pilot(plan, perf, auto_clear=True)
    manager.add(pilot)
    start = allocator.find(plan.stand.name, plan.stand.lat, plan.stand.lon)
    arrival = allocator.find(plan.arrival_stand.name, plan.arrival_stand.lat, plan.arrival_stand.lon)
    assert start is not None and allocator.holder(start) == plan.ident
    assert arrival is not None and allocator.holder(arrival) == plan.ident
    # Пока борт на стоянке, второй вылет её не получает.
    blocked = allocator.pick(airline="AFL", icao_type="A320", ignore="other")
    assert blocked is None or blocked.name != plan.stand.name
    for _ in range(400):
        manager.tick(1.0)
        if pilot.phase not in (PilotPhase.PARKED, PilotPhase.PUSHBACK):
            break
    assert pilot.phase not in (PilotPhase.PARKED, PilotPhase.PUSHBACK)
    assert allocator.holder(start) in (None, plan.ident)
    if allocator.holder(start) == plan.ident:
        hold = allocator._holds.get(allocator.key_of(start).index)
        assert hold is not None and hold.reserved
    else:
        assert allocator.is_free(start)
    manager.remove(plan.ident)
    assert allocator.holder(start) is None
    manager.close()


def test_player_on_stand_blocks_ai_assignment_and_spawn():
    stands = [
        _stand("12", 55.96248302, 37.40004380),
        _stand("13", 55.96255542, 37.40086573),
    ]
    allocator = StandAllocator.from_stands("UUEE", stands, None, load_overrides=False)
    allocator.set_player(55.96248302, 37.40004380, on_ground=True)
    picked = allocator.assign_departure("dep1", airline="AFL", icao_type="A320")
    assert picked is not None and picked.name == "13"
    assert allocator.holder(stands[0]) == "player"
    allocator.set_player(55.96248302, 37.40004380, on_ground=False)
    allocator.release("dep1")
    free = allocator.pick(airline="AFL", icao_type="A320")
    assert free is not None


def test_player_radius_marks_nearby_stand_busy():
    stands = [_stand("12", 55.96248302, 37.40004380)]
    allocator = StandAllocator.from_stands("UUEE", stands, None, load_overrides=False)
    # ~30 м к востоку — внутри радиуса 50 м.
    allocator.set_player(55.96248302, 37.40004380 + 0.0004, on_ground=True)
    assert allocator.pick(airline="AFL", icao_type="A320") is None
    allocator.set_player(55.97000000, 37.42000000, on_ground=True)
    assert allocator.pick(airline="AFL", icao_type="A320") is not None


def test_widebody_does_not_take_narrow_stand():
    stands = [
        _stand("C1", 55.97, 37.41, width="C", equipment=("jets", "turboprops")),
        _stand("E1", 55.971, 37.411, width="E", equipment=("heavy", "jets")),
    ]
    allocator = StandAllocator.from_stands("UUEE", stands, None, load_overrides=False)
    wide = allocator.pick(airline="AFL", icao_type="B77W")
    assert wide is not None and wide.name == "E1"
    narrow = allocator.pick(airline="AFL", icao_type="A320")
    assert narrow is not None and narrow.name == "C1"


def test_prefers_smallest_sufficient_width():
    stands = [
        _stand("E1", 55.97, 37.41, width="E", equipment=("heavy", "jets")),
        _stand("C1", 55.971, 37.411, width="C", equipment=("jets",)),
        _stand("D1", 55.972, 37.412, width="D", equipment=("heavy", "jets")),
    ]
    allocator = StandAllocator.from_stands("UUEE", stands, None, load_overrides=False)
    picked = allocator.pick(airline="SBI", icao_type="A320")
    assert picked is not None and picked.name == "C1"
    allocator.occupy("hold", picked)
    wide = allocator.pick(airline="AFL", icao_type="B77W")
    assert wide is not None and wide.name == "E1"


def test_no_suitable_stand_returns_none():
    stands = [_stand("C1", 55.97, 37.41, width="C")]
    allocator = StandAllocator.from_stands("UUEE", stands, None, load_overrides=False)
    assert allocator.pick(airline="AFL", icao_type="B77W") is None
    allocator.occupy("busy", stands[0])
    assert allocator.assign_arrival("x", airline="SBI", icao_type="A320") is None


def test_manager_player_contact_blocks_stand():
    plan = uuee_local_plan()
    stands = [
        AptStand(plan.stand.lat, plan.stand.lon, plan.stand.heading_deg, "gate",
                 ("jets",), plan.stand.name, "C", "airline", ()),
        _stand("13", plan.stand.lat + 0.002, plan.stand.lon + 0.002),
    ]
    allocator = StandAllocator.from_stands("UUEE", stands, None, load_overrides=False)
    manager = TrafficManager(stand_allocator=allocator)
    manager.set_player_contact(TrafficContact(
        ident="player", lat=plan.stand.lat, lon=plan.stand.lon,
        heading_deg=plan.stand.heading_deg, gs_kt=0.0, on_ground=True, is_player=True,
    ))
    picked = allocator.pick(airline="AFL", icao_type="A320")
    assert picked is not None and picked.name == "13"
    manager.close()


def test_as_pilot_stand_keeps_heading_and_name():
    stand = _stand("12", 55.96, 37.40)
    converted = as_pilot_stand(stand)
    assert isinstance(converted, Stand)
    assert converted.name == "12"
    assert converted.heading_deg == pytest.approx(90.0)


def test_four_gateway_airports_assign_hub_carrier():
    hubs = {"UUEE": "AFL", "UUDD": "SBI", "UUWW": "PBD", "ULLI": "SDM"}
    for icao, airline in hubs.items():
        allocator = StandAllocator.from_airport(_apt(icao))
        stand = allocator.assign_arrival(f"{airline.lower()}1", airline=airline, icao_type="A320")
        assert stand is not None, icao
        if icao == "UUEE":
            assert allocator.terminal_of(stand) in {"B", "C"}
        if icao == "UUWW":
            assert stand.name == "Terminal A"
        if icao == "ULLI":
            assert allocator.terminal_of(stand) in {"T1", "T1_west"}
        if icao == "UUDD":
            assert allocator.terminal_of(stand) in {"main", "remote"}
