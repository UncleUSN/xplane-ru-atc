"""Шина эфира: очередь без перекрытия, приоритет, PTT, COM1/COM2 и дальность УКВ."""
from ru_atc.airspace import FIELD_RADIUS_KM, com_channel_khz, destination
from ru_atc.app import App
from ru_atc.model import SimState
from ru_atc.radio_bus import (
    PRIORITY_AI,
    PRIORITY_ATC,
    PRIORITY_PLAYER,
    ROLE_AI,
    ROLE_ATC,
    ROLE_PLAYER,
    PlayerRadio,
    RadioBus,
    RadioTransmission,
    in_vhf_range,
    normalize_freq_khz,
    player_hears,
    same_channel,
    vhf_horizon_km,
)
from ru_atc.radio_log import RadioHistory
from ru_atc.sources.base import apply_raw

# Шереметьево, стоянка условно у КТА.
UUEE = (55.9726, 37.4146)


def _player(**kw) -> PlayerRadio:
    data = dict(com1_khz=118700, com2_khz=0, listen_com1=True, listen_com2=True,
                lat=UUEE[0], lon=UUEE[1], alt_ft=0.0)
    data.update(kw)
    return PlayerRadio(**data)


def _bus(player=None, history=None) -> RadioBus:
    bus = RadioBus(history=history)
    bus.set_player(player if player is not None else _player())
    return bus


def _near(bus, freq, callsign, text, *, role=ROLE_AI, priority=None, duration=2.0, now=0.0, **pos):
    lat = pos.get("lat", UUEE[0])
    lon = pos.get("lon", UUEE[1])
    alt = pos.get("alt_ft", 0.0)
    return bus.enqueue(
        freq, role, callsign, text,
        priority=priority, duration_s=duration, lat=lat, lon=lon, alt_ft=alt, now=now,
    )


def test_frequency_normalization_matches_existing_com_channels():
    assert normalize_freq_khz(118.7) == 118700
    assert normalize_freq_khz(118.700) == 118700
    assert normalize_freq_khz(118700) == 118700
    assert normalize_freq_khz("121.800") == 121800
    assert normalize_freq_khz(128595) == com_channel_khz(128595) == 128600
    assert normalize_freq_khz(128.600) == 128600
    assert same_channel(128595, 128600)
    assert not same_channel(128600, 128605)
    assert not same_channel(118.000, 118005)
    assert normalize_freq_khz(0) == 0
    assert normalize_freq_khz(None) == 0


def test_same_frequency_transmissions_do_not_overlap():
    bus = _bus()
    first = _near(bus, 118700, "АФЛ101", "первая", duration=2.0, now=0.0)
    second = _near(bus, 118.700, "СДМ202", "вторая", duration=2.0, now=0.0)
    started = bus.tick(0.0)
    assert [tx.callsign for tx in started] == ["АФЛ101"]
    assert first.start_t == 0.0 and first.end_t == 2.0
    assert second.start_t is None
    assert bus.tick(1.9) == []
    started = bus.tick(2.0)
    assert [tx.callsign for tx in started] == ["СДМ202"]
    assert second.start_t == 2.0 and second.end_t == 4.0
    active = bus.active()
    assert len(active) == 1 and active[0] is second


def test_rounded_833_channel_shares_the_same_air():
    bus = _bus(_player(com1_khz=128600))
    _near(bus, 128595, "АФЛ101", "на округлённом канале", duration=1.5, now=0.0)
    _near(bus, 128600, "СДМ202", "на том же канале", duration=1.5, now=0.0)
    started = bus.tick(0.0)
    assert len(started) == 1
    assert started[0].freq_khz == 128600
    assert bus.tick(1.0) == []
    later = bus.tick(1.5)
    assert len(later) == 1 and later[0].callsign == "СДМ202"


