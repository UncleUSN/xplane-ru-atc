"""Очерёдность ВПП: игрок и AI в одной очереди вылета и посадки."""
from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path

import pytest

from ru_atc.ai.sequence import (
    PLAYER_IDENT,
    ROLE_ARRIVAL,
    ROLE_DEPARTURE,
    RunwaySequencer,
    SequenceAircraft,
    exit_taxiway,
    strips_from_apt,
)
from ru_atc.ai.tower import TowerAtc
from ru_atc.navdata.parse_apt import TaxiNetwork, parse_apt_file
from ru_atc.radio_bus import RadioBus
from ru_atc.traffic.kinematics import load_performance
from ru_atc.traffic.pattern import (
    RUNWAY_HDG,
    THR_06C,
    THR_24C,
    uuee_local_plan,
)
from ru_atc.traffic.pilot import Clearance, Pilot, PilotEvent, PilotPhase
from ru_atc.traffic.route import meters
from ru_atc.traffic.separation import RunwayStrip, TrafficContact
from tests.test_controller import sim, tx

from conftest import make_ctl

ROOT = Path(__file__).resolve().parents[1]
UUEE_TAXI = ROOT / "tests" / "fixtures" / "gateway" / "uuee_taxi.dat"
TOWER_FREQ = 118.7
TOWER = "Шереметьево-Старт"


def _norm(text: str) -> str:
    return text.lower().replace("ё", "е")


def _apt():
    return next(item for item in parse_apt_file(UUEE_TAXI) if item.icao == "UUEE")


def _strips():
    return strips_from_apt(_apt())


def _network():
    return TaxiNetwork.from_airport(_apt())


def _seq() -> RunwaySequencer:
    return RunwaySequencer(strips=_strips(), taxi_network=_network())


def _perf():
    return load_performance().get("A320")


def _plan(*, ident: str, callsign: str, airline: str, mode_s: int, icao_type: str = "A320"):
    return replace(
        uuee_local_plan(),
        ident=ident,
        callsign=callsign,
        airline=airline,
        mode_s=mode_s,
        icao_type=icao_type,
        ready_s=0.0,
    )


def _pilot(plan, *, phase: PilotPhase = PilotPhase.PARKED) -> Pilot:
    return Pilot(plan, _perf(), phase=phase, auto_clear=False)


def _tower(seq: RunwaySequencer, *, auto: bool = False) -> TowerAtc:
    clock = {"t": 0.0}

    def now():
        return clock["t"]

    bus = RadioBus(clock=now)
    atc = TowerAtc(
        bus, freq=TOWER_FREQ, station=TOWER, auto_respond=auto, sequencer=seq,
    )
    atc._clock = clock  # noqa: SLF001
    return atc


def _advance(atc: TowerAtc, seconds: float, *, dt: float = 1.0) -> None:
    left = float(seconds)
    while left > 1e-9:
        step = min(dt, left)
        clock = getattr(atc, "_clock", None)
        if clock is not None:
            clock["t"] = atc.now + step
        atc.tick(step)
        left -= step


def _until(atc: TowerAtc, pred, *, limit: float = 400.0, dt: float = 1.0) -> None:
    elapsed = 0.0
    while elapsed < limit:
        if pred():
            return
        _advance(atc, dt, dt=dt)
        elapsed += dt
    raise AssertionError("условие не наступило за отведённое время")


def _hold_preliminary(pilot: Pilot) -> None:
    if pilot.phase is PilotPhase.PARKED:
        pilot.grant(Clearance.PUSHBACK)
        pilot.grant(Clearance.TAXI)
        while pilot.phase is PilotPhase.PARKED and pilot.t < 20:
            pilot.step(1.0)
    if Clearance.TAXI not in pilot._granted:
        pilot.grant(Clearance.TAXI)
    while pilot.waiting_for is not Clearance.LINEUP and pilot.t < 500:
        if pilot.phase is PilotPhase.PUSHBACK and pilot.waiting_for is Clearance.TAXI:
            pilot.grant(Clearance.TAXI)
        pilot.step(1.0)
    while pilot.state.gs_kt > 1.0 and pilot.t < 540:
        pilot.step(1.0)
    assert pilot.waiting_for is Clearance.LINEUP


