"""Эшелонирование AI-трафика: дистанция на рулении, узлы, ВПП и финал.

Менеджер перед шагом смотрит все борта и самолёт игрока. На земле ведомый
замедляется и встаёт через ``separation_hold``: кинематика сама гасит
скорость, курсор маршрута не прыгает. Узел или участок, где уже стоит
чужой борт, не занимается. На пересечении проходит один, остальные ждут;
если ожидания замкнулись в круг, младший по приоритету остаётся, старший
едет. На финале при занятой ВПП борт уходит на второй круг. Дистанцию
``final_separation_km`` держит очередь посадки. Самолёт игрока — такой же участник:
его не двигаем, но дистанцию, узлы, пересечения и полосу он занимает.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from ..airspace import angle_diff, bearing_deg, destination
from ..navdata.trajectory import regional_variation
from .pilot import Pilot, PilotPhase
from .route import meters

log = logging.getLogger(__name__)

PLAYER_IDENT = "player"
DEFAULT_FINAL_SEPARATION_KM = 5.0
MIN_FINAL_SEPARATION_KM = 0.5
MAX_FINAL_SEPARATION_KM = 30.0

# 20 узлов и тормоз 1.5 уз/с: до остановки около 70 м. Запас держит нос
# позади хвоста, а не в нём. Возобновление чуть дальше, чтобы не дёргаться.
FOLLOW_STOP_M = 115.0
FOLLOW_RESUME_M = 145.0
FOLLOW_SLOW_M = 200.0
FOLLOW_CONE_DEG = 50.0
# Чужая точка ближе этого уже занята. Свой борт встаёт, не доезжая.
NODE_OCCUPY_M = 38.0
NODE_HOLD_M = 70.0
INTERSECTION_M = 55.0
INTERSECTION_HOLD_M = 90.0
HEAD_ON_M = 180.0
HEAD_ON_CONE_DEG = 55.0
# Жёсткий пузырь: ближе этого борт не продолжает сближение.
# 20 узлов и тормоз 1.5 уз/с не успевают в 52 м, если встречный ещё катится.
BUBBLE_M = 100.0
BUBBLE_RESUME_M = 120.0
BUBBLE_SLOW_M = 160.0
BUBBLE_HARD_M = 55.0
# Если круг ожидания замер, старший едет только когда до блокера ещё есть место.
DEADLOCK_RELEASE_M = 62.0
# После разрыва круга старший держит право проезда, младший стоит: иначе
# следующий тик снова ставит то же удержание и круг замыкается.
DEADLOCK_GO_S = 14.0
DEADLOCK_CLEAR_M = 48.0
COLLISION_SAFE_M = 32.0
# Ниже этого зазора борт не продолжает сближение даже при праве проезда.
HARD_GAP_M = 30.0
CORRIDOR_ENTRY_M = 75.0
# Половина широкой ВПП плюс запас. Длина, если её не передали.
RUNWAY_HALF_WIDTH_M = 45.0
RUNWAY_DEFAULT_LENGTH_M = 3600.0
RUNWAY_END_MARGIN_M = 60.0
FINAL_WINDOW_KM = 24.0
FINAL_HEADING_DEG = 35.0
FINAL_CORRIDOR_DEG = 40.0
# Ниже этой путевой борт на земле считается стоящим.
STILL_KT = 1.2
# Стоящий на рулении дольше этого — уже не обычная очередь у развилки.
STUCK_WAIT_S = 75.0
# Крайний срок: борт снимаем, чтобы не держать рулёжку всю сессию.
STUCK_DESPAWN_S = 300.0
# Занятая ВПП уводит на второй круг только на короткой прямой:
# дальше вылет ещё успевает освободить полосу.
RUNWAY_GO_AROUND_M = 6500.0

_GROUND_PHASES = frozenset({
    PilotPhase.PARKED,
    PilotPhase.PUSHBACK,
    PilotPhase.TAXI_OUT,
    PilotPhase.LINEUP,
    PilotPhase.TAKEOFF,
    PilotPhase.LANDING,
    PilotPhase.TAXI_IN,
    PilotPhase.ARRIVED,
})
_TAXI_PHASES = frozenset({
    PilotPhase.PUSHBACK,
    PilotPhase.TAXI_OUT,
    PilotPhase.LINEUP,
    PilotPhase.TAXI_IN,
})
_APPROACH_PHASES = frozenset({PilotPhase.APPROACH, PilotPhase.LANDING})
_RUNWAY_PHASES = frozenset({
    PilotPhase.LINEUP, PilotPhase.TAKEOFF, PilotPhase.LANDING,
})
_PARKED_PHASES = frozenset({PilotPhase.PARKED, PilotPhase.ARRIVED})


def normalize_final_separation_km(value) -> float:
    """Километры на финале. Пустое, нечисло и выход из 0.5…30 дают 5."""
    if value is None or isinstance(value, bool):
        return DEFAULT_FINAL_SEPARATION_KM
    try:
        km = float(value)
    except (TypeError, ValueError):
        return DEFAULT_FINAL_SEPARATION_KM
    if not math.isfinite(km):
        return DEFAULT_FINAL_SEPARATION_KM
    if km < MIN_FINAL_SEPARATION_KM or km > MAX_FINAL_SEPARATION_KM:
        return DEFAULT_FINAL_SEPARATION_KM
    return km


def separation_from_traffic(traffic: dict | None) -> "SeparationConfig":
    data = traffic if isinstance(traffic, dict) else {}
    return SeparationConfig(
        final_separation_km=normalize_final_separation_km(data.get("final_separation_km")),
    )


@dataclass(frozen=True, slots=True)
class SeparationConfig:
    final_separation_km: float = DEFAULT_FINAL_SEPARATION_KM

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "final_separation_km",
            normalize_final_separation_km(self.final_separation_km),
        )


@dataclass(frozen=True, slots=True)
class RunwayStrip:
    """Одна полоса: порог, курс посадки и длина. 06C и 24C — одна лента."""

    name: str
    lat: float
    lon: float
    heading_deg: float
    length_m: float = RUNWAY_DEFAULT_LENGTH_M
    opposite_lat: float | None = None
    opposite_lon: float | None = None

    def other_end(self) -> tuple[float, float]:
        if self.opposite_lat is not None and self.opposite_lon is not None:
            return float(self.opposite_lat), float(self.opposite_lon)
        return destination(self.lat, self.lon, self.heading_deg, self.length_m / 1000.0)


@dataclass(slots=True)
class TrafficContact:
    """Снимок участника на один тик. Игрок фазы не имеет."""

    ident: str
    lat: float
    lon: float
    heading_deg: float
    gs_kt: float
    on_ground: bool
    alt_ft: float = 0.0
    phase: PilotPhase | None = None
    runway: str = ""
    is_player: bool = False
    vacating: bool = False


@dataclass
class _Hold:
    ident: str
    blocker: str
    reason: str


class Separation:
    """Один расчёт на тик менеджера. Состояние — гистерезис дистанции и ожидание."""

    def __init__(
        self,
        config: SeparationConfig | None = None,
        *,
        taxi_network=None,
        runways: Sequence[RunwayStrip] = (),
        taxi_router=None,
    ) -> None:
        self.config = config if config is not None else SeparationConfig()
        self.taxi_network = taxi_network
        self.taxi_router = taxi_router
        self.runways = tuple(runways)
        self._held: set[str] = set()
        self._wait_s: dict[str, float] = {}
        self._hold_s: dict[str, float] = {}
        self._hold_why: dict[str, tuple[str, str]] = {}
        self._stopped_s: dict[str, float] = {}
        self._degree: dict[int, int] = {}
        self._nodes: list[tuple[int, float, float]] = []
        self._edges: list[tuple[int, int, float, float, float, float, str]] = []
        self._claim: dict[str, tuple[str, int]] = {}
        self._t = 0.0
        self._go_until: dict[str, float] = {}
        self._yield_until: dict[str, tuple[str, float]] = {}
        self._corridors: list[tuple[int, ...]] = []
        self._edge_corridor: dict[tuple[int, int], int] = {}
        self._rerouted_at: dict[str, float] = {}
        self._hold_note: dict[str, tuple[str, str, str]] = {}
        self._corridor_claim: dict[int, tuple[str, int]] = {}
        self._player_yield_to = ""
        self._priority_over: dict[str, set[str]] = {}
        self._holds_now: dict[str, _Hold] = {}
        self._active_strips: tuple = ()
        if taxi_network is not None:
            self._index_network(taxi_network)

    @property
    def final_separation_km(self) -> float:
        return self.config.final_separation_km

    def set_taxi_network(self, taxi_network) -> None:
        self.taxi_network = taxi_network
        self._index_network(taxi_network)

    def set_taxi_router(self, taxi_router) -> None:
        self.taxi_router = taxi_router
        network = getattr(taxi_router, "network", None)
        if network is not None:
            self.set_taxi_network(network)

    def set_runways(self, runways: Sequence[RunwayStrip]) -> None:
        """Полосы аэродрома. 06L/24R — одна лента, 06C и 06R — соседние."""
        self.runways = tuple(runways or ())

    def apply(self, pilots: Sequence[Pilot], player: TrafficContact | None, dt: float) -> None:
        """Выставить удержания и уходы. Пилотов ещё не шагает."""
        self._t += max(0.0, float(dt))
        self._expire_passage()
        contacts = [_contact_from_pilot(pilot) for pilot in pilots]
        if player is not None and _player_present(player):
            contacts.append(player)
        strips = self._strips(pilots)
        self._active_strips = strips
        if not hasattr(self, "_active_strips"):
            self._active_strips = ()
        self._air(pilots, contacts, strips)
        self._ground(pilots, contacts, dt)

    def _index_network(self, network) -> None:
        self._degree = {}
        self._nodes = []
        self._edges = []
        self._corridors = []
        self._edge_corridor = {}
        self._corridor_claim = {}
        if network is None:
            return
        nodes = getattr(network, "nodes", {}) or {}
        for node_id, node in nodes.items():
            self._nodes.append((int(node_id), float(node.lat), float(node.lon)))
            outgoing = network.outgoing(node_id) if hasattr(network, "outgoing") else ()
            ends = {link.end_id for link in outgoing}
            self._degree[int(node_id)] = len(ends)
        seen = set()
        for edge in getattr(network, "edges", ()) or ():
            start = nodes.get(edge.start_id)
            end = nodes.get(edge.end_id)
            if start is None or end is None:
                continue
            key = (min(edge.start_id, edge.end_id), max(edge.start_id, edge.end_id))
            if key in seen:
                continue
            seen.add(key)
            self._edges.append((
                int(edge.start_id), int(edge.end_id),
                float(start.lat), float(start.lon), float(end.lat), float(end.lon),
                str(edge.name or ""),
            ))
        self._build_corridors(network)

    def _build_corridors(self, network) -> None:
        """Однопутный коридор — цепочка рёбер между узлами степени не 2."""
        neighbors: dict[int, set[int]] = {}
        for edge in getattr(network, "edges", ()) or ():
            if getattr(edge, "kind", "") == "runway":
                continue
            neighbors.setdefault(int(edge.start_id), set()).add(int(edge.end_id))
            neighbors.setdefault(int(edge.end_id), set()).add(int(edge.start_id))
        junctions = {node_id for node_id, linked in neighbors.items() if len(linked) != 2}
        seen: set[tuple[int, int]] = set()
        for start in junctions:
            for nxt in neighbors.get(start, ()):
                edge_key = (min(start, nxt), max(start, nxt))
                if edge_key in seen:
                    continue
                chain = [start, nxt]
                seen.add(edge_key)
                prev, cur = start, nxt
                while cur not in junctions:
                    onward = [node for node in neighbors.get(cur, ()) if node != prev]
                    if len(onward) != 1:
                        break
                    prev, cur = cur, onward[0]
                    seen.add((min(prev, cur), max(prev, cur)))
                    chain.append(cur)
                corridor_id = len(self._corridors)
                self._corridors.append(tuple(chain))
                for left, right in zip(chain, chain[1:]):
                    self._edge_corridor[(min(left, right), max(left, right))] = corridor_id

    def _on_any_runway(self, contact: TrafficContact) -> bool:
        strips = getattr(self, "_active_strips", ()) or self.runways
        return any(_near_strip(contact, strip) for strip in strips)

    def _strips(self, pilots: Sequence[Pilot]) -> tuple[RunwayStrip, ...]:
        if self.runways:
            return self.runways
        found: dict[str, RunwayStrip] = {}
        for pilot in pilots:
            dep = pilot.plan.departure_runway
            arr = pilot.plan.arrival_runway
            pair = meters(dep.lat, dep.lon, arr.lat, arr.lon) > 500.0 and _same_runway(dep.name, arr.name)
            for runway, other in ((arr, dep if pair else None), (dep, arr if pair else None)):
                key = _runway_family(runway.name)
                if key in found:
                    continue
                found[key] = RunwayStrip(
                    runway.name, runway.lat, runway.lon, runway.heading_deg,
                    length_m=(
                        meters(runway.lat, runway.lon, other.lat, other.lon)
                        if other is not None else RUNWAY_DEFAULT_LENGTH_M
                    ),
                    opposite_lat=None if other is None else other.lat,
                    opposite_lon=None if other is None else other.lon,
                )
        return tuple(found.values())

    def _air(self, pilots: Sequence[Pilot], contacts: Sequence[TrafficContact],
             strips: Sequence[RunwayStrip]) -> None:
        by_ident = {contact.ident: contact for contact in contacts}
        for pilot in pilots:
            if pilot.phase not in _APPROACH_PHASES or pilot.state.on_ground:
                continue
            if getattr(pilot, "_going_around", False):
                continue
            strip = _strip_for(pilot.plan.arrival_runway.name, strips)
            if strip is None:
                strip = RunwayStrip(
                    pilot.plan.arrival_runway.name,
                    pilot.plan.arrival_runway.lat,
                    pilot.plan.arrival_runway.lon,
                    pilot.plan.arrival_runway.heading_deg,
                )
            me = by_ident[pilot.plan.ident]
            if not _on_final(me, strip) and meters(
                me.lat, me.lon, strip.lat, strip.lon,
            ) > FINAL_WINDOW_KM * 1000.0:
                continue
            if _runway_busy(strip, contacts, ignore=me.ident):
                # Дальняя прямая ещё может дождаться освобождения. Уход — у порога.
                # Дистанцию на прямой держит очередь: без посадки борт уйдёт на ВПР.
                if meters(me.lat, me.lon, strip.lat, strip.lon) <= 4500.0:
                    pilot.go_around("ВПП занята")
                continue
            # Мало дистанции само по себе на второй круг не уводит.

    def _ground(self, pilots: Sequence[Pilot], contacts: Sequence[TrafficContact],
                dt: float) -> None:
        ground = [contact for contact in contacts if contact.on_ground]
        self._refresh_claims(ground)
        by_ident = {pilot.plan.ident: pilot for pilot in pilots}
        holds: dict[str, _Hold] = {}
        follow_gs: dict[str, float] = {}

        for pilot in pilots:
            ident = pilot.plan.ident
            if pilot.phase not in _TAXI_PHASES and not (
                pilot.phase is PilotPhase.TAKEOFF and pilot.state.on_ground
            ):
                pilot.set_separation(hold=False, follow_gs_kt=None)
                self._held.discard(ident)
                self._wait_s.pop(ident, None)
                self._hold_s.pop(ident, None)
                self._hold_why.pop(ident, None)
                self._stopped_s.pop(ident, None)
                continue
            me = next((contact for contact in ground if contact.ident == ident), None)
            if me is None:
                pilot.set_separation(hold=False, follow_gs_kt=None)
                self._held.discard(ident)
                self._wait_s.pop(ident, None)
                self._hold_s.pop(ident, None)
                self._hold_why.pop(ident, None)
                self._stopped_s.pop(ident, None)
                continue
            hold, blocker, reason, slow = self._ground_for(pilot, me, ground)
            # Исполнительный уже выехал: встречный на РД не должен держать его
            # на месте, иначе резерв ВПП запирает посадку.
            if (
                hold
                and pilot.phase is PilotPhase.LINEUP
                and reason != "gap"
                and blocker
            ):
                other = by_ident.get(blocker)
                if other is None or meters(me.lat, me.lon, other.state.lat, other.state.lon) >= HARD_GAP_M:
                    hold = False
            if hold:
                holds[ident] = _Hold(ident, blocker, reason)
            elif slow is not None:
                follow_gs[ident] = slow

        self._clear_node_for_vacating(holds, ground, by_ident)
        self._break_deadlocks(holds, ground, by_ident)
        self._apply_passage(holds, ground)
        self._enforce_hard_gap(holds, ground, by_ident)
        self._reroute_stuck(holds, ground, by_ident)
        self._holds_now = dict(holds)
        self._log_holds(holds, by_ident)

        step = max(0.0, float(dt))
        for pilot in pilots:
            ident = pilot.plan.ident
            if ident in holds:
                self._held.add(ident)
                self._wait_s[ident] = self._wait_s.get(ident, 0.0) + step
                self._hold_s[ident] = self._hold_s.get(ident, 0.0) + step
                hold = holds[ident]
                self._hold_why[ident] = (hold.blocker, hold.reason)
                if pilot.state.gs_kt <= STILL_KT:
                    self._stopped_s[ident] = self._stopped_s.get(ident, 0.0) + step
                else:
                    self._stopped_s.pop(ident, None)
                pilot.set_separation(hold=True, follow_gs_kt=None)
            elif ident in self._go_until:
                # На разъезде старший идёт медленно: уступивший уже стоит рядом.
                self._held.discard(ident)
                self._hold_s.pop(ident, None)
                self._hold_why.pop(ident, None)
                if pilot.state.gs_kt > STILL_KT:
                    self._stopped_s.pop(ident, None)
                pilot.set_separation(hold=False, follow_gs_kt=pilot.performance.taxi_slow_kt)
            elif ident in follow_gs:
                # Замедление за лидером — не стоянка. Крайний срок снятия
                # считает только полную остановку separation_hold.
                self._held.discard(ident)
                # Прежний смысл _wait_s: и удержание, и медленное следование.
                # Перестроение маршрута смотрит на это время.
                self._wait_s[ident] = self._wait_s.get(ident, 0.0) + step
                self._hold_s.pop(ident, None)
                self._hold_why.pop(ident, None)
                self._stopped_s.pop(ident, None)
                pilot.set_separation(hold=False, follow_gs_kt=follow_gs[ident])
            elif pilot.phase in _TAXI_PHASES or (
                pilot.phase is PilotPhase.TAKEOFF and pilot.state.on_ground
            ):
                self._held.discard(ident)
                self._wait_s.pop(ident, None)
                self._hold_s.pop(ident, None)
                # Короткий сброс hold не обнуляет стоянку: иначе взаимная
                # остановка мигает и не доходит до крайнего срока.
                if pilot.state.gs_kt > STILL_KT:
                    self._hold_why.pop(ident, None)
                    self._stopped_s.pop(ident, None)
                pilot.set_separation(hold=False, follow_gs_kt=None)
        live = {pilot.plan.ident for pilot in pilots}
        for stale in [ident for ident in list(self._hold_s) + list(self._stopped_s) if ident not in live]:
            self._hold_s.pop(stale, None)
            self._hold_why.pop(stale, None)
            self._wait_s.pop(stale, None)
            self._stopped_s.pop(stale, None)

    def _ground_for(
        self,
        pilot: Pilot,
        me: TrafficContact,
        ground: Sequence[TrafficContact],
    ) -> tuple[bool, str, str, float | None]:
        target = pilot.taxi_target()
        # Пока прилёт ещё на полосе, коридор и встречный не останавливают сход:
        # иначе борт замирает на ВПП и запирает посадку и взлёт.
        if me.vacating and self._on_any_runway(me):
            leader, gap = _leader_ahead(me, ground)
            if leader is not None and gap < FOLLOW_STOP_M:
                return True, leader.ident, "follow", None
            return False, "", "", None
        # Пока прилёт ещё на перроне, вылет не съезжает со стоянки в тот же коридор.
        if (
            not me.vacating
            and pilot.phase in (PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT)
            and pilot.plan.stand is not None
            and meters(me.lat, me.lon, pilot.plan.stand.lat, pilot.plan.stand.lon) <= 55.0
        ):
            for other in ground:
                if other.ident == me.ident or not other.vacating:
                    continue
                if meters(me.lat, me.lon, other.lat, other.lon) <= 320.0:
                    return True, other.ident, "stand", None
        # Встречный раньше пересечения: иначе круг отпускает старшего в лоб.
        head = _head_on(me, ground)
        if head is None and me.ident in self._held:
            head = _head_on(me, ground, limit_m=HEAD_ON_M + 40.0)
        reserved = self._edge_conflict(me, pilot, ground)
        if reserved is not None and not self._yields_to(me.ident, reserved.ident):
            return True, reserved.ident, "head-on", None
        if head is not None:
            if self._yields_to(me.ident, head.ident):
                head = None
        if head is not None:
            # Пока встречный ещё катится, тормозить должны оба: иначе старший
            # не успевает встать. Когда младший уже стоит, старший едет, пока
            # хватает своего тормозного пути. Иначе две стоянки запирают перрон.
            gap = meters(me.lat, me.lon, head.lat, head.lon)
            other_moving = head.gs_kt > STILL_KT
            i_yield = _priority(me, self._wait_s) < _priority(head, self._wait_s)
            clears = (
                head.vacating
                and head.gs_kt <= STILL_KT
                and _route_opens_gap(pilot, me, head)
            )
            if not clears and (other_moving or i_yield or gap < HEAD_ON_M):
                if not self._yields_to(me.ident, head.ident):
                    return True, head.ident, "head-on", None

        # Дистанция за впереди идущим. Тормоз 1.5 уз/с с 20 узлов — около 70 м.
        leader, gap = _leader_ahead(me, ground)
        resume = FOLLOW_RESUME_M if me.ident in self._held else FOLLOW_STOP_M
        if leader is not None and gap < resume:
            if not self._yields_to(me.ident, leader.ident):
                return True, leader.ident, "follow", None
        slow = None
        if leader is not None and gap < FOLLOW_SLOW_M:
            slow = max(pilot.performance.taxi_slow_kt, min(
                pilot.performance.taxi_kt,
                pilot.performance.taxi_slow_kt + (gap - FOLLOW_STOP_M) / 12.0,
            ))

        # Пузырь: младший встаёт заранее, старший — только если уже близко.
        near, near_gap = _nearest_ground(me, ground)
        bubble = BUBBLE_RESUME_M if me.ident in self._held else BUBBLE_M
        if near is not None and not _other_behind(me, near):
            moving_close = me.gs_kt > STILL_KT and near_gap < BUBBLE_M
            if near_gap < bubble and (
                near_gap < BUBBLE_HARD_M
                or moving_close
                or _priority(me, self._wait_s) < _priority(near, self._wait_s)
            ):
                if not self._yields_to(me.ident, near.ident):
                    return True, near.ident, "bubble", None
            if near_gap < BUBBLE_SLOW_M:
                cap = max(pilot.performance.taxi_slow_kt, min(
                    pilot.performance.taxi_kt,
                    pilot.performance.taxi_slow_kt + (near_gap - BUBBLE_M) / 12.0,
                ))
                slow = cap if slow is None else min(slow, cap)

        # Занятый следующий узел или точка маршрута.
        if target is not None:
            occupant = _occupant_of(target.lat, target.lon, ground, ignore=me.ident)
            if occupant is not None:
                if not self._yields_to(me.ident, occupant.ident):
                    dist = meters(me.lat, me.lon, target.lat, target.lon)
                    if dist <= NODE_HOLD_M or gap_or_inf(me, occupant) < FOLLOW_RESUME_M:
                        return True, occupant.ident, "node", None

        # Занятый участок: чужой борт на отрезке к следующей точке.
        if target is not None:
            blocker = _segment_blocker(me, target.lat, target.lon, ground)
            # На длинном участке едущий лидер в километре не должен держать
            # хвост полной остановкой: ближе 400 м снова работает обычный резерв.
            if blocker is not None and not (
                self.taxi_network is not None
                and blocker.gs_kt > STILL_KT
                and meters(me.lat, me.lon, blocker.lat, blocker.lon) > FOLLOW_SLOW_M
            ):
                if not self._yields_to(me.ident, blocker.ident):
                    return True, blocker.ident, "segment", None

        # ВПП занята — на исполнительный и на полосу не выезжаем.
        if pilot.phase in (PilotPhase.TAXI_OUT, PilotPhase.LINEUP) or (
            pilot.phase is PilotPhase.TAKEOFF and pilot.state.on_ground
            and pilot.state.gs_kt < 30.0
        ):
            strip = self._departure_strip(pilot)
            if strip is not None and _runway_busy(strip, ground, ignore=me.ident):
                if _near_runway_entry(me, strip, target):
                    occupant = _runway_occupant(strip, ground, ignore=me.ident)
                    if occupant is not None:
                        return True, occupant.ident, "runway", None

        # Пересечение: один проходит, остальные ждут.
        junction = self._junction_ahead(me, target)
        if junction is not None:
            rival = self._intersection_rival(me, junction, ground, pilot)
            if rival is not None and not self._yields_to(me.ident, rival.ident):
                return True, rival.ident, "intersection", None

        blocked = self._corridor_blocker(me, pilot, ground)
        if blocked is not None and not self._yields_to(me.ident, blocked.ident):
            return True, blocked.ident, "corridor", None

        # Прилёт освобождает полосу: вылет с пересекающимся курсом ждёт,
        # пока прилетевший не пройдёт общую точку. На одних вылетах этого нет.
        if target is not None and not me.vacating:
            arrival = _vacating_crossing(me, target, ground)
            if arrival is not None and not self._yields_to(me.ident, arrival.ident):
                return True, arrival.ident, "node", None

        return False, "", "", slow

    def _departure_strip(self, pilot: Pilot) -> RunwayStrip | None:
        strips = self._strips((pilot,))
        return _strip_for(pilot.plan.departure_runway.name, strips)

    def _junction_ahead(self, me: TrafficContact, target) -> tuple[float, float] | None:
        if target is not None:
            node_id = self._nearest_node(target.lat, target.lon, NODE_OCCUPY_M)
            if node_id is not None and self._degree.get(node_id, 0) >= 3:
                node = next(item for item in self._nodes if item[0] == node_id)
                return node[1], node[2]
            if self.taxi_network is not None:
                # На графе сквозной узел — не пересечение: иначе каждый
                # попутный участок держит чужой борт как соперника.
                return None
            # Без графа точка, к которой уже едет другой борт с другого курса, —
            # тоже пересечение.
            return target.lat, target.lon
        node_id = self._nearest_node(me.lat, me.lon, INTERSECTION_M)
        if node_id is not None and self._degree.get(node_id, 0) >= 3:
            node = next(item for item in self._nodes if item[0] == node_id)
            return node[1], node[2]
        return None

    def _intersection_rival(
        self,
        me: TrafficContact,
        junction: tuple[float, float],
        ground: Sequence[TrafficContact],
        pilot: Pilot,
    ) -> TrafficContact | None:
        dist_me = meters(me.lat, me.lon, junction[0], junction[1])
        if dist_me > INTERSECTION_HOLD_M:
            return None
        contenders = [me]
        for other in ground:
            if other.ident == me.ident:
                continue
            dist = meters(other.lat, other.lon, junction[0], junction[1])
            if dist > INTERSECTION_HOLD_M:
                continue
            # Попутный на той же рулёжке — это дистанция, не пересечение.
            if angle_diff(me.heading_deg, other.heading_deg) < 35.0 and dist > INTERSECTION_M:
                continue
            approaching = dist <= INTERSECTION_M or _heading_toward(other, junction)
            if approaching:
                contenders.append(other)
        if len(contenders) < 2:
            return None
        winner = max(contenders, key=lambda item: _intersection_rank(item, junction, self._wait_s))
        if winner.ident == me.ident:
            return None
        return winner

    def _edge_conflict(
        self, me: TrafficContact, pilot: Pilot, ground: Sequence[TrafficContact],
    ) -> TrafficContact | None:
        """На двусторонней рулёжке едет одно направление. Встречный ждёт."""
        mine = self._nearest_edge(me)
        target = pilot.taxi_target()
        ahead = None
        if target is not None:
            ahead = self._nearest_edge_at(target.lat, target.lon, me.heading_deg)
        keys = []
        if mine is not None:
            keys.append(mine)
        if ahead is not None and (mine is None or ahead[0] != mine[0]):
            keys.append(ahead)
        for key, direction, name in keys:
            # Участок, а не вся длина РД: иначе стоящий на «B» запирает всю Браво.
            claim_key = f"{key[0]}-{key[1]}"
            claimed = self._claim.get(claim_key)
            if claimed is None:
                continue
            owner, owner_dir = claimed
            if owner == me.ident or owner_dir == direction:
                continue
            blocker = next((item for item in ground if item.ident == owner), None)
            if blocker is None:
                continue
            if meters(me.lat, me.lon, blocker.lat, blocker.lon) > HEAD_ON_M + 40.0:
                continue
            return blocker
        return None

    def _refresh_claims(self, ground: Sequence[TrafficContact]) -> None:
        on_taxiway: dict[str, list[tuple[str, int]]] = {}
        for contact in ground:
            if contact.phase in _PARKED_PHASES:
                continue
            found = self._nearest_edge(contact)
            if found is None:
                continue
            key, direction, name = found
            claim_key = f"{key[0]}-{key[1]}"
            on_taxiway.setdefault(claim_key, []).append((contact.ident, direction))
        kept: dict[str, tuple[str, int]] = {}
        for name, (owner, direction) in self._claim.items():
            if any(ident == owner for ident, _dir in on_taxiway.get(name, ())):
                kept[name] = (owner, direction)
        by_ident = {contact.ident: contact for contact in ground}
        for name, occupants in on_taxiway.items():
            if name not in kept and occupants:
                owner_ident, owner_dir = max(
                    occupants,
                    key=lambda item: _priority(by_ident[item[0]], self._wait_s),
                )
                kept[name] = (owner_ident, owner_dir)
        self._claim = kept

    def _nearest_edge(self, contact: TrafficContact) -> tuple[tuple[int, int], int, str] | None:
        return self._nearest_edge_at(contact.lat, contact.lon, contact.heading_deg)

    def _nearest_edge_at(
        self, lat: float, lon: float, heading: float,
    ) -> tuple[tuple[int, int], int, str] | None:
        best = None
        best_d = 32.0
        for start_id, end_id, lat1, lon1, lat2, lon2, name in self._edges:
            _along, cross = _along_cross(lat, lon, lat1, lon1, lat2, lon2)
            if cross < best_d:
                best_d = cross
                bearing = bearing_deg(lat1, lon1, lat2, lon2)
                direction = 1 if angle_diff(heading, bearing) <= 90.0 else -1
                best = ((min(start_id, end_id), max(start_id, end_id)), direction, name)
        return best

    def _nearest_node(self, lat: float, lon: float, limit_m: float) -> int | None:
        best = None
        best_d = limit_m
        for node_id, nlat, nlon in self._nodes:
            dist = meters(lat, lon, nlat, nlon)
            if dist <= best_d:
                best_d = dist
                best = node_id
        return best

    def _expire_passage(self) -> None:
        self._go_until = {
            ident: until for ident, until in self._go_until.items() if until > self._t
        }
        self._yield_until = {
            ident: item for ident, item in self._yield_until.items() if item[1] > self._t
        }

    def _apply_passage(self, holds: dict[str, _Hold], ground: Sequence[TrafficContact]) -> None:
        """Удержать уступивших и не запирать старшего тем же кругом на следующем тике."""
        by_ident = {contact.ident: contact for contact in ground}
        for ident, (blocker, until) in list(self._yield_until.items()):
            if until <= self._t or ident not in by_ident:
                continue
            holds[ident] = _Hold(ident, blocker, "yield")
        for ident, until in list(self._go_until.items()):
            if until <= self._t or ident not in holds:
                continue
            # Уступивший не получает право проезда в том же окне: иначе двое
            # едут друг в друга, как только оба круга отпустили своих старших.
            if ident in self._yield_until:
                continue
            hold = holds[ident]
            me = by_ident.get(ident)
            blocker = by_ident.get(hold.blocker)
            if me is None:
                holds.pop(ident, None)
                continue
            # Право проезда снимает только удержание перед уступившим.
            # Чужой борт на пути и занятая полоса по-прежнему держат.
            if hold.reason == "runway":
                continue
            if hold.blocker not in self._yield_until and hold.reason != "yield":
                continue
            pilot = None
            if self._gap_breach(me, ground, pilot):
                continue
            holds.pop(ident, None)

    def _break_deadlocks(
        self,
        holds: dict[str, _Hold],
        ground: Sequence[TrafficContact],
        pilots: dict[str, Pilot],
    ) -> None:
        """Круг ожиданий: старший едет, младший стоит. Занятый узел не отдаём."""
        by_ident = {contact.ident: contact for contact in ground}
        changed = True
        guard = 0
        while changed and guard < 8:
            guard += 1
            changed = False
            cycles = _wait_cycles(holds)
            for cycle in cycles:
                members = [by_ident[ident] for ident in cycle if ident in by_ident]
                if len(members) < 2:
                    continue
                frozen = all(item.gs_kt <= STILL_KT for item in members)
                winner = self._pick_cycle_winner(members, holds, by_ident, pilots, frozen)
                if winner is None:
                    continue
                if winner.ident in self._yield_until:
                    continue
                hold = holds.get(winner.ident)
                if hold is None:
                    continue
                until = self._t + DEADLOCK_GO_S
                self._go_until[winner.ident] = until
                for member in members:
                    if member.ident == winner.ident:
                        continue
                    if member.ident in self._go_until:
                        continue
                    self._yield_until[member.ident] = (winner.ident, until)
                    holds[member.ident] = _Hold(member.ident, winner.ident, "yield")
                holds.pop(winner.ident, None)
                changed = True

    def _pick_cycle_winner(
        self,
        members: Sequence[TrafficContact],
        holds: dict[str, _Hold],
        by_ident: dict[str, TrafficContact],
        pilots: dict[str, Pilot],
        frozen: bool,
    ) -> TrafficContact | None:
        ranked = sorted(members, key=lambda item: _priority(item, self._wait_s), reverse=True)
        for candidate in ranked:
            if self._can_take_passage(candidate, members, holds, by_ident, pilots, frozen):
                return candidate
        return None

    def _can_take_passage(
        self,
        winner: TrafficContact,
        members: Sequence[TrafficContact],
        holds: dict[str, _Hold],
        by_ident: dict[str, TrafficContact],
        pilots: dict[str, Pilot],
        frozen: bool,
    ) -> bool:
        hold = holds.get(winner.ident)
        if hold is None:
            return False
        pilot = pilots.get(winner.ident)
        others = [item for item in members if item.ident != winner.ident]
        blocker = by_ident.get(hold.blocker)
        if blocker is not None and blocker not in others:
            others.append(blocker)
        for other in others:
            min_gap, _end_gap = _route_clearance(pilot, winner, other)
            if min_gap < COLLISION_SAFE_M:
                return False
        return True

    def _log_holds(self, holds: dict[str, _Hold], pilots: dict[str, Pilot]) -> None:
        current = {}
        for ident, hold in holds.items():
            pilot = pilots.get(ident)
            callsign = pilot.plan.callsign if pilot is not None else ident
            blocker = pilots.get(hold.blocker)
            blocker_cs = blocker.plan.callsign if blocker is not None else (hold.blocker or "-")
            segment = ""
            if pilot is not None:
                target = pilot.taxi_target()
                segment = str(getattr(target, "name", "") or "")
            note = (callsign, segment, blocker_cs, hold.reason)
            current[ident] = note
            prev = self._hold_note.get(ident)
            if prev != note:
                log.info(
                    "AI стоит: %s, участок %s, ждёт %s, причина %s",
                    callsign, segment or "-", blocker_cs, hold.reason,
                )
        self._hold_note = current

    def stuck_idents(self, limit_s: float = STUCK_DESPAWN_S) -> list[str]:
        """Борта, которые стоят в separation дольше крайнего срока.

        Считаем время стоянки, а не непрерывный hold: удержание может
        мигнуть на тик, и взаимная остановка иначе не доходит до срока.
        """
        limit = float(limit_s)
        found = []
        for ident, waited in self._stopped_s.items():
            if waited >= limit:
                found.append(ident)
        return found

    def hold_info(self, ident: str) -> tuple[str, str]:
        """Кого ждёт борт и почему. Пустая пара — удержания нет."""
        return self._hold_why.get(ident, ("", ""))

    def current_holds(self) -> dict[str, tuple[str, str]]:
        """Снимок удержаний: ident → (кого ждёт, причина)."""
        return {
            ident: (hold.blocker, hold.reason)
            for ident, hold in self._holds_now.items()
        }

    def wait_seconds(self, ident: str) -> float:
        return float(self._stopped_s.get(ident, 0.0) or self._hold_s.get(ident, 0.0))

    def set_player_yield(self, winner_ident: str) -> None:
        """Игрок уступает названному AI: эшелонирование больше не держит этот борт из‑за игрока."""
        self._player_yield_to = str(winner_ident or "")

    def clear_player_yield(self) -> None:
        self._player_yield_to = ""

    def player_yielding_to(self) -> str:
        return self._player_yield_to

    def grant_priority(self, winner: str, yielder: str) -> None:
        """Победитель едет, даже если эшелонирование ещё видит уступающего."""
        self._priority_over.setdefault(str(winner), set()).add(str(yielder))

    def clear_priority(self, winner: str = "", yielder: str = "") -> None:
        if winner and yielder:
            held = self._priority_over.get(str(winner))
            if held is not None:
                held.discard(str(yielder))
                if not held:
                    self._priority_over.pop(str(winner), None)
            return
        if winner:
            self._priority_over.pop(str(winner), None)
        else:
            self._priority_over.clear()

    def _yields_to(self, me: str, other: str) -> bool:
        if self._player_yield_to == me and other == PLAYER_IDENT:
            return True
        return str(other) in self._priority_over.get(me, ())

    def _corridor_direction(self, contact: TrafficContact, corridor_id: int, pilot: Pilot | None = None) -> int:
        chain = self._corridors[corridor_id]
        if len(chain) < 2:
            return 1
        start = next((item for item in self._nodes if item[0] == chain[0]), None)
        end = next((item for item in self._nodes if item[0] == chain[-1]), None)
        if start is None or end is None:
            return 1
        along = bearing_deg(start[1], start[2], end[1], end[2])
        heading = contact.heading_deg
        if pilot is not None:
            target = pilot.taxi_target()
            if target is not None:
                heading = bearing_deg(contact.lat, contact.lon, target.lat, target.lon)
        return 1 if angle_diff(heading, along) <= 90.0 else -1

    def _refresh_corridor_claims(self, ground: Sequence[TrafficContact]) -> None:
        live = {contact.ident: contact for contact in ground}
        kept: dict[int, tuple[str, int]] = {}
        for corridor_id, (owner, direction) in self._corridor_claim.items():
            contact = live.get(owner)
            if contact is None:
                continue
            here = self._corridor_of(contact)
            if here == corridor_id:
                kept[corridor_id] = (owner, direction)
                continue
            # Резерв на входе держим, пока борт ещё рядом с торцом коридора.
            if corridor_id < len(self._corridors):
                chain = self._corridors[corridor_id]
                for node_id in (chain[0], chain[-1]):
                    node = next((item for item in self._nodes if item[0] == node_id), None)
                    if node is not None and meters(contact.lat, contact.lon, node[1], node[2]) <= CORRIDOR_ENTRY_M + 20.0:
                        kept[corridor_id] = (owner, direction)
                        break
        self._corridor_claim = kept

    def _corridor_of(self, contact: TrafficContact) -> int | None:
        found = self._nearest_edge(contact)
        if found is None:
            return None
        key, _direction, _name = found
        return self._edge_corridor.get(key)

    def _corridor_blocker(
        self, me: TrafficContact, pilot: Pilot, ground: Sequence[TrafficContact],
    ) -> TrafficContact | None:
        """Не въезжать в коридор, где уже есть встречный или стоящий борт."""
        if not self._corridors:
            return None
        mine = self._corridor_of(me)
        target = pilot.taxi_target()
        ahead = None
        if target is not None:
            ahead_edge = self._nearest_edge_at(target.lat, target.lon, me.heading_deg)
            if ahead_edge is not None:
                ahead = self._edge_corridor.get(ahead_edge[0])
        wanted = mine if mine is not None else ahead
        if wanted is None:
            return None
        # На входе в чужой коридор ждём снаружи, а не внутри узкого участка.
        entering = mine != wanted
        if entering:
            chain = self._corridors[wanted]
            ends = (chain[0], chain[-1])
            near_entry = False
            for node_id in ends:
                node = next((item for item in self._nodes if item[0] == node_id), None)
                if node is not None and meters(me.lat, me.lon, node[1], node[2]) <= CORRIDOR_ENTRY_M:
                    near_entry = True
                    break
            if not near_entry and mine is None:
                # Стоянка ещё не на графе: коридор первой точки уже резервируем.
                near_entry = True
            if not near_entry:
                return None
        for other in ground:
            if other.ident == me.ident:
                continue
            if other.phase in (PilotPhase.LINEUP, PilotPhase.TAKEOFF, PilotPhase.LANDING):
                continue
            if other.phase in _PARKED_PHASES:
                continue
            other_corridor = self._corridor_of(other)
            if other_corridor != wanted:
                continue
            opposite = angle_diff(me.heading_deg, other.heading_deg) >= 120.0
            gap = meters(me.lat, me.lon, other.lat, other.lon)
            if entering and opposite and self._corridor_of(other) == wanted:
                return other
            if opposite and (not entering or gap < HEAD_ON_M):
                return other
            if entering and other.gs_kt <= STILL_KT and gap < FOLLOW_STOP_M:
                return other
            if entering and gap < FOLLOW_STOP_M:
                return other
        return None

    def _stop_distance_m(self, gs_kt: float) -> float:
        speed = max(0.0, float(gs_kt)) * 0.514444
        brake = 1.5 * 0.514444
        if brake <= 0.0:
            return 0.0
        return speed * speed / (2.0 * brake)

    def _gap_breach(
        self, me: TrafficContact, ground: Sequence[TrafficContact], pilot: Pilot | None = None,
    ) -> bool:
        margin = 0.0 if me.gs_kt <= STILL_KT else self._stop_distance_m(me.gs_kt) + 12.0
        limit = HARD_GAP_M + margin
        for other in ground:
            if other.ident == me.ident:
                continue
            gap = meters(me.lat, me.lon, other.lat, other.lon)
            if gap >= limit:
                continue
            bearing = bearing_deg(me.lat, me.lon, other.lat, other.lon)
            ahead = angle_diff(bearing, me.heading_deg) <= 120.0
            if not ahead and gap >= HARD_GAP_M:
                continue
            if gap < HARD_GAP_M and pilot is not None and _route_opens_gap(pilot, me, other):
                continue
            if pilot is not None and getattr(pilot, "back_taxi", False) and gap >= 24.0:
                continue
            # Соседняя стоянка бывает ближе 30 м, и последняя прямая к своему
            # месту проходит рядом с уже стоящим бортом. Чужое занятое место
            # не запирает заруливание, если само место свободно и касания нет.
            if (
                pilot is not None
                and pilot.phase is PilotPhase.TAXI_IN
                and other.phase in _PARKED_PHASES
                and gap >= 10.0
            ):
                goal = pilot.taxi_target() or pilot.plan.arrival_stand
                if goal is not None and meters(other.lat, other.lon, goal.lat, goal.lon) >= 25.0:
                    continue
            # Игрок стоит и уступил: жёсткий пол не держит борт вечно, если зазор ещё есть.
            if (
                other.ident == PLAYER_IDENT
                and other.gs_kt <= STILL_KT
                and self._yields_to(me.ident, PLAYER_IDENT)
                and gap >= 18.0
            ):
                continue
            # Победитель взаимной стоянки: второй стоит и уступил, зазор уже не схлопывается.
            if (
                other.gs_kt <= STILL_KT
                and me.gs_kt <= STILL_KT
                and gap >= 24.0
                and other.ident in self._priority_over.get(me.ident, ())
            ):
                continue
            if ahead or gap < HARD_GAP_M:
                return True
        return False

    def _enforce_hard_gap(
        self, holds: dict[str, _Hold], ground: Sequence[TrafficContact], pilots: dict[str, Pilot],
    ) -> None:
        """Пол не ниже 30 м: право проезда его не снимает."""
        for me in ground:
            if me.ident == PLAYER_IDENT:
                continue
            pilot = pilots.get(me.ident)
            if not self._gap_breach(me, ground, pilot):
                continue
            near, _gap = _nearest_ground(me, ground)
            blocker = "" if near is None else near.ident
            holds[me.ident] = _Hold(me.ident, blocker, "gap")
            self._go_until.pop(me.ident, None)

    def _clear_node_for_vacating(
        self,
        holds: dict[str, _Hold],
        ground: Sequence[TrafficContact],
        pilots: dict[str, Pilot],
    ) -> None:
        """Стоящий вылет съезжает с узла, если прилёт ждёт эту точку и путь расходится."""
        for arrival in ground:
            if not arrival.vacating:
                continue
            pilot = pilots.get(arrival.ident)
            if pilot is None:
                continue
            target = pilot.taxi_target()
            if target is None:
                continue
            occupant_contact = _occupant_of(target.lat, target.lon, ground, ignore=arrival.ident)
            if occupant_contact is None or occupant_contact.vacating:
                continue
            if occupant_contact.gs_kt > STILL_KT or occupant_contact.ident not in holds:
                continue
            occupant = pilots.get(occupant_contact.ident)
            if occupant is None or not _route_keeps_floor(occupant, occupant_contact, ground):
                continue
            until = self._t + 8.0
            holds.pop(occupant_contact.ident, None)
            self._go_until[occupant_contact.ident] = until
            self._yield_until[arrival.ident] = (occupant_contact.ident, until)
            holds[arrival.ident] = _Hold(arrival.ident, occupant_contact.ident, "yield")

    def _reroute_stuck(
        self,
        holds: dict[str, _Hold],
        ground: Sequence[TrafficContact],
        pilots: dict[str, Pilot],
    ) -> None:
        if self.taxi_router is None:
            return
        by_ident = {contact.ident: contact for contact in ground}
        frozen = [
            ident for ident, hold in holds.items()
            if ident in by_ident and by_ident[ident].gs_kt <= STILL_KT
            and self._wait_s.get(ident, 0.0) >= 8.0
        ]
        if len(frozen) < 2:
            return
        cycles = _wait_cycles(holds)
        stuck = {ident for cycle in cycles for ident in cycle}
        stuck.update(frozen)
        for ident in sorted(stuck, key=lambda item: _priority(by_ident[item], self._wait_s)):
            if self._t - self._rerouted_at.get(ident, -1e9) < 20.0:
                continue
            pilot = pilots.get(ident)
            me = by_ident.get(ident)
            if pilot is None or me is None:
                continue
            if self._reroute_pilot(pilot, me, ground):
                self._rerouted_at[ident] = self._t
                holds.pop(ident, None)
                break

    def _reroute_pilot(self, pilot: Pilot, me: TrafficContact, ground: Sequence[TrafficContact]) -> bool:
        router = self.taxi_router
        if router is None:
            return False
        avoid = set()
        for other in ground:
            if other.ident == me.ident:
                continue
            node_id = self._nearest_node(other.lat, other.lon, 55.0)
            if node_id is not None:
                avoid.add(node_id)
            corridor = self._corridor_of(other)
            if corridor is not None:
                avoid.update(self._corridors[corridor])
        start = self._nearest_node(me.lat, me.lon, 80.0)
        if start is None:
            return False
        avoid.discard(start)
        route = None
        arrival = pilot.phase is PilotPhase.TAXI_IN
        try:
            if arrival:
                stand = pilot.plan.arrival_stand.name
                route = router.to_stand(
                    start, stand, arrival_runway=pilot.plan.arrival_runway.name, avoid_nodes=avoid,
                )
            elif pilot.phase in (PilotPhase.TAXI_OUT, PilotPhase.PUSHBACK):
                route = router.to_runway_from(
                    start, pilot.plan.departure_runway.name, avoid_nodes=avoid,
                )
        except TypeError:
            return False
        if route is None:
            return False
        from .route import ground_route_from_taxi
        ground_route = ground_route_from_taxi(route)
        if not ground_route.points:
            return False
        pilot.replace_taxi_route(ground_route, arrival=arrival)
        return True


def player_from_sim(state) -> TrafficContact | None:
    """Самолёт игрока из снимка сима. Нет связи или нулевые координаты — нет участника."""
    if state is None or not getattr(state, "connected", False):
        return None
    try:
        lat = float(getattr(state, "lat", 0.0) or 0.0)
        lon = float(getattr(state, "lon", 0.0) or 0.0)
        heading_mag = float(getattr(state, "hdg_mag", 0.0) or 0.0)
        gs_kt = float(getattr(state, "gs_kt", 0.0) or 0.0)
        alt_ft = float(getattr(state, "alt_msl_ft", 0.0) or 0.0)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in (lat, lon, heading_mag, gs_kt, alt_ft)):
        return None
    if abs(lat) < 1e-6 and abs(lon) < 1e-6:
        return None
    # AI-борта и полосы живут в истинном курсе, сим отдаёт магнитный.
    heading = (heading_mag + regional_variation(lat, lon)) % 360.0
    on_ground = bool(getattr(state, "on_ground", True))
    return TrafficContact(
        ident=PLAYER_IDENT,
        lat=lat,
        lon=lon,
        heading_deg=heading,
        gs_kt=gs_kt,
        on_ground=on_ground,
        alt_ft=alt_ft,
        is_player=True,
        vacating=on_ground and gs_kt > 25.0,
    )


def _contact_from_pilot(pilot: Pilot) -> TrafficContact:
    state = pilot.state
    runway = ""
    if pilot.phase in (PilotPhase.LINEUP, PilotPhase.TAKEOFF):
        runway = pilot.plan.departure_runway.name
    elif pilot.phase in (PilotPhase.APPROACH, PilotPhase.LANDING, PilotPhase.TAXI_IN):
        runway = pilot.plan.arrival_runway.name
    vacating = pilot.phase in (PilotPhase.LANDING, PilotPhase.TAXI_IN)
    return TrafficContact(
        ident=pilot.plan.ident,
        lat=state.lat,
        lon=state.lon,
        heading_deg=state.heading_deg,
        gs_kt=state.gs_kt,
        on_ground=state.on_ground,
        alt_ft=state.alt_ft,
        phase=pilot.phase,
        runway=runway,
        vacating=vacating,
    )


def _player_present(player: TrafficContact) -> bool:
    try:
        lat = float(player.lat)
        lon = float(player.lon)
        heading = float(player.heading_deg)
    except (TypeError, ValueError):
        return False
    if not all(math.isfinite(value) for value in (lat, lon, heading)):
        return False
    return not (abs(lat) < 1e-6 and abs(lon) < 1e-6)


_OPPOSITE_SIDE = {"L": "R", "R": "L"}


def _runway_family(name: str) -> str:
    """Одна лента: 06L/24R, 06R/24L, 06C/24C. Параллельные не смешиваются."""
    text = (name or "").strip().upper()
    if len(text) >= 2 and text[:2].isdigit():
        number = int(text[:2])
        side = text[2:]
        if number > 18:
            number -= 18
            side = _OPPOSITE_SIDE.get(side, side)
        other = number + 18
        other_side = _OPPOSITE_SIDE.get(side, side)
        return f"{number:02d}{side}/{other:02d}{other_side}"
    return text


def _same_runway(left: str, right: str) -> bool:
    a = (left or "").strip().upper()
    b = (right or "").strip().upper()
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) < 2 or len(b) < 2 or not a[:2].isdigit() or not b[:2].isdigit():
        return False
    na, nb = int(a[:2]), int(b[:2])
    sa, sb = a[2:], b[2:]
    if na == nb:
        return sa == sb
    if (na - nb) % 36 != 18:
        return False
    return _OPPOSITE_SIDE.get(sa, sa) == sb


def _strip_for(name: str, strips: Sequence[RunwayStrip]) -> RunwayStrip | None:
    want = (name or "").strip().upper()
    for strip in strips:
        if not _same_runway(strip.name, want):
            continue
        if (strip.name or "").strip().upper() == want:
            return strip
        other_lat, other_lon = strip.other_end()
        return RunwayStrip(
            want, other_lat, other_lon, (strip.heading_deg + 180.0) % 360.0,
            length_m=strip.length_m,
            opposite_lat=strip.lat, opposite_lon=strip.lon,
        )
    return None


def _on_final(contact: TrafficContact, strip: RunwayStrip) -> bool:
    if contact.on_ground:
        return False
    if contact.phase is not None and contact.phase not in _APPROACH_PHASES:
        return False
    dist_m = meters(contact.lat, contact.lon, strip.lat, strip.lon)
    if dist_m > FINAL_WINDOW_KM * 1000.0 or dist_m < 80.0:
        return False
    if angle_diff(contact.heading_deg, strip.heading_deg) > FINAL_HEADING_DEG:
        return False
    from_thr = bearing_deg(strip.lat, strip.lon, contact.lat, contact.lon)
    reciprocal = (strip.heading_deg + 180.0) % 360.0
    return angle_diff(from_thr, reciprocal) <= FINAL_CORRIDOR_DEG


def _occupies_runway(contact: TrafficContact, strip: RunwayStrip) -> bool:
    if not contact.on_ground:
        return False
    if contact.phase is PilotPhase.TAKEOFF and not contact.on_ground:
        return False
    if contact.phase in _RUNWAY_PHASES and contact.runway and not _same_runway(contact.runway, strip.name):
        return False
    return _near_strip(contact, strip)


def _near_strip(contact: TrafficContact, strip: RunwayStrip) -> bool:
    other_lat, other_lon = strip.other_end()
    along, cross = _along_cross(
        contact.lat, contact.lon, strip.lat, strip.lon, other_lat, other_lon,
    )
    length = max(strip.length_m, meters(strip.lat, strip.lon, other_lat, other_lon))
    return (
        -RUNWAY_END_MARGIN_M <= along <= length + RUNWAY_END_MARGIN_M
        and abs(cross) <= RUNWAY_HALF_WIDTH_M
    )


def _runway_busy(strip: RunwayStrip, contacts: Iterable[TrafficContact], *, ignore: str) -> bool:
    return _runway_occupant(strip, contacts, ignore=ignore) is not None


def _runway_occupant(
    strip: RunwayStrip, contacts: Iterable[TrafficContact], *, ignore: str,
) -> TrafficContact | None:
    for contact in contacts:
        if contact.ident == ignore:
            continue
        if _occupies_runway(contact, strip):
            return contact
    return None


def _leader_ahead(
    me: TrafficContact, ground: Sequence[TrafficContact],
) -> tuple[TrafficContact | None, float]:
    best = None
    best_gap = float("inf")
    for other in ground:
        if other.ident == me.ident:
            continue
        gap = meters(me.lat, me.lon, other.lat, other.lon)
        if other.phase in _PARKED_PHASES and gap >= HARD_GAP_M:
            continue
        if gap > FOLLOW_SLOW_M or gap < 1.0:
            continue
        bearing = bearing_deg(me.lat, me.lon, other.lat, other.lon)
        if angle_diff(bearing, me.heading_deg) > FOLLOW_CONE_DEG:
            continue
        # Лидер — только попутный. Пересекающий курс — это перекрёсток,
        # иначе оба видят друг друга впереди и запираются.
        if angle_diff(me.heading_deg, other.heading_deg) > 40.0:
            continue
        if gap < best_gap:
            best_gap = gap
            best = other
    return best, best_gap


def _occupant_of(
    lat: float, lon: float, ground: Sequence[TrafficContact], *, ignore: str,
) -> TrafficContact | None:
    best = None
    best_d = NODE_OCCUPY_M
    for other in ground:
        if other.ident == ignore:
            continue
        if other.phase in _PARKED_PHASES:
            continue
        dist = meters(lat, lon, other.lat, other.lon)
        if dist <= best_d:
            best_d = dist
            best = other
    return best


def _segment_blocker(
    me: TrafficContact, lat: float, lon: float, ground: Sequence[TrafficContact],
) -> TrafficContact | None:
    length = meters(me.lat, me.lon, lat, lon)
    if length < 8.0:
        return None
    for other in ground:
        if other.ident == me.ident:
            continue
        if other.phase in _PARKED_PHASES:
            continue
        along, cross = _along_cross(other.lat, other.lon, me.lat, me.lon, lat, lon)
        if 8.0 < along < length - 5.0 and abs(cross) <= 18.0:
            return other
        # Уже почти в точке — не пускаем на участок.
        if meters(other.lat, other.lon, lat, lon) <= NODE_OCCUPY_M and length <= NODE_HOLD_M:
            return other
    return None


def _nearest_ground(
    me: TrafficContact, ground: Sequence[TrafficContact],
) -> tuple[TrafficContact | None, float]:
    best = None
    best_gap = float("inf")
    for other in ground:
        if other.ident == me.ident:
            continue
        gap = meters(me.lat, me.lon, other.lat, other.lon)
        if other.phase in _PARKED_PHASES and gap >= HARD_GAP_M:
            continue
        if gap < best_gap:
            best_gap = gap
            best = other
    return best, best_gap


def _vacating_crossing(me, target, ground) -> TrafficContact | None:
    best = None
    best_gap = 70.0
    for other in ground:
        if other.ident == me.ident or not other.vacating:
            continue
        if angle_diff(me.heading_deg, other.heading_deg) < 90.0:
            continue
        gap = meters(other.lat, other.lon, target.lat, target.lon)
        if gap > best_gap:
            continue
        bearing = bearing_deg(other.lat, other.lon, target.lat, target.lon)
        if angle_diff(bearing, other.heading_deg) > 75.0 and other.gs_kt > STILL_KT:
            continue
        if meters(me.lat, me.lon, target.lat, target.lon) > 100.0:
            continue
        best = other
        best_gap = gap
    return best


def _route_keeps_floor(pilot: Pilot, me: TrafficContact, ground: Sequence[TrafficContact]) -> bool:
    target = pilot.taxi_target()
    if target is None:
        return False
    bearing = bearing_deg(me.lat, me.lon, target.lat, target.lon)
    lat, lon = destination(me.lat, me.lon, bearing, 0.012)
    for other in ground:
        if other.ident == me.ident:
            continue
        if meters(lat, lon, other.lat, other.lon) < HARD_GAP_M:
            return False
    return True


def _route_opens_gap(pilot: Pilot, me: TrafficContact, other: TrafficContact) -> bool:
    gap = meters(me.lat, me.lon, other.lat, other.lon)
    target = pilot.taxi_target()
    if target is None:
        return False
    bearing = bearing_deg(me.lat, me.lon, target.lat, target.lon)
    lat, lon = destination(me.lat, me.lon, bearing, 0.012)
    return meters(lat, lon, other.lat, other.lon) > gap + 0.4


def _route_clearance(
    pilot: Pilot | None, me: TrafficContact, other: TrafficContact,
) -> tuple[float, float]:
    """Минимальная и конечная дистанция, если борт проедет ближайшие точки маршрута."""
    gap = meters(me.lat, me.lon, other.lat, other.lon)
    if pilot is None:
        return gap, gap
    points = []
    target = pilot.taxi_target()
    if target is not None:
        points.append(target)
    route = None
    if pilot.phase is PilotPhase.TAXI_OUT:
        route = pilot.plan.taxi_out
    elif pilot.phase is PilotPhase.TAXI_IN:
        route = pilot.plan.taxi_in
    elif pilot.phase is PilotPhase.PUSHBACK:
        route = pilot.plan.pushback
    if route is not None:
        chase = getattr(pilot, "_chase", None)
        index = 0 if chase is None else int(getattr(chase, "index", 0))
        points = list(route.points[index:index + 4])
    if not points:
        return gap, gap
    min_gap = gap
    lat, lon = me.lat, me.lon
    for point in points:
        leg = meters(lat, lon, point.lat, point.lon)
        steps = max(1, int(leg / 10.0))
        for step in range(1, steps + 1):
            frac = step / steps
            slat = lat + (point.lat - lat) * frac
            slon = lon + (point.lon - lon) * frac
            min_gap = min(min_gap, meters(slat, slon, other.lat, other.lon))
        lat, lon = point.lat, point.lon
    end_gap = meters(lat, lon, other.lat, other.lon)
    return min_gap, end_gap


def _other_behind(me: TrafficContact, other: TrafficContact) -> bool:
    gap = meters(me.lat, me.lon, other.lat, other.lon)
    if gap < 1.0:
        return False
    bearing = bearing_deg(me.lat, me.lon, other.lat, other.lon)
    return angle_diff(bearing, me.heading_deg) > 100.0


def _head_on(
    me: TrafficContact, ground: Sequence[TrafficContact], *, limit_m: float = HEAD_ON_M,
) -> TrafficContact | None:
    for other in ground:
        if other.ident == me.ident:
            continue
        gap = meters(me.lat, me.lon, other.lat, other.lon)
        if other.phase in _PARKED_PHASES and gap >= HARD_GAP_M:
            continue
        if gap > limit_m or gap < 1.0:
            continue
        bearing = bearing_deg(me.lat, me.lon, other.lat, other.lon)
        if angle_diff(bearing, me.heading_deg) > HEAD_ON_CONE_DEG:
            continue
        if angle_diff(me.heading_deg, other.heading_deg) < 120.0:
            continue
        # Встречный на соседней рулёжке не считается: нужен общий коридор.
        _along, cross = _along_cross(
            other.lat, other.lon, me.lat, me.lon,
            *destination(me.lat, me.lon, me.heading_deg, 0.25),
        )
        if abs(cross) > 18.0:
            continue
        return other
    return None


def _near_runway_entry(me: TrafficContact, strip: RunwayStrip, target) -> bool:
    if _near_strip(me, strip):
        return True
    if meters(me.lat, me.lon, strip.lat, strip.lon) <= 220.0:
        return True
    if target is not None and meters(target.lat, target.lon, strip.lat, strip.lon) <= 250.0:
        return True
    return False


def _heading_toward(contact: TrafficContact, point: tuple[float, float]) -> bool:
    dist = meters(contact.lat, contact.lon, point[0], point[1])
    if dist < 8.0:
        return True
    bearing = bearing_deg(contact.lat, contact.lon, point[0], point[1])
    return angle_diff(bearing, contact.heading_deg) <= 70.0


def _priority(contact: TrafficContact, wait_s: dict[str, float]) -> tuple:
    """Больше — выше приоритет. Игрок на земле не уступает AI на пересечении.

    Время ожидания сюда не входит: иначе уступивший обгоняет того, кто ехал,
    они меняются ролями и снова едут друг в друга.
    """
    vacating = 1 if contact.vacating else 0
    player = 1 if contact.is_player else 0
    # ident: меньшая строка чуть выше, чтобы порядок был устойчивым.
    return (player, vacating, tuple(-ord(ch) for ch in contact.ident))


def _intersection_rank(
    contact: TrafficContact, junction: tuple[float, float], wait_s: dict[str, float],
) -> tuple:
    dist = meters(contact.lat, contact.lon, junction[0], junction[1])
    inside = 1 if dist <= INTERSECTION_M * 0.6 else 0
    return (inside,) + _priority(contact, wait_s)


def _wait_cycles(holds: dict[str, _Hold]) -> list[list[str]]:
    graph = {ident: hold.blocker for ident, hold in holds.items() if hold.blocker in holds}
    seen: set[str] = set()
    cycles: list[list[str]] = []
    for start in graph:
        if start in seen:
            continue
        path: list[str] = []
        node = start
        index = {}
        while node in graph and node not in index:
            index[node] = len(path)
            path.append(node)
            node = graph[node]
        if node in index:
            cycles.append(path[index[node]:])
        seen.update(path)
    return cycles


def gap_or_inf(me: TrafficContact, other: TrafficContact) -> float:
    return meters(me.lat, me.lon, other.lat, other.lon)


def _along_cross(
    lat: float, lon: float, lat1: float, lon1: float, lat2: float, lon2: float,
) -> tuple[float, float]:
    north1 = (lat1 - lat) * 111320.0
    east1 = (lon1 - lon) * 111320.0 * math.cos(math.radians(lat))
    north2 = (lat2 - lat) * 111320.0
    east2 = (lon2 - lon) * 111320.0 * math.cos(math.radians(lat))
    dx, dy = east2 - east1, north2 - north1
    length_sq = dx * dx + dy * dy
    if length_sq < 1.0:
        return 0.0, math.hypot(east1, north1)
    t = max(0.0, min(1.0, -(east1 * dx + north1 * dy) / length_sq))
    # Знак along: от первой точки ко второй, в метрах от первой.
    along = t * math.sqrt(length_sq)
    east = east1 + t * dx
    north = north1 + t * dy
    cross = math.hypot(east, north)
    # Поперечное со знаком не нужно: берём модуль.
    # Если точка слева/справа, hypot уже расстояние до проекции.
    # Пересчитаем along от начала без зажима, чтобы понять «на отрезке».
    raw_t = -(east1 * dx + north1 * dy) / length_sq
    along = raw_t * math.sqrt(length_sq)
    return along, cross