def test_priority_then_fifo_within_priority():
    bus = _bus()
    _near(bus, 118700, "AI-LOW", "низкий", priority=PRIORITY_AI, duration=1.0, now=0.0)
    _near(bus, 118700, "ATC", "диспетчер", role=ROLE_ATC, priority=PRIORITY_ATC, duration=1.0, now=0.0)
    _near(bus, 118700, "AI-HIGH-A", "первый высокий", priority=PRIORITY_PLAYER, duration=1.0, now=0.0)
    _near(bus, 118700, "AI-HIGH-B", "второй высокий", priority=PRIORITY_PLAYER, duration=1.0, now=0.0)
    order = []
    t = 0.0
    for _ in range(4):
        started = bus.tick(t)
        assert len(started) == 1
        order.append(started[0].callsign)
        t = started[0].end_t
    assert order == ["AI-HIGH-A", "AI-HIGH-B", "ATC", "AI-LOW"]


def test_default_role_priority_player_before_atc_before_ai():
    bus = _bus()
    _near(bus, 118700, "БОРТ", "ai", role=ROLE_AI, duration=1.0, now=0.0)
    _near(bus, 118700, "Вышка", "atc", role=ROLE_ATC, duration=1.0, now=0.0)
    _near(bus, 118700, "ПИЛОТ", "player", role=ROLE_PLAYER, duration=1.0, now=0.0)
    order = [bus.tick(t)[0].callsign for t in (0.0, 1.0, 2.0)]
    assert order == ["ПИЛОТ", "Вышка", "БОРТ"]


def test_ptt_holds_player_tx_frequency_until_release():
    # COM2 настроен, но не прослушивается: иначе гарнитура занята чужой слышимой передачей.
    bus = _bus(_player(com1_khz=118700, com2_khz=121800, listen_com2=False))
    held = _near(bus, 118700, "АФЛ101", "жду тангенту", duration=1.0, now=0.0)
    other = _near(bus, 121800, "СДМ202", "другая частота", duration=1.0, now=0.0)
    bus.set_ptt(True)
    started = bus.tick(0.0)
    # На частоте передачи игрока старт закрыт, COM2 при этом может звучать.
    assert [tx.callsign for tx in started] == ["СДМ202"]
    assert held.start_t is None
    assert other.start_t == 0.0
    assert bus.tick(0.5) == []
    bus.set_ptt(False)
    started = bus.tick(0.5)
    assert [tx.callsign for tx in started] == ["АФЛ101"]
    assert held.start_t == 0.5


def test_ptt_does_not_cut_transmission_already_on_air():
    bus = _bus()
    live = _near(bus, 118700, "АФЛ101", "уже в эфире", duration=2.0, now=0.0)
    queued = _near(bus, 118700, "СДМ202", "следующий", duration=1.0, now=0.0)
    assert bus.tick(0.0)[0] is live
    bus.set_ptt(True)
    assert bus.tick(1.0) == []
    assert live.end_t == 2.0
    # Частота освободилась, но тангента ещё зажата.
    assert bus.tick(2.0) == []
    assert queued.start_t is None
    bus.set_ptt(False)
    started = bus.tick(2.0)
    assert started[0] is queued


def test_com1_com2_listen_filter():
    player = _player(com1_khz=118700, com2_khz=121800, listen_com1=True, listen_com2=False)
    bus = _bus(player)
    heard = _near(bus, 118700, "АФЛ101", "на COM1", duration=1.0, now=0.0)
    silent = _near(bus, 121800, "СДМ202", "на COM2", duration=1.0, now=0.0)
    foreign = _near(bus, 124000, "АФЛ303", "чужая", duration=1.0, now=0.0)
    started = bus.tick(0.0)
    names = {tx.callsign for tx in started}
    # COM2 не слушают, чужая частота тоже: они не занимают гарнитуру и могут идти вместе с COM1.
    assert names == {"АФЛ101", "СДМ202", "АФЛ303"}
    assert heard.heard is True
    assert silent.heard is False
    assert foreign.heard is False
    assert player_hears(heard, player)
    assert not player_hears(silent, player)

    player.listen_com2 = True
    bus.set_player(player)
    assert player.tuned_to(121800)
    assert player.tuned_to(118.700)


