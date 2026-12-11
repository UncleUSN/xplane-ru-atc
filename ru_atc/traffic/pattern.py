"""Короткий рейс UUEE→UUEE для headless-прогона фаз.

Геометрия порога 24C, стоянок и предварительного — из того же apt.dat, что
и сценарий PoC. SID/STAR нет: их построит #30 и подставит списки точек.
Здесь круг правым над полем, чтобы набор, крейсер, снижение и заход были
разными участками и борт успевал довернуть стандартным разворотом.
"""
from __future__ import annotations

from ..airspace import bearing_deg, destination
from .kinematics import approach_altitude_ft
from .pilot import PilotPlan, Runway, Stand
from .route import GroundRoute, RoutePoint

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
    return (
        f"Рейс {plan.callsign} {plan.departure_airport}→{plan.arrival_airport}: "
        f"стоянка {plan.stand.name}, ВПП {plan.departure_runway.name}, круг и заход."
    )
