"""Диспетчер → AI на земле: буксировка, руление, hold short, пересечение, уступка."""
from __future__ import annotations

from dataclasses import replace

import pytest

from ru_atc.ai.ground import GroundAtc
from ru_atc.airspace import destination
from ru_atc.navdata.parse_apt import parse_apt_text
from ru_atc.navdata.taxi_route import TaxiRouter
from ru_atc.radio_bus import ROLE_AI, ROLE_ATC, RadioBus
from ru_atc.traffic.kinematics import load_performance
from ru_atc.traffic.manager import TrafficManager
from ru_atc.traffic.pattern import uuee_local_plan
from ru_atc.traffic.pilot import (
    Clearance,
    Pilot,
    PilotEvent,
    PilotPhase,
    Runway,
    Stand,
    with_taxi_routes,
)
from ru_atc.traffic.route import GroundRoute, RoutePoint, meters
from tests.test_controller import sim, tx
from tests.test_taxi_route import AIRPORTS

from conftest import make_ctl

GROUND_FREQ = 121.8
STATION = "Шереметьево-Руление"


def _airports():
    return {item.icao: item for item in parse_apt_text(AIRPORTS)}


def _perf():
    return load_performance().get("A320")


def _stand(airport, name: str) -> Stand:
    found = next(item for item in airport.stands if item.name == name)
    return Stand(found.lat, found.lon, found.heading, found.name)


def _runway(airport, ident: str) -> Runway:
    found = next(item for item in airport.runways if item.ident == ident)
    return Runway(found.ident, found.lat, found.lon, found.heading_true, airport.elev_ft)


def _plan(airport, route, *, ident: str, callsign: str, airline: str, stand: str, runway: str, mode_s: int):
    base = uuee_local_plan()
    gate = _stand(airport, stand)
    rwy = _runway(airport, runway)
    hold = route.hold_shorts[-1]
    line_lat, line_lon = destination(hold.lat, hold.lon, rwy.heading_deg, 0.35)
    plan = replace(
        base,
        ident=ident,
        callsign=callsign,
        airline=airline,
        mode_s=mode_s,
        elevation_ft=airport.elev_ft,
        stand=gate,
        arrival_stand=gate,
        departure_runway=rwy,
        arrival_runway=rwy,
        lineup=RoutePoint(line_lat, line_lon, "lineup"),
        departure_airport=airport.icao,
        arrival_airport=airport.icao,
        ready_s=1.0,
    )
    return with_taxi_routes(plan, departure=route)


def _pilot(plan) -> Pilot:
    return Pilot(plan, _perf(), auto_clear=False)


def _atc(*, auto: bool = False) -> GroundAtc:
    clock = {"t": 0.0}

    def now():
        return clock["t"]

    bus = RadioBus(clock=now)
    atc = GroundAtc(bus, freq=GROUND_FREQ, station=STATION, qnh=1013, auto_respond=auto)
    atc._clock = clock  # noqa: SLF001 — тестовые часы шины
    return atc


def _advance(atc: GroundAtc, seconds: float, *, dt: float = 1.0) -> None:
    left = float(seconds)
    while left > 1e-9:
        step = min(dt, left)
        clock = getattr(atc, "_clock", None)
        if clock is not None:
            clock["t"] = atc.now + step
        atc.tick(step)
        left -= step


def _until(atc: GroundAtc, pred, *, limit: float = 400.0, dt: float = 1.0) -> None:
    elapsed = 0.0
    while elapsed < limit:
        if pred():
            return
        _advance(atc, dt, dt=dt)
        elapsed += dt
    raise AssertionError("условие не наступило за отведённое время")


def _texts(atc: GroundAtc) -> list[str]:
    atc.drain_radio()
    return [item.text for item in atc.bus.journal()]


def _norm(text: str) -> str:
    return text.lower().replace("ё", "е")


def _uuee_route():
    airport = _airports()["UUEE"]
    route = TaxiRouter.from_airport(airport).to_runway("1", "24C")
    assert route is not None
    return airport, route


