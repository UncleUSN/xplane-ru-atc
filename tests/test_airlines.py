"""Справочник авиакомпаний, поиск и подбор ливреи CSL."""
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from ru_atc.phraseology.callsign import DEFAULT_AIRLINES
from ru_atc.traffic.airlines import (
    BASE_AIRPORTS,
    KNOWN_TYPES_WITHOUT_PERFORMANCE,
    REQUIRED_AIRLINES,
    classify_csl_package,
    load_airlines,
    read_airlines,
    read_csl_models,
)
from ru_atc.traffic.performance import load_performance

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "data" / "traffic" / "airlines.yaml"
SCHEMA = json.loads((ROOT / "plugin" / "protocol" / "v1" / "envelope.schema.json").read_text(encoding="utf-8"))

# ICAO, IATA и русский радиопозывной. Позывные российских компаний — из DEFAULT_AIRLINES.
EXPECTED = {
    "AFL": ("SU", "Аэрофлот"),
    "SDM": ("FV", "Россия"),
    "SBI": ("S7", "Сибирь"),
    "PBD": ("DP", "Победа"),
    "SVR": ("U6", "Уральские"),
    "UTA": ("UT", "ЮТэйр"),
    "NWS": ("N4", "Нордвинд"),
    "AZO": ("A4", "Азимут"),
    "RWZ": ("WZ", "Ред Вингс"),
    "AUL": ("5N", "Смартавиа"),
    "LLM": ("YC", "Ямал"),
    "AZV": ("ZF", "Азур"),
    "TYA": ("Y7", "Нордстар"),
    "KAR": ("EO", "Пегас"),
    "RLU": ("7R", "РусЛайн"),
    "SYL": ("R3", "Якутия"),
    "GZP": ("4G", "Газпром"),
    "ABG": ("RL", "Роял Флайт"),
    "SHU": ("HZ", "Аврора"),
    "IAE": ("IO", "ИрАэро"),
    "DRU": ("6R", "Алроса"),
    "SSF": ("D2", "Северсталь"),
    "IZA": ("I8", "Ижавиа"),
    "UVT": ("RT", "ЮВТ"),
    "THY": ("TK", "Тёркиш"),
    "UAE": ("EK", "Эмирейтс"),
    "FDB": ("FZ", "Флайдубай"),
    "QTR": ("QR", "Катар"),
    "ASL": ("JU", "Эйр Сербия"),
    "BRU": ("B2", "Белавиа"),
    "UZB": ("HY", "Узбекские"),
    "AHY": ("J2", "Азал"),
    "CCA": ("CA", "Эйр Чайна"),
    "CSN": ("CZ", "Чайна Саутерн"),
    "CES": ("MU", "Чайна Истерн"),
    "ETD": ("EY", "Этихад"),
    "PGT": ("PC", "Пегасус"),
    "KZR": ("KC", "Астана"),
    "SMR": ("SZ", "Сомон Эйр"),
    "IRM": ("W5", "Махан"),
    "MSR": ("MS", "Иджипт"),
    "CHH": ("HU", "Хайнань"),
}


def _catalog():
    return load_airlines()


def _spawn_ok(fields: dict) -> None:
    message = {
        "v": 1,
        "op": "spawn",
        "seq": 2,
        "session": "a1b2c3d4e5f60718",
        "id": "sbi213",
        "icao_type": "A320",
        "callsign": "SBI213",
        "lat": 55.97,
        "lon": 37.41,
        "alt_ft": 630,
        "heading": 263,
    }
    message.update(fields)
    Draft202012Validator(SCHEMA).validate(message)
    assert "livery" not in fields or fields["livery"]


def test_catalog_covers_four_airports_and_key_carriers():
    catalog = _catalog()
    codes = set(catalog.icaos())
    for code in REQUIRED_AIRLINES:
        assert code in codes
    for airport in BASE_AIRPORTS:
        serving = catalog.for_airport(airport)
        assert serving, airport
        assert any(item.share(airport).hub for item in serving)
    assert catalog.for_airport("UUEE", hub_only=True)[0].icao == "AFL"
    assert {item.icao for item in catalog.for_airport("ULLI", hub_only=True)} >= {"SDM"}
    assert {item.icao for item in catalog.for_airport("UUDD", hub_only=True)} >= {"SBI"}
    assert {item.icao for item in catalog.for_airport("UUWW", hub_only=True)} >= {"PBD", "UTA"}
    afl = catalog.by_icao("AFL")
    assert afl is not None
    assert afl.iata == "SU"
    assert afl.spoken == "Аэрофлот"
    assert "A320" in afl.types
    assert "B738" in afl.types
    assert "SU95" not in afl.types
    assert catalog.by_icao("afl").icao == "AFL"
    kar = catalog.by_icao("KAR")
    assert kar is not None
    assert set(kar.types) == {"B772", "E190"}
    assert kar.serves("UUEE")
    pbd = catalog.by_icao("PBD")
    assert pbd is not None
    assert pbd.types == ("B738",)