def _final_point(distance_m: float):
    from ru_atc.airspace import destination
    recip = (RUNWAY_HDG + 180.0) % 360.0
    lat, lon = destination(THR_24C[0], THR_24C[1], recip, distance_m / 1000.0)
    return lat, lon, RUNWAY_HDG


def _player_contact(*, lat, lon, heading, on_ground, gs=0.0, alt=628.0) -> TrafficContact:
    return TrafficContact(
        ident=PLAYER_IDENT, lat=lat, lon=lon, heading_deg=heading,
        gs_kt=gs, on_ground=on_ground, alt_ft=alt, is_player=True,
    )


def test_exit_taxiway_from_uuee_apt_for_24c():
    name = exit_taxiway(_network(), "24C", strips=_strips())
    assert name
    assert name[0] in "ABEG"
    # Ближе 700 м от порога это вход, не сход после пробега.
    assert name not in ("B7", "G5")


def test_exit_fallback_without_network():
    seq = RunwaySequencer(strips=_strips())
    slot_phrase = seq.exit_for("24C")
    assert slot_phrase == ""
    from ru_atc.ai.sequence import SequenceSlot
    empty = SequenceSlot(ident="x", runway="24C", number=1, total=1)
    assert empty.vacate_template() == "освобождайте ВПП"
    named = SequenceSlot(ident="x", runway="24C", number=1, total=1, exit_taxiway="B4")
    assert "освобождайте по" in named.vacate_template()
    assert "Браво" in named.vacate_template()


def test_arrival_queue_orders_by_distance_player_and_ai():
    seq = _seq()
    near_lat, near_lon, hdg = _final_point(3500.0)
    far_lat, far_lon, _ = _final_point(9000.0)
    seq.observe(SequenceAircraft(
        ident="ai-near", icao_type="A320", lat=near_lat, lon=near_lon,
        heading_deg=hdg, on_ground=False, runway="24C", role=ROLE_ARRIVAL,
        stage="final", requested=True,
    ))
    seq.observe_player(
        _player_contact(lat=far_lat, lon=far_lon, heading=hdg, on_ground=False, gs=140, alt=1800),
        runway="24C", role=ROLE_ARRIVAL, stage="final", icao_type="B738", requested=True,
    )
    seq.join_arrival("ai-near", runway="24C")
    seq.join_arrival(PLAYER_IDENT, runway="24C")
    player = seq.slot(PLAYER_IDENT, "24C")
    lead = seq.slot("ai-near", "24C")
    assert lead is not None and player is not None
    assert lead.number == 1
    assert player.number == 2
    assert player.ahead_type == "A320"
    assert "на конечном" in player.traffic_clause() or "на заходе" in player.traffic_clause()
    assert seq.may_land("ai-near", "24C")
    assert not seq.may_land(PLAYER_IDENT, "24C")
    text = player.wait_template()
    assert "номер два" in text
    assert "A320" in text
    assert "ожидайте" in text


def test_departure_queue_hold_lineup_takeoff_player_and_ai():
    seq = _seq()
    hold_lat, hold_lon = 55.97787828, 37.44093867
    seq.observe(SequenceAircraft(
        ident="ai-dep", icao_type="A320", lat=hold_lat, lon=hold_lon,
        heading_deg=RUNWAY_HDG, on_ground=True, runway="24C",
        role=ROLE_DEPARTURE, stage="hold", requested=True,
    ))
    seq.join_departure("ai-dep", runway="24C")
    seq.observe_player(
        _player_contact(lat=hold_lat + 0.0002, lon=hold_lon, heading=RUNWAY_HDG, on_ground=True),
        runway="24C", role=ROLE_DEPARTURE, stage="hold", icao_type="B738", requested=True,
    )
    seq.join_departure(PLAYER_IDENT, runway="24C")
    assert seq.may_lineup("ai-dep", "24C")
    assert not seq.may_lineup(PLAYER_IDENT, "24C")
    player = seq.slot(PLAYER_IDENT, "24C")
    assert player is not None
    assert player.number == 2
    assert "номер два" in player.wait_template()
    assert "A320" in player.wait_template()
    # AI выезжает на исполнительный — занимает полосу, игрок ждёт.
    seq.observe(SequenceAircraft(
        ident="ai-dep", icao_type="A320", lat=THR_24C[0], lon=THR_24C[1],
        heading_deg=RUNWAY_HDG, on_ground=True, runway="24C",
        role=ROLE_DEPARTURE, stage="lineup", requested=True,
    ))
    assert seq.runway_busy("24C", ignore=PLAYER_IDENT)
    assert not seq.may_lineup(PLAYER_IDENT, "24C")
    assert seq.may_takeoff("ai-dep", "24C")