def _ulli_route():
    airport = _airports()["ULLI"]
    route = TaxiRouter.from_airport(airport).to_runway("1", "28R")
    assert route is not None
    return airport, route


def test_ai_does_not_push_or_taxi_without_clearance():
    airport, route = _uuee_route()
    plan = _plan(
        airport, route, ident="ai-wait", callsign="AFL1234", airline="AFL",
        stand="1", runway="24C", mode_s=1401001,
    )
    pilot = _pilot(plan)
    atc = _atc(auto=False)
    atc.add(pilot, route=route, stand="1", runway="24C")
    origin = (pilot.state.lat, pilot.state.lon)
    _advance(atc, 25)
    assert pilot.phase is PilotPhase.PARKED
    assert pilot.state.gs_kt == 0
    assert meters(origin[0], origin[1], pilot.state.lat, pilot.state.lon) < 1.0
    assert PilotEvent.READY_FOR_PUSHBACK in pilot.events
    flight = atc.flight("ai-wait")
    assert flight.pending_request == "push_start"
    texts = _texts(atc)
    assert any("разрешите буксировку и запуск" in _norm(item) for item in texts)
    assert not any("разрешаю" in _norm(item) for item in texts)
    atc.issue_standby("ai-wait")
    _advance(atc, 8)
    assert pilot.phase is PilotPhase.PARKED
    assert pilot.state.gs_kt < 0.2
    texts = _texts(atc)
    assert any("ожидайте" in _norm(item) for item in texts)


def test_startup_alone_does_not_start_pushback():
    airport, route = _uuee_route()
    plan = _plan(
        airport, route, ident="ai-start", callsign="SBI25", airline="SBI",
        stand="1", runway="24C", mode_s=1401002,
    )
    pilot = _pilot(plan)
    atc = _atc(auto=False)
    atc.add(pilot, route=route, stand="1", runway="24C")
    _until(atc, lambda: atc.flight("ai-start").pending_request == "push_start")
    atc.issue_startup("ai-start")
    _advance(atc, 12)
    assert atc.flight("ai-start").startup_cleared
    assert not atc.flight("ai-start").pushback_cleared
    assert pilot.phase is PilotPhase.PARKED
    assert Clearance.PUSHBACK not in pilot._granted
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "запуск разрешаю" in blob
    assert "запуск разрешили" in blob


def test_pushback_then_taxi_request_and_route_from_router():
    airport, route = _uuee_route()
    plan = _plan(
        airport, route, ident="ai-taxi", callsign="AFL1234", airline="AFL",
        stand="1", runway="24C", mode_s=1401003,
    )
    pilot = _pilot(plan)
    atc = _atc(auto=False)
    atc.add(pilot, route=route, stand="1", runway="24C")
    _until(atc, lambda: atc.flight("ai-taxi").pending_request == "push_start")
    atc.issue_push_start("ai-taxi")
    _until(atc, lambda: pilot.phase is PilotPhase.PUSHBACK, limit=20)
    _until(atc, lambda: pilot.waiting_for is Clearance.TAXI, limit=80)
    assert PilotEvent.PUSHBACK_COMPLETE in pilot.events
    _advance(atc, 6)
    assert pilot.phase is PilotPhase.PUSHBACK
    assert atc.flight("ai-taxi").pending_request == "taxi"
    atc.issue_taxi("ai-taxi")
    _until(atc, lambda: pilot.phase is PilotPhase.TAXI_OUT, limit=20)
    assert route.taxiways == ("A", "B")
    texts = _texts(atc)
    blob = " ".join(texts)
    assert "Аэрофлот 1234" in blob
    assert "по Альфа, Браво" in blob or "по Альфа" in blob
    assert "рулите к предварительному старту" in _norm(blob)
    assert "рулю к предварительному старту" in _norm(blob)
    roles = [item.role for item in atc.bus.journal()]
    assert ROLE_AI in roles and ROLE_ATC in roles


