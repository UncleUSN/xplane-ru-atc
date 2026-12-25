"""Расписания, почасовая плотность и детерминированный генератор рейсов."""
from pathlib import Path

import pytest
import yaml

from ru_atc.config import load_config
from ru_atc.traffic.airlines import BASE_AIRPORTS, load_airlines
from ru_atc.navdata.parse_apt import parse_apt_file
from ru_atc.traffic.schedule import (
    DEFAULT_DENSITY_PERCENT,
    FALLBACK_ICAO,
    ScheduleGenerator,
    clamp_density_percent,
    density_from_config,
    generate_flights,
    hour_of_day,
    intensity_at,
    is_russian_cabotage,
    is_russian_icao,
    list_schedule_files,
    load_schedule,
    local_seconds,
    validate_schedules_dir,
)
from ru_atc.traffic.stands import StandAllocator, aircraft_fit
from ru_atc.traffic.airlines import is_russian_carrier

ROOT = Path(__file__).resolve().parents[1]
SCHEDULES = ROOT / "data" / "traffic" / "schedules"
WIDE = {"A310", "A333", "A340", "B763", "B772", "B77W"}
REGIONAL = {"CRJ2", "SU95", "E170", "E190", "E195", "AT72", "AT76"}


def _flight_key(flight):
    return (
        flight.kind,
        flight.airline,
        flight.flight_number,
        flight.callsign,
        flight.icao_type,
        flight.origin,
        flight.destination,
        round(flight.scheduled_sec, 6),
        flight.scheduled_hour,
        flight.operator,
        flight.livery,
        flight.has_livery,
    )


def test_all_schedule_files_load_and_match_airlines():
    files = list_schedule_files(SCHEDULES)
    names = {path.name for path in files}
    assert names >= {f"{icao}.yaml" for icao in BASE_AIRPORTS} | {"default.yaml"}
    loaded = validate_schedules_dir(SCHEDULES)
    catalog = load_airlines()
    by_icao = {item.icao: item for item in loaded}
    assert set(BASE_AIRPORTS) <= set(by_icao)
    assert FALLBACK_ICAO in by_icao
    for profile in loaded:
        assert len(profile.hourly) == 24
        assert all(value >= 0 for value in profile.hourly)
        assert profile.utc_offset_hours == 3
        peak = max(profile.hourly[8], profile.hourly[18])
        night = min(profile.hourly[2], profile.hourly[3])
        assert peak > night
        others = {route.other for route in profile.routes}
        if profile.icao in BASE_AIRPORTS:
            for other in BASE_AIRPORTS:
                if other != profile.icao:
                    assert other in others
        for code, weight in profile.airlines:
            assert weight > 0
            found = catalog.by_icao(code)
            assert found is not None, code
            if profile.icao in BASE_AIRPORTS:
                assert found.serves(profile.icao), code
            types = profile.types[code]
            assert types
            for kind, type_weight in types:
                assert type_weight > 0
                assert found.flies(kind), f"{code} {kind}"
        for route in profile.routes:
            assert route.other != profile.icao or profile.icao == FALLBACK_ICAO
            assert 0 <= route.inbound_bearing_deg < 360
            assert route.duration_min >= 15
            if route.haul == "long":
                assert route.duration_min >= 240 or route.region == "international"


def test_density_follows_sim_hour():
    profile = load_schedule("UUEE")
    morning = intensity_at(profile, 8, 100)
    evening = intensity_at(profile, 18, 100)
    night = intensity_at(profile, 3, 100)
    assert morning.movements_per_hour > night.movements_per_hour
    assert evening.movements_per_hour > night.movements_per_hour
    assert morning.interval_sec < night.interval_sec
    peak_flights = 0
    night_flights = 0
    for seed in range(12):
        peak_flights += len(ScheduleGenerator("UUEE", seed=seed).generate_hour(8))
        night_flights += len(ScheduleGenerator("UUEE", seed=seed).generate_hour(3))
    assert peak_flights > night_flights
    # 05:00 UTC = 08:00 Москвы при смещении +3.
    assert hour_of_day(zulu_time_sec=5 * 3600, utc_offset_hours=3) == 8
    assert hour_of_day(local_time_sec=8 * 3600 + 120) == 8
    assert local_seconds(zulu_time_sec=22 * 3600, utc_offset_hours=3) == 1 * 3600
    gen = ScheduleGenerator("UUEE", seed=1)
    at_zulu = gen.generate_at(zulu_time_sec=5 * 3600, hours=1)
    assert at_zulu
    assert all(item.scheduled_hour == 8 for item in at_zulu)