def test_player_hears_only_tuned_and_selected_radios():
    tx_kwargs = dict(freq_khz=121800, role=ROLE_AI, callsign="СДМ202", text="проверка",
                     lat=UUEE[0], lon=UUEE[1], alt_ft=0.0)
    from ru_atc.radio_bus import RadioTransmission
    tx = RadioTransmission(**tx_kwargs)
    only_com1 = _player(com1_khz=118700, com2_khz=121800, listen_com1=True, listen_com2=False)
    both = _player(com1_khz=118700, com2_khz=121800, listen_com1=True, listen_com2=True)
    muted = _player(com1_khz=118700, com2_khz=121800, listen_com1=False, listen_com2=False)
    assert not player_hears(tx, only_com1)
    assert player_hears(tx, both)
    assert not player_hears(tx, muted)
    # 128.595 на COM1 — тот же канал, что 128.600 у передачи.
    snapped = RadioTransmission(freq_khz=128600, role=ROLE_AI, callsign="АФЛ", text="канал",
                                lat=UUEE[0], lon=UUEE[1], alt_ft=10)
    assert player_hears(snapped, _player(com1_khz=128595))


def test_audible_com1_and_com2_do_not_overlap_in_the_headset():
    bus = _bus(_player(com1_khz=118700, com2_khz=121800, listen_com1=True, listen_com2=True))
    com1 = _near(bus, 118700, "АФЛ101", "COM1", duration=2.0, now=0.0)
    com2 = _near(bus, 121800, "СДМ202", "COM2", duration=2.0, now=0.0)
    started = bus.tick(0.0)
    assert len(started) == 1
    assert started[0].heard is True
    assert (com1.start_t is None) != (com2.start_t is None)
    first = started[0]
    assert bus.tick(1.0) == []
    later = bus.tick(2.0)
    assert len(later) == 1 and later[0] is not first
    assert later[0].start_t == 2.0
    # На частотах они не пересеклись во времени.
    assert first.end_t <= later[0].start_t


def test_unlistened_frequency_can_run_while_player_hears_another():
    bus = _bus(_player(com1_khz=118700, com2_khz=121800, listen_com2=False))
    heard = _near(bus, 118700, "АФЛ101", "слышно", duration=2.0, now=0.0)
    hidden = _near(bus, 121800, "СДМ202", "не слушаем", duration=2.0, now=0.0)
    started = bus.tick(0.0)
    assert {tx.callsign for tx in started} == {"АФЛ101", "СДМ202"}
    assert heard.heard and not hidden.heard
    assert heard.start_t == hidden.start_t == 0.0


def test_vhf_horizon_grows_with_altitude():
    low = vhf_horizon_km(0, 0)
    high = vhf_horizon_km(10000, 10000)
    assert low > 30
    assert high > 400
    assert high > low
    assert vhf_horizon_km(35000, 0) > vhf_horizon_km(1000, 0)


def test_airport_near_ground_is_audible_inside_field_radius():
    lat2, lon2 = destination(UUEE[0], UUEE[1], 90, 8.0)
    assert in_vhf_range(UUEE[0], UUEE[1], 0.0, lat2, lon2, 5.0)
    assert in_vhf_range(UUEE[0], UUEE[1], 0.0, lat2, lon2, 5.0, near_km=FIELD_RADIUS_KM)


def test_ground_stations_beyond_horizon_are_inaudible():
    # Два борта на земле: горизонт с полом высоты около 32 км, 80 км уже за ним.
    lat2, lon2 = destination(UUEE[0], UUEE[1], 45, 80.0)
    assert not in_vhf_range(UUEE[0], UUEE[1], 0.0, lat2, lon2, 0.0)
    player = _player()
    bus = _bus(player)
    far = bus.enqueue(
        118700, ROLE_AI, "ДАЛЬНИЙ", "за горизонтом",
        duration_s=1.0, lat=lat2, lon=lon2, alt_ft=0.0, now=0.0,
    )
    started = bus.tick(0.0)
    assert started[0] is far
    assert far.heard is False
    assert bus.heard_ai() == []
    assert bus.ai_journal() == [far]


