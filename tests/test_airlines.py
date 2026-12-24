"""Справочник авиакомпаний, поиск и подбор ливреи CSL."""
from pathlib import Path

import pytest

from ru_atc.phraseology.callsign import DEFAULT_AIRLINES
from ru_atc.traffic.airlines import (
    BASE_AIRPORTS,
    REQUIRED_AIRLINES,
    classify_csl_package,
    load_airlines,
    read_airlines,
    read_csl_models,
)

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "data" / "traffic" / "airlines.yaml"


def _catalog():
    return load_airlines()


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
    assert catalog.by_icao("afl").icao == "AFL"


def test_spoken_matches_existing_phraseology():
    table = _catalog().spoken_table()
    for code, spoken in DEFAULT_AIRLINES.items():
        if code in table:
            assert table[code] == spoken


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
    assert catalog.get("нет-такой") is None
    assert catalog.by_icao("ZZZ") is None
    assert catalog.by_iata("ZZ") is None


def test_search_by_airport_and_type():
    catalog = _catalog()
    uuee = {item.icao for item in catalog.for_airport("uuee")}
    assert {"AFL", "SDM", "THY", "UAE"} <= uuee
    a320 = {item.icao for item in catalog.for_type("A320")}
    assert {"AFL", "SBI", "SDM"} <= a320
    b738 = {item.icao for item in catalog.for_type("b738")}
    assert {"PBD", "UTA", "FDB"} <= b738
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


def test_fallback_without_livery_does_not_crash():
    catalog = _catalog()
    none = catalog.pick_livery("AFL", "A320", csl_names=[])
    assert none.fallback is True
    assert none.livery is None
    assert none.reason == "без ливреи"
    assert "livery" not in none.spawn_fields()
    assert none.spawn_fields()["airline"] == "AFL"

    missing = catalog.pick_livery("нет", "A320", csl_names=["BB_Airbus"])
    assert missing.fallback is True
    assert missing.livery is None
    assert missing.spawn_fields() == {}

    unknown_type = catalog.pick_livery("AFL", "????", csl_names=None)
    assert unknown_type.fallback is True
    assert unknown_type.livery is None


def _write_index(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "xsb_aircraft.txt").write_text(
        "EXPORT_NAME __Bluebell_Airbus\n"
        "OBJ8_AIRCRAFT A320_AFL\n"
        "AIRLINE A320 AFL\n"
        "OBJ8_AIRCRAFT A320_SBI\n"
        "AIRLINE A320 SBI\n"
        "LIVERY A320 AFL SKYTEAM\n",
        encoding="utf-8",
    )
    return folder


def test_inventory_picks_operator_and_special_livery(tmp_path):
    catalog = _catalog()
    models = read_csl_models(_write_index(tmp_path / "BB_Airbus"))
    hit = catalog.pick_livery("AFL", "A320", csl_names=["BB_Airbus"], models=models)
    assert hit.fallback is False
    assert hit.operator == "AFL"
    sbi = catalog.pick_livery("S7", "A320", csl_names=["BB_Airbus"], models=models)
    assert sbi.fallback is False
    assert sbi.operator == "SBI"
    miss = catalog.pick_livery("PBD", "B738", csl_names=["BB_Boeing"], models=models)
    assert miss.fallback is True
    assert miss.livery is None


def test_classify_csl_package_names():
    assert classify_csl_package("BB_Airbus") == "bluebell"
    assert classify_csl_package("Bluebell_Boeing") == "bluebell"
    assert classify_csl_package("X-CSL_A320") == "xcsl"
    assert classify_csl_package("A320") == "xcsl"
    assert classify_csl_package("BB_Live") == "bluebell"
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
    bad_type = text.replace("types: [A320, A321, A20N, A21N, A333, B77W, SU95]", "types: [A320, !!]", 1)
    path.write_text(bad_type, encoding="utf-8")
    with pytest.raises(ValueError):
        read_airlines(path)
    bad_apt = text.replace("UUEE: {hub: true, weight: 100}", "UUEE: {hub: true, weight: 100}\n      UIII: {hub: false, weight: 1}", 1)
    path.write_text(bad_apt, encoding="utf-8")
    with pytest.raises(ValueError, match="аэропорт"):
        read_airlines(path)
