"""Живая сессия AI-трафика: земля, вышка и подход на общей шине эфира.

Спавнер с ``auto_clear=False`` сам разрешений не выдаёт. Этот контур
сажает борта на ``GroundAtc`` / ``TowerAtc`` / ``ApproachAtc``, передаёт
их между органами и при ``auto_respond`` закрывает пересечения ВПП.
Частоты берутся у аэродрома так же, как у диспетчера игрока: нет органа —
следующий по цепочке ``FALLBACK``.
"""
from __future__ import annotations

import logging
from typing import Iterable, Optional

from ..controller import FALLBACK
from ..radio_bus import RadioBus
from ..traffic.pilot import Clearance, Pilot, PilotEvent, PilotPhase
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

    def sync(self, pilots: Iterable[Pilot]) -> None:
        """Поставить новые борта на связь и снять ушедшие."""
        live = {pilot.plan.ident: pilot for pilot in pilots}
        for ident in list(self._known()):
            if ident not in live:
                self._drop(ident)
        for pilot in live.values():
            self._ensure(pilot)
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
        self._recover_missed()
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
                return None
            stand = pilot.plan.stand.name
            runway = pilot.plan.departure_runway.name
            return router.to_runway(stand, runway, width=width)
        except Exception:
            return None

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
        if self.tower is None:
            return
        target = self.radar or self.approach
        if target is None:
            return
        for ident, flight in list(self.tower.flights.items()):
            pilot = flight.pilot
            if not flight.arrival or pilot.state.on_ground:
                continue
            if not flight.reported_go_around and PilotEvent.GO_AROUND not in pilot.events:
                continue
            if pilot.phase is not PilotPhase.CLIMB:
                continue
            # Событие ухода остаётся в журнале пилота. Без этой метки борт
            # снимали с вышки после каждой передачи и снова выдавали заход.
            if getattr(pilot, "_missed_recovered", False):
                continue
            self._drop(ident)
            try:
                self._assign_air(pilot)
                pilot._missed_recovered = True
            except Exception:
                log.exception("Трафик: борт %s не вернулся на круг после ухода", ident)
                pilot.auto_clear = True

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
