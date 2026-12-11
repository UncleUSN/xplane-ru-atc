"""Сессия 30.11 на стоянке UUEE: частоты COM1, чужой АТИС, буква, подход atc.dat.

Игрок у терминала D Шереметьево (55.9648 N, 37.3975 E). План — вылет UUEE.
Навданные как в журнале: Деливери 128.600 (также 120.875), Старт 118.700,
АТИС UUEE 129.000, АТИС UUDD 128.300. Общий подход 118.550 из atc.dat
не становится основной частотой трёх московских аэродромов.
"""
import json
import sqlite3

import pytest

from ru_atc.airspace import (
    _COM_GRID, com_channel_khz, com_match, destination, radio_horizon_km, service_cap_km,
)
from ru_atc.events import Hint, Transmission
from ru_atc.model import SimState, normalize_com_khz
from ru_atc.navdata.cache import SCHEMA_SQL, NavCache, select_approach_override
from ru_atc.navdata.overlay import update_airport
from ru_atc.phases import Phase
from ru_atc.sources.base import DataSource, apply_raw

from conftest import make_ctl
from test_controller import sim, tx

# Стоянка 1 терминала D, как у борта плагина.
STAND = (55.9648, 37.3975)
_DELIVERY = "шереметьево деливери в сибирь 501 здравствуйте"


def _moscow_box():
    return [
        [54.0, 36.0],
        [54.0, 40.0],
        [57.0, 40.0],
        [57.0, 36.0],
    ]


def _uuee_only_box():
    return [
        [55.90, 37.20],
        [55.90, 37.60],
        [56.10, 37.60],
        [56.10, 37.20],
    ]


def _scenario(cfg, airspace):
    cfg["callsign"]["spoken"] = "Сибирь"
    cfg["callsign"]["number"] = "501"
    ctl = make_ctl(cfg, airspace)
    uuee = ctl.dep
    uudd = airspace.airports["UUDD"]
    uuee.atis_mhz = 129.0
    uudd.atis_mhz = 128.3
    delivery = uuee.unit("delivery")
    delivery.freq = 128.600
    delivery.aliases = [120.875]
    tower = uuee.unit("tower")
    tower.freq = 118.700
    tower.aliases = [131.500]
    ground = uuee.unit("ground")
    ground.freq = 123.600
    ground.aliases = [121.800]
    approach = uuee.unit("approach")
    approach.freq = 126.600
    approach.aliases = [122.700, 118.550]
    ctl.nav = object()
    ctl.dep_rwy = uuee.runway("24C")
    return ctl


def _parked(ctl, khz, **kw):
    base = dict(lat=STAND[0], lon=STAND[1], on_ground=True, agl_ft=0,
                local_time_sec=10 * 3600, wind_dir=250, wind_kt=10, qnh_hpa=1036,
                vis_m=9999, temp_c=5, dew_c=2, com1_khz=khz)
    base.update(kw)
    return sim(ctl, **base)


def _atis_lines(evs):
    return [e for e in evs if isinstance(e, Transmission) and e.kind == "atis"]


def _hints(evs, key=None):
    return [e for e in evs if isinstance(e, Hint) and (key is None or e.key == key)]


def test_channel_snap_keeps_adjacent_833_apart():
    assert com_channel_khz(128600) == 128600
    assert com_channel_khz(128595) == 128600
    assert com_channel_khz(128602) == 128600
    assert com_channel_khz(128605) == 128605
    assert com_channel_khz(120870) == 120875
    assert com_match(128.600, normalize_com_khz(128595))
    assert com_match(120.875, normalize_com_khz(12087))
    assert not com_match(128.600, 128605)
    assert not com_match(118.000, 118005)
    # 118.025 и 118.030 оба в сетке и отличаются на 5 кГц. Окно в 8 кГц их склеивало.
    assert com_channel_khz(118025) == 118025
    assert com_channel_khz(118030) == 118030
    assert com_channel_khz(normalize_com_khz(11802)) == 118025
    assert com_channel_khz(normalize_com_khz(11803)) == 118030
    assert not com_match(118.025, 118030)
    assert not com_match(118.030, normalize_com_khz(118025))
    assert 136980 not in _COM_GRID and 136975 in _COM_GRID
    assert radio_horizon_km(0) > 30
    assert service_cap_km("approach", 70) == 120
    assert service_cap_km("approach", 150) == 150
    assert service_cap_km("tower", 70) == 60