def test_hold_short_crossing_then_cross_then_preliminary():
    airport, route = _ulli_route()
    crossing = [item for item in route.hold_shorts if item.role == "crossing"]
    assert len(crossing) == 1 and crossing[0].runway == "01L"
    dest = route.hold_shorts[-1]
    assert dest.role == "destination" and dest.runway == "28R"
    plan = _plan(
        airport, route, ident="ai-cross", callsign="PBD6105", airline="PBD",
        stand="1", runway="28R", mode_s=1401004,
    )
    pilot = _pilot(plan)
    atc = GroundAtc(
        RadioBus(clock=lambda: 0.0), freq=121.7, station="Пулково-Руление",
        qnh=1013, auto_respond=True,
    )
    # Свои часы: tick двигает now, шина без внешнего clock берёт monotonic.
    atc.bus = RadioBus(clock=lambda: atc.now)
    atc.add(pilot, route=route, stand="1", runway="28R")
    _until(
        atc,
        lambda: pilot.waiting_for is Clearance.HOLD and pilot._chase.holding,
        limit=500,
    )
    _until(atc, lambda: pilot.state.gs_kt < 1.5, limit=40)
    assert pilot.phase is PilotPhase.TAXI_OUT
    hold = crossing[0]
    assert meters(pilot.state.lat, pilot.state.lon, hold.lat, hold.lon) < 45
    assert meters(pilot.state.lat, pilot.state.lon, dest.lat, dest.lon) > 200
    frozen = (pilot.state.lat, pilot.state.lon)
    _advance(atc, 8)
    assert meters(frozen[0], frozen[1], pilot.state.lat, pilot.state.lon) < 8
    assert pilot.waiting_for is Clearance.HOLD
    # Без «пересекайте» на полосу не выезжает, даже если руление уже разрешено.
    atc.issue_cross("ai-cross", "01L")
    _until(
        atc,
        lambda: pilot.waiting_for is Clearance.LINEUP and pilot._chase.holding,
        limit=400,
    )
    _until(atc, lambda: pilot.state.gs_kt < 1.5, limit=40)
    assert pilot.phase is PilotPhase.TAXI_OUT
    assert meters(pilot.state.lat, pilot.state.lon, dest.lat, dest.lon) < 45
    frozen = (pilot.state.lat, pilot.state.lon)
    _advance(atc, 10)
    assert pilot.phase is PilotPhase.TAXI_OUT
    assert pilot.waiting_for is Clearance.LINEUP
    assert meters(frozen[0], frozen[1], pilot.state.lat, pilot.state.lon) < 8
    # Пересечение ВПП вылета на предварительном не выпускает на полосу (#37).
    atc.issue_cross("ai-cross", "28R")
    _advance(atc, 8)
    assert pilot.phase is PilotPhase.TAXI_OUT
    assert pilot.waiting_for is Clearance.LINEUP
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "по альфа" in blob
    assert "перед впп 01 левая ожидать" in blob or "стоп перед впп 01 левая" in blob
    assert "пересекайте впп 01 левая" in blob
    assert "пересекаю впп" in blob
    assert "ожидаю перед впп" in blob
    assert "браво" in blob
    assert "стоп перед впп 28 правая" in blob
    flight = atc.flight("ai-cross")
    assert flight.last_readback is not None
    assert flight.last_readback.contains_keys(("впп", "Победа 6105"))


