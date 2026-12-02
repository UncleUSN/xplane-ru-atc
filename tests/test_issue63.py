"""Сессия 30.11 на стоянке UUEE: частоты COM1, чужой АТИС, буква, подход atc.dat.

Игрок у терминала D Шереметьево (55.9648 N, 37.3975 E). План — вылет UUEE.
Навданные как в журнале: Деливери 128.600 (также 120.875), Старт 118.700,
АТИС UUEE 129.000, АТИС UUDD 128.300. Общий подход 118.550 из atc.dat
не становится основной частотой трёх московских аэродромов.
"""
import json
import sqlite3

from ru_atc.airspace import com_channel_khz, com_match
from ru_atc.events import Hint, Transmission
from ru_atc.model import normalize_com_khz
from ru_atc.navdata.cache import SCHEMA_SQL, NavCache, select_approach_override
from ru_atc.navdata.overlay import update_airport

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