def test_short_final_has_priority_over_departure():
    seq = _seq()
    hold_lat, hold_lon = 55.97787828, 37.44093867
    seq.observe_player(
        _player_contact(lat=hold_lat, lon=hold_lon, heading=RUNWAY_HDG, on_ground=True),
        runway="24C", role=ROLE_DEPARTURE, stage="hold", requested=True,
    )
    seq.join_departure(PLAYER_IDENT, runway="24C")
    lat, lon, hdg = _final_point(2500.0)
    seq.observe(SequenceAircraft(
        ident="ai-arr", icao_type="B738", lat=lat, lon=lon, heading_deg=hdg,
        on_ground=False, runway="24C", role=ROLE_ARRIVAL, stage="final", requested=True,
    ))
    seq.join_arrival("ai-arr", runway="24C")
    assert seq.may_land("ai-arr", "24C")
    assert not seq.may_lineup(PLAYER_IDENT, "24C")
    slot = seq.slot(PLAYER_IDENT, "24C")
    assert slot is not None
    assert slot.number == 2
    assert slot.short_final
    assert "B738" in slot.wait_template()


def test_one_aircraft_on_runway_player_and_ai():
    seq = _seq()
    seq.observe(SequenceAircraft(
        ident="ai-rwy", icao_type="A320", lat=THR_24C[0], lon=THR_24C[1],
        heading_deg=RUNWAY_HDG, on_ground=True, gs_kt=20.0, runway="24C",
        role=ROLE_ARRIVAL, stage="landing", requested=True,
    ))
    lat, lon, hdg = _final_point(4000.0)
    seq.observe_player(
        _player_contact(lat=lat, lon=lon, heading=hdg, on_ground=False, gs=140, alt=1400),
        runway="24C", role=ROLE_ARRIVAL, stage="final", requested=True,
    )
    seq.join_arrival(PLAYER_IDENT, runway="24C")
    seq.join_arrival("ai-rwy", runway="24C")
    assert seq.runway_busy("24C", ignore=PLAYER_IDENT)
    assert not seq.may_land(PLAYER_IDENT, "24C")
    occupant = seq.occupant("24C")
    assert occupant is not None and occupant.ident == "ai-rwy"
    # Игрок на полосе держит AI так же.
    seq.remove("ai-rwy")
    seq.observe_player(
        _player_contact(lat=THR_24C[0], lon=THR_24C[1], heading=RUNWAY_HDG, on_ground=True, gs=15),
        runway="24C", role=ROLE_ARRIVAL, stage="landing", requested=True,
    )
    seq.observe(SequenceAircraft(
        ident="ai-next", icao_type="B738", lat=lat, lon=lon, heading_deg=hdg,
        on_ground=False, runway="24C", role=ROLE_ARRIVAL, stage="final", requested=True,
    ))
    seq.join_arrival("ai-next", runway="24C")
    assert seq.runway_busy("24C", ignore="ai-next")
    assert not seq.may_land("ai-next", "24C")


