"""Запросы и readback AI-пилотов на русской фразеологии."""
from __future__ import annotations

import pytest

from ru_atc.ai.callsign import spoken_callsign
from ru_atc.ai.phraseology import (
    READBACK_KINDS,
    REQUEST_KINDS,
    AiPilotRadio,
    AtcInstruction,
    enqueue_ai_phrase,
    instruction_keys,
    taxiway_words,
)
from ru_atc.phraseology.numbers import (
    alt_to_words,
    digits_to_words,
    freq_to_words,
    int_to_words,
    level_to_words,
    runway_to_words,
)
from ru_atc.phraseology.parser import parse
from ru_atc.radio_bus import ROLE_AI, RadioBus


RADIO = AiPilotRadio("AFL1234", airline="AFL")
GROUND = "Шереметьево-Руление"
TOWER = "Шереметьево-Старт"
RADAR = "Шереметьево-Круг"
APPROACH = "Шереметьево-Подход"


def _norm(text: str) -> str:
    return text.lower().replace("ё", "е")


def _has_all(text: str, keys) -> None:
    blob = _norm(text)
    missing = [key for key in keys if _norm(str(key)) not in blob]
    assert not missing, f"нет {missing} в «{text}»"


# ---------------------------------------------------------------------------
# Позывные
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw,airline,label,icao", [
    ("AFL1234", "AFL", "Аэрофлот 1234", "AFL"),
    ("AFL1234", None, "Аэрофлот 1234", "AFL"),
    ("SBI25", "SBI", "Сибирь 25", "SBI"),
    ("SBI25", None, "Сибирь 25", "SBI"),
    ("PBD6105", "PBD", "Победа 6105", "PBD"),
    ("PBD6105", None, "Победа 6105", "PBD"),
    ("SDM738", "SDM", "Россия 738", "SDM"),
    ("Аэрофлот 1234", None, "Аэрофлот 1234", "AFL"),
    ("Сибирь 25", None, "Сибирь 25", "SBI"),
    ("Победа 6105", None, "Победа 6105", "PBD"),
    ("RA-73123", None, "RA 73123", ""),
    ("1234", "AFL", "Аэрофлот 1234", "AFL"),
])
def test_spoken_callsign_from_icao_and_radio_form(raw, airline, label, icao):
    hit = spoken_callsign(raw, airline)
    assert hit.label == label
    assert hit.icao == icao


def test_unknown_airline_keeps_icao_code():
    hit = spoken_callsign("ZZZ12")
    assert hit.label == "ZZZ 12"
    assert hit.kind == "raw"


def test_callsign_speech_uses_digit_words():
    radio = AiPilotRadio("AFL1234")
    phrase = radio.request_taxi(GROUND)
    assert radio.callsign == "Аэрофлот 1234"
    assert "Аэрофлот 1234" in phrase.display
    assert "Аэрофлот один два три четыре" in phrase.speech
    assert "1234" not in phrase.speech


@pytest.mark.parametrize("raw,spoken_num", [
    ("SBI25", "два пять"),
    ("PBD6105", "шесть один ноль пять"),
    ("AFL1234", "один два три четыре"),
])
def test_airline_number_is_spoken_digit_by_digit(raw, spoken_num):
    phrase = AiPilotRadio(raw).request_push_start(GROUND)
    assert spoken_num in phrase.speech
    assert spoken_callsign(raw).speech.endswith(spoken_num)


