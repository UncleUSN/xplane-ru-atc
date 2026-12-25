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
from ru_atc.traffic.airlines import load_airlines
from ru_atc.traffic.schedule import list_schedule_files, load_schedule
from ru_atc.traffic.stands import (
    BASE_AIRPORTS,
    DEFAULT_CONFLICT_RADIUS_M,
    DEFAULT_PLAYER_RADIUS_M,
    StandAllocator,
    aircraft_equipment,
    aircraft_fit,
    aircraft_width_code,
    as_pilot_stand,
    load_stand_overrides,
    read_stand_overrides,
    validate_stand_overrides_dir,
    _meters,
)

ROOT = Path(__file__).resolve().parents[1]
STANDS = ROOT / "data" / "traffic" / "stands"
GATEWAY = ROOT / "tests" / "fixtures" / "gateway"
TEMPLATE_1301 = ("BAW", "AFR", "KLM", "DLH", "VIR", "SAS", "AZA", "IBE", "SVA")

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
    assert aircraft_width_code("A340") == "E"
    assert aircraft_width_code("A310") == "D"
    assert aircraft_width_code("CRJ2") == "B"
    assert aircraft_equipment("A320") == "jets"
    assert aircraft_equipment("B77W") == "heavy"
    assert aircraft_equipment("A340") == "heavy"
    assert aircraft_equipment("A310") == "heavy"
    assert aircraft_equipment("A333") == "heavy"
    assert aircraft_equipment("AT76") == "turboprops"
    assert aircraft_equipment("CRJ2") == "jets"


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
    # У SBI нет кода 1301 на аэродроме: стоянка AFL не запирается в fallback.
    assert sbi.name in {"Narrow C", "Common", "AFL only"}
    assert sbi.width in {"C", ""}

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
    assert allocator.player_radius_m == DEFAULT_PLAYER_RADIUS_M
    # ~15 м к востоку — внутри радиуса 25 м.
    allocator.set_player(55.96248302, 37.40004380 + 0.00024, on_ground=True)
    assert allocator.pick(airline="AFL", icao_type="A320") is None
    # ~40 м к востоку — соседний независимый гейт уже свободен.
    allocator.set_player(55.96248302, 37.40004380 + 0.00064, on_ground=True)
    assert allocator.pick(airline="AFL", icao_type="A320") is not None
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


_FIT = {
    "CRJ2": ("B", "jets"),
    "E170": ("C", "jets"), "E190": ("C", "jets"), "E195": ("C", "jets"), "SU95": ("C", "jets"),
    "A319": ("C", "jets"), "A320": ("C", "jets"), "A20N": ("C", "jets"),
    "A321": ("C", "jets"), "A21N": ("C", "jets"),
    "B738": ("C", "jets"), "B38M": ("C", "jets"),
    "AT72": ("C", "turboprops"), "AT76": ("C", "turboprops"),
    "A310": ("D", "heavy"), "B763": ("D", "heavy"),
    "A333": ("E", "heavy"), "A340": ("E", "heavy"),
    "B772": ("E", "heavy"), "B77W": ("E", "heavy"),
}


def _catalog_and_schedule_types():
    types = set()
    for item in load_airlines().all():
        types.update(item.types)
    for path in list_schedule_files():
        profile = load_schedule("ULLI" if path.stem.lower() == "default" else path.stem)
        if path.stem.lower() == "default":
            profile = load_schedule("URSS")
        for pairs in profile.types.values():
            types.update(kind for kind, _weight in pairs)
    return types


def test_catalog_and_schedule_types_have_stand_class():
    types = _catalog_and_schedule_types()
    assert types
    missing = sorted(kind for kind in types if kind not in _FIT)
    assert missing == [], missing
    for kind in sorted(types):
        assert aircraft_fit(kind) == _FIT[kind], kind
        perf = load_performance().get(kind)
        assert perf.fallback is False, kind


def test_ulli_a340_gets_heavy_stand_on_empty_apron():
    allocator = StandAllocator.from_airport(_apt("ULLI"))
    stand = allocator.pick(airline="IRM", icao_type="A340")
    assert stand is not None
    assert stand.width in {"E", "F"}
    assert "heavy" in stand.equipment
    a310 = allocator.pick(airline="IRM", icao_type="A310")
    assert a310 is not None
    for icao in BASE_AIRPORTS:
        other = StandAllocator.from_airport(_apt(icao))
        for kind in sorted(_catalog_and_schedule_types()):
            picked = other.pick(airline="AFL", icao_type=kind)
            assert picked is not None, (icao, kind, aircraft_fit(kind))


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
            assert allocator.terminal_of(stand) in {"T1", "T1_east"}
        if icao == "UUDD":
            assert allocator.terminal_of(stand) in {"main", "remote"}