def test_hold_short_without_cross_clearance_stays_put():
    airport, route = _ulli_route()
    plan = _plan(
        airport, route, ident="ai-hold", callsign="SBI25", airline="SBI",
        stand="1", runway="28R", mode_s=1401005,
    )
    pilot = _pilot(plan)
    atc = _atc(auto=True)
    atc.freq = 121.7
    atc.station = "Пулково-Руление"
    atc.add(pilot, route=route, stand="1", runway="28R")
    _until(atc, lambda: pilot._chase.holding, limit=500)
    _until(atc, lambda: pilot.state.gs_kt < 1.5, limit=40)
    hold = next(item for item in route.hold_shorts if item.role == "crossing")
    _advance(atc, 20)
    assert pilot.phase is PilotPhase.TAXI_OUT
    assert pilot.waiting_for is Clearance.HOLD
    assert meters(pilot.state.lat, pilot.state.lon, hold.lat, hold.lon) < 45
    dest = route.hold_shorts[-1]
    assert meters(pilot.state.lat, pilot.state.lon, dest.lat, dest.lon) > 200
    texts = _texts(atc)
    assert any("стоп перед впп" in _norm(item) for item in texts)
    assert any("ожидаю перед впп" in _norm(item) for item in texts)


def test_give_way_yields_until_named_traffic_clears():
    plan_a = uuee_local_plan()
    start = (plan_a.stand.lat, plan_a.stand.lon)
    heading = 90.0
    far_lat, far_lon = destination(start[0], start[1], heading, 0.55)
    mid_lat, mid_lon = destination(start[0], start[1], heading, 0.22)
    route = GroundRoute((
        RoutePoint(start[0], start[1], "start"),
        RoutePoint(mid_lat, mid_lon, "mid"),
        RoutePoint(far_lat, far_lon, "end"),
    ))
    lead_lat, lead_lon = destination(start[0], start[1], heading, 0.08)
    plan_b = replace(
        plan_a,
        ident="lead-b",
        callsign="SBI25",
        airline="SBI",
        mode_s=1401011,
        stand=Stand(lead_lat, lead_lon, heading, "B"),
        pushback=GroundRoute(()),
        taxi_out=GroundRoute((
            RoutePoint(lead_lat, lead_lon, "b0"),
            RoutePoint(far_lat, far_lon, "b1"),
        )),
        ready_s=0.0,
    )
    plan_a = replace(
        plan_a,
        ident="yield-a",
        callsign="AFL1234",
        airline="AFL",
        mode_s=1401010,
        stand=Stand(start[0], start[1], heading, "A"),
        pushback=GroundRoute(()),
        taxi_out=route,
        ready_s=0.0,
    )
    pilot_a = Pilot(plan_a, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=False)
    pilot_b = Pilot(plan_b, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=False)
    pilot_a.grant(Clearance.TAXI)
    pilot_b.grant(Clearance.TAXI)
    atc = _atc(auto=False)
    atc.add(pilot_a, runway="24C")
    atc.add(pilot_b, runway="24C")
    _advance(atc, 4)
    atc.issue_give_way("yield-a", "SBI25")
    assert pilot_a.give_way_hold
    _until(atc, lambda: pilot_a.state.gs_kt < 1.5, limit=40)
    held = (pilot_a.state.lat, pilot_a.state.lon)
    _advance(atc, 4)
    assert pilot_a.give_way_hold
    assert meters(held[0], held[1], pilot_a.state.lat, pilot_a.state.lon) < 8
    _until(
        atc,
        lambda: meters(
            pilot_a.state.lat, pilot_a.state.lon, pilot_b.state.lat, pilot_b.state.lon,
        ) > 170,
        limit=120,
    )
    _until(atc, lambda: not pilot_a.give_way_hold, limit=20)
    _advance(atc, 6)
    assert pilot_a.state.gs_kt > 2.0
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "уступите борту сибирь 25" in blob
    assert "уступаю борту сибирь 25" in blob