def test_uuee_delivery_answers_on_primary_alias_and_rounded_channel(cfg, airspace):
    ctl = _scenario(cfg, airspace)
    for khz in (128600, 120875, 128595):
        ev = ctl.on_pilot(_DELIVERY, _parked(ctl, khz))
        assert _hints(ev, "nofreq") == []
        assert _hints(ev, "wrong_station") == []
        said = tx(ev)
        assert said and said[0].unit.callsign == "Шереметьево-Деливери"
        assert said[0].unit.airport == "UUEE"


def test_delivery_call_on_start_names_the_station(cfg, airspace):
    ctl = _scenario(cfg, airspace)
    ev = ctl.on_pilot(_DELIVERY, _parked(ctl, 118700))
    assert tx(ev) == []
    text = _hints(ev, "wrong_station")[0].text
    assert text.startswith("Вы на частоте Шереметьево-Старт")
    assert "Шереметьево-Деливери — 128.600" in text
    assert "120.875" in text
    # Без названия службы Старт просто отвечает.
    plain = ctl.on_pilot("сибирь 501 здравствуйте", _parked(ctl, 118700, t=20))
    assert tx(plain) and tx(plain)[0].unit.type == "tower"


def test_uudd_atis_is_silent_from_the_uuee_stand(cfg, airspace):
    ctl = _scenario(cfg, airspace)
    s = _parked(ctl, 128300)
    auto = ctl.update(s)
    assert _atis_lines(auto) == []
    assert not any(isinstance(e, Transmission) and "Домодедово" in e.display for e in auto)
    ev = ctl.on_pilot("шереметьево деливери здравствуйте", s)
    assert _atis_lines(ev) == []
    assert tx(ev) == []
    text = _hints(ev, "nofreq")[0].text
    assert "128.300" in text
    assert "Домодедово-АТИС" in text and "отсюда не слышно" in text
    assert "Вы у Шереметьево (UUEE)" in text
    assert "32L" not in text
    wilco = ctl.on_pilot("подтверждаю", _parked(ctl, 128300, t=30))
    assert tx(wilco) == []
    assert "принята" not in _hints(wilco)[0].text


def test_own_atis_letter_is_stable_and_wilco_accepts_it(cfg, airspace):
    ctl = _scenario(cfg, airspace)
    first = _atis_lines(ctl.update(_parked(ctl, 129000, wind_dir=249)))
    assert len(first) == 1
    assert "Шереметьево" in first[0].display and "Альфа" in first[0].display
    assert "Домодедово" not in first[0].display
    again = _atis_lines(ctl.update(_parked(ctl, 129000, wind_dir=251, t=40)))
    assert again == []
    # Та же произносимая сводка при ветре 249 и 251 — буква не растёт.
    same = ctl._atis_letter(_parked(ctl, 129000, wind_dir=249), ctl.dep)
    same2 = ctl._atis_letter(_parked(ctl, 129000, wind_dir=251), ctl.dep)
    assert same[0][1] == same2[0][1] == "Альфа"
    ack = tx(ctl.on_pilot("подтверждаю", _parked(ctl, 129000, t=50)))
    assert ack and "Альфа" in ack[0].display and "принята" in ack[0].display
    assert ctl.atis_ack.get("UUEE") == 0
    # Чужая буква поправляется, час и другая погода двигают букву.
    wrong = tx(ctl.on_pilot("информация Браво", _parked(ctl, 129000, t=60)))
    assert wrong and "Альфа" in wrong[0].display and "Браво" in wrong[0].display
    hour = ctl._atis_letter(_parked(ctl, 129000, local_time_sec=11 * 3600), ctl.dep)
    assert hour[0][1] == "Браво"
    changed = ctl._atis_letter(_parked(ctl, 129000, wind_dir=40, wind_kt=12, local_time_sec=11 * 3600), ctl.dep)
    assert changed[0][1] == "Чарли"