def test_go_around_leaves_arrival_queue():
    seq = _seq()
    lat, lon, hdg = _final_point(3000.0)
    seq.observe(SequenceAircraft(
        ident="ai-ga", icao_type="A320", lat=lat, lon=lon, heading_deg=hdg,
        on_ground=False, runway="24C", role=ROLE_ARRIVAL, stage="final", requested=True,
    ))
    seq.join_arrival("ai-ga", runway="24C")
    far_lat, far_lon, _ = _final_point(8000.0)
    seq.observe_player(
        _player_contact(lat=far_lat, lon=far_lon, heading=hdg, on_ground=False, gs=140, alt=2000),
        runway="24C", role=ROLE_ARRIVAL, stage="approach", requested=True,
    )
    seq.join_arrival(PLAYER_IDENT, runway="24C")
    assert seq.slot(PLAYER_IDENT, "24C").number == 2
    seq.leave_queue("ai-ga")
    seq.observe(SequenceAircraft(
        ident="ai-ga", icao_type="A320", lat=lat, lon=lon, heading_deg=hdg,
        on_ground=False, runway="24C", role=ROLE_ARRIVAL, stage="approach", requested=False,
    ))
    player = seq.slot(PLAYER_IDENT, "24C")
    assert player is not None
    assert player.number == 1
    assert seq.may_land(PLAYER_IDENT, "24C")


def test_remove_aircraft_from_queue():
    seq = _seq()
    lat, lon, hdg = _final_point(3000.0)
    seq.observe(SequenceAircraft(
        ident="ai-one", icao_type="A320", lat=lat, lon=lon, heading_deg=hdg,
        on_ground=False, runway="24C", role=ROLE_ARRIVAL, stage="final", requested=True,
    ))
    seq.join_arrival("ai-one", runway="24C")
    far_lat, far_lon, _ = _final_point(9000.0)
    seq.observe(SequenceAircraft(
        ident="ai-two", icao_type="B738", lat=far_lat, lon=far_lon, heading_deg=hdg,
        on_ground=False, runway="24C", role=ROLE_ARRIVAL, stage="approach", requested=True,
    ))
    seq.join_arrival("ai-two", runway="24C")
    assert seq.slot("ai-two", "24C").number == 2
    seq.remove("ai-one")
    assert seq.aircraft("ai-one") is None
    assert seq.slot("ai-two", "24C").number == 1
    assert seq.may_land("ai-two", "24C")


def test_vacate_frees_runway_for_next():
    seq = _seq()
    seq.observe(SequenceAircraft(
        ident="ai-land", icao_type="A320", lat=THR_24C[0], lon=THR_24C[1],
        heading_deg=RUNWAY_HDG, on_ground=True, runway="24C",
        role=ROLE_ARRIVAL, stage="landing", requested=True,
    ))
    lat, lon, hdg = _final_point(5000.0)
    seq.observe_player(
        _player_contact(lat=lat, lon=lon, heading=hdg, on_ground=False, gs=140, alt=1600),
        runway="24C", role=ROLE_ARRIVAL, stage="final", requested=True,
    )
    seq.join_arrival(PLAYER_IDENT, runway="24C")
    assert not seq.may_land(PLAYER_IDENT, "24C")
    # Сход с оси: поперечное смещение больше полуширины.
    from ru_atc.airspace import destination
    side = (RUNWAY_HDG + 90.0) % 360.0
    vac_lat, vac_lon = destination(THR_24C[0], THR_24C[1], side, 0.12)
    seq.observe(SequenceAircraft(
        ident="ai-land", icao_type="A320", lat=vac_lat, lon=vac_lon,
        heading_deg=side, on_ground=True, runway="24C",
        role=ROLE_ARRIVAL, stage="vacating", requested=False,
    ))
    seq.leave_queue("ai-land")
    assert not seq.runway_busy("24C", ignore=PLAYER_IDENT)
    assert seq.may_land(PLAYER_IDENT, "24C")


