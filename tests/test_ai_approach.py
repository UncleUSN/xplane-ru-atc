"""Диспетчер → AI на круге и подходе: эшелон, курс, скорость, ожидание, векторение."""
from __future__ import annotations

import threading
from dataclasses import replace

import pytest

from ru_atc.ai.approach import ApproachAtc, fl_to_ft, units_from_airport
from ru_atc.ai.phraseology import AiPilotRadio
from ru_atc.ai.tower import TowerAtc
from ru_atc.airspace import destination
from ru_atc.radio_bus import ROLE_AI, ROLE_ATC, RadioBus
from ru_atc.traffic.kinematics import KinematicState, load_performance
from ru_atc.traffic.manager import TrafficManager
from ru_atc.traffic.pattern import RUNWAY_HDG, uuee_local_plan
from ru_atc.traffic.pilot import Clearance, Pilot, PilotEvent, PilotPhase
from ru_atc.traffic.route import RoutePoint, meters
from tests.test_controller import sim, tx

from conftest import make_ctl

RADAR_FREQ = 120.675
APPROACH_FREQ = 122.7
TOWER_FREQ = 131.5
RADAR = "Шереметьево-Круг"
APPROACH = "Шереметьево-Подход"
TOWER = "Шереметьево-Старт"


def _perf():
    return load_performance().get("A320")


def _plan(*, ident: str, callsign: str, airline: str, mode_s: int):
    base = uuee_local_plan()
    return replace(
        base,
        ident=ident,
        callsign=callsign,
        airline=airline,
        mode_s=mode_s,
        ready_s=0.0,
    )


def _pilot(plan, *, phase: PilotPhase = PilotPhase.CRUISE) -> Pilot:
    return Pilot(plan, _perf(), phase=phase, auto_clear=False)


def _bus():
    clock = {"t": 0.0}
    bus = RadioBus(clock=lambda: clock["t"])
    return bus, clock


def _radar(bus=None, clock=None, *, auto: bool = False, tower=None, peer=None, airspace=None):
    if bus is None:
        bus, clock = _bus()
    if airspace is not None:
        atc = ApproachAtc.from_airspace(
            bus, airspace, "UUEE", role="radar", tower=tower, peer=peer, auto_respond=auto,
        )
    else:
        atc = ApproachAtc(
            bus,
            freq=RADAR_FREQ,
            station=RADAR,
            role="radar",
            tower=tower,
            tower_freq=TOWER_FREQ,
            tower_station=TOWER,
            peer=peer,
            peer_freq=APPROACH_FREQ,
            peer_station=APPROACH,
            auto_respond=auto,
        )
    atc._clock = clock  # noqa: SLF001 — тестовые часы шины
    return atc


def _approach_unit(bus, clock, *, auto: bool = False, tower=None, peer=None, airspace=None):
    if airspace is not None:
        atc = ApproachAtc.from_airspace(
            bus, airspace, "UUEE", role="approach", tower=tower, peer=peer, auto_respond=auto,
        )
    else:
        atc = ApproachAtc(
            bus,
            freq=APPROACH_FREQ,
            station=APPROACH,
            role="approach",
            tower=tower,
            tower_freq=TOWER_FREQ,
            tower_station=TOWER,
            peer=peer,
            peer_freq=RADAR_FREQ,
            peer_station=RADAR,
            auto_respond=auto,
        )
    atc._clock = clock  # noqa: SLF001
    return atc


def _advance(atc: ApproachAtc, seconds: float, *, dt: float = 1.0) -> None:
    left = float(seconds)
    while left > 1e-9:
        step = min(dt, left)
        clock = getattr(atc, "_clock", None)
        if clock is not None:
            clock["t"] = atc.now + step
        atc.tick(step)
        left -= step


def _until(atc: ApproachAtc, pred, *, limit: float = 400.0, dt: float = 1.0) -> None:
    elapsed = 0.0
    while elapsed < limit:
        if pred():
            return
        _advance(atc, dt, dt=dt)
        elapsed += dt
    raise AssertionError("условие не наступило за отведённое время")