def test_regional_tracon_does_not_replace_each_approach():
    fields = [("UUEE", 55.9728, 37.4146), ("UUDD", 55.4088, 37.9063), ("UUWW", 55.5915, 37.2615)]
    big = {"role": "tracon", "icao": "", "freq": 118.550, "polygon": _moscow_box(), "toplevel": 0}
    center = {"role": "ctr", "icao": "", "freq": 118.550, "polygon": _moscow_box(), "toplevel": 0}
    own = {"role": "tracon", "icao": "UUEE", "freq": 119.500, "polygon": _uuee_only_box(), "toplevel": 0}
    for code, _lat, _lon in fields:
        primary, alias = select_approach_override([big, center], code, _lat, _lon, fields)
        assert primary is None
        assert alias == 118.550
    primary, alias = select_approach_override([own, big], "UUEE", 55.9728, 37.4146, fields)
    assert primary == (119.500, "atc.dat")
    assert alias == 118.550
    # Полигон только на Шереметьево — это его APP, даже без ICAO.
    local = {"role": "tracon", "icao": "", "freq": 126.000, "polygon": _uuee_only_box(), "toplevel": 0}
    primary, _alias = select_approach_override([local], "UUEE", 55.9728, 37.4146, fields)
    assert primary == (126.000, "atc.dat")
    primary, _alias = select_approach_override([local], "UUDD", 55.4088, 37.9063, fields)
    assert primary is None
    # Точка UUEE внутри, но в каталоге только Пулково — это не «полигон одного поля».
    primary, alias = select_approach_override(
        [local], "UUEE", 55.9728, 37.4146, [("ULLI", 59.8, 30.26)])
    assert primary is None
    assert alias == 126.000