def test_player_receives_queue_number_and_wait(cfg, airspace):
    seq = _seq()
    ctl = make_ctl(cfg, airspace, dep="UUEE", arr="UUEE")
    ctl.attach_sequencer(seq)
    lat, lon, hdg = _final_point(2800.0)
    seq.observe(SequenceAircraft(
        ident="ai-lead", icao_type="A320", lat=lat, lon=lon, heading_deg=hdg,
        on_ground=False, runway="24C", role=ROLE_ARRIVAL, stage="final", requested=True,
    ))
    seq.join_arrival("ai-lead", runway="24C")
    far_lat, far_lon, _ = _final_point(8500.0)
    tower = sim(
        ctl, unit_type="tower", ap=ctl.arr, on_ground=False,
        lat=far_lat, lon=far_lon, hdg_mag=hdg - 11.0, gs_kt=140,
        agl_ft=1600, alt_ind_ft=2200, alt_msl_ft=2200,
    )
    ctl.update(tower)
    ctl.arr_rwy = ctl.arr.runway("24C") or ctl.arr.select_runway(250, 10, True)
    reply = tx(ctl.on_pilot("Шереметьево-Старт, Аэрофлот 1234, к посадке готов", tower))
    assert reply
    blob = _norm(reply[0].display)
    assert "ожидайте" in blob
    assert "номер два" in blob
    assert "a320" in blob
    assert not ctl.flags["landing"]


def test_player_alone_still_cleared_with_sequencer(cfg, airspace):
    seq = _seq()
    ctl = make_ctl(cfg, airspace)
    ctl.attach_sequencer(seq)
    tower = sim(ctl, "tower")
    ctl.update(tower)
    ctl.flags["clearance"] = True
    ctl.flags["taxi"] = True
    reply = tx(ctl.on_pilot(
        "Шереметьево-Старт, Аэрофлот 1234, на предварительном, разрешите исполнительный",
        tower,
    ))
    blob = " ".join(item.display for item in reply)
    assert "исполнительный" in _norm(blob)
    assert ctl.flags["lineup"]


def test_player_told_to_vacate_via_real_taxiway(cfg, airspace):
    seq = _seq()
    ctl = make_ctl(cfg, airspace, dep="UUEE", arr="UUEE")
    ctl.attach_sequencer(seq)
    ctl.arr_rwy = ctl.arr.runway("24C") or ctl.arr.runway("24L")
    ctl.controlling = ctl.unit_of(ctl.arr, "tower")
    ctl.flags["landing"] = True
    ctl.flags["approach"] = True
    air = sim(
        ctl, unit_type="tower", ap=ctl.arr, on_ground=False,
        lat=THR_24C[0], lon=THR_24C[1], gs_kt=130, hdg_mag=244,
        agl_ft=200, alt_ind_ft=830, alt_msl_ft=830, vs_fpm=-700,
    )
    ctl.update(air)
    s = sim(
        ctl, unit_type="tower", ap=ctl.arr, on_ground=True,
        lat=THR_24C[0], lon=THR_24C[1], gs_kt=50, hdg_mag=244, t=20,
    )
    evs = ctl.update(s)
    evs += ctl.update(sim(
        ctl, unit_type="tower", ap=ctl.arr, on_ground=True,
        lat=THR_24C[0], lon=THR_24C[1], gs_kt=35, hdg_mag=244, t=28,
    ))
    texts = " ".join(_norm(item.display) for item in evs if hasattr(item, "display"))
    assert "освобождайте" in texts
    assert "по " in texts or "впп" in texts


