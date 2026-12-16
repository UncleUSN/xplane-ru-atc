"""Короткий рейс UUEE→UUEE для headless-прогона фаз.

Геометрия порога 24C, стоянок и предварительного — из того же apt.dat, что
и сценарий PoC. ``uuee_local_plan`` — круг без схем, запасной путь.
``uuee_pattern_plan`` подставляет SID, STAR и заход из CIFP, если файл
аэродрома нашёлся: сначала установка X-Plane, иначе учебный комплект
``data/cifp``. Круг правым над полем остаётся, когда схемы нет.
"""
from __future__ import annotations

import logging
from dataclasses import replace

from ..airspace import bearing_deg, destination, haversine_km
from .kinematics import approach_altitude_ft
from .pilot import PilotPlan, Runway, Stand
from .route import GroundRoute, RoutePoint

log = logging.getLogger(__name__)

# apt.dat шлюза X-Plane, пакет 89298. Те же числа, что в data/traffic/poc_uuee.yaml.
ELEV_FT = 628.0
THR_24C = (55.97802222, 37.44188611)
THR_06C = (55.96980833, 37.38690556)
HOLD_24C = (55.97787828, 37.44093867)
STAND_1 = (55.96567131, 37.39800704)
STAND_1_HDG = 75.0
STAND_12 = (55.96248302, 37.40004380)
STAND_12_HDG = 164.7
# Истинный курс 24C: от порога 24C к порогу 06C.
RUNWAY_HDG = bearing_deg(THR_24C[0], THR_24C[1], THR_06C[0], THR_06C[1])
RECIP_HDG = (RUNWAY_HDG + 180.0) % 360.0
RIGHT_HDG = (RUNWAY_HDG + 90.0) % 360.0

CRUISE_FT = 4000.0
# Дальше этого круг UUEE не уводим: живой SID уходит на 150 км и на FL270,
# а крейсер сценария — 4000 футов над полем. Учебные точки ближе.
PATTERN_RADIUS_KM = 28.0
# Заход длиннее 5.6 км PoC: с 250 узлов до Vref нужно около 6 км.
FINAL_M = 12000.0
# Исполнительный чуть в глубине полосы: от предварительного до курса 255
# не хватает 60 м, а разворот на земле — около 30 м радиуса.
LINEUP_M = 350.0
PUSHBACK_M = 45.0


def _at(lat: float, lon: float, dist_m: float, heading: float, alt_ft: float | None, name: str) -> RoutePoint:
    lat2, lon2 = destination(lat, lon, heading, dist_m / 1000.0)
    return RoutePoint(lat2, lon2, name, alt_ft)


def uuee_local_plan() -> PilotPlan:
    """AFL901 со стоянки 1 на 24C и обратно на стоянку 12. Все фазы, без X-Plane."""
    runway = Runway("24C", THR_24C[0], THR_24C[1], RUNWAY_HDG, ELEV_FT)
    stand = Stand(STAND_1[0], STAND_1[1], STAND_1_HDG, "1")
    arrival = Stand(STAND_12[0], STAND_12[1], STAND_12_HDG, "12")
    push_end = _at(stand.lat, stand.lon, PUSHBACK_M, (stand.heading_deg + 180.0) % 360.0, None, "pushback")
    hold = RoutePoint(HOLD_24C[0], HOLD_24C[1], "24C")
    mid = RoutePoint(
        stand.lat + (hold.lat - stand.lat) * 0.5,
        stand.lon + (hold.lon - stand.lon) * 0.5,
        "taxi",
    )
    lineup = _at(runway.lat, runway.lon, LINEUP_M, RUNWAY_HDG, None, "lineup")
    climb_1 = _at(runway.lat, runway.lon, 7000.0, RUNWAY_HDG, 2500.0, "climb")
    climb_2 = _at(runway.lat, runway.lon, 14000.0, RUNWAY_HDG, CRUISE_FT, "toc")
    crosswind = _at(climb_2.lat, climb_2.lon, 10000.0, RIGHT_HDG, CRUISE_FT, "crosswind")
    final = _at(runway.lat, runway.lon, FINAL_M, RECIP_HDG, None, "faf")
    # Высота на глиссаде 3°, чтобы снижение кончалось у луча.
    final_alt = approach_altitude_ft(FINAL_M, ELEV_FT)
    final = RoutePoint(final.lat, final.lon, "faf", final_alt)
    abeam = _at(final.lat, final.lon, 10000.0, RIGHT_HDG, 3400.0, "base")
    downwind = _at(crosswind.lat, crosswind.lon, 13000.0, RECIP_HDG, CRUISE_FT, "downwind")
    rollout = _at(runway.lat, runway.lon, 1500.0, RUNWAY_HDG, ELEV_FT, "rollout")
    exit_pt = _at(runway.lat, runway.lon, 1800.0, RUNWAY_HDG, None, "exit")
    to_stand = RoutePoint(
        (exit_pt.lat + arrival.lat) / 2.0,
        (exit_pt.lon + arrival.lon) / 2.0,
        "taxi-in",
    )
    gate = RoutePoint(arrival.lat, arrival.lon, arrival.name)
    return PilotPlan(
        ident="pattern-uuee",
        icao_type="A320",
        callsign="AFL901",
        airline="AFL",
        mode_s=1400901,
        elevation_ft=ELEV_FT,
        departure_airport="UUEE",
        arrival_airport="UUEE",
        stand=stand,
        arrival_stand=arrival,
        departure_runway=runway,
        arrival_runway=runway,
        pushback=GroundRoute((push_end,)),
        taxi_out=GroundRoute((mid, hold), (hold,)),
        lineup=lineup,
        climb=(climb_1, climb_2),
        cruise_alt_ft=CRUISE_FT,
        cruise=(crosswind, downwind),
        descent=(abeam, final),
        approach=(RoutePoint(runway.lat, runway.lon, "threshold"), rollout),
        taxi_in=GroundRoute((exit_pt, to_stand, gate)),
        ready_s=1.0,
    )