def _with_template_1301(stands, *, operations=("airline", "none", "")):
    coded = []
    for stand in stands:
        ops = (stand.operations or "").strip().lower()
        if stand.ramp_type in {"gate", "tie-down", "tie_down"} and ops in operations:
            coded.append(replace(stand, airlines=TEMPLATE_1301))
        else:
            coded.append(stand)
    return tuple(coded)


def test_yaml_radius_and_ulli_east_group():
    for icao in BASE_AIRPORTS:
        item = load_stand_overrides(icao)
        assert item is not None
        assert item.player_radius_m == DEFAULT_PLAYER_RADIUS_M
        assert any("*" in rule.airlines for rule in item.rules)
    ulli = load_stand_overrides("ULLI")
    assert "T1_east" in ulli.terminals
    assert "T1_west" not in ulli.terminals
    apt = _apt("ULLI")
    t1 = [stand for stand in apt.stands if stand.name[:3].isdigit() and 101 <= int(stand.name[:3]) <= 156]
    east = [stand for stand in apt.stands if stand.name[:3].isdigit() and 301 <= int(stand.name[:3]) <= 319]
    assert t1 and east
    assert sum(stand.lon for stand in east) / len(east) > sum(stand.lon for stand in t1) / len(t1)


def test_template_1301_codes_keep_narrowbody_on_class_c_gate():
    stands = [
        _stand("C-gate", 55.9700, 37.4100, width="C", ramp="gate", airlines=TEMPLATE_1301),
        _stand("E-open", 55.9720, 37.4120, width="E", ramp="tie-down",
               equipment=("heavy", "jets")),
        _stand("Wide F", 55.9740, 37.4140, width="F", ramp="gate",
               equipment=("heavy",), airlines=TEMPLATE_1301),
    ]
    allocator = StandAllocator.from_stands("UUEE", stands, None, load_overrides=False)
    picked = allocator.pick(airline="SBI", icao_type="A320")
    assert picked is not None
    assert picked.name == "C-gate"
    assert picked.width == "C"


def test_template_1301_on_gateway_does_not_send_unlisted_airline_to_wide_or_cargo():
    cases = {
        "UUEE": ("SBI", "SVR", "UTA", "AZO", "RWZ"),
        "UUDD": ("RWZ", "PBD", "THY"),
        "UUWW": ("AFL", "SBI", "SVR"),
        "ULLI": ("AZO",),
    }
    for icao, airlines in cases.items():
        apt = _apt(icao)
        stands = _with_template_1301(apt.stands)
        overrides = load_stand_overrides(icao)
        allocator = StandAllocator.from_stands(icao, stands, overrides, load_overrides=False)
        for airline in airlines:
            stand = allocator.pick(airline=airline, icao_type="A320")
            assert stand is not None, (icao, airline)
            assert stand.width in {"C", "B", ""}, (icao, airline, stand.name, stand.width)
            assert stand.ramp_type == "gate", (icao, airline, stand.name, stand.ramp_type)
            assert "cargo" not in stand.name.lower()
            assert (stand.operations or "") not in {"cargo", "general_aviation"}
            if icao == "UUWW":
                assert stand.name == "Terminal A"
            if icao == "UUEE":
                assert allocator.terminal_of(stand) in {"B", "C", "D", "F"}


def test_matching_1301_code_still_beats_common_when_airline_is_listed():
    stands = [
        _stand("AFL only", 55.970, 37.410, airlines=("AFL",)),
        _stand("Common C", 55.971, 37.411),
        _stand("Template", 55.972, 37.412, airlines=TEMPLATE_1301),
    ]
    allocator = StandAllocator.from_stands("UUEE", stands, None, load_overrides=False)
    afl = allocator.pick(airline="AFL", icao_type="A320")
    assert afl is not None and afl.name == "AFL only"
    sbi = allocator.pick(airline="SBI", icao_type="A320")
    assert sbi is not None
    assert sbi.name in {"AFL only", "Common C", "Template"}