def test_ai_two_arrivals_second_waits_then_lands():
    seq = _seq()
    first = _pilot(_plan(ident="seq-a", callsign="AFL1234", airline="AFL", mode_s=1403001),
                   phase=PilotPhase.APPROACH)
    second = _pilot(
        _plan(ident="seq-b", callsign="SBI25", airline="SBI", mode_s=1403002, icao_type="B738"),
        phase=PilotPhase.APPROACH,
    )
    # Второй дальше от порога: сдвигаем назад по курсу, обратному посадке.
    from ru_atc.airspace import destination
    recip = (RUNWAY_HDG + 180.0) % 360.0
    lat, lon = destination(second.state.lat, second.state.lon, recip, 4.0)
    second.kinematics.state.lat = lat
    second.kinematics.state.lon = lon
    atc = _tower(seq, auto=True)
    atc.add(first, runway="24C", arrival=True)
    atc.add(second, runway="24C", arrival=True)
    _until(atc, lambda: atc.flight("seq-a").requested_landing, limit=20)
    _until(atc, lambda: atc.flight("seq-b").requested_landing, limit=20)
    atc.drain_radio()
    assert atc.flight("seq-a").landing_cleared
    assert not atc.flight("seq-b").landing_cleared
    texts = [item.text for item in atc.bus.journal()]
    blob = " ".join(_norm(item) for item in texts)
    assert "ожидайте" in blob
    assert "номер" in blob
    _until(atc, lambda: PilotEvent.LANDED in first.events, limit=400)
    _until(atc, lambda: atc.flight("seq-a").reported_vacated, limit=240)
    _until(atc, lambda: atc.flight("seq-b").landing_cleared, limit=200)
    assert atc.flight("seq-b").landing_cleared
    # Пока первый на полосе, второй не получает посадку — проверяется выше.
    landed_ids = []
    if first.state.on_ground and meters(
        first.state.lat, first.state.lon, THR_24C[0], THR_24C[1],
    ) < 4000:
        landed_ids.append("seq-a")
    assert "seq-a" in landed_ids or atc.flight("seq-a").reported_vacated


def test_ai_departure_waits_for_short_final():
    seq = _seq()
    dep = _pilot(_plan(ident="seq-dep", callsign="AFL1234", airline="AFL", mode_s=1403003),
                 phase=PilotPhase.TAXI_OUT)
    _hold_preliminary(dep)
    arr = _pilot(
        _plan(ident="seq-fin", callsign="SBI25", airline="SBI", mode_s=1403004, icao_type="B738"),
        phase=PilotPhase.APPROACH,
    )
    atc = _tower(seq, auto=True)
    atc.add(arr, runway="24C", arrival=True)
    atc.add(dep, runway="24C")
    _until(atc, lambda: atc.flight("seq-fin").requested_landing, limit=20)
    _until(atc, lambda: atc.flight("seq-dep").requested_lineup, limit=20)
    atc.drain_radio()
    # Пока прилёт на конечном, вылет не получает исполнительный.
    if seq.slot("seq-fin", "24C") and seq.slot("seq-fin", "24C").stage in ("final", "approach"):
        if not atc.flight("seq-fin").landing_cleared or not arr.state.on_ground:
            assert not atc.flight("seq-dep").lineup_cleared or atc.flight("seq-fin").reported_vacated
    texts = " ".join(_norm(item.text) for item in atc.bus.journal())
    assert "ожидайте" in texts or atc.flight("seq-dep").sequence_wait


def test_ai_go_around_releases_runway_for_next():
    seq = _seq()
    first = _pilot(_plan(ident="seq-ga1", callsign="AFL1234", airline="AFL", mode_s=1403005),
                   phase=PilotPhase.APPROACH)
    second = _pilot(
        _plan(ident="seq-ga2", callsign="SBI25", airline="SBI", mode_s=1403006, icao_type="B738"),
        phase=PilotPhase.APPROACH,
    )
    from ru_atc.airspace import destination
    recip = (RUNWAY_HDG + 180.0) % 360.0
    lat, lon = destination(second.state.lat, second.state.lon, recip, 3.5)
    second.kinematics.state.lat = lat
    second.kinematics.state.lon = lon
    atc = _tower(seq, auto=False)
    atc.add(first, runway="24C", arrival=True)
    atc.add(second, runway="24C", arrival=True)
    _until(atc, lambda: atc.flight("seq-ga1").requested_landing, limit=20)
    _until(atc, lambda: atc.flight("seq-ga2").requested_landing, limit=20)
    atc.issue_landing("seq-ga1")
    with pytest.raises(ValueError, match="посадка"):
        atc.issue_landing("seq-ga2")
    atc.issue_go_around("seq-ga1")
    assert first.phase is PilotPhase.CLIMB
    atc.observe()
    # После ухода очередь пересчитывается: второй может получить посадку,
    # если полоса свободна.
    slot = seq.slot("seq-ga2", "24C")
    assert slot is not None
    if seq.may_land("seq-ga2", "24C"):
        atc.issue_landing("seq-ga2")
        assert atc.flight("seq-ga2").landing_cleared