def test_airborne_traffic_is_heard_beyond_ground_horizon():
    lat2, lon2 = destination(UUEE[0], UUEE[1], 180, 80.0)
    player = _player(alt_ft=0.0)
    bus = _bus(player)
    high = bus.enqueue(
        118700, ROLE_AI, "ВЫСОКИЙ", "с эшелона",
        duration_s=1.0, lat=lat2, lon=lon2, alt_ft=20000.0, now=0.0,
    )
    bus.tick(0.0)
    assert high.heard is True
    assert bus.heard_ai() == [high]


def test_missing_coordinates_do_not_cut_audibility():
    player = _player()
    from ru_atc.radio_bus import RadioTransmission
    tx = RadioTransmission(freq_khz=118700, role=ROLE_AI, callsign="АФЛ", text="без точки")
    assert player_hears(tx, player)


def test_ai_transmissions_go_to_radio_history_when_heard():
    history = RadioHistory(limit=5, max_len=80)
    bus = _bus(history=history)
    _near(bus, 118700, "АФЛ101", "разрешите руление", duration=1.0, now=0.0)
    far_lat, far_lon = destination(UUEE[0], UUEE[1], 10, 90.0)
    bus.enqueue(
        118700, ROLE_AI, "ДАЛЬНИЙ", "меня не слышно",
        duration_s=1.0, lat=far_lat, lon=far_lon, alt_ft=0.0, now=0.0,
    )
    bus.enqueue(121800, ROLE_AI, "ЧУЖОЙ", "другая частота", duration_s=1.0,
                lat=UUEE[0], lon=UUEE[1], alt_ft=0.0, now=0.0)
    # Сначала слышимый на COM1, чужая частота параллельно, дальний на той же COM1 ждёт.
    bus.tick(0.0)
    lines = history.lines()
    assert len(lines) == 1
    assert lines[0][0] == "ai"
    assert lines[0][1].startswith("▶ АФЛ101:")
    assert "разрешите руление" in lines[0][1]
    bus.tick(1.0)
    texts = " ".join(text for _, text in history.lines())
    assert "АФЛ101" in texts
    assert "ДАЛЬНИЙ" not in texts
    assert "ЧУЖОЙ" not in texts
    journal_names = [tx.callsign for tx in bus.ai_journal()]
    assert "АФЛ101" in journal_names and "ЧУЖОЙ" in journal_names


def test_history_keeps_ai_as_neat_as_pilot_and_atc():
    history = RadioHistory(limit=5, max_len=80)
    history.add_pilot("понял")
    history.add_atc("Старт", "взлёт разрешаю")
    history.add_ai("АФЛ101", "исполнительный занял")
    lines = history.lines()
    assert lines[0] == ("pilot", "◀ ПИЛОТ: понял")
    assert lines[1][0] == "atc" and lines[1][1].startswith("▶ Старт:")
    assert lines[2][0] == "ai" and lines[2][1] == "▶ АФЛ101: исполнительный занял"


def test_player_radio_from_sim_reads_com2_and_listen_flags():
    state = SimState(
        connected=True, lat=UUEE[0], lon=UUEE[1], agl_ft=12.0,
        com1_khz=118700, com2_khz=121800, listen_com1=True, listen_com2=False,
    )
    player = PlayerRadio.from_sim(state)
    assert player.com1_khz == 118700 and player.com2_khz == 121800
    assert player.listen_com1 is True and player.listen_com2 is False
    assert player.listened_channels() == (118700,)
    raw = apply_raw(SimState(), {"com2_raw": 121800, "audio_com1": 1, "audio_com2": 0})
    assert raw.com2_khz == 121800
    assert raw.listen_com1 is True and raw.listen_com2 is False
    raw = apply_raw(SimState(), {"audio_com_selection": 7, "com2_raw": [121800]})
    assert raw.tx_com == 2 and raw.com2_khz == 121800
    raw = apply_raw(raw, {"audio_com_selection": 6})
    assert raw.tx_com == 1