def test_mars_neighbors_are_mutually_exclusive():
    apt = _apt("UUEE")
    stands = {stand.name: stand for stand in apt.stands}
    left, right = stands["132"], stands["132A"]
    assert _meters(left.lat, left.lon, right.lat, right.lon) < DEFAULT_CONFLICT_RADIUS_M
    allocator = StandAllocator.from_airport(apt)

    occupied = allocator.assign_departure("dep1", airline="AFL", icao_type="A320")
    assert occupied is not None
    allocator.release("dep1")
    allocator.occupy("dep1", left, reserved=False)
    assert allocator.is_free(right) is False
    assert allocator.holder(right) == "dep1"
    with pytest.raises(ValueError, match="занята"):
        allocator.occupy("dep2", right)
    allocator.release("dep1")
    assert allocator.is_free(right) is True

    allocator.reserve("arr1", left)
    assert allocator.is_free(right) is False
    other = allocator.assign_arrival("arr2", airline="AFL", icao_type="A320")
    assert other is not None
    assert other.name != "132A"
    assert _meters(other.lat, other.lon, left.lat, left.lon) > DEFAULT_CONFLICT_RADIUS_M
    allocator.release("arr1")
    allocator.release("arr2")

    allocator.set_player(left.lat, left.lon, on_ground=True)
    assert allocator.holder(left) == "player"
    assert allocator.is_free(right) is False
    assert allocator.holder(right) == "player"
    picked = allocator.pick(airline="AFL", icao_type="A320")
    assert picked is None or picked.name not in {"132", "132A"}


def test_mars_pairs_on_real_gateway_geometry():
    pairs = {
        "UUEE": (("132", "132A"), ("134", "134A"), ("139", "139A")),
        "UUDD": (("12", "12A"), ("18", "18B"), ("60", "60A")),
        "ULLI": (("101", "101B"),),
    }
    for icao, names in pairs.items():
        apt = _apt(icao)
        by_name = {}
        for stand in apt.stands:
            by_name.setdefault(stand.name, stand)
        allocator = StandAllocator.from_airport(apt)
        for left_name, right_name in names:
            left, right = by_name[left_name], by_name[right_name]
            assert _meters(left.lat, left.lon, right.lat, right.lon) <= DEFAULT_CONFLICT_RADIUS_M
            allocator.occupy("hold", left)
            assert allocator.is_free(right) is False, (icao, left_name, right_name)
            allocator.release("hold")
            allocator.reserve("arr", right)
            assert allocator.is_free(left) is False, (icao, left_name, right_name)
            allocator.release("arr")


def test_player_radius_does_not_block_independent_neighbor_gate():
    assert DEFAULT_PLAYER_RADIUS_M <= 25.0
    uuee = _apt("UUEE")
    stands = {stand.name: stand for stand in uuee.stands}
    gate_113, gate_114 = stands["113"], stands["114"]
    distance = _meters(gate_113.lat, gate_113.lon, gate_114.lat, gate_114.lon)
    assert 40.0 < distance < 55.0
    allocator = StandAllocator.from_airport(uuee)
    assert allocator.player_radius_m == DEFAULT_PLAYER_RADIUS_M
    allocator.set_player(gate_113.lat, gate_113.lon, on_ground=True)
    assert allocator.player_blocks(gate_113) is True
    assert allocator.player_blocks(gate_114) is False
    assert allocator.is_free(gate_114) is True

    uudd = _apt("UUDD")
    stands = {stand.name: stand for stand in uudd.stands}
    gate_1, gate_2 = stands["1"], stands["2"]
    allocator = StandAllocator.from_airport(uudd)
    allocator.set_player(gate_1.lat, gate_1.lon, on_ground=True)
    assert allocator.player_blocks(gate_2) is False
    assert allocator.is_free(gate_2) is True


def test_passenger_airliner_does_not_get_cargo_or_ga():
    stands = [
        _stand("Cargo", 55.60602, 37.27707, width="C", ramp="gate", operations="airline"),
        _stand("GA1", 55.59858, 37.25254, width="B", ramp="tie-down",
               operations="general_aviation", equipment=("jets", "turboprops", "props")),
        _stand("Freight", 55.60700, 37.27800, width="C", ramp="gate", operations="cargo"),
    ]
    allocator = StandAllocator.from_stands("UUWW", stands, None, load_overrides=False)
    assert allocator.pick(airline="AFL", icao_type="A320") is None
    assert allocator.assign_arrival("afl1", airline="SBI", icao_type="A320") is None

    apt = _apt("UUWW")
    live = StandAllocator.from_airport(apt)
    taken = []
    while True:
        stand = live.pick(airline="PBD", icao_type="A320")
        if stand is None:
            break
        assert stand.name != "Cargo"
        assert (stand.operations or "") != "general_aviation"
        live.occupy(f"pbd{len(taken)}", stand)
        taken.append(stand)
        if len(taken) > 40:
            break
    leftover = live.pick(airline="AFL", icao_type="A320")
    assert leftover is None or leftover.name != "Cargo"
    cargo = next(stand for stand in apt.stands if stand.name == "Cargo")
    assert live.is_free(cargo) is True