def test_density_percent_scales_and_clamps():
    assert clamp_density_percent(0) == 0
    assert clamp_density_percent(100) == 100
    assert clamp_density_percent(200) == 200
    assert clamp_density_percent(-10) == 0
    assert clamp_density_percent(250) == 200
    assert clamp_density_percent(None) == DEFAULT_DENSITY_PERCENT
    assert clamp_density_percent("nope") == DEFAULT_DENSITY_PERCENT
    assert clamp_density_percent(True) == DEFAULT_DENSITY_PERCENT
    zero = ScheduleGenerator("UUEE", seed=7, density_percent=0).generate_day()
    assert zero == ()
    day_100 = ScheduleGenerator("UUEE", seed=7, density_percent=100).generate_day()
    day_200 = ScheduleGenerator("UUEE", seed=7, density_percent=200).generate_day()
    assert len(day_100) > 0
    ratio = len(day_200) / len(day_100)
    assert 1.7 <= ratio <= 2.3
    high = intensity_at(load_schedule("UUEE"), 8, 200)
    base = intensity_at(load_schedule("UUEE"), 8, 100)
    assert high.movements_per_hour == pytest.approx(2.0 * base.movements_per_hour)
    clamped = ScheduleGenerator("UUEE", seed=3, density_percent=250).generate_day()
    same = ScheduleGenerator("UUEE", seed=3, density_percent=200).generate_day()
    assert [_flight_key(item) for item in clamped] == [_flight_key(item) for item in same]


def test_generator_is_reproducible_with_seed():
    first = ScheduleGenerator("UUDD", seed=42, density_percent=100).generate_window(7, hours=4)
    second = ScheduleGenerator("UUDD", seed=42, density_percent=100).generate_window(7, hours=4)
    other = ScheduleGenerator("UUDD", seed=43, density_percent=100).generate_window(7, hours=4)
    assert first
    assert [_flight_key(item) for item in first] == [_flight_key(item) for item in second]
    assert [_flight_key(item) for item in first] != [_flight_key(item) for item in other]
    again = generate_flights("UUDD", seed=42, hour=7, hours=4)
    assert [_flight_key(item) for item in again] == [_flight_key(item) for item in first]


def test_active_callsigns_are_unique_in_window():
    flights = ScheduleGenerator("UUEE", seed=11, density_percent=150).generate_day()
    assert flights
    seen_at: dict[str, float] = {}
    for flight in flights:
        previous = seen_at.get(flight.callsign)
        if previous is not None:
            assert flight.scheduled_sec >= previous
        seen_at[flight.callsign] = flight.scheduled_sec + flight.duration_min * 60
        assert flight.callsign == f"{flight.airline}{flight.flight_number}"
        assert flight.spoken
        catalog = load_airlines()
        company = catalog.by_icao(flight.airline)
        assert company is not None
        assert company.flies(flight.icao_type)
        if flight.kind == "departure":
            assert flight.origin == "UUEE"
            assert flight.destination != "UUEE"
        else:
            assert flight.destination == "UUEE"
            assert flight.origin != "UUEE"
        if flight.haul == "long":
            # На дальнем плече широкий тип предпочтителен, если он есть у компании.
            if any(kind in WIDE for kind in company.types):
                assert flight.icao_type in WIDE
        if flight.haul == "short" and any(kind not in WIDE for kind in company.types):
            assert flight.icao_type not in WIDE