# ---------------------------------------------------------------------------
# Запросы
# ---------------------------------------------------------------------------
REQUEST_CASES = [
    ("startup", {"station": GROUND, "stand": "20"}, "request_startup",
     ["Шереметьево-Руление", "Аэрофлот 1234", "стоянк", "20", "разрешите запуск"]),
    ("pushback", {"station": GROUND}, "request_pushback",
     ["Аэрофлот 1234", "разрешите буксировку"]),
    ("push_start", {"station": GROUND, "stand": "12"}, "request_push_start",
     ["буксировку и запуск", "стоянк", "12"]),
    ("taxi", {"station": GROUND, "runway": "24C"}, "request_taxi",
     ["разрешите руление", "ВПП", "24"]),
    ("ready_preliminary", {"station": TOWER, "runway": "24C"}, "request_lineup",
     ["на предварительном", "исполнительный", "24"]),
    ("ready_executive", {"station": TOWER, "runway": "24C"}, "ready_departure",
     ["на исполнительном", "к взлёту готов", "24"]),
    ("check_in_ground", {"station": GROUND, "stand": "20"}, "check_in",
     ["Шереметьево-Руление", "здравствуйте", "стоянк", "на связи"]),
    ("check_in_tower", {"station": TOWER, "runway": "24C"}, "check_in",
     ["Шереметьево-Старт", "на предварительном", "24"]),
    ("check_in_radar", {"station": RADAR, "altitude_ft": 2000, "climbing_to_ft": 6000},
     "report_airborne", ["Шереметьево-Круг", "в наборе", "прохожу", "2000", "6000"]),
    ("check_in_approach", {"station": APPROACH, "level": 70, "descending_to_fl": 50},
     "check_in", ["Шереметьево-Подход", "эшелон", "070"]),
    ("runway_vacated", {"station": GROUND, "runway": "24C"}, "runway_vacated",
     ["освободил", "24"]),
    ("go_around", {"station": TOWER}, "going_around",
     ["ухожу на второй круг"]),
    ("request_landing", {"station": TOWER, "runway": "24C"}, "request_landing",
     ["к посадке готов", "24"]),
]


@pytest.mark.parametrize("kind,kwargs,intent,keys", REQUEST_CASES)
def test_every_request_kind_has_callsign_and_parser_intent(kind, kwargs, intent, keys):
    phrase = RADIO.request(kind, **kwargs)
    assert phrase.kind == kind
    assert phrase.role in ("request", "report")
    assert RADIO.callsign in phrase.display
    _has_all(phrase.display, keys)
    parsed = parse(phrase.display)
    assert intent in parsed.intents or parsed.intent == intent
    assert parsed.callsign is not None
    assert parsed.callsign.spoken == "Аэрофлот"
    assert parsed.callsign.number == "1234"


def test_all_request_kinds_are_covered():
    covered = {row[0] for row in REQUEST_CASES}
    assert covered == set(REQUEST_KINDS)


def test_request_speech_renders_runway_and_altitude_with_numbers_py():
    taxi = RADIO.request_taxi(GROUND, runway="24C")
    assert runway_to_words("24C") in taxi.speech
    assert "24C" not in taxi.speech
    climb = RADIO.check_in_radar(RADAR, altitude_ft=2000, climbing_to_ft=6000)
    assert alt_to_words(2000) in climb.speech
    assert alt_to_words(6000) in climb.speech
    assert "2000" not in climb.speech
    parsed = parse(climb.display)
    assert parsed.slots.get("alt_ft") == 2000
    assert parsed.slots.get("target_alt_ft") == 6000
    level = RADIO.check_in_approach(APPROACH, level=70)
    assert f"эшелон {level_to_words(70)}" in level.speech
    stand = RADIO.request_startup(GROUND, stand="20")
    assert "стоянка двадцать" in stand.speech
    assert "стоянка 20" in stand.display


def test_tower_arrival_check_in_reports_final():
    phrase = RADIO.check_in_tower(TOWER, runway="24L", arrival=True)
    _has_all(phrase.display, ["на посадочном", "24", "левая"])
    assert parse(phrase.display).intent in ("report_established", "check_in")


def test_unknown_request_kind_raises():
    with pytest.raises(ValueError, match="неизвестный запрос"):
        RADIO.request("coffee")