def test_app_publishes_heard_ai_and_keeps_dispatcher_cycle(cfg):
    cfg["sim"]["source"] = "mock"
    app = App(cfg, demo=True, no_voice=True)
    app.radio.set_player(_player(com1_khz=118700))
    app.radio.enqueue(
        118700, ROLE_AI, "АФЛ101", "Шереметьево-руление, на стоянке",
        duration_s=1.0, lat=UUEE[0], lon=UUEE[1], alt_ft=0.0, now=0.0,
    )
    started = app.radio.tick(0.0)
    assert started and started[0].heard
    kind, payload = app.ui_q.get_nowait()
    assert kind == "ai" and payload.callsign == "АФЛ101"
    # Цикл диспетчера по-прежнему кладёт ответ в окно сам, шина его не копит.
    from ru_atc.events import Transmission
    unit = app.ctl.dep.unit("delivery")
    app._dispatch([Transmission(unit, "Аэрофлот 1234, слушаю", "Аэрофлот 1234, слушаю")])
    kind, payload = app.ui_q.get_nowait()
    assert kind == "atc" and "слушаю" in payload.display
    assert app.radio.pending() == []


def test_833_mhz_and_raw_units_match_dispatcher_channels():
    assert same_channel(128.595, 128.600)
    assert same_channel("128,595", 128600)
    assert same_channel(128595000, 128.600)
    assert same_channel(12087, 120.875)
    assert not same_channel(128.600, 128.605)
    assert not same_channel(118.025, 118.030)
    assert normalize_freq_khz(118.025) == 118025
    assert normalize_freq_khz(118.030) == 118030


def test_zero_coordinates_do_not_silence_nearby_traffic():
    far_lat, far_lon = destination(UUEE[0], UUEE[1], 10, 200.0)
    assert in_vhf_range(0.0, 0.0, 0.0, UUEE[0], UUEE[1], 0.0)
    assert in_vhf_range(None, None, None, UUEE[0], UUEE[1], 0.0)
    connected = PlayerRadio.from_sim(SimState(
        connected=True, lat=0.0, lon=0.0, agl_ft=0.0, com1_khz=118700,
    ))
    assert connected.lat is None and connected.lon is None
    tx = RadioTransmission(
        freq_khz=118700, role=ROLE_AI, callsign="АФЛ", text="рядом",
        lat=UUEE[0], lon=UUEE[1], alt_ft=0.0,
    )
    assert player_hears(tx, connected)
    missing_alt = RadioTransmission(
        freq_khz=118700, role=ROLE_AI, callsign="АФЛ", text="без высоты",
        lat=UUEE[0], lon=UUEE[1], alt_ft=None,
    )
    assert player_hears(missing_alt, _player())
    assert not in_vhf_range(UUEE[0], UUEE[1], None, far_lat, far_lon, None)


def test_bus_near_km_limits_airport_ground_link():
    lat2, lon2 = destination(UUEE[0], UUEE[1], 90, 8.0)
    bus = RadioBus(near_km=40.0)
    bus.set_player(_player())
    close = bus.enqueue(
        118700, ROLE_AI, "БЛИЖНИЙ", "на поле",
        duration_s=1.0, lat=lat2, lon=lon2, alt_ft=0.0, now=0.0,
    )
    bus.tick(0.0)
    assert close.heard is True
    # Пол горизонта ~32 км: без расширенного near_km 40 км на земле уже не слышно.
    far_lat, far_lon = destination(UUEE[0], UUEE[1], 90, 40.0)
    assert not in_vhf_range(UUEE[0], UUEE[1], 0.0, far_lat, far_lon, 0.0)
    assert in_vhf_range(UUEE[0], UUEE[1], 0.0, far_lat, far_lon, 0.0, near_km=40.0)
    bus = RadioBus(near_km=40.0)
    bus.set_player(_player())
    widened = bus.enqueue(
        118700, ROLE_AI, "ПОЛЕ", "свой район",
        duration_s=1.0, lat=far_lat, lon=far_lon, alt_ft=0.0, now=0.0,
    )
    bus.tick(0.0)
    assert widened.heard is True


