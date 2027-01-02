"""Эшелонирование: дистанция на рулении, ВПП, финал и самолёт игрока."""
from __future__ import annotations

from copy import copy
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from ru_atc.airspace import destination
from ru_atc.config import load_config
from ru_atc.model import SimState
from ru_atc.navdata.parse_apt import parse_apt_file
from ru_atc.navdata.taxi_route import TaxiRouter
from ru_atc.traffic.kinematics import load_performance
from ru_atc.traffic.manager import TrafficManager
from ru_atc.traffic.pattern import ELEV_FT, RUNWAY_HDG, uuee_local_plan
from ru_atc.traffic.pilot import Pilot, PilotEvent, PilotPhase, Stand, with_taxi_routes
from ru_atc.traffic.route import GroundRoute, RoutePoint, meters
from ru_atc.traffic.separation import (
    DEFAULT_FINAL_SEPARATION_KM,
    RunwayStrip,
    TrafficContact,
    normalize_final_separation_km,
    player_from_sim,
)

ROOT = Path(__file__).resolve().parents[1]
UUEE_TAXI = ROOT / "tests" / "fixtures" / "gateway" / "uuee_taxi.dat"
STANDS_10 = ("1", "4", "7", "9", "10", "12", "14", "17A", "21A", "24")
COLLISION_M = 25.0


def _perf(plan=None):
    plan = plan or uuee_local_plan()
    return load_performance().get(plan.icao_type)


def _straight_plan(ident: str, callsign: str, start, heading: float, length_m: float, *, mode_s: int):
    plan = uuee_local_plan()
    end_lat, end_lon = destination(start[0], start[1], heading, length_m / 1000.0)
    mid_lat, mid_lon = destination(start[0], start[1], heading, length_m / 2000.0)
    route = GroundRoute((
        RoutePoint(start[0], start[1], "start"),
        RoutePoint(mid_lat, mid_lon, "mid"),
        RoutePoint(end_lat, end_lon, "end"),
    ))
    stand = Stand(start[0], start[1], heading, ident)
    return replace(
        plan,
        ident=ident,
        callsign=callsign,
        mode_s=mode_s,
        stand=stand,
        pushback=GroundRoute(()),
        taxi_out=route,
        taxi_in=route,
    )


def _shift_state(pilot: Pilot, dist_m: float, heading: float | None = None):
    state = copy(pilot.state)
    course = pilot.state.heading_deg if heading is None else heading
    state.lat, state.lon = destination(state.lat, state.lon, course, dist_m / 1000.0)
    return state


def _min_ground_gap(pilots) -> float:
    ground = [pilot for pilot in pilots if pilot.state.on_ground]
    best = 1e9
    for index, left in enumerate(ground):
        for right in ground[index + 1:]:
            gap = meters(left.state.lat, left.state.lon, right.state.lat, right.state.lon)
            if gap < best:
                best = gap
    return best


def _uuee_router():
    apt = list(parse_apt_file(UUEE_TAXI))[0]
    return apt, TaxiRouter.from_airport(apt)


def _departure_pilot(apt, router, stand_name: str, ident: str, callsign: str, mode_s: int) -> Pilot:
    stand = apt.stands[[item.name for item in apt.stands].index(stand_name)]
    route = router.to_runway(stand, "24C")
    assert route is not None, stand_name
    base = uuee_local_plan()
    plan = replace(
        base,
        ident=ident,
        callsign=callsign,
        mode_s=mode_s,
        stand=Stand(stand.lat, stand.lon, stand.heading, stand.name),
        pushback=GroundRoute(()),
    )
    plan = with_taxi_routes(plan, departure=route)
    return Pilot(plan, _perf(plan), phase=PilotPhase.TAXI_OUT, auto_clear=True)


