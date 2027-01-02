"""Назначение приоритета на рулении: кто едет, кто ждёт.

Один и тот же выбор нужен диспетчеру Руления для встречных AI и для
случая, когда игрок стоит и не запрашивает движение. Сначала смотрим,
кому физически можно проехать, если другой ждёт. Затем прилёт раньше
вылета, затем ближе к цели. При полном равенстве берём устойчивый
жребий от seed сессии, чтобы повтор прогона не менял сторону.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

from ..traffic.pilot import Pilot, PilotPhase
from ..traffic.route import meters
from ..traffic.separation import PLAYER_IDENT, STILL_KT, TrafficContact

# Сколько секунд взаимной стоянки уже считается блокировкой, а не паузой.
DEADLOCK_DETECT_S = 8.0
# Игрок стоит без движения: после этого AI получает приоритет.
PLAYER_IDLE_YIELD_S = 45.0
# Карман / место уступить: столько метров до чужого борта уже можно стоять.
YIELD_POCKET_M = 55.0


@dataclass(frozen=True, slots=True)
class TaxiActor:
    """Участник конфликта на рулении."""

    ident: str
    callsign: str
    arrival: bool
    lat: float
    lon: float
    gs_kt: float
    remaining_m: float
    can_pass_if_other_waits: bool
    is_player: bool = False
    vacating: bool = False


def remaining_to_goal(pilot: Pilot) -> float:
    """Оставшийся путь по текущему маршруту, метры. Нет цели — ноль."""
    target = pilot.taxi_target()
    if target is None:
        if pilot.phase is PilotPhase.TAXI_IN:
            stand = pilot.plan.arrival_stand
            return meters(pilot.state.lat, pilot.state.lon, stand.lat, stand.lon)
        if pilot.phase is PilotPhase.TAXI_OUT:
            hold = pilot.plan.lineup
            return meters(pilot.state.lat, pilot.state.lon, hold.lat, hold.lon)
        return 0.0
    dist = meters(pilot.state.lat, pilot.state.lon, target.lat, target.lon)
    route = None
    if pilot.phase is PilotPhase.TAXI_IN:
        route = pilot.plan.taxi_in
    elif pilot.phase is PilotPhase.TAXI_OUT:
        route = pilot.plan.taxi_out
    chase = getattr(pilot, "_chase", None)
    if route is None or chase is None:
        return dist
    points = route.points
    index = int(getattr(chase, "index", 0) or 0)
    prev_lat, prev_lon = target.lat, target.lon
    for point in points[index + 1:]:
        dist += meters(prev_lat, prev_lon, point.lat, point.lon)
        prev_lat, prev_lon = point.lat, point.lon
    return dist


def actor_from_pilot(pilot: Pilot, *, other: Optional[Pilot] = None) -> TaxiActor:
    arrival = pilot.phase in (
        PilotPhase.LANDING, PilotPhase.TAXI_IN, PilotPhase.ARRIVED,
    ) or (
        str(pilot.plan.arrival_airport or "").upper()
        == str(pilot.plan.departure_airport or "").upper()
        and pilot.phase in (PilotPhase.TAXI_IN, PilotPhase.LANDING)
    )
    if pilot.phase in (PilotPhase.TAXI_IN, PilotPhase.LANDING):
        arrival = True
    if pilot.phase in (PilotPhase.TAXI_OUT, PilotPhase.PUSHBACK, PilotPhase.LINEUP):
        arrival = False
    gap = 1e9
    if other is not None:
        gap = meters(pilot.state.lat, pilot.state.lon, other.state.lat, other.state.lon)
    # Проехать можно, если после остановки другого остаётся карман или путь свободен.
    can_pass = gap >= YIELD_POCKET_M or pilot.state.gs_kt > STILL_KT
    return TaxiActor(
        ident=pilot.plan.ident,
        callsign=pilot.plan.callsign,
        arrival=arrival,
        lat=float(pilot.state.lat),
        lon=float(pilot.state.lon),
        gs_kt=float(pilot.state.gs_kt),
        remaining_m=remaining_to_goal(pilot),
        can_pass_if_other_waits=can_pass,
        vacating=pilot.phase in (PilotPhase.LANDING, PilotPhase.TAXI_IN),
    )


def actor_from_player(contact: TrafficContact, *, callsign: str = "player") -> TaxiActor:
    return TaxiActor(
        ident=PLAYER_IDENT,
        callsign=callsign or PLAYER_IDENT,
        arrival=False,
        lat=float(contact.lat),
        lon=float(contact.lon),
        gs_kt=float(contact.gs_kt),
        remaining_m=0.0,
        can_pass_if_other_waits=contact.gs_kt <= STILL_KT,
        is_player=True,
    )


def pick_priority(
    actors: Sequence[TaxiActor],
    *,
    seed: int = 0,
    player_keeps_priority: bool = True,
) -> Optional[TaxiActor]:
    """Кто получает право проезда. ``None``, если выбирать не из кого."""
    members = [item for item in actors if item is not None]
    if not members:
        return None
    if len(members) == 1:
        return members[0]

    def rank(item: TaxiActor) -> tuple:
        player = 1 if item.is_player and player_keeps_priority else 0
        can_pass = 1 if item.can_pass_if_other_waits else 0
        arrival = 1 if item.arrival or item.vacating else 0
        # Ближе к цели — выше. Жребий только при равенстве.
        lot = _session_lot(seed, item.ident)
        return (player, can_pass, arrival, -item.remaining_m, lot)

    return max(members, key=rank)


def pick_yielder(actors: Sequence[TaxiActor], winner: TaxiActor) -> Optional[TaxiActor]:
    others = [item for item in actors if item.ident != winner.ident]
    if not others:
        return None
    # Уступает тот, кому сложнее проехать и кто дальше от цели.
    return max(others, key=lambda item: (not item.can_pass_if_other_waits, item.remaining_m, item.ident))


def deadlock_groups(holds: dict) -> list[list[str]]:
    """Пары встречных и циклы ожиданий. ``holds`` — ident → blocker."""
    graph = {ident: blocker for ident, blocker in holds.items() if blocker}
    groups: list[list[str]] = []
    seen: set[str] = set()
    for start, blocker in graph.items():
        if start in seen:
            continue
        if graph.get(blocker) == start:
            if blocker not in seen:
                groups.append([start, blocker])
            seen.add(start)
            seen.add(blocker)
            continue
        chain = [start]
        cur = start
        local = {start}
        while cur in graph:
            nxt = graph[cur]
            if nxt in local:
                cycle = chain[chain.index(nxt):]
                if len(cycle) >= 2:
                    groups.append(cycle)
                    seen.update(cycle)
                break
            if nxt not in graph:
                break
            chain.append(nxt)
            local.add(nxt)
            cur = nxt
    return groups


def _session_lot(seed: int, ident: str) -> int:
    mix = int(seed or 0) & 0xFFFFFFFF
    for char in str(ident):
        mix = (mix * 33 + ord(char)) & 0xFFFFFFFF
    return mix


def player_is_idle(*, gs_kt: float, taxi_cleared: bool, pushback_cleared: bool) -> bool:
    """Игрок не едет. Разрешение само по себе не считается движением, если стоит."""
    if gs_kt > STILL_KT:
        return False
    if taxi_cleared or pushback_cleared:
        # Стоит после разрешения — всё ещё не двигается.
        return True
    return True


def player_keeps_priority(*, gs_kt: float, taxi_cleared: bool, pushback_cleared: bool) -> bool:
    """Приоритет игрока, пока он едет по разрешению."""
    moving = gs_kt > STILL_KT
    cleared = bool(taxi_cleared or pushback_cleared)
    return bool(moving and cleared)