# ---------------------------------------------------------------------------
# Readback: каждый тип и ключевые элементы
# ---------------------------------------------------------------------------
READBACK_CASES = [
    (AtcInstruction("startup", qnh=998),
     ["запуск разрешили", "QNH", "998"]),
    (AtcInstruction("pushback"),
     ["буксировку разрешили"]),
    (AtcInstruction("push_start", qnh=998),
     ["буксировку и запуск разрешили", "QNH", "998"]),
    (AtcInstruction("taxi", runway="24C", taxiways=("A", "B"), hold_short_runway="06L", qnh=998),
     ["рулю", "предварительн", "24", "центральная", "Альфа", "Браво", "06", "левая", "ожида", "QNH", "998"]),
    (AtcInstruction("taxi", dest="stand", stand="20", taxiways=("M4",)),
     ["рулю", "стоянк", "20", "Майк"]),
    (AtcInstruction("hold_short", runway="24C"),
     ["ожидаю", "перед ВПП", "24", "центральная"]),
    (AtcInstruction("cross_runway", runway="06L"),
     ["пересекаю", "ВПП", "06", "левая"]),
    (AtcInstruction("give_way", give_way_to="SBI25"),
     ["уступаю", "Сибирь", "25"]),
    (AtcInstruction("pass_traffic", give_way_to="SBI25"),
     ["ожидаю", "пропускаю", "Сибирь", "25"]),
    (AtcInstruction("continue_taxi"),
     ["продолжаю руление"]),
    (AtcInstruction("lineup", runway="24C"),
     ["исполнительный", "ВПП", "24"]),
    (AtcInstruction("takeoff", runway="24C"),
     ["ВПП", "24", "взлетаю"]),
    (AtcInstruction("landing", runway="24L"),
     ["ВПП", "24", "левая", "посадку разрешили"]),
    (AtcInstruction("go_around"),
     ["ухожу на второй круг"]),
    (AtcInstruction("continue_approach", runway="24C"),
     ["продолжаю заход", "24"]),
    (AtcInstruction("vacate", runway="24C", taxiways=("B4",)),
     ["освобождаю", "Браво", "24"]),
    (AtcInstruction("vacate", runway="24C"),
     ["освобождаю ВПП", "24"]),
    (AtcInstruction("climb", level=120),
     ["набираю", "эшелон", "120"]),
    (AtcInstruction("climb", altitude_ft=6000),
     ["набираю", "6000"]),
    (AtcInstruction("descend", level=70),
     ["снижаюсь", "эшелон", "070"]),
    (AtcInstruction("descend", altitude_ft=3000, qnh=998),
     ["снижаюсь", "3000", "QNH", "998"]),
    (AtcInstruction("heading", heading=240),
     ["курс", "240"]),
    (AtcInstruction("speed", speed_kt=210),
     ["скорость", "210"]),
    (AtcInstruction("hold", hold_fix="LAKIB"),
     ["ожидаю", "LAKIB"]),
    (AtcInstruction("direct", direct_fix="LAKIB"),
     ["прямо", "LAKIB"]),
    (AtcInstruction("approach", approach="ILS", runway="24C"),
     ["заход", "ILS", "ВПП", "24", "разрешили"]),
    (AtcInstruction("contact", station=RADAR, freq=120.675),
     ["работаю", "Шереметьево-Круг", "120.675"]),
    (AtcInstruction("qnh", qnh=998),
     ["QNH", "998"]),
    (AtcInstruction("qfe", qfe=748),
     ["QFE", "748"]),
    (AtcInstruction("squawk", squawk="1501"),
     ["ответчик", "1501"]),
]


@pytest.mark.parametrize("instruction,keys", READBACK_CASES)
def test_readback_contains_every_key_element(instruction, keys):
    phrase = RADIO.readback(instruction)
    assert phrase.role == "readback"
    assert phrase.display.endswith(RADIO.callsign) or RADIO.callsign in phrase.display
    _has_all(phrase.display, keys)
    _has_all(phrase.display, instruction_keys(instruction))
    parsed = parse(phrase.display)
    assert RADIO.callsign in phrase.display
    if instruction.kind not in ("give_way", "pass_traffic"):
        assert parsed.callsign is not None
        assert parsed.callsign.label == "Аэрофлот 1234"
    else:
        # В повторе первым звучит чужой борт, свой позывной — в конце.
        assert "Сибирь 25" in phrase.display


def test_all_readback_kinds_are_covered():
    covered = {case[0].kind for case in READBACK_CASES}
    assert covered == set(READBACK_KINDS)