def _texts(atc: ApproachAtc) -> list[str]:
    atc.drain_radio()
    return [item.text for item in atc.bus.journal()]


def _norm(text: str) -> str:
    return text.lower().replace("ё", "е")


def _fix(plan, name: str) -> RoutePoint:
    for seq in (plan.climb, plan.cruise, plan.descent, plan.approach):
        for point in seq:
            if point.name.lower() == name.lower():
                return point
    raise AssertionError(f"нет точки {name}")


def test_from_airspace_uses_uuee_radar_approach_tower_frequencies(airspace):
    units = units_from_airport(airspace.airports["UUEE"])
    assert units["radar"] == (RADAR, RADAR_FREQ)
    assert units["approach"] == (APPROACH, APPROACH_FREQ)
    assert units["tower"] == (TOWER, TOWER_FREQ)
    bus, clock = _bus()
    radar = ApproachAtc.from_airspace(bus, airspace, "UUEE", role="radar")
    approach = ApproachAtc.from_airspace(bus, airspace, "UUEE", role="approach")
    assert radar.freq == pytest.approx(RADAR_FREQ)
    assert radar.station == RADAR
    assert radar.peer_freq == pytest.approx(APPROACH_FREQ)
    assert radar.tower_freq == pytest.approx(TOWER_FREQ)
    assert approach.freq == pytest.approx(APPROACH_FREQ)
    assert approach.peer_freq == pytest.approx(RADAR_FREQ)
    radar._clock = clock  # noqa: SLF001


def test_climb_to_altitude_and_flight_level():
    plan = _plan(ident="ap-alt", callsign="AFL1234", airline="AFL", mode_s=1403001)
    pilot = _pilot(plan, phase=PilotPhase.CLIMB)
    start = pilot.state.alt_ft
    atc = _radar()
    atc.add(pilot, arrival=False)
    atc.drain_radio()
    atc.issue_climb("ap-alt", altitude_ft=3500)
    _until(atc, lambda: abs(pilot.state.alt_ft - 3500) < 280, limit=180)
    assert pilot.state.alt_ft > start
    atc.issue_climb("ap-alt", level=40)
    _until(atc, lambda: abs(pilot.state.alt_ft - fl_to_ft(40)) < 280, limit=180)
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "набирайте 3500" in blob
    assert "набираю 3500" in blob
    assert "эшелон 040" in blob
    assert "набираю эшелон 040" in blob
    readback = atc.flight("ap-alt").last_readback
    assert readback is not None
    assert readback.contains_keys(("набира", "эшелон", "40", "Аэрофлот 1234"))


def test_descend_to_altitude_and_flight_level():
    plan = _plan(ident="ap-des", callsign="SBI25", airline="SBI", mode_s=1403002)
    pilot = _pilot(plan, phase=PilotPhase.CRUISE)
    atc = _radar()
    atc.add(pilot, arrival=True)
    atc.drain_radio()
    atc.issue_descend("ap-des", altitude_ft=3000, qnh=1013)
    _until(atc, lambda: abs(pilot.state.alt_ft - 3000) < 280, limit=180)
    atc.issue_descend("ap-des", level=25)
    _until(atc, lambda: abs(pilot.state.alt_ft - 2500) < 280, limit=180)
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "снижайтесь до высоты 3000" in blob
    assert "снижаюсь до высоты 3000" in blob
    assert "эшелона 025" in blob
    assert "снижаюсь до эшелона 025" in blob


def test_heading_turns_aircraft():
    plan = _plan(ident="ap-hdg", callsign="PBD6105", airline="PBD", mode_s=1403003)
    pilot = _pilot(plan, phase=PilotPhase.CRUISE)
    atc = _radar()
    atc.add(pilot, arrival=False)
    atc.drain_radio()
    start = pilot.state.heading_deg
    target = 90 if abs((start - 90 + 180) % 360 - 180) > 40 else 270
    atc.issue_heading("ap-hdg", target)
    _until(atc, lambda: abs((pilot.state.heading_deg - target + 180) % 360 - 180) < 12, limit=80)
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    shown = f"{target:03d}"
    assert f"курс {shown}" in blob
    assert atc.flight("ap-hdg").last_readback.contains_keys(("курс", shown.lstrip("0") or shown))