def test_icao_iata_and_spoken_table():
    catalog = _catalog()
    assert set(catalog.icaos()) == set(EXPECTED)
    for icao, (iata, spoken) in EXPECTED.items():
        item = catalog.by_icao(icao)
        assert item is not None, icao
        assert item.iata == iata, icao
        assert item.spoken == spoken, icao
        assert catalog.by_iata(iata).icao == icao


def test_spoken_matches_existing_phraseology():
    table = _catalog().spoken_table()
    for code, spoken in DEFAULT_AIRLINES.items():
        assert code in table, code
        assert table[code] == spoken


def test_types_are_known_to_performance_or_listed_extras():
    known = set(load_performance().icaos()) | set(KNOWN_TYPES_WITHOUT_PERFORMANCE)
    extras = set()
    for item in _catalog().all():
        extras.update(kind for kind in item.types if kind not in load_performance().icaos())
        for kind in item.types:
            assert kind in known, f"{item.icao} {kind}"
            perf = load_performance().get(kind)
            assert perf.fallback is False, f"{item.icao} {kind}"
    assert extras <= set(KNOWN_TYPES_WITHOUT_PERFORMANCE)
    assert extras == set()


def test_lookup_by_iata_and_alias():
    catalog = _catalog()
    assert catalog.by_iata("SU").icao == "AFL"
    assert catalog.by_iata("s7").icao == "SBI"
    assert catalog.get("SU").icao == "AFL"
    assert catalog.get("S7").icao == "SBI"
    assert catalog.get("DP").icao == "PBD"
    assert catalog.get("аэрофлот").icao == "AFL"
    assert catalog.get("Сибирь").icao == "SBI"
    assert catalog.get("YC").icao == "LLM"
    assert catalog.get("Пегас").icao == "KAR"
    assert catalog.get("Пегасус").icao == "PGT"
    assert catalog.get("нет-такой") is None
    assert catalog.by_icao("ZZZ") is None
    assert catalog.by_iata("ZZ") is None


def test_search_by_airport_and_type():
    catalog = _catalog()
    uuee = {item.icao for item in catalog.for_airport("uuee")}
    assert {"AFL", "SDM", "THY", "UAE", "KAR", "SHU"} <= uuee
    a320 = {item.icao for item in catalog.for_type("A320")}
    assert {"AFL", "SBI", "SDM"} <= a320
    b738 = {item.icao for item in catalog.for_type("b738")}
    assert {"PBD", "UTA", "FDB", "AFL"} <= b738
    assert catalog.for_type("ZZZZ") == ()
    assert catalog.for_airport("UUEE")[0].share("UUEE").weight >= catalog.for_airport("UUEE")[-1].share("UUEE").weight


def test_bluebell_and_xcsl_livery_pick():
    catalog = _catalog()
    bluebell = catalog.pick_livery("AFL", "A320", csl_names=["BB_Airbus", "BB_Boeing"])
    assert bluebell.fallback is False
    assert bluebell.family == "bluebell"
    assert bluebell.operator == "AFL"
    assert bluebell.airline == "AFL"
    assert bluebell.livery is None
    assert bluebell.spawn_fields() == {"airline": "AFL"}
    _spawn_ok(bluebell.spawn_fields())

    xcsl = catalog.pick_livery("SBI", "A320", csl_names=["A320", "B738"])
    assert xcsl.fallback is False
    assert xcsl.family == "xcsl"
    assert xcsl.operator == "SBI"

    both = catalog.pick_livery("SU", "A320", csl_names=["A320", "BB_Airbus"])
    assert both.family == "bluebell"
    assert both.operator == "AFL"

    alias = catalog.pick_livery("s7", "B738", csl_names=["BB_Boeing"])
    assert alias.airline == "SBI"
    assert alias.operator == "SBI"

    marked = catalog.pick_livery("AFL", "A320", csl_names=["BB_Airbus (livetraffic)"])
    assert marked.family == "bluebell"
    assert marked.fallback is False


def test_empty_bluebell_falls_through_to_xcsl_or_plain_model():
    catalog = _catalog()
    only_bluebell = catalog.pick_livery("PBD", "B738", csl_names=["BB_Boeing"])
    assert only_bluebell.fallback is True
    assert only_bluebell.livery is None
    assert only_bluebell.spawn_fields() == {"airline": "PBD"}
    _spawn_ok(only_bluebell.spawn_fields())

    mixed = catalog.pick_livery("PBD", "B738", csl_names=["BB_Boeing", "B738"])
    assert mixed.fallback is False
    assert mixed.family == "xcsl"
    assert mixed.operator == "PBD"

    azimuth = catalog.pick_livery("AZO", "SU95", csl_names=["BB_Airbus", "SU95"])
    assert azimuth.fallback is True
    assert azimuth.livery is None
    _spawn_ok(azimuth.spawn_fields())