def test_combined_instruction_reads_back_every_slot():
    ins = AtcInstruction(
        "climb",
        level=120,
        heading=240,
        speed_kt=250,
        station=RADAR,
        freq=120.675,
        squawk= "1501",
        qnh=998,
    )
    phrase = RADIO.readback(ins)
    _has_all(phrase.display, [
        "набираю", "120", "курс", "240", "скорость", "250",
        "Шереметьево-Круг", "120.675", "ответчик", "1501", "QNH", "998",
        "Аэрофлот 1234",
    ])
    _has_all(phrase.speech, [
        level_to_words(120),
        digits_to_words("240"),
        int_to_words(250),
        freq_to_words(120.675),
        digits_to_words("1501"),
        int_to_words(998),
        "один два три четыре",
    ])


def test_readback_speech_uses_numbers_py_for_runway_freq_heading_squawk():
    taxi = RADIO.readback(AtcInstruction(
        "taxi", runway="06L", taxiways=("A", "M4"), hold_short_runway="24C", qnh=1013,
    ))
    assert runway_to_words("06L") in taxi.speech
    assert runway_to_words("24C") in taxi.speech
    assert "альфа" in taxi.speech
    assert "майк четыре" in taxi.speech
    assert int_to_words(1013) in taxi.speech
    assert "1013" not in taxi.speech

    contact = RADIO.readback(AtcInstruction("contact", station=TOWER, freq=131.5))
    assert freq_to_words(131.5) in contact.speech
    heading = RADIO.readback(AtcInstruction("heading", heading=40))
    assert digits_to_words("040") in heading.speech
    sq = RADIO.readback(AtcInstruction("squawk", squawk="0711"))
    assert digits_to_words("0711") in sq.speech
    qfe = RADIO.readback(AtcInstruction("qfe", qfe=748))
    assert int_to_words(748) in qfe.speech
    assert "миллиметр" in qfe.speech


def test_give_way_other_traffic_uses_airline_name_and_digit_speech():
    phrase = AiPilotRadio("PBD6105").readback(AtcInstruction("give_way", give_way_to="AFL1234"))
    _has_all(phrase.display, ["Победа 6105", "Аэрофлот", "1234", "уступаю"])
    assert "Аэрофлот один два три четыре" in phrase.speech
    assert "Победа шесть один ноль пять" in phrase.speech


def test_taxiway_words_match_radio_alphabet():
    assert taxiway_words("A") == ("Альфа", "альфа")
    assert taxiway_words("M4") == ("Майк 4", "майк четыре")


def test_readback_from_kind_string():
    phrase = RADIO.readback("hold_short", runway="24R")
    _has_all(phrase.display, ["ожидаю", "перед ВПП", "24", "правая"])


def test_unknown_readback_kind_raises():
    with pytest.raises(ValueError, match="неизвестный тип"):
        RADIO.readback(AtcInstruction("coffee"))


def test_enqueue_puts_ai_phrase_on_radio_bus():
    bus = RadioBus(clock=lambda: 0.0)
    phrase = RADIO.request_taxi(GROUND)
    tx = enqueue_ai_phrase(bus, 121.8, phrase, lat=55.97, lon=37.41, alt_ft=0.0, now=0.0)
    assert tx.role == ROLE_AI
    assert tx.callsign == "Аэрофлот 1234"
    assert tx.text == phrase.display
    started = bus.tick(now=0.0)
    assert started and started[0].text == phrase.display