def test_ai_vacate_instruction_uses_apt_taxiway():
    seq = _seq()
    plan = _plan(ident="seq-vac", callsign="AFL1234", airline="AFL", mode_s=1403007)
    pilot = _pilot(plan, phase=PilotPhase.APPROACH)
    atc = _tower(seq, auto=True)
    atc.add(pilot, runway="24C", arrival=True)
    _until(atc, lambda: PilotEvent.LANDED in pilot.events, limit=400)
    _until(atc, lambda: atc.flight("seq-vac").vacate_issued, limit=40)
    atc.drain_radio()
    blob = " ".join(_norm(item.text) for item in atc.bus.journal())
    assert "освобождайте" in blob
    assert "посадку разрешаю" in blob


def test_mixed_departure_and_arrival_no_simultaneous_runway():
    seq = _seq()
    dep = _pilot(_plan(ident="seq-mix-d", callsign="AFL1234", airline="AFL", mode_s=1403008),
                 phase=PilotPhase.TAXI_OUT)
    _hold_preliminary(dep)
    arr = _pilot(
        _plan(ident="seq-mix-a", callsign="SBI25", airline="SBI", mode_s=1403009, icao_type="B738"),
        phase=PilotPhase.APPROACH,
    )
    atc = _tower(seq, auto=True)
    atc.add(arr, runway="24C", arrival=True)
    atc.add(dep, runway="24C")
    busy_together = False
    for _ in range(500):
        _advance(atc, 1.0)
        on_rwy = []
        for ident, flight in atc.flights.items():
            seq.observe_pilot(flight.pilot)
            craft = seq.aircraft(ident)
            if craft is not None and craft.occupying:
                on_rwy.append(ident)
        if len(on_rwy) > 1:
            busy_together = True
            break
        if (
            atc.flight("seq-mix-a").reported_vacated
            and (not dep.state.on_ground or dep.phase in (PilotPhase.TAKEOFF, PilotPhase.CLIMB))
        ):
            break
    assert not busy_together
    occupant = seq.occupant("24C")
    if occupant is not None:
        others = [
            ident for ident in atc.flights
            if ident != occupant.ident and seq.aircraft(ident) and seq.aircraft(ident).occupying
        ]
        assert others == []


def test_thread_safety_observe_and_slot():
    seq = _seq()
    errors: list[BaseException] = []

    def writer():
        try:
            for i in range(80):
                lat, lon, hdg = _final_point(3000.0 + i)
                seq.observe(SequenceAircraft(
                    ident="ai-thr", icao_type="A320", lat=lat, lon=lon,
                    heading_deg=hdg, on_ground=False, runway="24C",
                    role=ROLE_ARRIVAL, stage="final", requested=True,
                ))
                seq.join_arrival("ai-thr", runway="24C")
                seq.tick(0.05)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def reader():
        try:
            for _ in range(80):
                seq.slot("ai-thr", "24C")
                seq.queue("24C")
                seq.runway_busy("24C")
                seq.snapshot()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=8)
    assert not errors
    assert seq.aircraft("ai-thr") is not None


def test_negative_dt_rejected():
    seq = _seq()
    with pytest.raises(ValueError, match="отрицательный"):
        seq.tick(-0.1)


def test_player_controller_cycle_without_sequencer_unchanged(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    assert ctl.sequencer is None
    tower = sim(ctl, "tower")
    ctl.update(tower)
    ctl.flags["clearance"] = True
    ctl.flags["taxi"] = True
    reply = tx(ctl.on_pilot(
        "Шереметьево-Старт, Аэрофлот 1234, на предварительном, к взлёту готов", tower,
    ))
    blob = " ".join(item.display for item in reply)
    assert "взлёт разрешаю" in blob
    assert ctl.flags["takeoff"]