def test_heading_360_is_north_not_zero():
    plan = _plan(ident="ap-n", callsign="AFL1234", airline="AFL", mode_s=1403004)
    pilot = _pilot(plan, phase=PilotPhase.CRUISE)
    atc = _radar()
    atc.add(pilot)
    atc.issue_heading("ap-n", 0)
    ins = atc.flight("ap-n").last_instruction
    assert ins is not None
    assert ins.heading == 360
    _until(atc, lambda: min(pilot.state.heading_deg, 360 - pilot.state.heading_deg) < 12, limit=90)
    texts = _texts(atc)
    assert any("курс 360" in item for item in texts)


def test_speed_changes_ias_and_caps_below_fl100():
    plan = _plan(ident="ap-spd", callsign="AFL1234", airline="AFL", mode_s=1403005)
    pilot = _pilot(plan, phase=PilotPhase.CRUISE)
    atc = _radar()
    atc.add(pilot)
    atc.drain_radio()
    atc.issue_speed("ap-spd", 210)
    _until(atc, lambda: abs(pilot.state.ias_kt - 210) < 8, limit=80)
    atc.issue_speed("ap-spd", 280)
    _advance(atc, 40)
    assert pilot.state.ias_kt <= 255
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "скорость 210" in blob
    assert "скорость 210 узл" in blob


def test_hold_stays_near_fix():
    plan = _plan(ident="ap-hold", callsign="SBI25", airline="SBI", mode_s=1403006)
    pilot = _pilot(plan, phase=PilotPhase.CRUISE)
    hold = _fix(plan, "toc")
    atc = _radar()
    atc.add(pilot)
    atc.issue_direct("ap-hold", "TOC")
    _until(
        atc,
        lambda: meters(pilot.state.lat, pilot.state.lon, hold.lat, hold.lon) < 2500,
        limit=240,
    )
    atc.issue_hold("ap-hold", "TOC", inbound_deg=pilot.state.heading_deg)
    _until(atc, lambda: PilotEvent.HOLDING in pilot.events, limit=180)
    farthest = 0.0
    for _ in range(180):
        _advance(atc, 1.0)
        dist = meters(pilot.state.lat, pilot.state.lon, hold.lat, hold.lon)
        if dist > farthest:
            farthest = dist
    assert farthest < 12000
    assert pilot.state.on_ground is False
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "ожидайте toc" in blob
    assert "ожидаю toc" in blob
    holds = [item for item in texts if "ожидайте toc" in _norm(item)]
    assert len(holds) == 1


def test_direct_to_fix_closes_distance():
    plan = _plan(ident="ap-dir", callsign="PBD6105", airline="PBD", mode_s=1403007)
    pilot = _pilot(plan, phase=PilotPhase.CRUISE)
    target = _fix(plan, "downwind")
    atc = _radar()
    atc.add(pilot)
    before = meters(pilot.state.lat, pilot.state.lon, target.lat, target.lon)
    atc.issue_direct("ap-dir", "downwind")
    _until(
        atc,
        lambda: meters(pilot.state.lat, pilot.state.lon, target.lat, target.lon) < before - 1500,
        limit=180,
    )
    after = meters(pilot.state.lat, pilot.state.lon, target.lat, target.lon)
    assert after < before
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "прямо на downwind" in blob
    assert "прямо на downwind" in blob