def test_give_way_does_not_break_ground_separation():
    base = uuee_local_plan()
    start = (base.stand.lat, base.stand.lon)
    heading = 90.0
    far_lat, far_lon = destination(start[0], start[1], heading, 0.70)
    lead_lat, lead_lon = destination(start[0], start[1], heading, 0.18)
    route_a = GroundRoute((
        RoutePoint(start[0], start[1], "a0"),
        RoutePoint(far_lat, far_lon, "a1"),
    ))
    route_b = GroundRoute((
        RoutePoint(lead_lat, lead_lon, "b0"),
        RoutePoint(far_lat, far_lon, "b1"),
    ))
    plan_a = replace(
        base, ident="sep-a", callsign="AFL1234", airline="AFL", mode_s=1401020,
        stand=Stand(start[0], start[1], heading, "A"),
        pushback=GroundRoute(()), taxi_out=route_a, ready_s=0.0,
    )
    plan_b = replace(
        base, ident="sep-b", callsign="PBD6105", airline="PBD", mode_s=1401021,
        stand=Stand(lead_lat, lead_lon, heading, "B"),
        pushback=GroundRoute(()), taxi_out=route_b, ready_s=0.0,
    )
    pilot_a = Pilot(plan_a, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=False)
    pilot_b = Pilot(plan_b, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=False)
    pilot_a.grant(Clearance.TAXI)
    pilot_b.grant(Clearance.TAXI)
    manager = TrafficManager()
    manager.add(pilot_a)
    manager.add(pilot_b)
    atc = _atc(auto=False)
    atc.add(pilot_a, runway="24C")
    atc.add(pilot_b, runway="24C")
    closest = 1e9
    issued = False
    for _ in range(90):
        manager.tick(1.0)
        clock = getattr(atc, "_clock", None)
        if clock is not None:
            clock["t"] = atc.now + 1.0
        atc.after_traffic(1.0)
        dist = meters(
            pilot_a.state.lat, pilot_a.state.lon, pilot_b.state.lat, pilot_b.state.lon,
        )
        closest = min(closest, dist)
        if not issued and pilot_a.state.gs_kt > 2 and pilot_b.state.gs_kt > 2:
            atc.issue_give_way("sep-a", "PBD6105")
            issued = True
        if issued and pilot_a.give_way_hold and pilot_a.state.gs_kt < 1.5:
            break
    assert issued
    assert closest > 25.0
    assert pilot_a.give_way_hold
    assert pilot_a.state.gs_kt < 2.0


def test_radio_exchange_order_on_ground_frequency():
    airport, route = _uuee_route()
    plan = _plan(
        airport, route, ident="ai-radio", callsign="AFL1234", airline="AFL",
        stand="1", runway="24C", mode_s=1401030,
    )
    pilot = _pilot(plan)
    atc = _atc(auto=False)
    atc.add(pilot, route=route, stand="1", runway="24C")
    _until(atc, lambda: atc.flight("ai-radio").pending_request == "push_start")
    atc.drain_radio()
    journal = atc.bus.journal()
    assert journal
    assert journal[0].role == ROLE_AI
    assert "Аэрофлот 1234" in journal[0].text
    assert journal[0].freq_khz == 121800
    atc.issue_push_start("ai-radio")
    atc.drain_radio()
    texts = [item.text for item in atc.bus.journal()]
    roles = [item.role for item in atc.bus.journal()]
    push_atc = next(i for i, text in enumerate(texts) if "буксировку и запуск разрешаю" in text)
    push_rb = next(i for i, text in enumerate(texts) if "буксировку и запуск разрешили" in text)
    assert roles[push_atc] == ROLE_ATC
    assert roles[push_rb] == ROLE_AI
    assert push_rb > push_atc
    assert "QNH 1013" in texts[push_atc]
    readback = atc.flight("ai-radio").last_readback
    assert readback is not None
    assert readback.contains_keys(("буксировк", "запуск", "Аэрофлот 1234"))


def test_hold_shorts_keep_runway_names_from_router():
    airport, route = _ulli_route()
    plan = _plan(
        airport, route, ident="ai-names", callsign="PBD6105", airline="PBD",
        stand="1", runway="28R", mode_s=1401040,
    )
    names = [point.name for point in plan.taxi_out.hold_shorts]
    assert "01L" in names
    assert "28R" in names
    assert "hold" not in names