def test_generated_wiki_examples_match_the_radio_page():
    from pathlib import Path
    page = (Path(__file__).resolve().parents[1] / "docs" / "wiki" / "Радиообмен.md").read_text(encoding="utf-8")
    a, s, p = AiPilotRadio("AFL1234"), AiPilotRadio("SBI25"), AiPilotRadio("PBD6105")
    generated = [
        a.request_push_start(GROUND, stand="20").display,
        s.request_taxi(GROUND).display,
        p.ready_preliminary(TOWER).display,
        a.ready_executive(TOWER).display,
        s.check_in_ground(GROUND, stand="12").display,
        p.check_in_tower(TOWER, runway="24C").display,
        a.check_in_radar(RADAR, altitude_ft=2000, climbing_to_ft=6000).display,
        s.check_in_approach(APPROACH, level=70).display,
        a.report_runway_vacated(GROUND, runway="24C").display,
        p.report_go_around().display,
        a.readback(AtcInstruction("push_start", qnh=998)).display,
        s.readback(AtcInstruction("taxi", runway="24C", taxiways=("A", "B"), hold_short_runway="06L")).display,
        p.readback(AtcInstruction("hold_short", runway="24C")).display,
        a.readback(AtcInstruction("cross_runway", runway="06L")).display,
        s.readback(AtcInstruction("give_way", give_way_to="AFL1234")).display,
        p.readback(AtcInstruction("lineup", runway="24C")).display,
        a.readback(AtcInstruction("takeoff", runway="24C")).display,
        s.readback(AtcInstruction("landing", runway="24L")).display,
        p.readback(AtcInstruction("go_around")).display,
        a.readback(AtcInstruction("climb", level=120, heading=240, speed_kt=250)).display,
        s.readback(AtcInstruction("descend", altitude_ft=3000, qnh=998)).display,
        p.readback(AtcInstruction("direct", direct_fix="LAKIB", hold_fix="LAKIB")).display,
        a.readback(AtcInstruction("approach", approach="ILS", runway="24C")).display,
        s.readback(AtcInstruction("contact", station=RADAR, freq=120.675, squawk="1501")).display,
        p.readback(AtcInstruction("qfe", qfe=748)).display,
    ]
    missing = [line for line in generated if line not in page]
    assert not missing, missing


def test_sibir_and_pobeda_requests_keep_their_callsigns():
    sibir = AiPilotRadio("SBI25").request_taxi(GROUND)
    pobeda = AiPilotRadio("PBD6105").ready_executive(TOWER)
    assert sibir.display.startswith("Шереметьево-Руление, Сибирь 25")
    assert "Победа 6105" in pobeda.display
    assert parse(sibir.display).callsign.label == "Сибирь 25"
    assert parse(pobeda.display).callsign.label == "Победа 6105"


@pytest.mark.parametrize("raw,airline,label,kind", [
    ("AFL0123", None, "Аэрофлот 123", "airline"),
    ("AFL0001", "AFL", "Аэрофлот 1", "airline"),
    ("Сибирь 025", None, "Сибирь 25", "airline"),
    ("AFL 1234", None, "Аэрофлот 1234", "airline"),
    ("AFL-1234", None, "Аэрофлот 1234", "airline"),
    ("afl1234", None, "Аэрофлот 1234", "airline"),
    ("RA73123", None, "RA 73123", "registration"),
    ("РА-73123", None, "RA 73123", "registration"),
    ("RA-01234", None, "RA 01234", "registration"),
    ("ZZZ1234", None, "ZZZ 1234", "raw"),
    ("XYZ1", None, "XYZ 1", "raw"),
    ("", None, "", "raw"),
    ("   ", None, "", "raw"),
    ("AFL", None, "AFL", "raw"),
    ("1234", None, "1234", "raw"),
    ("???", None, "???", "raw"),
    ("VP-BXX", None, "VP-BXX", "raw"),
    ("AFL12345", None, "AFL12345", "raw"),
])
def test_callsign_edge_cases(raw, airline, label, kind):
    hit = spoken_callsign(raw, airline)
    assert hit.label == label
    assert hit.kind == kind


def test_empty_and_unknown_callsign_still_builds_a_request():
    empty = AiPilotRadio("")
    phrase = empty.request_taxi(GROUND)
    assert "разрешите руление" in phrase.display
    unknown = AiPilotRadio("ZZZ12")
    spoken = unknown.request_push_start(GROUND)
    assert "ZZZ 12" in spoken.display
    assert "один два" in spoken.speech


def test_pilot_readback_does_not_use_controller_verb_razreshayu():
    samples = [
        RADIO.readback(AtcInstruction("startup", qnh=998)),
        RADIO.readback(AtcInstruction("pushback")),
        RADIO.readback(AtcInstruction("push_start", qnh=998)),
        RADIO.readback(AtcInstruction("landing", runway="24L")),
        RADIO.readback(AtcInstruction("approach", approach="ILS", runway="06R")),
    ]
    for phrase in samples:
        assert "разрешаю" not in phrase.display.lower()
        assert "разрешаю" not in phrase.speech.lower()
        assert "разрешили" in phrase.display.lower()