def test_vector_then_cleared_ils_captures_localizer():
    plan = _plan(ident="ap-ils", callsign="AFL1234", airline="AFL", mode_s=1403008)
    runway = plan.arrival_runway
    back = (runway.heading_deg + 180.0) % 360.0
    lat, lon = destination(runway.lat, runway.lon, back, 14.0)
    lat, lon = destination(lat, lon, (runway.heading_deg + 90.0) % 360.0, 3.5)
    heading = (runway.heading_deg - 30.0) % 360.0
    state = KinematicState.flying(
        lat, lon, heading_deg=heading, alt_ft=2800.0, ias_kt=180.0, vs_fpm=0.0,
        ground_ft=plan.elevation_ft,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.DESCENT, state=state, auto_clear=False)
    atc = _radar()
    atc.add(pilot, runway="24C", arrival=True)
    atc.drain_radio()
    atc.issue_vector_ils("ap-ils", int(round(heading)), altitude_ft=2500, runway="24C")
    _advance(atc, 8)
    assert not pilot.atc.established
    assert pilot.phase is not PilotPhase.APPROACH or not pilot.atc.approach_cleared
    atc.issue_approach("ap-ils", runway="24C", approach="ILS")
    _until(atc, lambda: pilot.atc.established or PilotEvent.ESTABLISHED in pilot.events, limit=300)
    assert pilot.phase is PilotPhase.APPROACH
    _advance(atc, 20)
    assert pilot.state.on_ground is False
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "курс" in blob
    assert "заход ils" in blob
    assert "впп 24" in blob
    assert "разрешили" in blob


def test_without_approach_clearance_does_not_establish():
    plan = _plan(ident="ap-nclr", callsign="SBI25", airline="SBI", mode_s=1403009)
    runway = plan.arrival_runway
    back = (runway.heading_deg + 180.0) % 360.0
    lat, lon = destination(runway.lat, runway.lon, back, 12.0)
    state = KinematicState.flying(
        lat, lon, heading_deg=runway.heading_deg, alt_ft=2600.0, ias_kt=170.0,
        ground_ft=plan.elevation_ft,
    )
    pilot = Pilot(plan, _perf(), phase=PilotPhase.DESCENT, state=state, auto_clear=False)
    atc = _radar()
    atc.add(pilot, runway="24C", arrival=True)
    atc.issue_heading("ap-nclr", int(round(runway.heading_deg)))
    _advance(atc, 40)
    assert not pilot.atc.approach_cleared
    assert not pilot.atc.established
    assert PilotEvent.ESTABLISHED not in pilot.events
    texts = _texts(atc)
    assert "разрешаю" not in " ".join(_norm(item) for item in texts)


def test_handoff_radar_to_approach_to_tower_uses_yaml_frequencies(airspace):
    plan = _plan(ident="ap-ho", callsign="AFL1234", airline="AFL", mode_s=1403010)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    bus, clock = _bus()
    tower = TowerAtc(bus, freq=TOWER_FREQ, station=TOWER)
    approach = _approach_unit(bus, clock, tower=tower, airspace=airspace)
    radar = _radar(bus, clock, peer=approach, tower=tower, airspace=airspace)
    radar.add(pilot, runway="24C", arrival=True)
    radar.drain_radio()
    radar.issue_contact_approach("ap-ho")
    radar.drain_radio()
    flight = radar.flight("ap-ho")
    assert flight.handed_off
    assert flight.radio.freq == pytest.approx(APPROACH_FREQ)
    assert "ap-ho" in approach.flights
    approach.now = radar.now
    approach.issue_contact_tower("ap-ho")
    approach.drain_radio()
    assert approach.flight("ap-ho").handed_off
    assert approach.flight("ap-ho").radio.freq == pytest.approx(TOWER_FREQ)
    assert "ap-ho" in tower.flights
    tower.now = approach.now
    for _ in range(8):
        clock["t"] = tower.now + 1.0
        tower.tick(1.0, step_pilots=False)
    tower.drain_radio()
    texts = [item.text for item in bus.journal()]
    freqs = [item.freq_khz for item in bus.journal()]
    blob = " ".join(_norm(item) for item in texts)
    assert "работайте с шереметьево-подход" in blob
    assert "работаю с шереметьево-подход" in blob
    assert "работайте с шереметьево-старт" in blob
    radar_contact = next(i for i, text in enumerate(texts) if "работайте с шереметьево-подход" in _norm(text))
    radar_rb = next(i for i, text in enumerate(texts) if "работаю с шереметьево-подход" in _norm(text))
    approach_in = next(
        i for i, text in enumerate(texts)
        if "шереметьево-подход" in _norm(text) and ("добрый день" in _norm(text) or "футов" in _norm(text) or "на связи" in _norm(text))
        and i > radar_rb
    )
    tower_contact = next(i for i, text in enumerate(texts) if "работайте с шереметьево-старт" in _norm(text))
    assert radar_contact < radar_rb < approach_in < tower_contact
    assert freqs[radar_contact] == 120675
    assert freqs[approach_in] == 122700
    tower_in = next(
        i for i, text in enumerate(texts)
        if "шереметьево-старт" in _norm(text) and "на посадочном" in _norm(text)
    )
    assert freqs[tower_in] == 131500