def test_request_is_not_repeated_while_waiting():
    airport, route = _uuee_route()
    plan = _plan(
        airport, route, ident="ai-once", callsign="AFL1234", airline="AFL",
        stand="1", runway="24C", mode_s=1401041,
    )
    pilot = _pilot(plan)
    atc = _atc(auto=False)
    atc.add(pilot, route=route, stand="1", runway="24C")
    _advance(atc, 40)
    texts = _texts(atc)
    reqs = [item for item in texts if "разрешите буксировку и запуск" in _norm(item)]
    assert len(reqs) == 1
    atc.issue_standby("ai-once")
    _advance(atc, 20)
    texts = _texts(atc)
    reqs = [item for item in texts if "разрешите буксировку и запуск" in _norm(item)]
    assert len(reqs) == 1
    assert pilot.phase is PilotPhase.PARKED


def test_auto_respond_radio_order_is_request_then_clearance_then_readback():
    airport, route = _uuee_route()
    plan = _plan(
        airport, route, ident="ai-order", callsign="AFL1234", airline="AFL",
        stand="1", runway="24C", mode_s=1401042,
    )
    pilot = _pilot(plan)
    atc = _atc(auto=True)
    atc.add(pilot, route=route, stand="1", runway="24C")
    _until(atc, lambda: atc.flight("ai-order").pushback_cleared, limit=40)
    texts = _texts(atc)
    req = next(i for i, text in enumerate(texts) if "разрешите буксировку и запуск" in _norm(text))
    clear = next(i for i, text in enumerate(texts) if "буксировку и запуск разрешаю" in text)
    readback = next(i for i, text in enumerate(texts) if "буксировку и запуск разрешили" in text)
    assert req < clear < readback


def test_empty_route_does_not_crash_taxi_clearance():
    airport, route = _uuee_route()
    plan = _plan(
        airport, route, ident="ai-empty", callsign="AFL1234", airline="AFL",
        stand="1", runway="24C", mode_s=1401043,
    )
    pilot = _pilot(plan)
    atc = _atc(auto=False)
    class Empty:
        points = ()
        hold_shorts = ()
        taxiways = ()
        phrase = ""
    flight = atc.add(pilot, route=Empty(), stand="1", runway="24C")
    assert flight.route is None
    _until(atc, lambda: atc.flight("ai-empty").pending_request in {"push_start", "taxi"})
    ins = atc.issue_taxi("ai-empty", route=Empty())
    assert ins.kind == "taxi"
    assert atc.flight("ai-empty").taxi_cleared
    texts = _texts(atc)
    assert any("рулите к предварительному старту" in _norm(item) for item in texts)


def test_cross_wrong_runway_does_not_release_hold():
    airport, route = _ulli_route()
    plan = _plan(
        airport, route, ident="ai-wrong", callsign="SBI25", airline="SBI",
        stand="1", runway="28R", mode_s=1401044,
    )
    pilot = _pilot(plan)
    atc = _atc(auto=True)
    atc.freq = 121.7
    atc.station = "Пулково-Руление"
    atc.add(pilot, route=route, stand="1", runway="28R")
    _until(atc, lambda: pilot._chase.holding, limit=500)
    _until(atc, lambda: pilot.state.gs_kt < 1.5, limit=40)
    atc.issue_cross("ai-wrong", "24C")
    _advance(atc, 8)
    assert pilot._chase.holding
    assert pilot.waiting_for is Clearance.HOLD
    atc.issue_cross("ai-wrong", "19R")
    _until(atc, lambda: not pilot._chase.holding, limit=20)
    assert pilot.phase is PilotPhase.TAXI_OUT


