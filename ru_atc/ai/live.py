"""Живая сессия AI-трафика: земля, вышка и подход на общей шине эфира.

Спавнер с ``auto_clear=False`` сам разрешений не выдаёт. Этот контур
сажает борта на ``GroundAtc`` / ``TowerAtc`` / ``ApproachAtc``, передаёт
их между органами и при ``auto_respond`` закрывает пересечения ВПП.
Частоты берутся у аэродрома так же, как у диспетчера игрока: нет органа —
следующий по цепочке ``FALLBACK``.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from typing import Iterable, Optional

from ..airspace import bearing_deg
from ..controller import FALLBACK
from ..radio_bus import RadioBus
from ..traffic.pilot import Clearance, Pilot, PilotEvent, PilotPhase, with_taxi_routes
from ..traffic.route import GroundRoute, RoutePoint, meters
from ..traffic.stands import aircraft_fit
from .approach import ApproachAtc
from .ground import GroundAtc
from .tower import TowerAtc

log = logging.getLogger(__name__)

_GROUND_DEP = frozenset({
    PilotPhase.PARKED, PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT,
})
_TOWER_GROUND = frozenset({
    PilotPhase.LINEUP, PilotPhase.TAKEOFF, PilotPhase.LANDING,
})
_AIR = frozenset({
    PilotPhase.TAKEOFF, PilotPhase.CLIMB, PilotPhase.CRUISE,
    PilotPhase.DESCENT, PilotPhase.APPROACH,
})
_STATIC = frozenset({PilotPhase.ARRIVED})
# Дальше этого от такси-графа маршрут уже не аэродром, а ошибка.
TAXI_RADIUS_M = 1000.0
TAXI_JOIN_M = 180.0


def unit_for(airport, role: str):
    """Орган роли или запасной по той же цепочке, что у игрока."""
    if airport is None:
        return None
    for name in FALLBACK.get(role, [role]):
        unit = airport.unit(name) if hasattr(airport, "unit") else None
        if unit is not None:
            return unit
    return None


class LiveTrafficAtc:
    """Диспетчеры живого трафика одного аэродрома."""

    def __init__(
        self,
        bus: RadioBus,
        airport,
        *,
        sequencer=None,
        taxi_network=None,
        taxi_router=None,
        qnh: int = 1013,
        clock_start: float | None = None,
    ) -> None:
        self.bus = bus
        self.airport = airport
        self.sequencer = sequencer
        self.taxi_network = taxi_network
        self.taxi_router = taxi_router
        self.qnh = int(qnh)
        self.separation = None
        self.session_seed = 0
        self.player_contact = None
        self.player_callsign = ""
        self.player_taxi_cleared = False
        self.player_pushback_cleared = False
        self.player_idle_s = 0.0
        self.player_clear_s = 0.0
        self.player_hold_for = ""
        self.player_hold_said = False
        self.player_release_said = False
        self.player_hold_cool_s = 0.0
        self.player_hold_last = ""
        self.player_release_wait_s = 0.0
        now = float(bus.clock() if clock_start is None else clock_start)
        self.ground: GroundAtc | None = None
        self.tower: TowerAtc | None = None
        self.radar: ApproachAtc | None = None
        self.approach: ApproachAtc | None = None
        self._build(now)

    @property
    def ready(self) -> bool:
        return any(item is not None for item in (self.ground, self.tower, self.radar, self.approach))

    def _build(self, now: float) -> None:
        ground_u = unit_for(self.airport, "ground")
        tower_u = unit_for(self.airport, "tower")
        radar_u = unit_for(self.airport, "radar")
        approach_u = unit_for(self.airport, "approach")
        if ground_u is not None:
            self.ground = GroundAtc(
                self.bus,
                freq=float(ground_u.freq),
                station=str(ground_u.callsign),
                qnh=self.qnh,
                auto_respond=True,
                clock_start=now,
                sequencer=self.sequencer,
            )
            self.ground.separation = self.separation
            self.ground.session_seed = self.session_seed
        if tower_u is not None:
            self.tower = TowerAtc(
                self.bus,
                freq=float(tower_u.freq),
                station=str(tower_u.callsign),
                ground=self.ground,
                ground_freq=float(ground_u.freq) if ground_u is not None else float(tower_u.freq),
                ground_station=str(ground_u.callsign) if ground_u is not None else str(tower_u.callsign),
                radar_freq=float(radar_u.freq) if radar_u is not None else float(tower_u.freq),
                radar_station=str(radar_u.callsign) if radar_u is not None else str(tower_u.callsign),
                auto_respond=True,
                clock_start=now,
                sequencer=self.sequencer,
                taxi_network=self.taxi_network,
            )
        if radar_u is not None:
            self.radar = ApproachAtc(
                self.bus,
                freq=float(radar_u.freq),
                station=str(radar_u.callsign),
                role="radar",
                tower=self.tower,
                tower_freq=float(tower_u.freq) if tower_u is not None else float(radar_u.freq),
                tower_station=str(tower_u.callsign) if tower_u is not None else str(radar_u.callsign),
                auto_respond=True,
                clock_start=now,
                sequencer=self.sequencer,
            )
        if approach_u is not None and (
            radar_u is None or abs(float(approach_u.freq) - float(radar_u.freq)) >= 0.02
        ):
            self.approach = ApproachAtc(
                self.bus,
                freq=float(approach_u.freq),
                station=str(approach_u.callsign),
                role="approach",
                tower=self.tower,
                tower_freq=float(tower_u.freq) if tower_u is not None else float(approach_u.freq),
                tower_station=str(tower_u.callsign) if tower_u is not None else str(approach_u.callsign),
                auto_respond=True,
                clock_start=now,
                sequencer=self.sequencer,
            )
        if self.radar is not None and self.approach is not None:
            self.radar.peer = self.approach
            self.radar.peer_freq = self.approach.freq
            self.radar.peer_station = self.approach.station
            self.approach.peer = self.radar
            self.approach.peer_freq = self.radar.freq
            self.approach.peer_station = self.radar.station
        if self.tower is not None:
            self.tower.ground = self.ground
            self.tower.radar = self.radar or self.approach

    def set_qnh(self, qnh: int) -> None:
        self.qnh = int(qnh)
        if self.ground is not None:
            self.ground.qnh = self.qnh

    def bind_runtime(self, *, separation=None, seed: int = 0) -> None:
        self.separation = separation
        self.session_seed = int(seed or 0)
        if self.ground is not None:
            self.ground.separation = separation
            self.ground.session_seed = self.session_seed

    def set_player_motion(
        self,
        contact,
        *,
        callsign: str = "",
        taxi_cleared: bool = False,
        pushback_cleared: bool = False,
    ) -> None:
        self.player_contact = contact
        self.player_callsign = callsign
        self.player_taxi_cleared = bool(taxi_cleared)
        self.player_pushback_cleared = bool(pushback_cleared)

    def sync(self, pilots: Iterable[Pilot]) -> None:
        """Поставить новые борта на связь и снять ушедшие."""
        live = {pilot.plan.ident: pilot for pilot in pilots}
        for ident in list(self._known()):
            if ident not in live:
                self._drop(ident)
        for pilot in live.values():
            self._ensure(pilot)
        if self.ground is not None:
            self.ground.linked_pilots = dict(live)
        self._handoff_ready()

    def after_traffic(self, dt: float) -> None:
        """После шага менеджера: события, пересечения, передачи, эфир."""
        step = max(0.0, float(dt))
        self._align_clocks(step)
        if self.ground is not None:
            self.ground.after_traffic(step)
            self._release_ground_holds()
        self._handoff_ready()
        if self.tower is not None:
            self.tower.after_traffic(step)
        elif self.ground is not None:
            self._fallback_tower()
        if self.radar is not None:
            self.radar.after_traffic(step)
        if self.approach is not None:
            self.approach.after_traffic(step)
        self._replan_arrivals()
        self._recover_missed()
        self._resolve_player_priority(step)
        self._handoff_ready()

    def close(self) -> None:
        for ident in list(self._known()):
            self._drop(ident)
        self.ground = None
        self.tower = None
        self.radar = None
        self.approach = None

    def _align_clocks(self, dt: float) -> None:
        now = float(self.bus.clock())
        base = now - dt
        for unit in (self.ground, self.tower, self.radar, self.approach):
            if unit is not None:
                unit.now = base

    def _known(self) -> set[str]:
        found: set[str] = set()
        for unit in (self.ground, self.tower, self.radar, self.approach):
            if unit is not None:
                found.update(unit.flights)
        return found

    def _drop(self, ident: str) -> None:
        for unit in (self.ground, self.tower, self.radar, self.approach):
            if unit is not None and ident in unit.flights:
                unit.remove(ident)

    def _on_any(self, ident: str) -> bool:
        return ident in self._known()

    def _ensure(self, pilot: Pilot) -> None:
        ident = pilot.plan.ident
        if self._on_any(ident):
            return
        if pilot.phase in _STATIC and pilot.state.on_ground and pilot.state.gs_kt < 1.0:
            return
        try:
            self._assign(pilot)
        except Exception:
            log.exception("Трафик: борт %s не встал на связь", ident)
            pilot.auto_clear = True

    def _assign(self, pilot: Pilot) -> None:
        phase = pilot.phase
        # TAKEOFF ещё на разбеге: ApproachAtc такой борт не принимает.
        if not pilot.state.on_ground or (phase in _AIR and phase is not PilotPhase.TAKEOFF):
            self._assign_air(pilot)
            return
        if phase in _TOWER_GROUND and self.tower is not None:
            self.tower.add(pilot, arrival=phase in (PilotPhase.LANDING,))
            return
        if phase is PilotPhase.TAXI_IN:
            if self.ground is not None:
                self._add_ground(pilot, arrival=True)
                return
            if self.tower is not None:
                self.tower.add(pilot, arrival=True)
                return
        if self.ground is not None:
            self._add_ground(pilot, arrival=phase in (PilotPhase.LANDING, PilotPhase.TAXI_IN, PilotPhase.ARRIVED))
            return
        if self.tower is not None:
            self.tower.add(pilot, arrival=phase in (PilotPhase.LANDING, PilotPhase.TAXI_IN))
            return
        pilot.auto_clear = True

    def _assign_air(self, pilot: Pilot) -> None:
        arrival = (
            pilot.phase in (PilotPhase.DESCENT, PilotPhase.APPROACH)
            or bool(getattr(pilot, "_going_around", False))
            or (
                PilotEvent.GO_AROUND in pilot.events
                and pilot.phase in (PilotPhase.CLIMB, PilotPhase.APPROACH, PilotPhase.DESCENT)
            )
        )
        target = None
        if arrival:
            target = self.approach or self.radar or self.tower
        else:
            target = self.radar or self.approach or self.tower
        if target is None:
            pilot.auto_clear = True
            return
        if target is self.tower:
            self.tower.add(pilot, arrival=arrival)
            return
        target.add(pilot, arrival=arrival)

    def _add_ground(self, pilot: Pilot, *, arrival: bool) -> None:
        if self.ground is None:
            return
        route = self._route_for(pilot, arrival=arrival)
        runway = (
            pilot.plan.arrival_runway.name if arrival else pilot.plan.departure_runway.name
        )
        stand = pilot.plan.arrival_stand.name if arrival else pilot.plan.stand.name
        self.ground.add(pilot, route=route, stand=stand, runway=runway, arrival=arrival)

    def _route_for(self, pilot: Pilot, *, arrival: bool):
        router = self.taxi_router
        if router is None:
            return None
        width, _equipment = aircraft_fit(pilot.plan.icao_type)
        try:
            if arrival:
                return self._arrival_taxi_route(pilot, width=width)
            stand = pilot.plan.stand.name
            runway = pilot.plan.departure_runway.name
            return router.to_runway(stand, runway, width=width)
        except Exception:
            return None

    def _arrival_taxi_route(self, pilot: Pilot, *, width: str = ""):
        """Маршрут от текущей точки схода, не от порога посадки."""
        router = self.taxi_router
        if router is None:
            return None
        network = getattr(router, "network", None)
        nodes = getattr(network, "nodes", {}) or {}
        start = _nearest_node_id(nodes, pilot.state.lat, pilot.state.lon, TAXI_JOIN_M)
        if start is None:
            runway = pilot.plan.arrival_runway
            start = _nearest_node_id(nodes, runway.lat, runway.lon, 400.0)
        if start is None:
            return None
        try:
            route = router.to_stand(
                start,
                pilot.plan.arrival_stand.name,
                width=width,
                arrival_runway=pilot.plan.arrival_runway.name,
            )
        except Exception:
            return None
        if route is None:
            return None
        from ..traffic.spawner import taxi_network_ready, distance_to_taxi_graph_m
        if taxi_network_ready(network):
            for point in getattr(route, "points", ()) or ():
                if distance_to_taxi_graph_m(network, float(point.lat), float(point.lon)) > TAXI_RADIUS_M:
                    log.error(
                        "Трафик: маршрут заруливания %s уходит дальше %.0f м от рулёжной сети",
                        pilot.plan.callsign, TAXI_RADIUS_M,
                    )
                    return None
        return route

    def _replan_arrivals(self) -> None:
        seen = set()
        for unit in (self.ground, self.tower):
            if unit is None:
                continue
            for flight in list(unit.flights.values()):
                pilot = flight.pilot
                ident = pilot.plan.ident
                if ident in seen:
                    continue
                seen.add(ident)
                if pilot.phase is not PilotPhase.TAXI_IN or not pilot.state.on_ground:
                    continue
                if getattr(pilot, "_taxi_in_replanned", False):
                    continue
                from ..traffic.spawner import taxi_network_ready, distance_to_taxi_graph_m
                network = self.taxi_network
                if network is None and self.ground is not None and self.ground.separation is not None:
                    network = getattr(self.ground.separation, "taxi_network", None)
                need = taxi_network_ready(network) and any(
                    distance_to_taxi_graph_m(network, point.lat, point.lon) > TAXI_RADIUS_M
                    for point in pilot.plan.taxi_in.points
                )
                if not need:
                    pilot._taxi_in_replanned = True
                    continue
                width, _equipment = aircraft_fit(pilot.plan.icao_type)
                route = self._arrival_taxi_route(pilot, width=width)
                if route is not None:
                    try:
                        pilot.plan = with_taxi_routes(pilot.plan, arrival=route)
                        pilot._arm_phase(PilotPhase.TAXI_IN)
                        if self.ground is not None and ident in self.ground.flights:
                            self.ground.flights[ident].route = route
                    except ValueError:
                        log.exception("Трафик: маршрут заруливания %s не подставился", ident)
                pilot._taxi_in_replanned = True

    def _handoff_ready(self) -> None:
        if self.ground is None or self.tower is None:
            return
        for ident, flight in list(self.ground.flights.items()):
            if flight.arrival:
                continue
            waiting = flight.pilot.waiting_for is Clearance.LINEUP
            holding_dest = (
                flight.pilot.phase is PilotPhase.TAXI_OUT
                and flight.pilot._chase.holding
                and flight.hold_role == "destination"
            )
            if not waiting and not holding_dest:
                continue
            radio = flight.radio
            runway = flight.runway
            self.ground.remove(ident)
            if ident not in self.tower.flights:
                self.tower.add(flight.pilot, runway=runway, radio=radio, arrival=False)

    def _release_ground_holds(self) -> None:
        if self.ground is None:
            return
        for ident, flight in list(self.ground.flights.items()):
            pilot = flight.pilot
            if not pilot._chase.holding:
                continue
            if pilot.waiting_for is Clearance.LINEUP or flight.hold_role == "destination":
                continue
            runway = flight.hold_runway
            if not runway:
                pilot.release_hold()
                continue
            if runway in flight.crossed:
                continue
            try:
                self.ground.issue_cross(ident, runway)
            except (KeyError, ValueError):
                continue

    def _recover_missed(self) -> None:
        """После ухода снимаем борт с вышки и снова сажаем на круг/подход."""
        target = self.radar or self.approach
        if target is None:
            return
        seen = set()
        for unit in (self.tower, self.radar, self.approach):
            if unit is None:
                continue
            for ident, flight in list(unit.flights.items()):
                if ident in seen:
                    continue
                pilot = flight.pilot
                if not getattr(flight, "arrival", True) or pilot.state.on_ground:
                    continue
                if PilotEvent.GO_AROUND not in pilot.events and not getattr(pilot, "_going_around", False):
                    continue
                if pilot.phase is not PilotPhase.CLIMB:
                    continue
                if getattr(pilot, "_missed_recovered", False):
                    continue
                seen.add(ident)
                ga_count = int(getattr(pilot, "_ga_count", 0) or 0)
                if hasattr(flight, "arrival"):
                    flight.arrival = True
                if ga_count >= 3:
                    pilot._remove_after_ga = True
                    log.warning(
                        "AI снят: %s уход после перевода на другую ВПП, причина %s",
                        pilot.plan.callsign, getattr(pilot, "_ga_reason", ""),
                    )
                    continue
                if ga_count >= 2 and not getattr(pilot, "_diverted_after_ga", False):
                    if not self._divert_after_second_go_around(pilot):
                        # Параллельной нет: повторный заход на ту же полосу, не увод с круга.
                        log.info(
                            "AI %s второй уход, параллельной ВПП нет, повторный заход на %s",
                            pilot.plan.callsign, pilot.plan.arrival_runway.name,
                        )
                if unit is target:
                    flight.handed_off = False
                    if hasattr(flight, "arrival"):
                        flight.arrival = True
                    if hasattr(flight, "approach_cleared"):
                        flight.approach_cleared = False
                    pilot._missed_recovered = True
                    continue
                self._drop(ident)
                try:
                    self._assign_air(pilot)
                    pilot._missed_recovered = True
                except Exception:
                    log.exception("Трафик: борт %s не вернулся на круг после ухода", ident)
                    pilot.auto_clear = True

    def _divert_after_second_go_around(self, pilot: Pilot) -> bool:
        """Второй уход: другая свободная параллельная полоса того же курса."""
        from ..airspace import angle_diff
        from ..traffic.pilot import Runway
        from .sequence import same_runway

        current = pilot.plan.arrival_runway
        chosen = None
        strip = None
        for item in getattr(self.airport, "runways", ()) or ():
            ident = str(getattr(item, "ident", "") or getattr(item, "id", "") or "")
            if not ident or same_runway(ident, current.name):
                continue
            heading = float(
                getattr(item, "heading_true", None)
                or getattr(item, "heading_deg", None)
                or getattr(item, "hdg", 0.0)
                or 0.0
            )
            if angle_diff(heading, current.heading_deg) > 40.0:
                continue
            if self.sequencer is not None and (
                self.sequencer.runway_busy(ident) or self.sequencer.runway_reserved(ident)
            ):
                continue
            found = self.sequencer._strip(ident) if self.sequencer is not None else None
            if found is None:
                continue
            chosen = ident
            strip = found
            break
        if chosen is None or strip is None:
            return False
        runway = Runway(
            chosen,
            float(strip.lat),
            float(strip.lon),
            float(strip.heading_deg),
            float(current.elevation_ft),
            float(getattr(current, "tch_ft", 50.0) or 50.0),
        )
        from dataclasses import replace
        pilot.plan = replace(
            pilot.plan,
            arrival_runway=runway,
            approach=self._shift_to_runway(pilot.plan.approach, current, runway),
            missed=self._shift_to_runway(pilot.plan.missed, current, runway),
        )
        pilot._diverted_after_ga = True
        pilot._missed_recovered = False
        pilot._rejoin_leg = "climb"
        pilot._was_on_final = False
        pilot.atc.approach_cleared = False
        pilot.atc.established = False
        for unit in (self.tower, self.radar, self.approach):
            if unit is None:
                continue
            flight = unit.flights.get(pilot.plan.ident)
            if flight is not None:
                flight.runway = runway.name
                if hasattr(flight, "approach_cleared"):
                    flight.approach_cleared = False
                if hasattr(flight, "landing_cleared"):
                    flight.landing_cleared = False
                if hasattr(flight, "requested_landing"):
                    flight.requested_landing = False
        log.info("AI %s после второго ухода направлен на ВПП %s", pilot.plan.callsign, runway.name)
        return True

    @staticmethod
    def _shift_to_runway(points, old, new):
        """Точки захода/ухода старой полосы переносим на новую параллельную.

        Сдвиг и поворот считаются от порога старой полосы к порогу новой,
        поэтому схема остаётся той же относительно своей оси.
        """
        from ..airspace import bearing_deg, destination
        from ..traffic.route import meters
        pts = tuple(points or ())
        if not pts:
            return pts
        turn = float(new.heading_deg) - float(old.heading_deg)
        out = []
        for point in pts:
            dist = meters(old.lat, old.lon, point.lat, point.lon)
            if dist < 1.0:
                lat, lon = float(new.lat), float(new.lon)
            else:
                brg = bearing_deg(old.lat, old.lon, point.lat, point.lon) + turn
                lat, lon = destination(new.lat, new.lon, brg % 360.0, dist / 1000.0)
            out.append(replace(point, lat=lat, lon=lon))
        return tuple(out)

    def _resolve_player_priority(self, dt: float) -> None:
        """Игрок стоит без движения: AI получает приоритет, игроку — ожидание."""
        from .taxi_priority import PLAYER_IDLE_YIELD_S, player_keeps_priority
        from ..traffic.separation import PLAYER_IDENT, STILL_KT, player_from_sim

        contact = self.player_contact
        if contact is None and hasattr(self, "_player_sim"):
            contact = player_from_sim(self._player_sim)
        sep = self.separation
        if sep is None or contact is None or self.ground is None:
            return
        on_ground = bool(getattr(contact, "on_ground", True))
        gs_kt = float(getattr(contact, "gs_kt", 0.0) or 0.0)
        keeps = player_keeps_priority(
            gs_kt=gs_kt,
            taxi_cleared=self.player_taxi_cleared,
            pushback_cleared=self.player_pushback_cleared,
        ) or gs_kt > STILL_KT
        idle = on_ground and gs_kt <= STILL_KT
        waiting = []
        holds = sep.current_holds() if hasattr(sep, "current_holds") else {}
        for ident, (blocker, _reason) in holds.items():
            if blocker == PLAYER_IDENT:
                waiting.append(ident)
        self.player_hold_cool_s = max(0.0, float(getattr(self, "player_hold_cool_s", 0.0) or 0.0) - max(0.0, float(dt)))
        # В воздухе игрок руление не держит: команда «на месте» ему не нужна.
        if not on_ground or keeps or not idle or not waiting:
            # Снимаем ожидание только после устойчивого свободного условия
            # и когда AI уже проехал конфликтную точку.
            if self.player_hold_said:
                winner = sep.player_yielding_to() if hasattr(sep, "player_yielding_to") else ""
                passed = self._player_conflict_passed(winner)
                self.player_clear_s = float(getattr(self, "player_clear_s", 0.0) or 0.0) + max(0.0, float(dt))
                if (self.player_clear_s < 12.0 or not passed) and not keeps and idle and on_ground:
                    return
            self.player_idle_s = 0.0
            self.player_clear_s = 0.0
            if self.player_hold_said and (not waiting or not idle or not on_ground or keeps):
                self.player_release_said = False
                self.player_hold_last = self.player_hold_for
                self.player_hold_cool_s = 30.0
                self.player_hold_for = ""
                self.player_hold_said = False
                self.ground.player_hold_for = ""
                sep.clear_player_yield()
                self.ground.player_release = True
            return
        self.player_clear_s = 0.0
        self.player_idle_s += max(0.0, float(dt))
        if self.player_idle_s < PLAYER_IDLE_YIELD_S:
            return
        # Сначала тот, кто дольше стоит за игроком.
        winner = max(waiting, key=lambda ident: sep.wait_seconds(ident) if hasattr(sep, "wait_seconds") else 0.0)
        flight = self.ground.flights.get(winner)
        if flight is None:
            pilot = None
            linked = getattr(self.ground, "linked_pilots", {}) or {}
            pilot = linked.get(winner)
            callsign = pilot.plan.callsign if pilot is not None else winner
        else:
            pilot = flight.pilot
            callsign = flight.callsign
        sep.set_player_yield(winner)
        sep.grant_priority(winner, "player")
        if pilot is not None:
            pilot.set_separation(hold=False, follow_gs_kt=None)
            self._free_pushback_from_player(pilot)
        if not self.player_hold_said:
            if self.player_hold_cool_s > 0.0 and callsign == self.player_hold_last:
                return
            self.player_hold_for = callsign
            self.player_hold_said = True
            self.ground.player_hold_for = callsign

    def _player_conflict_passed(self, winner: str) -> bool:
        """AI проехал игрока: уже не стоит за ним и отошёл дальше жёсткого пола."""
        if not winner or self.separation is None:
            return True
        holds = self.separation.current_holds() if hasattr(self.separation, "current_holds") else {}
        blocker, _reason = holds.get(winner, ("", ""))
        if blocker == "player":
            return False
        contact = self.player_contact
        pilot = None
        if self.ground is not None:
            flight = self.ground.flights.get(winner)
            pilot = flight.pilot if flight is not None else (self.ground.linked_pilots or {}).get(winner)
        if contact is None or pilot is None:
            return True
        gap = meters(pilot.state.lat, pilot.state.lon, float(contact.lat), float(contact.lon))
        return gap >= 45.0 or pilot.state.gs_kt > 1.2

    def _free_pushback_from_player(self, pilot) -> None:
        """Если буксировка упирается в игрока, берём другое направление от стоянки."""
        from ..traffic.pilot import PilotPhase
        from ..airspace import destination
        from ..traffic.route import GroundRoute, RoutePoint

        if pilot.phase is not PilotPhase.PUSHBACK or self.player_contact is None:
            return
        stand = pilot.plan.stand
        target = pilot.taxi_target()
        if stand is None or target is None:
            return
        player = self.player_contact
        now_gap = meters(pilot.state.lat, pilot.state.lon, float(player.lat), float(player.lon))
        aim_gap = meters(target.lat, target.lon, float(player.lat), float(player.lon))
        if aim_gap >= now_gap and aim_gap >= 40.0:
            return
        # Точка буксировки ближе к игроку, чем сам борт: толкаем в другую сторону.
        away = bearing_deg(float(player.lat), float(player.lon), stand.lat, stand.lon)
        lat, lon = destination(stand.lat, stand.lon, away, 0.045)
        route = GroundRoute((RoutePoint(lat, lon, "pushback"),))
        try:
            pilot.plan = replace(pilot.plan, pushback=route)
            pilot._arm_phase(PilotPhase.PUSHBACK)
        except Exception:
            return

    def _fallback_tower(self) -> None:
        """Вышки нет: иначе борт навсегда останется на предварительном."""
        if self.ground is None:
            return
        for flight in list(self.ground.flights.values()):
            pilot = flight.pilot
            if pilot.waiting_for is Clearance.LINEUP:
                pilot.grant(Clearance.LINEUP)
            if pilot.waiting_for is Clearance.TAKEOFF:
                pilot.grant(Clearance.TAKEOFF)
            if pilot.waiting_for is Clearance.LANDING:
                pilot.grant(Clearance.LANDING)


def _nearest_node_id(nodes, lat: float, lon: float, limit_m: float):
    best = None
    best_d = float(limit_m)
    for node_id, node in (nodes or {}).items():
        dist = meters(float(lat), float(lon), float(node.lat), float(node.lon))
        if dist <= best_d:
            best_d = dist
            best = int(node_id)
    return best