def test_fallback_for_unknown_icao():
    for icao in ("URSS", "USSS"):
        profile = load_schedule(icao)
        assert profile.fallback is True
        assert profile.icao == icao
        flights = ScheduleGenerator(icao, seed=5, density_percent=100).generate_window(9, hours=3)
        assert flights
        for flight in flights:
            assert flight.origin == icao or flight.destination == icao
            assert flight.origin != flight.destination
            catalog = load_airlines()
            company = catalog.by_icao(flight.airline)
            assert company is not None
            assert company.flies(flight.icao_type)
            assert flight.callsign.startswith(flight.airline)


def test_config_density_default_and_override(tmp_path):
    cfg = load_config("/nonexistent/config.yaml")
    assert cfg["traffic"]["density_percent"] == 100
    assert density_from_config(cfg) == 100
    example = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    assert example["traffic"]["density_percent"] == 100
    path = tmp_path / "config.yaml"
    path.write_text("traffic:\n  density_percent: 40\n", encoding="utf-8")
    loaded = load_config(str(path))
    assert loaded["traffic"]["density_percent"] == 40
    path.write_text("traffic:\n  density_percent: 0\n", encoding="utf-8")
    assert load_config(str(path))["traffic"]["density_percent"] == 0
    path.write_text("traffic:\n  density_percent: 200\n", encoding="utf-8")
    assert load_config(str(path))["traffic"]["density_percent"] == 200
    path.write_text("traffic:\n  density_percent: 250\n", encoding="utf-8")
    assert load_config(str(path))["traffic"]["density_percent"] == 200
    path.write_text("traffic:\n  density_percent: -5\n", encoding="utf-8")
    assert load_config(str(path))["traffic"]["density_percent"] == 0
    path.write_text("traffic:\n  density_percent: nope\n", encoding="utf-8")
    assert load_config(str(path))["traffic"]["density_percent"] == 100
    wiki = (ROOT / "docs" / "wiki" / "Данные.md").read_text(encoding="utf-8")
    assert "density_percent" in wiki
    assert "data/traffic/schedules/" in wiki
    setup = (ROOT / "docs" / "wiki" / "Настройка.md").read_text(encoding="utf-8")
    assert "density_percent" in setup


def test_mutual_moscow_petersburg_flights_appear():
    flights = ScheduleGenerator("ULLI", seed=21, density_percent=100).generate_day()
    others = {flight.origin if flight.kind == "arrival" else flight.destination for flight in flights}
    assert others & set(BASE_AIRPORTS) - {"ULLI"}
    uuee = ScheduleGenerator("UUEE", seed=21, density_percent=100).generate_day()
    dest = {flight.origin if flight.kind == "arrival" else flight.destination for flight in uuee}
    assert "ULLI" in dest


def test_density_percent_keeps_positive_fraction():
    assert clamp_density_percent(0.4) == 1
    assert clamp_density_percent(0.5) == 1
    assert clamp_density_percent(0.6) == 1
    assert clamp_density_percent(1.5) == 2
    assert clamp_density_percent(50) == 50
    tiny = ScheduleGenerator("UUEE", seed=7, density_percent=0.4).generate_day()
    assert tiny
    half = ScheduleGenerator("UUEE", seed=7, density_percent=50).generate_day()
    full = ScheduleGenerator("UUEE", seed=7, density_percent=100).generate_day()
    assert 0 < len(half) < len(full)
    ratio = len(half) / len(full)
    assert 0.35 <= ratio <= 0.65
    empty = ScheduleGenerator("UUEE", seed=1).generate_window(8, hours=0)
    assert empty == ()