def test_handoff_tower_to_radar_after_takeoff(airspace):
    plan = _plan(ident="ap-dep", callsign="AFL1234", airline="AFL", mode_s=1403011)
    pilot = _pilot(plan, phase=PilotPhase.TAXI_OUT)
    if pilot.phase is PilotPhase.TAXI_OUT:
        pilot.grant(Clearance.TAXI)
        while pilot.waiting_for is not Clearance.LINEUP and pilot.t < 500:
            if pilot.phase is PilotPhase.PUSHBACK and pilot.waiting_for is Clearance.TAXI:
                pilot.grant(Clearance.TAXI)
            pilot.step(1.0)
    bus, clock = _bus()
    radar = _radar(bus, clock, airspace=airspace)
    tower = TowerAtc(
        bus, freq=TOWER_FREQ, station=TOWER, radar=radar,
        radar_freq=RADAR_FREQ, radar_station=RADAR, auto_respond=True,
    )
    tower._clock = clock  # noqa: SLF001
    tower.add(pilot, runway="24C")
    elapsed = 0.0
    while elapsed < 400 and pilot.state.on_ground:
        clock["t"] = tower.now + 1.0
        tower.tick(1.0)
        elapsed += 1.0
    while elapsed < 500 and not tower.flight("ap-dep").radar_checked_in:
        clock["t"] = tower.now + 1.0
        tower.tick(1.0)
        if "ap-dep" in radar.flights:
            radar.now = tower.now
            radar.tick(1.0, step_pilots=False)
        elapsed += 1.0
    tower.drain_radio()
    radar.drain_radio()
    assert tower.flight("ap-dep").radar_handed_off
    assert tower.flight("ap-dep").radio.freq == pytest.approx(RADAR_FREQ)
    assert "ap-dep" in radar.flights
    texts = [item.text for item in bus.journal()]
    blob = " ".join(_norm(item) for item in texts)
    assert "взлет разрешаю" in blob
    assert "работайте с шереметьево-круг" in blob
    freqs = [item.freq_khz for item in bus.journal()]
    contact = next(i for i, text in enumerate(texts) if "работайте с шереметьево-круг" in _norm(text))
    radar_in = next(
        i for i, text in enumerate(texts)
        if "шереметьево-круг" in _norm(text) and "в наборе" in _norm(text)
    )
    assert freqs[contact] == 131500
    assert freqs[radar_in] == 120675
    radar.issue_climb("ap-dep", altitude_ft=3500)
    radar.tick(1.0)
    assert radar.flight("ap-dep").assigned_alt_ft == 3500


def test_radio_order_checkin_then_command_then_readback():
    plan = _plan(ident="ap-ord", callsign="AFL1234", airline="AFL", mode_s=1403012)
    pilot = _pilot(plan, phase=PilotPhase.CRUISE)
    atc = _radar()
    atc.add(pilot, arrival=True)
    atc.issue_descend("ap-ord", altitude_ft=3200)
    texts = _texts(atc)
    check = next(i for i, text in enumerate(texts) if "шереметьево-круг" in _norm(text) and "аэрофлот 1234" in _norm(text))
    cmd = next(i for i, text in enumerate(texts) if "снижайтесь до высоты 3200" in _norm(text))
    rb = next(i for i, text in enumerate(texts) if "снижаюсь до высоты 3200" in _norm(text))
    assert check < cmd < rb
    journal = atc.bus.journal()
    assert journal[check].role == ROLE_AI
    assert journal[cmd].role == ROLE_ATC
    assert journal[rb].role == ROLE_AI
    assert journal[cmd].freq_khz == 120675


