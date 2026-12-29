import pytest

from ru_atc.events import Hint, Transmission
from ru_atc.model import SimState

from conftest import make_ctl


def sim(ctl, unit_type="delivery", ap=None, **kw):
    ap = ap or ctl.dep
    s = SimState(t=kw.pop("t", 10.0), connected=True, lat=ap.lat, lon=ap.lon, qnh_hpa=998.4,
                 wind_dir=250, wind_kt=10)
    u = ap.unit(unit_type)
    s.com1_khz = u.khz if u else 0
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def tx(evs):
    return [e for e in evs if isinstance(e, Transmission)]


def test_clearance_and_correct_readback(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    s = sim(ctl)
    ctl.update(s)
    t = tx(ctl.on_pilot("Шереметьево Деливери, Аэрофлот 1234, прошу разрешение до Пулково", s))[0]
    assert "разрешено до Пулково" in t.display and "ответчик" in t.display and "6000" in t.display
    assert t.unit.callsign == "Шереметьево-Деливери"
    assert "один" in t.speech or "пять" in t.speech      # номер ответчика в речи словами
    sq = ctl.squawk
    words = " ".join({"0": "ноль", "1": "один", "2": "два", "3": "три", "4": "четыре", "5": "пять",
                      "6": "шесть", "7": "семь"}[c] for c in sq)
    r = tx(ctl.on_pilot(f"шесть тысяч футов, ответчик {words}, Аэрофлот 1234", s))[0]
    assert "правильно" in r.display and "Шереметьево-Руление" in r.display
    assert ctl.pending is None
    assert ctl.handoff_to.callsign == "Шереметьево-Руление"


@pytest.mark.parametrize("phrase", [
    "подтверждаю",
    "подтвреждаю",
    "понял",
    "принял",
    "выполняю",
    "вас понял",
    "так точно",
    "роджер",
    "уилко",
    "Аэрофлот 1234, понял",
    "Шереметьево-Деливери, Аэрофлот один два три четыре, подтверждаю",
])
def test_bare_confirmation_accepts_clearance(cfg, airspace, phrase):
    ctl = make_ctl(cfg, airspace)
    s = sim(ctl)
    ctl.on_pilot("прошу разрешение до Пулково", s)
    ev = ctl.on_pilot(phrase, s)
    assert ctl.pending is None
    assert ctl.handoff_to is not None and ctl.handoff_to.callsign == "Шереметьево-Руление"
    shown = tx(ev)
    assert shown and "Руление" in shown[0].display and "правильно" in shown[0].display


def test_confirmation_with_wrong_value_is_still_corrected(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    s = sim(ctl)
    ctl.on_pilot("прошу разрешение до Пулково", s)
    r = tx(ctl.on_pilot("подтверждаю, ответчик 7777", s))[0]
    assert "неправильно" in r.display and ctl.squawk in r.display
    assert ctl.pending is not None
    # голое подтверждение после поправки диспетчера указание закрывает
    ev = ctl.on_pilot("понял", s)
    assert ctl.pending is None
    assert any("Руление" in t.display for t in tx(ev))


def test_wrong_runway_and_level_and_frequency(cfg, airspace):
    from ru_atc.controller import PendingReadback

    ctl = make_ctl(cfg, airspace)
    s = sim(ctl)
    ctl.on_pilot("прошу разрешение до Пулково", s)
    ctl.on_pilot("подтверждаю", s)
    s = sim(ctl, unit_type="ground")
    ctl.on_pilot("разрешите буксировку и запуск", s)
    tx(ctl.on_pilot("разрешите руление", s))
    bad = tx(ctl.on_pilot("ВПП 06 левая", s))[0]
    assert "неправильно" in bad.display and ctl.pending is not None

    unit = ctl.dep.unit("delivery")
    s = sim(ctl)
    ctl.controlling = unit
    ctl.pending = PendingReadback(items={"level": 330}, t=s.t, unit=unit, seq=7)
    r = tx(ctl.on_pilot("эшелон 240", s))[0]
    assert "неправильно" in r.display and "330" in r.display
    ctl.pending = PendingReadback(items={"freq": 121.8}, t=s.t, unit=unit, seq=8)
    r = tx(ctl.on_pilot("частота 132.6", s))[0]
    assert "неправильно" in r.display and "121.8" in r.display
    ctl.pending = PendingReadback(items={"level": 150}, t=s.t, unit=unit, seq=9)
    ok = tx(ctl.on_pilot("так точно", s))
    assert ctl.pending is None and ok and "правильно" in ok[0].display


def test_garbage_does_not_confirm(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    s = sim(ctl)
    ctl.on_pilot("прошу разрешение до Пулково", s)
    r = tx(ctl.on_pilot("абракадабра", s))[0]
    assert "подтвердите" in r.display and ctl.pending is not None


# Фразы из реального эфира: Vosk услышал «делились»/«шереметев» и «пятьсот первый».
_LOG_REQUEST = "шереметьево делились сибирь сибирь пятьсот один прошу разрешения вылет пулково"
_LOG_WILCO = "шереметев деливери сибирь пятьсот первый подтверждаю приём"
_LOG_WILCO_SHORT = "сибирь пятьсот первый подтверждаю"


def _siberia(cfg, airspace, **atc):
    cfg["callsign"]["spoken"] = "Сибирь"
    cfg["callsign"]["number"] = "501"
    return make_ctl(cfg, airspace, **atc)


@pytest.mark.parametrize("phrase", [_LOG_WILCO, _LOG_WILCO_SHORT, "подтверждаю приём"])
def test_ifr_clearance_bare_wilco_from_sim_log(cfg, airspace, phrase):
    ctl = _siberia(cfg, airspace)
    s = sim(ctl)
    issued = tx(ctl.on_pilot(_LOG_REQUEST, s))[0]
    assert "разрешено до Пулково" in issued.display and "6000" in issued.display
    assert ctl.squawk and ctl.pending is not None
    reply = tx(ctl.on_pilot(phrase, s))[0]
    assert reply.display.startswith("Сибирь 501")
    assert "правильно" in reply.display and "подтвердите" not in reply.display
    assert "Руление" in reply.display
    assert ctl.pending is None
    assert ctl.handoff_to is not None and ctl.handoff_to.type == "ground"


def test_ifr_clearance_wilco_when_config_has_no_strictness_key(cfg, airspace):
    # Старый config.yaml без readback_strictness — по умолчанию мягкий режим.
    del cfg["atc"]["readback_strictness"]
    ctl = _siberia(cfg, airspace)
    s = sim(ctl)
    ctl.on_pilot(_LOG_REQUEST, s)
    reply = tx(ctl.on_pilot(_LOG_WILCO, s))[0]
    assert "правильно" in reply.display and "подтвердите" not in reply.display
    assert ctl.pending is None and ctl.handoff_to.type == "ground"


def test_clearance_wilco_with_wrong_squawk_still_corrected(cfg, airspace):
    ctl = _siberia(cfg, airspace)
    s = sim(ctl)
    ctl.on_pilot(_LOG_REQUEST, s)
    r = tx(ctl.on_pilot("подтверждаю приём, ответчик 7777", s))[0]
    assert "неправильно" in r.display and ctl.squawk in r.display
    assert ctl.pending is not None


def test_readback_prompt_stops_after_two_tries(cfg, airspace):
    ctl = _siberia(cfg, airspace)
    s = sim(ctl)
    ctl.on_pilot(_LOG_REQUEST, s)
    sq = ctl.squawk
    for _ in range(2):
        r = tx(ctl.on_pilot("абракадабра", s))[0]
        assert "подтвердите" in r.display and sq in r.display
        assert ctl.pending is not None
    final = tx(ctl.on_pilot("абракадабра", s))[0]
    assert ctl.pending is None
    assert "подтвердите" not in final.display and "неправильно" not in final.display
    assert sq in final.display and "6000" in final.display
    assert ctl.handoff_to is not None and ctl.handoff_to.type == "ground"


def test_strict_readback_rejects_bare_confirmation(cfg, airspace):
    ctl = make_ctl(cfg, airspace, readback_strictness="strict")
    s = sim(ctl)
    ctl.on_pilot("прошу разрешение до Пулково", s)
    r = tx(ctl.on_pilot("подтверждаю", s))[0]
    assert "подтвердите" in r.display and ctl.pending is not None
    # в строгом режиме по-прежнему принимается полное повторение
    words_sq = " ".join({"0": "ноль", "1": "один", "2": "два", "3": "три", "4": "четыре",
                         "5": "пять", "6": "шесть", "7": "семь"}[c] for c in ctl.squawk)
    r = tx(ctl.on_pilot(f"6000 футов, ответчик {words_sq}", s))[0]
    assert "правильно" in r.display and ctl.pending is None


def test_wrong_readback(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    s = sim(ctl)
    ctl.on_pilot("прошу разрешение до Пулково", s)
    r = tx(ctl.on_pilot("6000 футов, ответчик 7777", s))[0]
    assert "неправильно" in r.display and ctl.squawk in r.display
    r = tx(ctl.on_pilot("ответчик " + ctl.squawk, s))[0]
    assert "подтвердите" in r.display and "6000" in r.display


def test_strict_frequency_no_station(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    s = sim(ctl, com1_khz=123450)
    evs = ctl.on_pilot("прошу разрешение до Пулково", s)
    assert not tx(evs)
    assert any(isinstance(e, Hint) and "никто не отвечает" in e.text for e in evs)


def test_redirect_to_correct_unit(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    s = sim(ctl, unit_type="tower")
    r = tx(ctl.on_pilot("прошу разрешение до Пулково", s))[0]
    assert r.unit.callsign == "Шереметьево-Старт"
    assert "работайте с Шереметьево-Деливери" in r.display


def test_push_without_clearance(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    s = sim(ctl, unit_type="ground")
    r = tx(ctl.on_pilot("разрешите буксировку и запуск", s))[0]
    assert "не получено" in r.display


def test_taxi_and_takeoff(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    s = sim(ctl)
    ctl.on_pilot("прошу разрешение до Пулково", s)
    ctl.on_pilot(f"6000 футов ответчик {ctl.squawk}", s)
    s = sim(ctl, unit_type="ground")
    tx(ctl.on_pilot("разрешите буксировку и запуск", s))
    r = tx(ctl.on_pilot("разрешите руление", s))[0]
    assert "предварительному старту ВПП 24" in r.display and "QNH 998" in r.display
    assert ctl.handoff_to.type == "tower"
    s = sim(ctl, unit_type="tower")
    r = tx(ctl.on_pilot("на предварительном, к взлёту готов", s))[0]
    assert "взлёт разрешаю" in r.display and "ветер 250° 5 м/с" in r.display
    assert ctl.flags["takeoff"]


def test_non_strict_mode(cfg, airspace):
    ctl = make_ctl(cfg, airspace, strict_frequency=False)
    s = sim(ctl, com1_khz=0)
    r = tx(ctl.on_pilot("прошу разрешение до Пулково", s))[0]
    assert r.unit.type == "delivery"


def test_radio_check_and_say_again(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    s = sim(ctl)
    r = tx(ctl.on_pilot("Деливери, Аэрофлот 1234, проверка связи", s))[0]
    assert "слышу" in r.display
    r2 = tx(ctl.on_pilot("повторите", s))[0]
    assert r2.display == r.display


def test_unknown_phrase(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    s = sim(ctl)
    r = tx(ctl.on_pilot("абракадабра", s))[0]
    assert "повторите" in r.display


def test_pushback_ack_and_done_do_not_repeat_clearance_or_say_again(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    ground = sim(ctl, "ground")
    ctl.update(ground)
    ctl.flags["clearance"] = True
    cleared = tx(ctl.on_pilot("разрешите буксировку", ground))
    assert cleared and "буксировку разрешаю" in cleared[0].display
    ack = tx(ctl.on_pilot("принято начинать буксировку", ground))
    assert not any("повторите" in t.display or "буксировку разрешаю" in t.display for t in ack)
    done = tx(ctl.on_pilot("буксировку закончил", ground))
    assert not any("повторите" in t.display or "буксировку разрешаю" in t.display for t in done)
    taxi = tx(ctl.on_pilot("прошу разрешения на руление", ground))
    assert taxi and "рулите" in taxi[0].display


def test_regional_fallback_units(cfg, airspace):
    # У UUBW нет своих органов — обслуживает Москва-Контроль
    ctl = make_ctl(cfg, airspace, dep="UUBW", arr="UUEE")
    u = ctl.unit_of(ctl.dep, "delivery")
    assert u.callsign == "Москва-Контроль"


def test_speech_has_no_digits(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    s = sim(ctl)
    r = tx(ctl.on_pilot("прошу разрешение до Пулково", s))[0]
    assert not any(ch.isdigit() for ch in r.speech), r.speech


def _hints(evs):
    return [e.text for e in evs if isinstance(e, Hint)]


def test_beacon_hint_on_startup_and_pushback_not_in_flight(cfg, airspace):
    from ru_atc.phases import Phase

    ctl = make_ctl(cfg, airspace)
    startup = sim(ctl, n2=[40.0, 40.0], beacon=False, on_ground=True, gs_kt=0.0, t=10.0)
    ev = ctl.update(startup)
    assert ctl.phase is Phase.STARTUP
    assert any("Проблесковый маяк" in text for text in _hints(ev))

    ctl = make_ctl(cfg, airspace)
    parked = sim(ctl, n2=[0.0, 0.0], beacon=False, on_ground=True, gs_kt=0.0, parking_brake=1.0, t=10.0)
    ctl.update(parked)
    ctl.tracker.pushback_cleared = True
    push = sim(ctl, n2=[0.0, 0.0], beacon=False, on_ground=True, gs_kt=2.0, parking_brake=0.0, t=12.0)
    ev = ctl.update(push)
    assert ctl.phase is Phase.PUSHBACK
    assert any("Проблесковый маяк" in text for text in _hints(ev))

    ctl = make_ctl(cfg, airspace)
    taxi = sim(ctl, n2=[40.0, 40.0], beacon=False, on_ground=True, gs_kt=8.0, t=10.0)
    ev = ctl.update(taxi)
    assert ctl.phase is Phase.TAXI_OUT
    assert any("Проблесковый маяк" in text for text in _hints(ev))

    ctl = make_ctl(cfg, airspace)
    parked = sim(ctl, n2=[0.0, 0.0], beacon=False, on_ground=True, gs_kt=0.0, parking_brake=1.0, t=10.0)
    ev = ctl.update(parked)
    assert ctl.phase is Phase.PARKED
    assert not any("Проблесковый маяк" in text for text in _hints(ev))

    ctl = make_ctl(cfg, airspace)
    taxi = sim(ctl, n2=[40.0, 40.0], beacon=False, on_ground=True, gs_kt=8.0, t=10.0)
    ctl.update(taxi)
    assert ctl.phase is Phase.TAXI_OUT
    ctl.tracker.lineup_cleared = True
    if ctl.dep_rwy is None:
        ctl.dep_rwy = ctl.dep.select_runway(250, 10)
    lineup = sim(
        ctl, "tower", n2=[40.0, 40.0], beacon=False, on_ground=True, gs_kt=5.0,
        hdg_mag=ctl.dep_rwy.hdg, t=12.0,
    )
    ev = ctl.update(lineup)
    assert ctl.phase is Phase.LINEUP
    assert not any("Проблесковый маяк" in text for text in _hints(ev))

    ctl = make_ctl(cfg, airspace)
    lineup = sim(ctl, "tower", n2=[40.0, 40.0], beacon=False, on_ground=True, gs_kt=45.0, t=10.0)
    ev = ctl.update(lineup)
    assert ctl.phase is Phase.TAKEOFF
    assert not any("Проблесковый маяк" in text for text in _hints(ev))

    ctl = make_ctl(cfg, airspace)
    climb = sim(
        ctl, "tower", n2=[40.0, 40.0], beacon=False, on_ground=False,
        gs_kt=160.0, vs_fpm=1800.0, agl_ft=800.0, alt_ind_ft=1400.0, t=10.0,
    )
    ev = ctl.update(climb)
    assert ctl.phase is Phase.CLIMB
    assert not any("Проблесковый маяк" in text for text in _hints(ev))

    ctl = make_ctl(cfg, airspace)
    cruise = sim(
        ctl, "tower", n2=[40.0, 40.0], beacon=False, on_ground=False,
        gs_kt=250.0, vs_fpm=0.0, agl_ft=20000.0, alt_ind_ft=20000.0, t=10.0,
    )
    ev = ctl.update(cruise)
    assert ctl.phase is Phase.CRUISE
    assert not any("Проблесковый маяк" in text for text in _hints(ev))

    ctl = make_ctl(cfg, airspace)
    descent = sim(
        ctl, "tower", ap=ctl.arr, n2=[40.0, 40.0], beacon=False, on_ground=False,
        gs_kt=220.0, vs_fpm=-800.0, agl_ft=4000.0, alt_ind_ft=4600.0, t=10.0,
    )
    ev = ctl.update(descent)
    assert ctl.phase is Phase.DESCENT
    assert not any("Проблесковый маяк" in text for text in _hints(ev))
    approach = sim(
        ctl, "tower", ap=ctl.arr, n2=[40.0, 40.0], beacon=False, on_ground=False,
        gs_kt=140.0, vs_fpm=-700.0, agl_ft=1800.0, alt_ind_ft=2400.0, t=12.0,
    )
    ev = ctl.update(approach)
    assert ctl.phase is Phase.APPROACH
    assert not any("Проблесковый маяк" in text for text in _hints(ev))

    landing = sim(
        ctl, "tower", ap=ctl.arr, n2=[40.0, 40.0], beacon=False, on_ground=True, gs_kt=90.0, t=13.0,
    )
    ev = ctl.update(landing)
    assert ctl.phase is Phase.LANDING
    assert not any("Проблесковый маяк" in text for text in _hints(ev))

    taxi_in = sim(
        ctl, "ground", ap=ctl.arr, n2=[40.0, 40.0], beacon=False, on_ground=True, gs_kt=18.0, t=14.0,
    )
    ev = ctl.update(taxi_in)
    assert ctl.phase is Phase.TAXI_IN
    assert not any("Проблесковый маяк" in text for text in _hints(ev))