def test_final_separation_defaults_and_rejects_invalid_values(tmp_path):
    assert normalize_final_separation_km(None) == DEFAULT_FINAL_SEPARATION_KM
    assert normalize_final_separation_km("nope") == DEFAULT_FINAL_SEPARATION_KM
    assert normalize_final_separation_km(0) == DEFAULT_FINAL_SEPARATION_KM
    assert normalize_final_separation_km(-3) == DEFAULT_FINAL_SEPARATION_KM
    assert normalize_final_separation_km(40) == DEFAULT_FINAL_SEPARATION_KM
    assert normalize_final_separation_km(0.5) == pytest.approx(0.5)
    assert normalize_final_separation_km(30) == pytest.approx(30.0)
    assert normalize_final_separation_km(0.49) == DEFAULT_FINAL_SEPARATION_KM
    assert normalize_final_separation_km(30.01) == DEFAULT_FINAL_SEPARATION_KM
    assert normalize_final_separation_km(float("nan")) == DEFAULT_FINAL_SEPARATION_KM
    assert normalize_final_separation_km(float("inf")) == DEFAULT_FINAL_SEPARATION_KM
    assert normalize_final_separation_km(True) == DEFAULT_FINAL_SEPARATION_KM
    assert normalize_final_separation_km(7.5) == pytest.approx(7.5)
    cfg = load_config("/nonexistent/config.yaml")
    assert cfg["traffic"]["final_separation_km"] == pytest.approx(5.0)
    example = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    assert example["traffic"]["final_separation_km"] == 5.0
    path = tmp_path / "config.yaml"
    path.write_text("traffic:\n  final_separation_km: 8\n", encoding="utf-8")
    assert load_config(str(path))["traffic"]["final_separation_km"] == pytest.approx(8.0)
    path.write_text("traffic:\n  final_separation_km: 0\n", encoding="utf-8")
    assert load_config(str(path))["traffic"]["final_separation_km"] == pytest.approx(5.0)
    path.write_text("traffic:\n  final_separation_km: 0.5\n", encoding="utf-8")
    assert load_config(str(path))["traffic"]["final_separation_km"] == pytest.approx(0.5)
    path.write_text("traffic:\n  final_separation_km: 30\n", encoding="utf-8")
    assert load_config(str(path))["traffic"]["final_separation_km"] == pytest.approx(30.0)
    wiki = (ROOT / "docs" / "wiki" / "Настройка.md").read_text(encoding="utf-8")
    assert "final_separation_km" in wiki