def describe_pattern(plan: PilotPlan) -> str:
    """Одна строка для окна и журнала."""
    procedures = []
    if plan.sid_name:
        procedures.append(f"SID {plan.sid_name}")
    if plan.star_name:
        procedures.append(f"STAR {plan.star_name}")
    if plan.approach_name:
        procedures.append(f"заход {plan.approach_name}")
    route = ", ".join(procedures)
    if route:
        route = f", {route}"
    return (
        f"Рейс {plan.callsign} {plan.departure_airport}→{plan.arrival_airport}: "
        f"стоянка {plan.stand.name}, ВПП {plan.departure_runway.name}, круг и заход{route}."
    )


def limit_local_route(points, lat: float, lon: float, radius_km: float = PATTERN_RADIUS_KM):
    """Оставить точки круга, пока они рядом с полем. Дальняя схема обрезается.

    Первая далёкая точка и всё после неё не входят: иначе набор уходит
    на 150 км, а крейсер разворачивается назад и не успевает на заход.
    """
    kept = []
    for point in points:
        if haversine_km(lat, lon, point.lat, point.lon) > radius_km:
            break
        kept.append(point)
    return tuple(kept)


def uuee_pattern_plan(cfg: dict | None = None, *, use_xplane: bool = False) -> PilotPlan:
    """Тот же рейс, но набор, крейсер, снижение и заход — из CIFP.

    ``use_xplane`` ищет живой файл в установке. Его нет или путь не
    собрался — берётся учебный комплект. Нет и его — геометрический круг.
    """
    base = uuee_local_plan()
    loaded = None
    source = ""
    if use_xplane and cfg:
        loaded, source = _from_xplane(cfg)
    if loaded is None:
        from ..navdata.trajectory import load_bundled_airport
        loaded = load_bundled_airport("UUEE")
        source = "учебный CIFP" if loaded is not None else ""
    if loaded is None:
        log.info("Рейс UUEE: CIFP нет, круг без схем")
        return base
    legs, fixes, runways = loaded
    end = runways.get(("UUEE", "24C"))
    downwind = fixes.resolve("W24C")
    outbound = None
    if end is not None and downwind is not None:
        outbound = bearing_deg(end.lat, end.lon, downwind[0], downwind[1])
    # Прилёт с той же стороны круга, справа от курса 24C. Так STAR
    # с входом у поля не уводит снижение на чужой берег.
    inbound = outbound
    if inbound is None and end is not None:
        inbound = (end.heading_deg + 90.0) % 360.0
    from ..navdata.trajectory import assemble_flight, gradient_from_performance
    from .performance import load_performance
    try:
        climb_gradient = gradient_from_performance(load_performance().get("A320"))
    except (OSError, ValueError, KeyError):
        climb_gradient = None
    try:
        trajectory = assemble_flight(
            departure_airport="UUEE",
            arrival_airport="UUEE",
            departure_runway="24C",
            arrival_runway="24C",
            departure_legs=legs,
            arrival_legs=legs,
            fixes=fixes,
            runways=runways,
            outbound_deg=outbound,
            inbound_deg=inbound,
            # Примерно 11° восточного для Москвы. Истинный курс в записи (буква T)
            # склонение не получает. Учебный комплект записан истинными курсами.
            mag_var_deg=11.0,
            climb_gradient=climb_gradient,
        )
    except Exception:
        log.exception("Рейс UUEE: траектория CIFP не собралась")
        return base
    climb = limit_local_route(trajectory.climb, end.lat, end.lon) if end is not None else trajectory.climb
    cruise = limit_local_route(trajectory.cruise, end.lat, end.lon) if end is not None else trajectory.cruise
    descent = limit_local_route(
        trajectory.descent, base.arrival_runway.lat, base.arrival_runway.lon,
    )
    if len(climb) < 2:
        climb = base.climb
    if len(cruise) < 2:
        cruise = base.cruise
    if len(descent) < 2:
        descent = base.descent
    if len(climb) < 2 or len(trajectory.approach) < 2:
        log.info("Рейс UUEE: в CIFP нет полного пути 24C, остаётся круг")
        return base
    plan = replace(
        base,
        climb=climb,
        cruise=cruise,
        descent=descent,
        approach=trajectory.approach,
        missed=trajectory.missed,
        sid_name=trajectory.sid_name,
        star_name=trajectory.star_name,
        approach_name=trajectory.approach_name,
        arrival_runway=replace(base.arrival_runway, tch_ft=trajectory.tch_ft),
    )
    log.info(
        "Рейс UUEE: %s SID %s, STAR %s, заход %s",
        source, plan.sid_name or "—", plan.star_name or "—", plan.approach_name or "—",
    )
    return plan


def _from_xplane(cfg: dict) -> tuple[object, str]:
    from ..navdata.trajectory import load_xplane_airport
    from ..xplane_install import resolve_xplane_root

    root, _notes = resolve_xplane_root(
        str((cfg.get("navdata") or {}).get("xplane_path") or ""),
        str((cfg.get("flight_plan_import") or {}).get("xplane_path") or ""),
    )
    if root is None:
        return None, ""
    try:
        loaded = load_xplane_airport(root, "UUEE")
    except Exception:
        log.exception("Рейс UUEE: CIFP %s не прочитан", root)
        return None, ""
    if loaded is None:
        return None, ""
    return loaded, f"CIFP {root}"