def test_heading_360_and_zero_stay_north():
    for raw in (360, 0, 720):
        ins = AtcInstruction("heading", heading=raw)
        assert ins.heading == 360
        phrase = RADIO.readback(ins)
        assert "курс 360" in phrase.display
        assert digits_to_words("360") in phrase.speech
        assert "000" not in phrase.display
        _has_all(phrase.display, instruction_keys(ins))


def test_speed_display_agrees_with_russian_knots():
    one = RADIO.readback(AtcInstruction("speed", speed_kt=1))
    two = RADIO.readback(AtcInstruction("speed", speed_kt=22))
    many = RADIO.readback(AtcInstruction("speed", speed_kt=210))
    assert "скорость 1 узел" in one.display
    assert "скорость один узел" in one.speech
    assert "скорость 22 узла" in two.display
    assert "скорость двадцать два узла" in two.speech
    assert "скорость 210 узлов" in many.display


def test_runway_sides_and_833_frequency_go_through_numbers_py():
    taxi = RADIO.request_taxi(GROUND, runway="06R")
    assert "06 правая" in taxi.display
    assert runway_to_words("06R") in taxi.speech
    left = RADIO.readback(AtcInstruction("landing", runway="24L"))
    assert "24 левая" in left.display
    assert runway_to_words("24L") in left.speech
    hold = RADIO.readback(AtcInstruction("hold_short", runway="06R"))
    assert "06 правая" in hold.display
    contact = RADIO.readback(AtcInstruction("contact", station=RADAR, freq=118.005))
    assert "118.005" in contact.display
    assert freq_to_words(118.005) in contact.speech
    assert "118.005" not in contact.speech
    quarter = RADIO.readback(AtcInstruction("contact", freq=121.800))
    assert "121.8" in quarter.display
    assert freq_to_words(121.8) in quarter.speech


def test_radar_check_in_keeps_current_and_target_apart():
    climb = RADIO.check_in_radar(RADAR, level=70, climbing_to_fl=120)
    parsed = parse(climb.display)
    assert parsed.slots.get("level") == 70
    assert parsed.slots.get("target_level") == 120
    assert "прохожу" in climb.display


def test_readback_covers_every_required_slot_together():
    ins = AtcInstruction(
        "taxi",
        runway="24L",
        taxiways=("A", "M4"),
        hold_short_runway="06R",
        give_way_to="SBI25",
        qnh=1013,
    )
    phrase = RADIO.readback(ins)
    _has_all(phrase.display, [
        "рулю", "24", "левая", "Альфа", "Майк", "06", "правая", "ожида",
        "Сибирь", "25", "QNH", "1013",
    ])
    _has_all(phrase.display, instruction_keys(ins))
    air = RADIO.readback(AtcInstruction(
        "descend",
        altitude_ft=3000,
        heading=40,
        speed_kt=180,
        hold_fix="LAKIB",
        station=APPROACH,
        freq=118.005,
        qfe=748,
        squawk="0711",
    ))
    _has_all(air.display, [
        "снижаюсь", "3000", "курс", "040", "скорость", "180",
        "ожидаю", "LAKIB", "Шереметьево-Подход", "118.005",
        "QFE", "748", "ответчик", "0711",
    ])
    _has_all(air.speech, [
        alt_to_words(3000),
        digits_to_words("040"),
        int_to_words(180),
        freq_to_words(118.005),
        int_to_words(748),
        digits_to_words("0711"),
    ])


def test_enqueue_accepts_833_channel():
    bus = RadioBus(clock=lambda: 0.0)
    phrase = RADIO.readback(AtcInstruction("contact", freq=118.005))
    tx = enqueue_ai_phrase(bus, 118.005, phrase, now=0.0)
    assert tx.role == ROLE_AI
    assert tx.text == phrase.display
    started = bus.tick(now=0.0)
    assert started and started[0].text == phrase.display