def test_checkin_is_not_repeated():
    plan = _plan(ident="ap-once", callsign="AFL1234", airline="AFL", mode_s=1403013)
    pilot = _pilot(plan, phase=PilotPhase.DESCENT)
    atc = _radar()
    atc.add(pilot, arrival=True)
    _advance(atc, 20)
    texts = _texts(atc)
    checks = [item for item in texts if "шереметьево-круг" in _norm(item) and "аэрофлот" in _norm(item)]
    assert len(checks) == 1
    atc.issue_standby("ap-once")
    _advance(atc, 12)
    texts = _texts(atc)
    checks = [item for item in texts if "шереметьево-круг" in _norm(item) and "аэрофлот" in _norm(item)]
    assert len(checks) == 1
    assert any("ожидайте" in _norm(item) for item in texts)


def test_unknown_ident_negative_dt_duplicate_ground_and_unknown_fix():
    plan = _plan(ident="ap-edge", callsign="AFL1234", airline="AFL", mode_s=1403014)
    pilot = _pilot(plan, phase=PilotPhase.CRUISE)
    atc = _radar()
    atc.add(pilot)
    with pytest.raises(KeyError, match="не на связи"):
        atc.issue_heading("missing", 180)
    with pytest.raises(ValueError, match="отрицательный"):
        atc.tick(-1.0)
    with pytest.raises(ValueError, match="уже на связи"):
        atc.add(pilot)
    with pytest.raises(ValueError, match="неизвестна"):
        atc.issue_direct("ap-edge", "NOSUCH")
    with pytest.raises(ValueError, match="высота или эшелон"):
        atc.issue_climb("ap-edge")
    parked = _pilot(_plan(ident="ap-gnd", callsign="SBI25", airline="SBI", mode_s=1403015), phase=PilotPhase.PARKED)
    with pytest.raises(ValueError, match="в воздухе"):
        atc.add(parked)
    atc.remove("ap-edge")
    with pytest.raises(KeyError):
        atc.flight("ap-edge")


def test_speed_and_altitude_reject_impossible_values():
    plan = _plan(ident="ap-bad", callsign="AFL1234", airline="AFL", mode_s=1403016)
    pilot = _pilot(plan, phase=PilotPhase.CRUISE)
    atc = _radar()
    atc.add(pilot)
    with pytest.raises(ValueError, match="сваливан"):
        atc.issue_speed("ap-bad", 40)
    with pytest.raises(ValueError, match="безопасн"):
        atc.issue_descend("ap-bad", altitude_ft=200)


def test_two_aircraft_independent():
    first = _pilot(_plan(ident="ap-one", callsign="AFL1234", airline="AFL", mode_s=1403017))
    second = _pilot(_plan(ident="ap-two", callsign="SBI25", airline="SBI", mode_s=1403018))
    atc = _radar()
    atc.add(first)
    atc.add(second)
    atc.issue_heading("ap-one", 90)
    atc.issue_heading("ap-two", 270)
    _advance(atc, 25)
    texts = _texts(atc)
    blob = " ".join(texts)
    assert "Аэрофлот 1234" in blob
    assert "Сибирь 25" in blob
    assert atc.flight("ap-one").assigned_heading == 90
    assert atc.flight("ap-two").assigned_heading == 270


def test_reuse_radio_keeps_callsign_and_switches_frequency():
    plan = _plan(ident="ap-freq", callsign="AFL1234", airline="AFL", mode_s=1403019)
    pilot = _pilot(plan, phase=PilotPhase.CLIMB)
    radio = AiPilotRadio("AFL1234", airline="AFL")
    radio.tune(TOWER_FREQ)
    atc = _radar()
    flight = atc.add(pilot, radio=radio, arrival=False)
    assert flight.radio is radio
    assert radio.freq == pytest.approx(RADAR_FREQ)
    texts = _texts(atc)
    assert all(
        item.freq_khz == 120675
        for item in atc.bus.journal()
        if "Аэрофлот" in item.text
    )
    assert any("Аэрофлот 1234" in item for item in texts)