def test_foreign_carriers_do_not_fly_russian_cabotage():
    assert is_russian_icao("UUEE")
    assert is_russian_icao("UMKK")
    assert is_russian_icao("URSS")
    assert not is_russian_icao("UMMS")
    assert not is_russian_icao("UTTT")
    assert not is_russian_icao("LTFM")
    assert is_russian_cabotage("UUEE", "USSS")
    assert not is_russian_cabotage("UUEE", "OMDB")
    catalog = load_airlines()
    russian = {code for code in catalog.icaos() if is_russian_carrier(code)}
    foreign = {code for code in catalog.icaos() if not is_russian_carrier(code)}
    assert "AFL" in russian and "SDM" in russian
    assert {"THY", "UAE", "QTR", "FDB", "IRM"} <= foreign
    saw_foreign_international = False
    saw_russian_domestic = False
    saw_russian_international = False
    for icao in (*BASE_AIRPORTS, "URSS", "USSS"):
        for seed in range(6):
            flights = ScheduleGenerator(icao, seed=seed, density_percent=100).generate_day()
            assert flights
            for flight in flights:
                other = flight.destination if flight.kind == "departure" else flight.origin
                if flight.airline in foreign:
                    assert not is_russian_cabotage(flight.origin, flight.destination), (
                        flight.airline, flight.origin, flight.destination, flight.region,
                    )
                    assert flight.region == "international"
                    saw_foreign_international = True
                if flight.airline in russian and flight.region == "domestic":
                    saw_russian_domestic = True
                    assert is_russian_icao(other) or not is_russian_icao(icao)
                if flight.airline in russian and flight.region == "international":
                    saw_russian_international = True
    assert saw_foreign_international
    assert saw_russian_domestic
    assert saw_russian_international


def test_window_crosses_midnight_in_order_and_keeps_callsigns_unique():
    gen = ScheduleGenerator("UUEE", seed=4, density_percent=150)
    flights = gen.generate_window(22, hours=5)
    assert flights
    hours = [item.scheduled_hour for item in flights]
    assert 22 in hours and 23 in hours and 0 in hours
    deltas = [((item.scheduled_hour - 22) % 24, item.scheduled_sec) for item in flights]
    assert deltas == sorted(deltas)
    active: dict[str, float] = {}
    for flight in flights:
        stamp = ((flight.scheduled_hour - 22) % 24) * 3600.0 + (flight.scheduled_sec % 3600.0)
        expired = [code for code, until in active.items() if until <= stamp]
        for code in expired:
            del active[code]
        assert flight.callsign not in active
        active[flight.callsign] = stamp + flight.duration_min * 60.0
    again = ScheduleGenerator("UUEE", seed=4, density_percent=150).generate_window(22, hours=5)
    assert [_flight_key(item) for item in again] == [_flight_key(item) for item in flights]


def test_unknown_airport_fallback_has_no_self_flights():
    profile = load_schedule("URSS")
    assert profile.fallback is True
    flights = ScheduleGenerator("URSS", seed=9, density_percent=100).generate_day()
    assert flights
    for flight in flights:
        assert flight.origin != flight.destination
        assert "URSS" in {flight.origin, flight.destination}
        other = flight.destination if flight.kind == "departure" else flight.origin
        assert other != "URSS"


def test_schedule_types_match_stand_class_and_ulli_a340():
    types = set()
    catalog = load_airlines()
    for item in catalog.all():
        types.update(item.types)
    for path in list_schedule_files(SCHEDULES):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        for mapping in (raw.get("types") or {}).values():
            types.update(mapping)
    assert "A340" in types and "A310" in types and "CRJ2" in types
    for kind in sorted(types):
        width, equipment = aircraft_fit(kind)
        assert width in "ABCDEF"
        if kind in WIDE:
            assert equipment == "heavy", kind
        if kind in {"AT72", "AT76"}:
            assert equipment == "turboprops"
    apt = list(parse_apt_file(ROOT / "tests" / "fixtures" / "gateway" / "ulli_taxi.dat"))[0]
    stand = StandAllocator.from_airport(apt).pick(airline="IRM", icao_type="A340")
    assert stand is not None
    assert "heavy" in stand.equipment


def test_generated_installer_configs_keep_density_default():
    example = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    assert example["traffic"]["density_percent"] == 100
    files = sorted((ROOT / "installer" / "generated").glob("config-*.yaml"))
    assert files
    for path in files:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert data["traffic"]["density_percent"] == 100, path.name
        text = path.read_text(encoding="utf-8")
        assert "density_percent: 100" in text