def _give_way_pair():
    plan_a = uuee_local_plan()
    start = (plan_a.stand.lat, plan_a.stand.lon)
    heading = 90.0
    far_lat, far_lon = destination(start[0], start[1], heading, 0.55)
    mid_lat, mid_lon = destination(start[0], start[1], heading, 0.22)
    route = GroundRoute((
        RoutePoint(start[0], start[1], "start"),
        RoutePoint(mid_lat, mid_lon, "mid"),
        RoutePoint(far_lat, far_lon, "end"),
    ))
    lead_lat, lead_lon = destination(start[0], start[1], heading, 0.08)
    plan_b = replace(
        plan_a,
        ident="lead-b",
        callsign="SBI25",
        airline="SBI",
        mode_s=1401051,
        stand=Stand(lead_lat, lead_lon, heading, "B"),
        pushback=GroundRoute(()),
        taxi_out=GroundRoute((
            RoutePoint(lead_lat, lead_lon, "b0"),
            RoutePoint(far_lat, far_lon, "b1"),
        )),
        ready_s=0.0,
    )
    plan_a = replace(
        plan_a,
        ident="yield-a",
        callsign="AFL1234",
        airline="AFL",
        mode_s=1401050,
        stand=Stand(start[0], start[1], heading, "A"),
        pushback=GroundRoute(()),
        taxi_out=route,
        ready_s=0.0,
    )
    pilot_a = Pilot(plan_a, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=False)
    pilot_b = Pilot(plan_b, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=False)
    pilot_a.grant(Clearance.TAXI)
    pilot_b.grant(Clearance.TAXI)
    atc = _atc(auto=False)
    atc.add(pilot_a, runway="24C")
    atc.add(pilot_b, runway="24C")
    return atc, pilot_a, pilot_b


def test_give_way_releases_when_named_traffic_disappears():
    atc, pilot_a, pilot_b = _give_way_pair()
    _advance(atc, 4)
    atc.issue_give_way("yield-a", "Сибирь 25")
    _until(atc, lambda: pilot_a.state.gs_kt < 1.5, limit=40)
    assert pilot_a.give_way_hold
    atc.remove("lead-b")
    _until(atc, lambda: not pilot_a.give_way_hold, limit=10)
    _advance(atc, 6)
    assert pilot_a.state.gs_kt > 2.0
    assert pilot_b.plan.ident not in atc.flights


def test_give_way_unknown_or_self_does_not_deadlock():
    atc, pilot_a, _pilot_b = _give_way_pair()
    _advance(atc, 3)
    atc.issue_give_way("yield-a", "UNKNOWN99")
    _advance(atc, 6)
    assert not pilot_a.give_way_hold
    assert pilot_a.state.gs_kt > 2.0
    atc.issue_give_way("yield-a", "AFL1234")
    _advance(atc, 4)
    assert not pilot_a.give_way_hold
    texts = _texts(atc)
    blob = " ".join(_norm(item) for item in texts)
    assert "уступите борту" in blob


def test_two_ai_aircraft_request_without_moving():
    airport, route = _uuee_route()
    first = _pilot(_plan(
        airport, route, ident="ai-one", callsign="AFL1234", airline="AFL",
        stand="1", runway="24C", mode_s=1401060,
    ))
    second = _pilot(_plan(
        airport, route, ident="ai-two", callsign="SBI25", airline="SBI",
        stand="1", runway="24C", mode_s=1401061,
    ))
    atc = _atc(auto=False)
    atc.add(first, route=route, stand="1", runway="24C")
    atc.add(second, route=route, stand="1", runway="24C")
    _advance(atc, 12)
    assert first.phase is PilotPhase.PARKED
    assert second.phase is PilotPhase.PARKED
    texts = _texts(atc)
    blob = " ".join(texts)
    assert "Аэрофлот 1234" in blob
    assert "Сибирь 25" in blob
    assert atc.flight("ai-one").pending_request == "push_start"
    assert atc.flight("ai-two").pending_request == "push_start"


def test_player_controller_cycle_still_clears_pushback(cfg, airspace):
    ctl = make_ctl(cfg, airspace)
    ground = sim(ctl, "ground")
    ctl.update(ground)
    ctl.flags["clearance"] = True
    reply = tx(ctl.on_pilot("Шереметьево-Руление, Аэрофлот 1234, разрешите буксировку и запуск", ground))
    assert reply
    assert "буксировку и запуск разрешаю" in reply[0].display
    assert ctl.flags["pushback"] and ctl.flags["startup"]