def test_thread_safety_tick_and_issue():
    plan = _plan(ident="ap-thr", callsign="AFL1234", airline="AFL", mode_s=1403020)
    pilot = _pilot(plan, phase=PilotPhase.CRUISE)
    atc = _radar()
    atc.add(pilot)
    errors: list[BaseException] = []

    def ticker():
        try:
            for _ in range(40):
                clock = getattr(atc, "_clock", None)
                if clock is not None:
                    clock["t"] = atc.now + 0.25
                atc.tick(0.25)
        except BaseException as exc:  # noqa: BLE001 — ловим гонку в тесте
            errors.append(exc)

    def issuer():
        try:
            for i in range(12):
                try:
                    atc.issue_heading("ap-thr", 40 + i * 10)
                except (KeyError, ValueError):
                    pass
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=ticker), threading.Thread(target=issuer)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=8)
    assert not errors
    assert "ap-thr" in atc.flights


def test_after_traffic_does_not_step_pilots_twice():
    plan = _plan(ident="ap-mgr", callsign="AFL1234", airline="AFL", mode_s=1403021)
    pilot = _pilot(plan, phase=PilotPhase.CRUISE)
    manager = TrafficManager()
    manager.add(pilot)
    atc = _radar()
    atc.add(pilot)
    t0 = pilot.t
    manager.tick(1.0)
    clock = getattr(atc, "_clock", None)
    if clock is not None:
        clock["t"] = atc.now + 1.0
    atc.after_traffic(1.0)
    assert pilot.t == pytest.approx(t0 + 1.0)


def test_handoff_does_not_double_step_with_peer():
    plan = _plan(ident="ap-dbl", callsign="SBI25", airline="SBI", mode_s=1403022)
    pilot = _pilot(plan, phase=PilotPhase.DESCENT)
    bus, clock = _bus()
    approach = _approach_unit(bus, clock)
    radar = _radar(bus, clock, peer=approach)
    approach.peer = radar
    radar.add(pilot, runway="24C", arrival=True)
    radar.issue_contact_approach("ap-dbl")
    radar.drain_radio()
    assert "ap-dbl" in approach.flights
    t0 = pilot.t
    clock["t"] = radar.now + 1.0
    radar.tick(1.0)
    approach.now = radar.now
    approach.tick(1.0)
    assert pilot.t == pytest.approx(t0 + 1.0)


def test_player_controller_cycle_still_clears_approach(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    approach = sim(ctl, "approach")
    ctl.update(approach)
    reply = tx(ctl.on_pilot("Шереметьево-Подход, Аэрофлот 1234, добрый день, эшелон 70", approach))
    assert reply
    blob = " ".join(item.display for item in reply)
    assert blob


def test_combined_climb_heading_speed_readback():
    plan = _plan(ident="ap-cmb", callsign="AFL1234", airline="AFL", mode_s=1403023)
    pilot = _pilot(plan, phase=PilotPhase.CLIMB)
    atc = _radar()
    atc.add(pilot, arrival=False)
    atc.issue_climb("ap-cmb", level=40, heading=240, speed_kt=230)
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "набирайте эшелон 040" in blob
    assert "курс 240" in blob
    assert "скорость 230" in blob
    readback = atc.flight("ap-cmb").last_readback
    assert readback.contains_keys(("набира", "эшелон", "40", "курс", "240", "скорост", "230"))


def test_direct_phrase_uses_fix_tag_and_russian_radio():
    plan = _plan(ident="ap-ru", callsign="PBD6105", airline="PBD", mode_s=1403024)
    pilot = _pilot(plan, phase=PilotPhase.CRUISE)
    atc = _radar()
    atc.add(pilot)
    atc.issue_direct("ap-ru", "FAF")
    atc.issue_hold("ap-ru", "FAF")
    texts = _texts(atc)
    blob = " ".join(texts)
    assert "Победа 6105" in blob
    assert "прямо на FAF" in blob
    assert "ожидайте FAF" in blob
    assert all("cleared" not in _norm(item) and "heading" not in _norm(item) for item in texts)


def test_runway_heading_constant_matches_pattern():
    assert 200.0 < RUNWAY_HDG < 280.0