def test_overlay_keeps_apt_approach_and_extra_delivery(cfg, airspace):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA_SQL)
    box = json.dumps(_moscow_box())
    for icao, kind, mhz in (
            ("UUEE", "delivery", 128.600),
            ("UUEE", "delivery", 121.100),
            ("UUEE", "approach", 126.600),
            ("UUDD", "approach", 127.700),
            ("UUWW", "approach", 126.000),
            ("UUEE", "atis", 129.000),
            ("UUDD", "atis", 128.300)):
        db.execute("INSERT INTO frequencies (airport, kind, mhz, name, source) VALUES (?,?,?,?,?)",
                   (icao, kind, mhz, kind, "apt"))
    db.execute(
        """INSERT INTO controllers (facility_id, name, spoken, role, icao, freq, extra,
           floor_ft, ceiling_ft, polygon, transition_alt, toplevel, source)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("UUWV-APP", "MOSCOW APP", "", "tracon", "", 118.550, "", 0, 18000, box, None, 0, "atc"))
    cache = NavCache(db)
    fields = [(code, airspace.airports[code].lat, airspace.airports[code].lon)
              for code in ("UUEE", "UUDD", "UUWW")]
    uuee = airspace.airports["UUEE"]
    update_airport(uuee, cache, quiet=True, fields=fields)
    delivery = uuee.unit("delivery")
    assert abs(delivery.freq - 128.600) < 0.001
    assert any(abs(item - 121.100) < 0.001 for item in delivery.aliases)
    assert any(abs(item - 120.875) < 0.001 for item in delivery.aliases)
    approach = uuee.unit("approach")
    assert abs(approach.freq - 126.600) < 0.001
    assert any(abs(item - 118.550) < 0.001 for item in approach.aliases)
    assert abs(uuee.atis_mhz - 129.0) < 0.001
    for code, apt_mhz in (("UUDD", 127.700), ("UUWW", 126.000)):
        ap = airspace.airports[code]
        update_airport(ap, cache, quiet=True, fields=fields)
        unit = ap.unit("approach")
        assert unit is not None and abs(unit.freq - apt_mhz) < 0.001
        assert any(abs(item - 118.550) < 0.001 for item in unit.aliases)
    cache.close()


def _from_dataref(raw_com, **kw):
    """COM1 как его отдают UDP (float) и Web API (int): килогерцы канала, не герцы."""
    state = apply_raw(SimState(connected=True), {
        "lat": STAND[0], "lon": STAND[1], "on_ground": 1,
        "agl_m": 2.0, "elev_m": 191.4,
        "com1_raw": raw_com,
        "wind_dir": 249, "wind_ms": 5,
        "qnh_pas": 103600, "vis_m": 9999, "temp_c": 5, "dew_c": 2,
        "local_time_sec": 10 * 3600,
    })
    state.t = kw.pop("t", 10.0)
    for key, value in kw.items():
        setattr(state, key, value)
    return state


def test_terminal_d_session_through_dataref_units(cfg, airspace):
    """Стоянка терминала D: пять частот из журнала, единицы UDP и Web API."""
    ctl = _scenario(cfg, airspace)
    # 128.600: кГц, float UDP, герцы, единицы 10 Гц, старый dataref 10 кГц.
    for raw in (128600, 128600.0, 128600000, 12860000, 12860):
        ev = ctl.on_pilot(_DELIVERY, _from_dataref(raw, t=10))
        assert _hints(ev, "nofreq") == [] and _hints(ev, "wrong_station") == []
        said = tx(ev)
        assert said and said[0].unit.callsign == "Шереметьево-Деливери", raw
    # 120.875 — «также», в том числе округление старого dataref вниз (12087 → 120.870).
    for raw in (120875, 120875.0, 12087, 120870):
        ev = ctl.on_pilot("как слышите", _from_dataref(raw, t=20))
        assert tx(ev) and tx(ev)[0].unit.type == "delivery", raw
    # 118.700 — Старт. Вызов Деливери, и с приветствием, и с запросом разрешения: голоса нет.
    hello = ctl.on_pilot(_DELIVERY, _from_dataref(118700, t=30))
    assert tx(hello) == []
    assert "Вы на частоте Шереметьево-Старт" in _hints(hello, "wrong_station")[0].text
    ask = ctl.on_pilot(
        "шереметьево деливери сибирь 501 прошу разрешение до пулково",
        _from_dataref(118700, t=40))
    assert tx(ask) == []
    text = _hints(ask, "wrong_station")[0].text
    assert "Шереметьево-Деливери — 128.600" in text and "120.875" in text
    assert ctl.handoff_to is None and ctl.take_tune() is None
    assert ctl.radio_callsign == ("Сибирь", "501")
    # Голое приветствие на Старте — это Старт, не подсказка.
    plain = ctl.on_pilot("сибирь 501 здравствуйте", _from_dataref(118700, t=50))
    assert tx(plain) and tx(plain)[0].unit.type == "tower"
    # «Также» Старта, руления и подхода, включая общую зону 118.550.
    for raw, kind in ((131500, "tower"), (123600, "ground"), (121800, "ground"),
                      (126600, "approach"), (118550, "approach")):
        ev = ctl.on_pilot("шереметьево здравствуйте", _from_dataref(raw, t=60))
        assert tx(ev) and tx(ev)[0].unit.type == kind, raw
    # 129.000 — свой АТИС. 128.300 — Домодедово, молчит, буква Шереметьево не закрывается.
    atis = _atis_lines(ctl.update(_from_dataref(129000, t=70)))
    assert len(atis) == 1 and "Шереметьево" in atis[0].display and "Альфа" in atis[0].display
    foreign = ctl.update(_from_dataref(128300, t=80))
    assert _atis_lines(foreign) == []
    named = ctl.on_pilot("информацию Альфа получил", _from_dataref(128300, t=90))
    assert tx(named) == []
    assert ctl.atis_ack.get("UUEE") is None
    assert "Домодедово-АТИС" in _hints(named, "nofreq")[0].text
    assert "отсюда не слышно" in _hints(named, "nofreq")[0].text
    assert "Москва-Контроль" not in _hints(named, "nofreq")[0].text
    reminded = tx(ctl.on_pilot("прошу разрешение до пулково", _from_dataref(128600, t=100)))
    assert reminded and "информация Альфа" in reminded[0].display


def test_role_words_do_not_eat_plain_phraseology(cfg, airspace):
    ctl = _scenario(cfg, airspace)
    assert ctl._spoken_role("ухожу на второй круг") is None
    assert ctl._spoken_role("подхожу к полосе") is None
    assert ctl._spoken_role("на предварительном старте") is None
    assert ctl._spoken_role("контролирую высоту") is None
    assert ctl._spoken_role("шереметьево круг") == "radar"
    assert ctl._spoken_role("шереметьево подход") == "approach"
    assert ctl._spoken_role("шереметьево старт") == "tower"
    assert ctl._spoken_role("москва контроль") == "control"
    on_tower = _parked(ctl, 118700)
    ev = ctl.on_pilot("сибирь 501 подхожу здравствуйте", on_tower)
    assert _hints(ev, "wrong_station") == []
    assert tx(ev) and tx(ev)[0].unit.type == "tower"
    # Повтор с «руление» на частоте Деливери остаётся readback, а не сменой станции.
    ctl.on_pilot("прошу разрешение до пулково", _parked(ctl, 128600, t=15))
    assert ctl.pending is not None
    closed = ctl.on_pilot("шереметьево руление подтверждаю", _parked(ctl, 128600, t=25))
    assert ctl.pending is None
    assert tx(closed)


def test_no_position_uses_the_plan_and_not_the_gulf(cfg, airspace):
    ctl = _scenario(cfg, airspace)
    blind = _parked(ctl, 128600, lat=0.0, lon=0.0)
    ev = ctl.on_pilot(_DELIVERY, blind)
    assert tx(ev) and tx(ev)[0].unit.airport == "UUEE"
    foreign = ctl.update(_parked(ctl, 128300, lat=0.0, lon=0.0, t=20))
    assert _atis_lines(foreign) == []
    # В крейсере без координат РЦ отвечает: полигон ещё не с чем сравнить.
    ctl.tracker.phase = Phase.CRUISE
    center = ctl.on_pilot("москва контроль здравствуйте", _parked(ctl, 127000, lat=0.0, lon=0.0, on_ground=False, t=30))
    assert tx(center) and tx(center)[0].unit.type == "control"


def test_airborne_range_keeps_center_and_cuts_the_tower(cfg, airspace):
    ctl = _scenario(cfg, airspace)
    uuee = ctl.dep

    def airborne(khz, dist_km):
        lat, lon = destination(uuee.lat, uuee.lon, 0, dist_km)
        return _parked(ctl, khz, lat=lat, lon=lon, on_ground=False, agl_ft=15000,
                       alt_msl_ft=15000, t=40)

    # 90 км дальше радиуса подхода 70, но внутри потолка 120 — Подход ещё слышит.
    near = ctl.on_pilot("шереметьево подход здравствуйте", airborne(126600, 90))
    assert tx(near) and tx(near)[0].unit.type == "approach"
    far = ctl.on_pilot("шереметьево подход здравствуйте", airborne(126600, 140))
    assert tx(far) == [] and _hints(far, "nofreq")
    # Вышка дальше 60 км молчит. РЦ над Шереметьево на 127.000 отвечает.
    tower = ctl.on_pilot("шереметьево старт здравствуйте", airborne(118700, 70))
    assert tx(tower) == []
    overhead = _parked(ctl, 127000, on_ground=False, agl_ft=10000, alt_msl_ft=10000, t=50)
    center = ctl.on_pilot("москва контроль здравствуйте", overhead)
    assert tx(center) and tx(center)[0].unit.callsign == "Москва-Контроль"
    # Свои частоты со стоянки по-прежнему не отдают РЦ: поле со службами его перекрывает.
    ramp = ctl.on_pilot("москва контроль здравствуйте", _parked(ctl, 127000, t=60))
    assert tx(ramp) == []
    ramp_hint = _hints(ramp, "nofreq")[0].text
    assert "Москва-Контроль" in ramp_hint and "отсюда не слышно" in ramp_hint


class _Socket(DataSource):
    """Тот же вход, что у Web API: decode_update уже разложил dataref, дальше _update_raw."""

    def push(self, data):
        self._update_raw(data)


def test_socket_check_in_answers_when_frequency_check_is_off(cfg, airspace):
    """Журнал со стоянки: «На частоте 120.875 никто не отвечает», хотя Деливери в списке.

    Так бывает, когда atc.strict_frequency выключен. Раньше первый check_in
    не выбирал станцию вообще: нужного органа у приветствия нет, текущего ещё нет.
    """
    cfg["atc"]["strict_frequency"] = False
    ctl = _scenario(cfg, airspace)
    src = _Socket()
    src.push({
        "lat": STAND[0], "lon": STAND[1], "on_ground": 1,
        "agl_m": 2.0, "elev_m": 191.4,
        "com1_raw": 120875,
    })
    snap = src.snapshot()
    assert snap.com1_khz == 120875 and snap.com1_reported == 120875.0
    assert snap.on_ground is True
    ev = ctl.on_pilot(_DELIVERY, snap)
    assert _hints(ev, "nofreq") == []
    assert tx(ev) and tx(ev)[0].unit.callsign == "Шереметьево-Деливери"
    src.push({"com1_raw": 128600.0})
    again = ctl.on_pilot(_DELIVERY, src.snapshot())
    assert _hints(again, "nofreq") == []
    assert tx(again) and tx(again)[0].unit.type == "delivery"


def test_empty_frequency_prints_one_diagnostic_line(cfg, airspace):
    ctl = _scenario(cfg, airspace)
    src = _Socket()
    src.push({
        "lat": STAND[0], "lon": STAND[1], "on_ground": 1,
        "agl_m": 2.0, "elev_m": 191.4,
        "com1_raw": 123450,
    })
    ev = ctl.on_pilot("сибирь 501 здравствуйте", src.snapshot())
    assert _hints(ev, "nofreq")
    diag = _hints(ev, "nofreq_diag")[0].text
    assert "COM1 raw=123450" in diag
    assert "norm=123450" in diag
    assert "UUEE" in diag and "земля 1" in diag
    assert "strict 1" in diag
    assert "Шереметьево-Деливери" in diag and "канал не совпал" in diag
    # Подсказка для пилота остаётся. Вторая передача на том же канале диагностику не повторяет.
    human = _hints(ev, "nofreq")[0].text
    assert human.startswith("На частоте 123.450 никто не отвечает")
    assert "COM1 raw=" not in human
    state = src.snapshot()
    state.t = state.t + 5
    repeat = ctl.on_pilot("сибирь 501 здравствуйте", state)
    assert _hints(repeat, "nofreq")
    assert _hints(repeat, "nofreq_diag") == []
    state.t = state.t + 50
    later = ctl.on_pilot("сибирь 501 здравствуйте", state)
    assert _hints(later, "nofreq_diag")


def _strict(cfg, airspace, strict):
    cfg["atc"]["strict_frequency"] = strict
    return _scenario(cfg, airspace)


@pytest.mark.parametrize("strict", [True, False])
def test_uuee_stand_both_frequency_modes(cfg, airspace, strict):
    """Стоянка D: оба режима. Просьба с известным органом при strict=false частоту не смотрит."""
    delivery = _strict(cfg, airspace, strict)
    for khz in (128600, 120875):
        ev = delivery.on_pilot(_DELIVERY, _parked(delivery, khz))
        assert _hints(ev, "nofreq") == [], (strict, khz)
        assert tx(ev) and tx(ev)[0].unit.callsign == "Шереметьево-Деливери"

    start = _strict(cfg, airspace, strict)
    wrong = start.on_pilot(_DELIVERY, _parked(start, 118700))
    assert tx(wrong) == []
    assert _hints(wrong, "wrong_station")
    assert _hints(wrong, "nofreq_diag") == []

    ask = _strict(cfg, airspace, strict)
    said = tx(ask.on_pilot("прошу разрешение до пулково", _parked(ask, 118700)))
    assert said
    if strict:
        assert said[0].unit.type == "tower" and "Деливери" in said[0].display
    else:
        assert said[0].unit.type == "delivery"

    foreign = _strict(cfg, airspace, strict)
    missed = foreign.on_pilot("здравствуйте", _parked(foreign, 128300, t=40))
    assert tx(missed) == []
    assert "Домодедово" in _hints(missed, "nofreq")[0].text
    diag = _hints(missed, "nofreq_diag")[0].text
    assert "Домодедово-АТИС" in diag and "не слышно" in diag
    assert _hints(foreign.on_pilot("здравствуйте", _parked(foreign, 128300, t=50)), "nofreq_diag") == []

    own = _strict(cfg, airspace, strict)
    played = _atis_lines(own.update(_parked(own, 129000)))
    assert played and "Шереметьево" in played[0].display and "Домодедово" not in played[0].display


@pytest.mark.parametrize("strict", [True, False])
def test_frequency_modes_airborne_blind_and_other_fields(cfg, airspace, strict):
    ctl = _strict(cfg, airspace, strict)
    lat, lon = destination(ctl.dep.lat, ctl.dep.lon, 0, 90)
    near = ctl.on_pilot(
        "шереметьево подход здравствуйте",
        _parked(ctl, 126600, lat=lat, lon=lon, on_ground=False, agl_ft=15000, alt_msl_ft=15000))
    assert tx(near) and tx(near)[0].unit.type == "approach"
    far_ctl = _strict(cfg, airspace, strict)
    far_lat, far_lon = destination(far_ctl.dep.lat, far_ctl.dep.lon, 0, 140)
    far = far_ctl.on_pilot(
        "шереметьево подход здравствуйте",
        _parked(far_ctl, 126600, lat=far_lat, lon=far_lon, on_ground=False,
                agl_ft=15000, alt_msl_ft=15000, t=20))
    assert tx(far) == [] and _hints(far, "nofreq")

    blind = _strict(cfg, airspace, strict)
    ev = blind.on_pilot(_DELIVERY, _parked(blind, 128600, lat=0.0, lon=0.0))
    assert tx(ev) and tx(ev)[0].unit.airport == "UUEE"
    silent = blind.update(_parked(blind, 128300, lat=0.0, lon=0.0, t=15))
    assert _atis_lines(silent) == []

    pulkovo = _strict(cfg, airspace, strict)
    pulkovo.dep = airspace.airports["ULLI"]
    pulkovo.arr = airspace.airports["UUEE"]
    ulli = pulkovo.dep
    hello = pulkovo.on_pilot(
        "пулково деливери здравствуйте",
        _parked(pulkovo, ulli.unit("delivery").khz, lat=ulli.lat, lon=ulli.lon, t=30))
    assert tx(hello) and tx(hello)[0].unit.airport == "ULLI"

    zhuk = _strict(cfg, airspace, strict)
    uubw = airspace.airports["UUBW"]
    center = zhuk.on_pilot(
        "москва контроль здравствуйте",
        _parked(zhuk, 127000, lat=uubw.lat, lon=uubw.lon, t=40))
    assert tx(center) and tx(center)[0].unit.callsign == "Москва-Контроль"


def test_zhukovsky_without_units_still_reaches_moscow_control(cfg, airspace):
    ctl = _scenario(cfg, airspace)
    uubw = airspace.airports["UUBW"]
    assert not uubw.units
    parked = _parked(ctl, 127000, lat=uubw.lat, lon=uubw.lon, t=70)
    ev = ctl.on_pilot("москва контроль здравствуйте", parked)
    assert tx(ev) and tx(ev)[0].unit.callsign == "Москва-Контроль"
    # Чужой АТИС и со стоянки Жуковского не звучит.
    silent = ctl.update(_parked(ctl, 128300, lat=uubw.lat, lon=uubw.lon, t=80))
    assert _atis_lines(silent) == []