def test_ptt_follows_tx_selector_and_frequency_switch():
    bus = _bus(_player(com1_khz=118700, com2_khz=121800, listen_com2=False, tx_com=2))
    com1 = _near(bus, 118700, "COM1", "не канал передачи", duration=1.0, now=0.0)
    com2 = _near(bus, 121800, "COM2", "канал передачи", duration=1.0, now=0.0)
    bus.set_ptt(True)
    started = bus.tick(0.0)
    assert [tx.callsign for tx in started] == ["COM1"]
    assert com2.start_t is None and com1.start_t == 0.0
    # Смена COM1 при зажатой тангенте на COM2 старую частоту передачи не держит.
    bus.set_player(_player(com1_khz=124000, com2_khz=121800, listen_com2=False, tx_com=2))
    bus.tick(0.2)
    assert com2.start_t is None
    bus.set_player(_player(com1_khz=124000, com2_khz=125000, listen_com2=False, tx_com=2))
    started = bus.tick(0.3)
    assert [tx.callsign for tx in started] == ["COM2"]
    assert com2.start_t == 0.3


def test_stuck_ptt_holds_only_tx_channel_without_freezing_the_bus():
    bus = _bus(_player(com1_khz=118700, com2_khz=121800, listen_com2=True))
    held = _near(bus, 118700, "ЖДУ", "тангента", duration=1.0, now=0.0)
    other = _near(bus, 121800, "COM2", "другой канал", duration=1.0, now=0.0)
    bus.set_ptt(True)
    started = bus.tick(0.0)
    assert [tx.callsign for tx in started] == ["COM2"]
    assert held.start_t is None and other.start_t == 0.0
    assert bus.tick(3.0) == []
    assert held.start_t is None
    assert [tx.callsign for tx in bus.pending()] == ["ЖДУ"]
    bus.set_ptt(False)
    started = bus.tick(3.0)
    assert started[0] is held


def test_retune_frees_headset_for_the_new_channel():
    history = RadioHistory(limit=5, max_len=80)
    bus = _bus(_player(com1_khz=118700, com2_khz=121800, listen_com2=True), history=history)
    old = _near(bus, 118700, "СТАРЫЙ", "ещё звучит", duration=3.0, now=0.0)
    new = _near(bus, 121800, "НОВЫЙ", "уже на COM2", duration=1.0, now=0.0)
    assert bus.tick(0.0)[0] is old
    assert old.heard is True and new.start_t is None
    bus.set_player(_player(com1_khz=121800, com2_khz=0, listen_com1=True))
    started = bus.tick(0.5)
    assert started[0] is new
    assert new.heard is True
    texts = " ".join(text for _, text in history.lines())
    assert "СТАРЫЙ" in texts and "НОВЫЙ" in texts
    bus.tick(0.6)
    assert len(history.lines()) == 2


def test_history_logs_ai_once_when_it_becomes_audible():
    history = RadioHistory(limit=5, max_len=80)
    bus = _bus(_player(com1_khz=118700, listen_com1=False), history=history)
    tx = _near(bus, 118700, "АФЛ101", "сначала без звука", duration=2.0, now=0.0)
    bus.tick(0.0)
    assert tx.heard is False
    assert history.lines() == []
    bus.set_player(_player(com1_khz=118700, listen_com1=True))
    assert bus.tick(0.4) == []
    lines = history.lines()
    assert len(lines) == 1
    assert lines[0][1] == "▶ АФЛ101: сначала без звука"
    bus.tick(0.5)
    assert len(history.lines()) == 1


def test_queue_drains_after_priority_without_hanging():
    bus = _bus(_player(listen_com1=False))
    for i in range(3):
        _near(bus, 118700, f"AI{i}", "низкий", duration=0.5, now=0.0)
    _near(bus, 118700, "ATC", "выше", role=ROLE_ATC, duration=0.5, now=0.0)
    order = []
    t = 0.0
    for _ in range(6):
        started = bus.tick(t)
        if not started:
            break
        order.append(started[0].callsign)
        t = started[0].end_t
    assert order == ["ATC", "AI0", "AI1", "AI2"]
    assert bus.pending() == []
    assert bus.active() == []