def test_fallback_without_livery_does_not_crash():
    catalog = _catalog()
    none = catalog.pick_livery("AFL", "A320", csl_names=[])
    assert none.fallback is True
    assert none.livery is None
    assert none.reason == "без ливреи"
    assert "livery" not in none.spawn_fields()
    assert none.spawn_fields()["airline"] == "AFL"
    _spawn_ok(none.spawn_fields())

    missing = catalog.pick_livery("нет", "A320", csl_names=["BB_Airbus"])
    assert missing.fallback is True
    assert missing.livery is None
    assert missing.spawn_fields() == {}

    unknown_type = catalog.pick_livery("AFL", "????", csl_names=None)
    assert unknown_type.fallback is True
    assert unknown_type.livery is None

    empty = catalog.pick_livery("AFL", "A320", csl_names=[])
    assert "" not in empty.spawn_fields().values()


def _write_index(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "xsb_aircraft.txt").write_text(
        "EXPORT_NAME __Bluebell_Airbus\n"
        "OBJ8_AIRCRAFT A320_AFL\n"
        "AIRLINE A320 AFL\n"
        "OBJ8_AIRCRAFT A320_SBI\n"
        "AIRLINE A320 SBI\n"
        "LIVERY A320 AFL SKYTEAM\n"
        "AIRLINE A320 - WHITE\n",
        encoding="utf-8",
    )
    return folder


def test_inventory_picks_operator_and_special_livery(tmp_path):
    catalog = _catalog()
    models = read_csl_models(_write_index(tmp_path / "BB_Airbus"))
    assert any(item.operator == "" and item.livery == "WHITE" for item in models)
    hit = catalog.pick_livery("AFL", "A320", csl_names=["BB_Airbus"], models=models)
    assert hit.fallback is False
    assert hit.operator == "AFL"
    sbi = catalog.pick_livery("S7", "A320", csl_names=["BB_Airbus"], models=models)
    assert sbi.fallback is False
    assert sbi.operator == "SBI"
    miss = catalog.pick_livery("PBD", "B738", csl_names=["BB_Boeing"], models=models)
    assert miss.fallback is True
    assert miss.livery is None
    wrong_type = catalog.pick_livery("AFL", "B738", csl_names=["BB_Boeing"], models=models)
    assert wrong_type.fallback is True
    assert wrong_type.livery is None

    text = CATALOG.read_text(encoding="utf-8").replace(
        "      bluebell: [AFL]\n      xcsl: [AFL]",
        "      bluebell: [AFL]\n      xcsl: [AFL]\n      special: SKYTEAM",
        1,
    )
    path = tmp_path / "special.yaml"
    path.write_text(text, encoding="utf-8")
    special = read_airlines(path).pick_livery("AFL", "A320", csl_names=["BB_Airbus"], models=models)
    assert special.fallback is False
    assert special.livery == "SKYTEAM"
    assert special.spawn_fields() == {"airline": "AFL", "livery": "SKYTEAM"}
    _spawn_ok(special.spawn_fields())


def test_classify_csl_package_names():
    assert classify_csl_package("BB_Airbus") == "bluebell"
    assert classify_csl_package("Bluebell_Boeing") == "bluebell"
    assert classify_csl_package("X-CSL_A320") == "xcsl"
    assert classify_csl_package("A320") == "xcsl"
    assert classify_csl_package("SU95") == "xcsl"
    assert classify_csl_package("BB_Live") == "bluebell"
    assert classify_csl_package("BB_Airbus (livetraffic)") == "bluebell"
    assert classify_csl_package("A320 (xpilot)") == "xcsl"
    assert classify_csl_package("Ship") == "other"


def test_bad_airlines_file_is_russian(tmp_path):
    missing = tmp_path / "нет.yaml"
    with pytest.raises(ValueError, match="не читается"):
        read_airlines(missing)
    text = CATALOG.read_text(encoding="utf-8")
    broken = text.replace("spoken: Аэрофлот", "spoken: Aeroflot", 1)
    path = tmp_path / "bad.yaml"
    path.write_text(broken, encoding="utf-8")
    with pytest.raises(ValueError, match="фразеологией"):
        read_airlines(path)
    dup = text.replace("iata: FV", "iata: SU", 1)
    path.write_text(dup, encoding="utf-8")
    with pytest.raises(ValueError, match="IATA"):
        read_airlines(path)
    empty = text.replace("spoken: Аэрофлот", "spoken: ''", 1)
    path.write_text(empty, encoding="utf-8")
    with pytest.raises(ValueError, match="радиопозывной"):
        read_airlines(path)
    bad_type = text.replace("types: [A320, A321, A20N, A21N, A333, B738, B77W]", "types: [A320, !!]", 1)
    path.write_text(bad_type, encoding="utf-8")
    with pytest.raises(ValueError):
        read_airlines(path)
    bad_apt = text.replace("UUEE: {hub: true, weight: 100}", "UUEE: {hub: true, weight: 100}\n      UIII: {hub: false, weight: 1}", 1)
    path.write_text(bad_apt, encoding="utf-8")
    with pytest.raises(ValueError, match="аэропорт"):
        read_airlines(path)
    dropped = text.replace("  SHU:\n", "  XXX:\n", 1)
    path.write_text(dropped, encoding="utf-8")
    with pytest.raises(ValueError, match="нет компании"):
        read_airlines(path)