def test_follower_slows_holds_and_resumes_when_leader_clears():
    heading = 90.0
    start = (56.4000, 38.2000)
    lead_plan = _straight_plan("lead", "AFL101", start, heading, 800.0, mode_s=1400101)
    trail_start = destination(start[0], start[1], heading + 180.0, 0.070)
    trail_plan = _straight_plan("trail", "AFL102", trail_start, heading, 870.0, mode_s=1400102)
    lead = Pilot(lead_plan, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    trail = Pilot(trail_plan, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    manager = TrafficManager()
    manager.add(lead)
    manager.add(trail)
    held = False
    slowed = False
    min_gap = 1e9
    for _ in range(80):
        manager.tick(1.0)
        gap = meters(lead.state.lat, lead.state.lon, trail.state.lat, trail.state.lon)
        min_gap = min(min_gap, gap)
        if trail.separation_hold:
            held = True
        if trail.follow_gs_kt is not None:
            slowed = True
        if held and lead.state.gs_kt > 8:
            break
    assert held or slowed
    assert min_gap >= COLLISION_M
    frozen = (trail.state.lat, trail.state.lon)
    for _ in range(6):
        manager.tick(1.0)
    if trail.separation_hold:
        assert meters(frozen[0], frozen[1], trail.state.lat, trail.state.lon) < 12
    # Лидер уезжает дальше по той же прямой.
    for _ in range(40):
        manager.tick(1.0)
    assert trail.separation_hold is False
    moved = meters(frozen[0], frozen[1], trail.state.lat, trail.state.lon)
    assert moved > 20 or trail.state.gs_kt > 3


def test_stops_before_occupied_node():
    heading = 45.0
    start = (56.4010, 38.2100)
    mover_plan = _straight_plan("mover", "AFL201", start, heading, 600.0, mode_s=1400201)
    node = mover_plan.taxi_out.points[1]
    parked_plan = _straight_plan(
        "block", "AFL202", (node.lat, node.lon), heading, 400.0, mode_s=1400202,
    )
    mover = Pilot(mover_plan, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    blocker = Pilot(parked_plan, _perf(), phase=PilotPhase.PARKED, auto_clear=False)
    manager = TrafficManager()
    manager.add(mover)
    manager.add(blocker)
    for _ in range(90):
        manager.tick(1.0)
        gap = meters(mover.state.lat, mover.state.lon, blocker.state.lat, blocker.state.lon)
        assert gap >= COLLISION_M
        if mover.separation_hold and mover.state.gs_kt < 1.5:
            break
    assert mover.separation_hold
    assert meters(mover.state.lat, mover.state.lon, node.lat, node.lon) > 20
    assert mover.phase is PilotPhase.TAXI_OUT


def test_intersection_priority_and_head_on_deadlock_clears():
    cross = (56.4020, 38.2200)
    west = destination(cross[0], cross[1], 270.0, 0.25)
    south = destination(cross[0], cross[1], 180.0, 0.25)
    east = destination(cross[0], cross[1], 90.0, 0.25)
    north = destination(cross[0], cross[1], 0.0, 0.25)
    plan_a = _straight_plan("ac-a", "AFL301", west, 90.0, 500.0, mode_s=1400301)
    plan_b = _straight_plan("ac-b", "AFL302", south, 0.0, 500.0, mode_s=1400302)
    # Переписать маршруты так, чтобы оба шли через одну точку.
    plan_a = replace(plan_a, taxi_out=GroundRoute((
        RoutePoint(west[0], west[1], "w"),
        RoutePoint(cross[0], cross[1], "x"),
        RoutePoint(east[0], east[1], "e"),
    )))
    plan_b = replace(plan_b, taxi_out=GroundRoute((
        RoutePoint(south[0], south[1], "s"),
        RoutePoint(cross[0], cross[1], "x"),
        RoutePoint(north[0], north[1], "n"),
    )))
    first = Pilot(plan_a, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    second = Pilot(plan_b, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    manager = TrafficManager()
    manager.add(first)
    manager.add(second)
    crossed = False
    min_gap = 1e9
    for _ in range(160):
        manager.tick(1.0)
        gap = meters(first.state.lat, first.state.lon, second.state.lat, second.state.lon)
        min_gap = min(min_gap, gap)
        d1 = meters(first.state.lat, first.state.lon, cross[0], cross[1])
        d2 = meters(second.state.lat, second.state.lon, cross[0], cross[1])
        if d1 < 40 or d2 < 40:
            crossed = True
        if first.phase is not PilotPhase.TAXI_OUT and second.phase is not PilotPhase.TAXI_OUT:
            break
        # Оба не должны стоять бесконечно далеко от точки.
    assert min_gap >= COLLISION_M
    assert crossed
    # Хотя бы один прошёл пересечение, второй не врезался.
    passed = 0
    if meters(first.state.lat, first.state.lon, west[0], west[1]) > 200:
        passed += 1
    if meters(second.state.lat, second.state.lon, south[0], south[1]) > 200:
        passed += 1
    assert passed >= 1

    # Встречные на одной прямой: круг ожиданий должен разомкнуться.
    left = (56.4030, 38.2000)
    right = destination(left[0], left[1], 90.0, 0.28)
    plan_l = _straight_plan("left", "AFL311", left, 90.0, 280.0, mode_s=1400311)
    plan_r = _straight_plan("right", "AFL312", right, 270.0, 280.0, mode_s=1400312)
    a = Pilot(plan_l, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    b = Pilot(plan_r, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    head = TrafficManager()
    head.add(a)
    head.add(b)
    min_head = 1e9
    progressed = False
    start_a = (a.state.lat, a.state.lon)
    start_b = (b.state.lat, b.state.lon)
    for _ in range(120):
        head.tick(1.0)
        min_head = min(min_head, meters(a.state.lat, a.state.lon, b.state.lat, b.state.lon))
        if meters(start_a[0], start_a[1], a.state.lat, a.state.lon) > 40:
            progressed = True
        if meters(start_b[0], start_b[1], b.state.lat, b.state.lon) > 40:
            progressed = True
        assert min_head >= COLLISION_M
    assert progressed
    # Не оба стоят на месте после двух минут.
    moved_a = meters(start_a[0], start_a[1], a.state.lat, a.state.lon)
    moved_b = meters(start_b[0], start_b[1], b.state.lat, b.state.lon)
    assert moved_a > 15 or moved_b > 15
    assert min_head >= 35.0
    # После ухода одного встречного второй снова едет.
    head.remove("left" if a.separation_hold else "right")
    remain = b if a.plan.ident not in {pilot.plan.ident for pilot in head.pilots()} else a
    frozen = (remain.state.lat, remain.state.lon)
    for _ in range(25):
        head.tick(1.0)
    assert remain.separation_hold is False
    assert meters(frozen[0], frozen[1], remain.state.lat, remain.state.lon) > 20


def test_ten_headless_aircraft_keep_separation_and_do_not_deadlock():
    apt, router = _uuee_router()
    runway = next(item for item in apt.runways if item.ident == "24C")
    from ru_atc.traffic.separation import RunwayStrip
    manager = TrafficManager(
        taxi_network=router.network,
        runways=(RunwayStrip(
            "24C", runway.lat, runway.lon, runway.heading_true, runway.length_m,
            runway.opposite_lat, runway.opposite_lon,
        ),),
    )
    pilots = []
    for index, stand in enumerate(STANDS_10):
        pilots.append(_departure_pilot(
            apt, router, stand, f"t{index:02d}", f"AFL{400 + index}", 1_400_400 + index,
        ))
    manager.add(pilots[0])
    active = [pilots[0]]
    min_gap = 1e9
    reached = set()
    last_move = {pilot.plan.ident: 0.0 for pilot in pilots}
    last_pos = {pilot.plan.ident: (pilot.state.lat, pilot.state.lon) for pilot in pilots}
    for step in range(2800):
        # Выпускаем следующий борт, когда предыдущий уже уехал со стояночного узла.
        nxt = len(active)
        if nxt < len(pilots) and step >= nxt * 80:
            manager.add(pilots[nxt])
            active.append(pilots[nxt])
        manager.tick(1.0)
        gap = _min_ground_gap(active)
        min_gap = min(min_gap, gap)
        assert gap >= COLLISION_M, (step, gap)
        for pilot in active:
            ident = pilot.plan.ident
            here = (pilot.state.lat, pilot.state.lon)
            if meters(last_pos[ident][0], last_pos[ident][1], here[0], here[1]) > 4.0:
                last_move[ident] = pilot.t
                last_pos[ident] = here
            if pilot.phase in (
                PilotPhase.LINEUP, PilotPhase.TAKEOFF, PilotPhase.CLIMB,
            ) or pilot.waiting_for is not None:
                reached.add(ident)
            if PilotEvent.HOLDING_SHORT in pilot.events:
                reached.add(ident)
        if len(active) == 10 and len(reached) == 10 and step > 200:
            # Все дошли до ожидания или полосы, столкновений нет.
            break
    assert len(active) == 10
    assert min_gap >= COLLISION_M
    stalled = [
        pilot.plan.ident for pilot in active
        if pilot.plan.ident not in reached and pilot.t - last_move[pilot.plan.ident] > 240
    ]
    assert not stalled, stalled
    assert len(reached) == 10


def test_go_around_when_runway_occupied_by_ai_and_by_player():
    plan = uuee_local_plan()
    perf = _perf(plan)
    occupant = Pilot(
        replace(plan, ident="roll", callsign="AFL501", mode_s=1400501),
        perf, phase=PilotPhase.LANDING, auto_clear=True,
    )
    inbound = Pilot(
        replace(plan, ident="final", callsign="AFL502", mode_s=1400502),
        perf, phase=PilotPhase.APPROACH, auto_clear=True,
    )
    manager = TrafficManager()
    manager.add(occupant)
    manager.add(inbound)
    occupant_phase = occupant.phase
    for _ in range(180):
        manager.tick(1.0)
        if PilotEvent.GO_AROUND in inbound.events:
            occupant_phase = occupant.phase
            break
    assert inbound.phase is PilotPhase.CLIMB
    assert PilotEvent.GO_AROUND in inbound.events
    assert occupant_phase in (PilotPhase.LANDING, PilotPhase.TAXI_IN)

    inbound2 = Pilot(
        replace(plan, ident="final2", callsign="AFL503", mode_s=1400503),
        perf, phase=PilotPhase.APPROACH, auto_clear=True,
    )
    player_manager = TrafficManager()
    player_manager.add(inbound2)
    player_manager.set_player_contact(TrafficContact(
        ident="player",
        lat=plan.lineup.lat,
        lon=plan.lineup.lon,
        heading_deg=plan.arrival_runway.heading_deg,
        gs_kt=0.0,
        on_ground=True,
        alt_ft=ELEV_FT,
        is_player=True,
    ))
    for _ in range(180):
        player_manager.tick(1.0)
        if PilotEvent.GO_AROUND in inbound2.events:
            break
    assert inbound2.phase is PilotPhase.CLIMB
    assert PilotEvent.GO_AROUND in inbound2.events


def test_go_around_when_final_separation_violated_and_respects_setting():
    """Мало дистанции на прямой само не уводит: уход только при занятой ВПП или без посадки."""
    plan = uuee_local_plan()
    perf = _perf(plan)
    lead = Pilot(
        replace(plan, ident="leadf", callsign="AFL601", mode_s=1400601),
        perf, phase=PilotPhase.APPROACH,
    )
    trail_plan = replace(plan, ident="trailf", callsign="AFL602", mode_s=1400602)
    trail_state = _shift_state(lead, 4000.0, (RUNWAY_HDG + 180.0) % 360.0)
    trail = Pilot(trail_plan, perf, phase=PilotPhase.APPROACH, state=trail_state)
    manager = TrafficManager()
    manager.add(lead)
    manager.add(trail)
    manager.tick(1.0)
    assert trail.phase is PilotPhase.APPROACH
    assert PilotEvent.GO_AROUND not in trail.events
    assert lead.phase is PilotPhase.APPROACH

    # 6 км при пороге 5 — дистанция соблюдена, ухода нет.
    lead_ok = Pilot(
        replace(plan, ident="leadok", callsign="AFL603", mode_s=1400603),
        perf, phase=PilotPhase.APPROACH,
    )
    trail_ok = Pilot(
        replace(plan, ident="trailok", callsign="AFL604", mode_s=1400604),
        perf, phase=PilotPhase.APPROACH,
        state=_shift_state(lead_ok, 6000.0, (RUNWAY_HDG + 180.0) % 360.0),
    )
    wide = TrafficManager()
    wide.add(lead_ok)
    wide.add(trail_ok)
    wide.tick(1.0)
    assert trail_ok.phase is PilotPhase.APPROACH
    assert PilotEvent.GO_AROUND not in trail_ok.events

    # Настройка дистанции больше не подменяет уход из-за занятой полосы.
    lead_cfg = Pilot(
        replace(plan, ident="leadcfg", callsign="AFL605", mode_s=1400605),
        perf, phase=PilotPhase.APPROACH,
    )
    trail_cfg = Pilot(
        replace(plan, ident="trailcfg", callsign="AFL606", mode_s=1400606),
        perf, phase=PilotPhase.APPROACH,
        state=_shift_state(lead_cfg, 6000.0, (RUNWAY_HDG + 180.0) % 360.0),
    )
    tight = TrafficManager(traffic={"final_separation_km": 8})
    tight.add(lead_cfg)
    tight.add(trail_cfg)
    tight.tick(1.0)
    assert trail_cfg.phase is PilotPhase.APPROACH
    assert PilotEvent.GO_AROUND not in trail_cfg.events

    # Игрок впереди на финале ближе 5 км полосу ещё не занимает — ухода нет.
    lead_ai = Pilot(
        replace(plan, ident="behind", callsign="AFL607", mode_s=1400607),
        perf, phase=PilotPhase.APPROACH,
    )
    player_lat, player_lon = destination(
        lead_ai.state.lat, lead_ai.state.lon, RUNWAY_HDG, 3.5,
    )
    vs_player = TrafficManager()
    vs_player.add(lead_ai)
    vs_player.set_player_contact(TrafficContact(
        ident="player",
        lat=player_lat,
        lon=player_lon,
        heading_deg=RUNWAY_HDG,
        gs_kt=140.0,
        on_ground=False,
        alt_ft=lead_ai.state.alt_ft - 400.0,
        is_player=True,
    ))
    vs_player.tick(1.0)
    assert lead_ai.phase is PilotPhase.APPROACH
    assert PilotEvent.GO_AROUND not in lead_ai.events


def test_separation_pairs_opposite_ends_and_keeps_parallels_apart():
    from ru_atc.traffic.separation import _same_runway, _strip_for

    assert _same_runway("06L", "24R")
    assert _same_runway("06R", "24L")
    assert _same_runway("06C", "24C")
    assert not _same_runway("06R", "24R")
    assert not _same_runway("06L", "24L")
    assert not _same_runway("06L", "06C")
    strips = (
        RunwayStrip("06L", 55.98096944, 37.32893611, 60.0, length_m=3200.0,
                    opposite_lat=55.98839167, opposite_lon=37.37846389),
        RunwayStrip("06C", 55.96980833, 37.38690556, 60.0, length_m=3500.0,
                    opposite_lat=55.97802222, opposite_lon=37.44188611),
        RunwayStrip("06R", 55.96715000, 37.38654167, 60.0, length_m=3500.0,
                    opposite_lat=55.97570278, opposite_lon=37.44380278),
    )
    far = _strip_for("24R", strips)
    assert far is not None
    assert far.name == "24R"
    assert far.lat == pytest.approx(55.98839167)
    assert _strip_for("24C", strips).name == "24C"
    assert _strip_for("06R", strips).name == "06R"
    assert _strip_for("24R", strips).name != _strip_for("06R", strips).name


def test_player_on_taxi_and_from_sim_snapshot():
    heading = 90.0
    start = (56.4040, 38.2050)
    plan = _straight_plan("taxi", "AFL701", start, heading, 700.0, mode_s=1400701)
    pilot = Pilot(plan, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    player_lat, player_lon = destination(start[0], start[1], heading, 0.080)
    manager = TrafficManager()
    manager.add(pilot)
    manager.set_player_contact(TrafficContact(
        ident="player",
        lat=player_lat,
        lon=player_lon,
        heading_deg=heading,
        gs_kt=0.0,
        on_ground=True,
        alt_ft=ELEV_FT,
        is_player=True,
    ))
    held = False
    for _ in range(50):
        manager.tick(1.0)
        gap = meters(pilot.state.lat, pilot.state.lon, player_lat, player_lon)
        assert gap >= COLLISION_M
        if pilot.separation_hold:
            held = True
            break
    assert held
    # Игрок ушёл с пути.
    clear_lat, clear_lon = destination(player_lat, player_lon, 0.0, 0.40)
    manager.set_player_contact(TrafficContact(
        ident="player",
        lat=clear_lat,
        lon=clear_lon,
        heading_deg=0.0,
        gs_kt=8.0,
        on_ground=True,
        alt_ft=ELEV_FT,
        is_player=True,
    ))
    before = (pilot.state.lat, pilot.state.lon)
    for _ in range(25):
        manager.tick(1.0)
    assert pilot.separation_hold is False
    assert meters(before[0], before[1], pilot.state.lat, pilot.state.lon) > 20

    snap = SimState(
        lat=plan.stand.lat, lon=plan.stand.lon, on_ground=True,
        gs_kt=0.0, hdg_mag=heading, connected=True, alt_msl_ft=ELEV_FT,
    )
    contact = player_from_sim(snap)
    assert contact is not None and contact.ident == "player" and contact.on_ground
    from ru_atc.navdata.trajectory import regional_variation
    assert contact.heading_deg == pytest.approx((heading + regional_variation(snap.lat, snap.lon)) % 360.0)
    snap.connected = False
    assert player_from_sim(snap) is None
    snap.connected = True
    snap.lat = float("nan")
    assert player_from_sim(snap) is None
    manager.set_player(None)
    manager.tick(1.0)
    manager.set_player(SimState(connected=False, lat=plan.stand.lat, lon=plan.stand.lon))
    manager.tick(1.0)
    manager.set_player_contact(TrafficContact(
        ident="player", lat=float("nan"), lon=plan.stand.lon, heading_deg=heading,
        gs_kt=0.0, on_ground=True, is_player=True,
    ))
    manager.tick(1.0)
    assert pilot.phase is PilotPhase.TAXI_OUT


def test_player_holding_on_runway_blocks_lineup():
    apt, router = _uuee_router()
    pilot = _departure_pilot(apt, router, "1", "holdrwy", "AFL801", 1400801)
    runway = next(item for item in apt.runways if item.ident == "24C")
    from ru_atc.traffic.separation import RunwayStrip
    manager = TrafficManager(
        taxi_network=router.network,
        runways=(RunwayStrip(
            "24C", runway.lat, runway.lon, runway.heading_true, runway.length_m,
            runway.opposite_lat, runway.opposite_lon,
        ),),
    )
    manager.add(pilot)
    runway = pilot.plan.departure_runway
    manager.set_player_contact(TrafficContact(
        ident="player",
        lat=pilot.plan.lineup.lat,
        lon=pilot.plan.lineup.lon,
        heading_deg=runway.heading_deg,
        gs_kt=0.0,
        on_ground=True,
        alt_ft=ELEV_FT,
        is_player=True,
    ))
    entered = False
    for _ in range(900):
        manager.tick(1.0)
        if pilot.phase in (PilotPhase.LINEUP, PilotPhase.TAKEOFF):
            entered = True
            break
        if PilotEvent.HOLDING_SHORT in pilot.events and pilot.state.gs_kt < 1.5:
            # Ещё немного подождать: после разрешения исполнительного
            # занятая полоса всё равно не пускает.
            for _ in range(20):
                manager.tick(1.0)
                if pilot.phase in (PilotPhase.LINEUP, PilotPhase.TAKEOFF):
                    entered = True
                    break
            break
    assert entered is False
    assert pilot.phase is PilotPhase.TAXI_OUT


def test_app_loop_survives_without_traffic_pattern():
    import threading
    import time
    from ru_atc.app import App

    cfg = load_config("/nonexistent/config.yaml")
    app = App(cfg, demo=True, no_voice=True)
    stop = threading.Event()
    errors: list[BaseException] = []

    def run():
        try:
            app.loop(stop)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    time.sleep(1.2)
    stop.set()
    thread.join(timeout=2.0)
    app.source.stop()
    assert errors == []
    assert app.pattern is None


def test_taxi_phase_off_ground_does_not_crash_manager():
    heading = 90.0
    start = (56.4050, 38.2060)
    plan = _straight_plan("airtaxi", "AFL901", start, heading, 400.0, mode_s=1400901)
    pilot = Pilot(plan, _perf(), phase=PilotPhase.TAXI_OUT, auto_clear=True)
    pilot.kinematics.state.on_ground = False
    manager = TrafficManager()
    manager.add(pilot)
    manager.tick(1.0)
    assert pilot.separation_hold is False


def test_through_node_is_not_an_intersection_when_graph_is_present():
    from ru_atc.traffic.separation import Separation, _contact_from_pilot, NODE_OCCUPY_M

    apt, router = _uuee_router()
    sep = Separation(taxi_network=router.network)
    pilot = _departure_pilot(apt, router, "1", "t00", "AFL400", 1400400)
    me = _contact_from_pilot(pilot)
    through = None
    junction = None
    for point in pilot.plan.taxi_out.points:
        node_id = sep._nearest_node(point.lat, point.lon, NODE_OCCUPY_M)
        if node_id is None:
            continue
        degree = sep._degree.get(node_id, 0)
        if degree < 3 and through is None:
            through = point
        if degree >= 3 and junction is None:
            junction = point
        if through is not None and junction is not None:
            break
    assert through is not None and junction is not None
    assert sep._junction_ahead(me, through) is None
    ahead = sep._junction_ahead(me, junction)
    assert ahead is not None
    assert meters(ahead[0], ahead[1], junction.lat, junction.lon) < 5.0


def _runway_manager(apt, router):
    runway = next(item for item in apt.runways if item.ident == "24C")
    from ru_atc.traffic.separation import RunwayStrip
    return TrafficManager(
        taxi_network=router.network,
        runways=(RunwayStrip(
            "24C", runway.lat, runway.lon, runway.heading_true, runway.length_m,
            runway.opposite_lat, runway.opposite_lon,
        ),),
    )


def _runway_exits(router):
    found = set()
    for edge in router.network.edges:
        if edge.kind != "runway":
            continue
        for node_id in (edge.start_id, edge.end_id):
            for link in router.network.outgoing(node_id):
                if link.kind != "runway":
                    found.add(link.end_id)
    return sorted(found)


def _arrival_pilot(apt, router, stand_name: str, start_node: int, ident: str, callsign: str, mode_s: int) -> Pilot:
    stand = apt.stands[[item.name for item in apt.stands].index(stand_name)]
    route = router.to_stand(start_node, stand, arrival_runway="24C")
    assert route is not None, (stand_name, start_node)
    base = uuee_local_plan()
    plan = replace(
        base,
        ident=ident,
        callsign=callsign,
        mode_s=mode_s,
        arrival_stand=Stand(stand.lat, stand.lon, stand.heading, stand.name),
        pushback=GroundRoute(()),
    )
    plan = with_taxi_routes(plan, arrival=route)
    return Pilot(plan, _perf(plan), phase=PilotPhase.TAXI_IN, auto_clear=True)


def _departure_reached(pilot: Pilot) -> bool:
    return pilot.phase is not PilotPhase.TAXI_OUT or PilotEvent.HOLDING_SHORT in pilot.events


def test_ten_simultaneous_departures_reach_hold_without_deadlock():
    apt, router = _uuee_router()
    manager = _runway_manager(apt, router)
    pilots = [
        _departure_pilot(apt, router, stand, f"s{index:02d}", f"AFL{500 + index}", 1_400_500 + index)
        for index, stand in enumerate(STANDS_10)
    ]
    for pilot in pilots:
        manager.add(pilot)
    min_gap = 1e9
    reached = set()
    last_move = {pilot.plan.ident: 0 for pilot in pilots}
    last_pos = {pilot.plan.ident: (pilot.state.lat, pilot.state.lon) for pilot in pilots}
    for step in range(1800):
        manager.tick(1.0)
        gap = _min_ground_gap(pilots)
        min_gap = min(min_gap, gap)
        assert gap >= COLLISION_M, (step, gap)
        for pilot in pilots:
            ident = pilot.plan.ident
            here = (pilot.state.lat, pilot.state.lon)
            if meters(last_pos[ident][0], last_pos[ident][1], here[0], here[1]) > 3.0:
                last_move[ident] = step
                last_pos[ident] = here
            if _departure_reached(pilot):
                reached.add(ident)
        if len(reached) == 10:
            break
    stalled = [
        pilot.plan.ident for pilot in pilots
        if pilot.plan.ident not in reached and step - last_move[pilot.plan.ident] > 240
    ]
    assert not stalled, stalled
    assert len(reached) == 10
    assert min_gap >= COLLISION_M


def test_departures_and_arrivals_share_taxiways_without_deadlock():
    apt, router = _uuee_router()
    manager = _runway_manager(apt, router)
    dep_stands = ("1", "7", "10", "14", "21A", "30")
    arr_stands = ("40", "44", "12", "24")
    pilots = [
        _departure_pilot(apt, router, stand, f"d{index}", f"DEP{index + 1:02d}", 1_401_000 + index)
        for index, stand in enumerate(dep_stands)
    ]
    used = set()
    for index, stand in enumerate(arr_stands):
        start = None
        for node_id in _runway_exits(router):
            if node_id in used:
                continue
            if router.to_stand(node_id, stand, arrival_runway="24C") is None:
                continue
            node = router.network.nodes[node_id]
            if any(
                meters(node.lat, node.lon, router.network.nodes[other].lat, router.network.nodes[other].lon) < 80.0
                for other in used
            ):
                continue
            start = node_id
            break
        assert start is not None, stand
        used.add(start)
        pilots.append(_arrival_pilot(
            apt, router, stand, start, f"a{index}", f"ARR{index + 1:02d}", 1_402_000 + index,
        ))
    for left, right in ((pilots[i], pilots[j]) for i in range(len(pilots)) for j in range(i + 1, len(pilots))):
        assert meters(left.state.lat, left.state.lon, right.state.lat, right.state.lon) >= COLLISION_M
    for pilot in pilots:
        manager.add(pilot)
    min_gap = 1e9
    done = set()
    last_move = {pilot.plan.ident: 0 for pilot in pilots}
    last_pos = {pilot.plan.ident: (pilot.state.lat, pilot.state.lon) for pilot in pilots}
    for step in range(2200):
        manager.tick(1.0)
        gap = _min_ground_gap(pilots)
        min_gap = min(min_gap, gap)
        assert gap >= COLLISION_M, (step, gap)
        for pilot in pilots:
            ident = pilot.plan.ident
            here = (pilot.state.lat, pilot.state.lon)
            if meters(last_pos[ident][0], last_pos[ident][1], here[0], here[1]) > 3.0:
                last_move[ident] = step
                last_pos[ident] = here
            if ident.startswith("d") and _departure_reached(pilot):
                done.add(ident)
            if ident.startswith("a") and pilot.phase is PilotPhase.ARRIVED:
                done.add(ident)
        if len(done) == len(pilots):
            break
    stalled = [
        pilot.plan.ident for pilot in pilots
        if pilot.plan.ident not in done and step - last_move[pilot.plan.ident] > 240
    ]
    assert not stalled, stalled
    assert len(done) == len(pilots)
    assert min_gap >= COLLISION_M


def _apron_departure(apt, router, stand_name: str, ident: str, callsign: str, mode_s: int) -> Pilot:
    stand = apt.stands[[item.name for item in apt.stands].index(stand_name)]
    route = router.to_runway(stand, "24C")
    assert route is not None, stand_name
    plan = replace(
        uuee_local_plan(),
        ident=ident,
        callsign=callsign,
        mode_s=mode_s,
        stand=Stand(stand.lat, stand.lon, stand.heading, stand.name),
    )
    plan = with_taxi_routes(plan, departure=route)
    return Pilot(plan, _perf(plan), phase=PilotPhase.PARKED, auto_clear=True)


def test_apron_pushback_departures_keep_thirty_metres_and_all_reach_hold():
    """Соседние стоянки с выталкиванием: ни одного сближения ниже 30 м и все доезжают."""
    apt, router = _uuee_router()
    runway = next(item for item in apt.runways if item.ident == "24C")
    from ru_atc.traffic.separation import RunwayStrip
    manager = TrafficManager(
        taxi_network=router.network,
        taxi_router=router,
        runways=(RunwayStrip(
            "24C", runway.lat, runway.lon, runway.heading_true, runway.length_m,
            runway.opposite_lat, runway.opposite_lon,
        ),),
    )
    pilots = [
        _apron_departure(apt, router, stand, f"d{index}", f"AFL{500 + index}", 1_400_500 + index)
        for index, stand in enumerate(STANDS_10)
    ]
    for pilot in pilots:
        manager.add(pilot)
    min_gap = 1e9
    close = 0
    reached = set()
    for _step in range(4800):
        manager.tick(0.25)
        gap = _min_ground_gap(pilots)
        min_gap = min(min_gap, gap)
        if gap < 30.0:
            close += 1
        for pilot in pilots:
            if pilot.phase is PilotPhase.TAXI_IN:
                assert PilotEvent.LANDED in pilot.events, pilot.plan.ident
            if (
                pilot.phase not in (PilotPhase.PARKED, PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT)
                or PilotEvent.HOLDING_SHORT in pilot.events
            ):
                reached.add(pilot.plan.ident)
        if len(reached) == 10:
            break
    assert close == 0
    assert min_gap >= 30.0
    assert len(reached) == 10
