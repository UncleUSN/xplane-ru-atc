"""Диспетчер вышки для AI-бортов: исполнительный, взлёт, посадка, второй круг.

Цикл «игрок ↔ диспетчер» живёт в ``Controller``: вышка AI его не подменяет.
Если передан общий ``RunwaySequencer``, игрок и AI стоят в одной очереди ВПП.
AI запрашивает разрешение через ``AiPilotRadio``, указание уходит в ``RadioBus``
русской фразой диспетчера, борт повторяет его ``readback``. На предварительном
без «занимайте исполнительный» на ВПП не выезжает, без «взлёт разрешаю» разбег
не начинает. На заходе без «посадку разрешаю» на ВПР уходит на второй круг;
«продолжайте заход» снижение не останавливает. Занятая полоса, борт впереди
и короткая прямая дают «ожидайте» и номер в очереди. После посадки —
«освобождайте по …». После освобождения полосы вышка переводит борт на
частоту руления. После взлёта, если привязан круг, вышка передаёт борт на
его частоту. Эшелонирование ``separation`` не меняется.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from ..phraseology.render import Renderer
from ..radio_bus import ROLE_ATC, RadioBus, RadioTransmission
from ..traffic.pilot import Clearance, Pilot, PilotEvent, PilotPhase
from ..traffic.route import meters
from ..traffic.separation import RUNWAY_DEFAULT_LENGTH_M, RunwayStrip
from .phraseology import AiPhrase, AiPilotRadio, AtcInstruction, enqueue_ai_phrase
from .sequence import ROLE_ARRIVAL, ROLE_DEPARTURE, RunwaySequencer, runway_family

# Дальше осевой после пробега полоса уже свободна, даже если фаза ещё посадка.
VACATE_LATERAL_M = 55.0
_AIR_ARRIVAL = frozenset({
    PilotPhase.DESCENT, PilotPhase.APPROACH, PilotPhase.CLIMB,
})


def _clean_runway(rwy: str) -> str:
    return str(rwy or "").strip().upper().replace(" ", "")


@dataclass
class TowerFlight:
    """Один AI-борт на вышке: пилот, радио и выданные разрешения."""

    pilot: Pilot
    radio: AiPilotRadio
    runway: str = ""
    arrival: bool = False
    checked_in: bool = False
    requested_lineup: bool = False
    requested_takeoff: bool = False
    requested_landing: bool = False
    reported_vacated: bool = False
    reported_go_around: bool = False
    commanded_go_around: bool = False
    lineup_cleared: bool = False
    takeoff_cleared: bool = False
    landing_cleared: bool = False
    continue_cleared: bool = False
    handed_off: bool = False
    ground_checked_in: bool = False
    radar_handed_off: bool = False
    radar_checked_in: bool = False
    pending_request: str = ""
    last_instruction: Optional[AtcInstruction] = None
    last_request: Optional[AiPhrase] = None
    last_readback: Optional[AiPhrase] = None
    last_atc_display: str = ""
    last_atc_speech: str = ""
    last_request_tx: Optional[RadioTransmission] = None
    last_readback_tx: Optional[RadioTransmission] = None
    auto_issue: str = ""
    event_cursor: int = 0
    sequence_wait: str = ""
    vacate_issued: bool = False

    @property
    def ident(self) -> str:
        return self.pilot.plan.ident

    @property
    def callsign(self) -> str:
        return self.pilot.plan.callsign


class TowerAtc:
    """Вышка AI. Частота — орган старта, очередь — ``RadioBus``."""

    def __init__(
        self,
        bus: RadioBus,
        *,
        freq: float = 118.7,
        station: str = "Шереметьево-Старт",
        ground=None,
        ground_freq: float = 121.8,
        ground_station: str = "Шереметьево-Руление",
        radar=None,
        radar_freq: float = 120.675,
        radar_station: str = "Шереметьево-Круг",
        auto_respond: bool = False,
        clock_start: float = 0.0,
        sequencer: Optional[RunwaySequencer] = None,
        sequence: bool = True,
        taxi_network=None,
    ) -> None:
        self.bus = bus
        self.freq = float(freq)
        self.station = " ".join(str(station or "").split())
        self.ground = ground
        self.ground_freq = float(ground_freq)
        self.ground_station = " ".join(str(ground_station or "").split())
        self.radar = radar
        self.radar_freq = float(radar_freq)
        self.radar_station = " ".join(str(radar_station or "").split())
        self.auto_respond = bool(auto_respond)
        self.now = float(clock_start)
        self.flights: Dict[str, TowerFlight] = {}
        self.atc_log: List[Tuple[str, str, str]] = []
        self._lock = threading.RLock()
        self._deferred: List[Tuple] = []
        if sequencer is not None:
            self.sequencer = sequencer
        elif sequence:
            self.sequencer = RunwaySequencer(clock_start=clock_start, taxi_network=taxi_network)
        else:
            self.sequencer = None
        if taxi_network is not None and self.sequencer is not None:
            self.sequencer.set_taxi_network(taxi_network)

    def add(
        self,
        pilot: Pilot,
        *,
        runway: str = "",
        radio: Optional[AiPilotRadio] = None,
        arrival: Optional[bool] = None,
    ) -> TowerFlight:
        """Поставить борт под управление. ``auto_clear`` снимается: без радио не летит."""
        with self._lock:
            return self._add(pilot, runway=runway, radio=radio, arrival=arrival)

    def _add(
        self,
        pilot,
        *,
        runway: str = "",
        radio: Optional[AiPilotRadio] = None,
        arrival: Optional[bool] = None,
    ) -> TowerFlight:
        if pilot.plan.ident in self.flights:
            raise ValueError(f"борт {pilot.plan.ident} уже на связи")
        pilot.auto_clear = False
        if arrival is None:
            arrival = pilot.phase in _AIR_ARRIVAL or (
                pilot.phase in (PilotPhase.LANDING, PilotPhase.TAXI_IN, PilotPhase.ARRIVED)
            )
        if radio is None:
            radio = AiPilotRadio(pilot.plan.callsign, airline=pilot.plan.airline)
        radio.tune(self.freq)
        default_rwy = (
            pilot.plan.arrival_runway.name if arrival else pilot.plan.departure_runway.name
        )
        flight = TowerFlight(
            pilot=pilot,
            radio=radio,
            runway=_clean_runway(runway or default_rwy),
            arrival=bool(arrival),
            event_cursor=len(pilot.events),
        )
        self.flights[pilot.plan.ident] = flight
        self._ensure_strips(pilot)
        self._sync_sequence(flight)
        return flight

    def remove(self, ident: str) -> None:
        with self._lock:
            self.flights.pop(ident, None)
            self._deferred = [item for item in self._deferred if item[1] != ident]
            if self.sequencer is not None:
                self.sequencer.remove(ident)

    def flight(self, ident: str) -> TowerFlight:
        with self._lock:
            try:
                return self.flights[ident]
            except KeyError as exc:
                raise KeyError(f"борт {ident} не на связи с вышкой") from exc

    def tick(self, dt: float, *, step_pilots: bool = True) -> None:
        """Шаг бортов (если нужно), разбор событий и очередь эфира."""
        if dt < 0.0:
            raise ValueError("dt: отрицательный шаг не двигает борт")
        with self._lock:
            self.now += float(dt)
            if self.sequencer is not None:
                self.sequencer.tick(dt)
            if step_pilots:
                for flight in self.flights.values():
                    if dt > 0.0 and not self._ground_owns(flight):
                        flight.pilot.step(dt)
            self._observe()
            self.bus.tick(self.now)
            self._flush_radio()

    def after_traffic(self, dt: float) -> None:
        """После ``TrafficManager.tick``: события и эфир. Борта уже шагнули."""
        if dt < 0.0:
            raise ValueError("dt: отрицательный шаг не двигает борт")
        with self._lock:
            self.now += float(dt)
            if self.sequencer is not None:
                self.sequencer.tick(dt)
            self._observe()
            self.bus.tick(self.now)
            self._flush_radio()

    def observe(self) -> None:
        with self._lock:
            self._observe()

    def drain_radio(self, *, step_s: float = 8.0, limit: int = 80) -> None:
        """Доиграть очередь эфира. Кинематику не двигает."""
        with self._lock:
            for _ in range(limit):
                self._flush_radio()
                waiting_auto = any(
                    flight.auto_issue or flight.sequence_wait
                    for flight in self.flights.values()
                )
                waiting_handoff = any(
                    flight.reported_vacated and not flight.handed_off
                    for flight in self.flights.values()
                )
                waiting_checkin = any(
                    flight.handed_off and not flight.ground_checked_in
                    for flight in self.flights.values()
                )
                waiting_radar = any(
                    (not flight.arrival)
                    and (not flight.pilot.state.on_ground)
                    and flight.pilot.phase in (PilotPhase.CLIMB, PilotPhase.TAKEOFF)
                    and not flight.radar_handed_off
                    for flight in self.flights.values()
                )
                waiting_radar_in = any(
                    flight.radar_handed_off and not flight.radar_checked_in
                    for flight in self.flights.values()
                )
                if (
                    not self.bus.pending()
                    and not self.bus.active()
                    and not self._deferred
                    and not waiting_auto
                    and not waiting_checkin
                    and not waiting_radar_in
                    and not (self.auto_respond and waiting_handoff)
                    and not (self.auto_respond and self.radar is not None and waiting_radar)
                ):
                    return
                self.now += float(step_s)
                self.bus.tick(self.now)
            self._flush_radio()

    def issue_lineup(self, ident: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            self._sync_sequence(flight)
            if not self._sequence_allows(flight, "lineup"):
                raise ValueError("исполнительный: борт не первый или ВПП занята")
            flight.lineup_cleared = True
            flight.pilot.grant(Clearance.LINEUP)
            flight.sequence_wait = ""
            if self.sequencer is not None:
                self.sequencer.reserve(flight.ident)
            ins = AtcInstruction("lineup", runway=flight.runway)
            self._speak_and_readback(
                flight, ins, f"{{cs}}, занимайте исполнительный старт ВПП {{rwy:{flight.runway}}}",
            )
            flight.pending_request = ""
            return ins

    def issue_takeoff(self, ident: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            ready = flight.lineup_cleared or flight.pilot.phase in (
                PilotPhase.LINEUP, PilotPhase.TAKEOFF,
            )
            if not ready:
                raise ValueError("взлёт: сначала нужен исполнительный")
            self._sync_sequence(flight)
            if not self._sequence_allows(flight, "takeoff"):
                raise ValueError("взлёт: ВПП занята или на прямой другой борт")
            flight.takeoff_cleared = True
            flight.sequence_wait = ""
            flight.pilot.grant(Clearance.TAKEOFF)
            if self.sequencer is not None:
                self.sequencer.reserve(flight.ident)
            ins = AtcInstruction("takeoff", runway=flight.runway)
            self._speak_and_readback(
                flight, ins, f"{{cs}}, ВПП {{rwy:{flight.runway}}}, взлёт разрешаю",
            )
            flight.pending_request = ""
            return ins

    def issue_continue(self, ident: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            flight.continue_cleared = True
            ins = AtcInstruction("continue_approach", runway=flight.runway)
            self._speak_and_readback(flight, ins, "{cs}, продолжайте заход")
            flight.pending_request = ""
            return ins

    def issue_landing(self, ident: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            self._sync_sequence(flight)
            if not self._sequence_allows(flight, "landing"):
                raise ValueError("посадка: борт не первый или ВПП занята")
            flight.landing_cleared = True
            flight.sequence_wait = ""
            flight.pilot.grant(Clearance.LANDING)
            if self.sequencer is not None:
                self.sequencer.reserve(flight.ident)
            ins = AtcInstruction("landing", runway=flight.runway)
            self._speak_and_readback(
                flight, ins, f"{{cs}}, ВПП {{rwy:{flight.runway}}}, посадку разрешаю",
            )
            flight.pending_request = ""
            return ins

    def issue_go_around(self, ident: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            if not flight.pilot.go_around("указание вышки"):
                raise ValueError("уход на второй круг: борт уже на земле")
            flight.commanded_go_around = True
            flight.landing_cleared = False
            flight.continue_cleared = False
            flight.sequence_wait = ""
            flight.requested_landing = False
            if self.sequencer is not None:
                self.sequencer.leave_queue(flight.ident)
            ins = AtcInstruction("go_around")
            self._speak_and_readback(flight, ins, "{cs}, уходите на второй круг")
            flight.pending_request = ""
            return ins

    def issue_contact_ground(self, ident: str) -> AtcInstruction:
        """После освобождения ВПП: «работайте с рулением <частота>»."""
        with self._lock:
            flight = self._flight(ident)
            if not flight.reported_vacated:
                raise ValueError("полоса ещё не освобождена")
            if flight.handed_off and flight.last_instruction is not None:
                return flight.last_instruction
            ins = AtcInstruction(
                "contact", station=self.ground_station, freq=self.ground_freq,
            )
            self._speak_and_readback(
                flight,
                ins,
                f"{{cs}}, работайте с {self.ground_station} {{freq:{self.ground_freq}}}",
            )
            flight.pending_request = ""
            return ins

    def issue_contact_radar(self, ident: str) -> AtcInstruction:
        """После взлёта: «работайте с кругом <частота>»."""
        with self._lock:
            flight = self._flight(ident)
            if flight.arrival:
                raise ValueError("прилёт на круг с вышки не передаём")
            if flight.pilot.state.on_ground:
                raise ValueError("борт ещё на земле")
            if flight.radar_handed_off and flight.last_instruction is not None:
                return flight.last_instruction
            ins = AtcInstruction(
                "contact", station=self.radar_station, freq=self.radar_freq,
            )
            self._speak_and_readback(
                flight,
                ins,
                f"{{cs}}, работайте с {self.radar_station} {{freq:{self.radar_freq}}}",
            )
            flight.pending_request = ""
            return ins

    def issue_standby(self, ident: str) -> str:
        """Отказ без разрешения: борт остаётся ждать."""
        with self._lock:
            flight = self._flight(ident)
            display, speech = self._render(flight, self._standby_template(flight))
            if self._request_unfinished(flight):
                self._deferred.append(("standby", flight.ident, display, speech))
            else:
                self._enqueue_atc(flight, display)
                flight.last_atc_display = display
                flight.last_atc_speech = speech
            flight.pending_request = ""
            return display

    def radio_texts(self) -> List[str]:
        return [tx.text for tx in self.bus.journal()]

    def _flight(self, ident: str) -> TowerFlight:
        try:
            return self.flights[ident]
        except KeyError as exc:
            raise KeyError(f"борт {ident} не на связи с вышкой") from exc

    def _ground_owns(self, flight: TowerFlight) -> bool:
        """После передачи земле шаг кинематики делает GroundAtc, не вышка."""
        if flight.handed_off and self.ground is not None:
            if flight.ident in getattr(self.ground, "flights", {}):
                return True
        if flight.radar_handed_off and self.radar is not None:
            return flight.ident in getattr(self.radar, "flights", {})
        return False

    def _observe(self) -> None:
        for flight in list(self.flights.values()):
            self._observe_flight(flight)
            self._sync_sequence(flight)
            self._maybe_vacate_instruction(flight)

    def _flush_radio(self) -> None:
        self._flush_deferred()
        self._flush_auto()
        self._flush_handoff()
        self._flush_ground_checkin()
        self._flush_radar_handoff()
        self._flush_radar_checkin()
        if self.bus.pending() and not self.bus.active():
            self.bus.tick(self.now)

    def _observe_flight(self, flight: TowerFlight) -> None:
        events = flight.pilot.events
        fresh = events[flight.event_cursor:]
        flight.event_cursor = len(events)
        for event in fresh:
            if event is PilotEvent.HOLDING_SHORT:
                self._on_holding_short(flight)
            elif event is PilotEvent.LINED_UP:
                self._request_takeoff(flight)
            elif event is PilotEvent.APPROACHING:
                self._on_approaching(flight)
            elif event is PilotEvent.GO_AROUND:
                self._on_go_around(flight)
            elif event is PilotEvent.LANDED:
                flight.reported_go_around = False
        if flight.arrival:
            self._observe_arrival(flight)
        else:
            self._observe_departure(flight)
        if self._runway_vacated(flight):
            self._report_vacated(flight)

    def _observe_departure(self, flight: TowerFlight) -> None:
        pilot = flight.pilot
        if (
            not flight.requested_lineup
            and not flight.lineup_cleared
            and (
                pilot.waiting_for is Clearance.LINEUP
                or (pilot.phase is PilotPhase.TAXI_OUT and pilot._chase.holding)
            )
        ):
            self._request_lineup(flight)
        if (
            not flight.requested_takeoff
            and not flight.takeoff_cleared
            and (
                PilotEvent.LINED_UP in pilot.events
                or pilot.waiting_for is Clearance.TAKEOFF
            )
        ):
            self._request_takeoff(flight)

    def _observe_arrival(self, flight: TowerFlight) -> None:
        # Передача с круга или подхода может прийти ещё на снижении:
        # выход «на посадочном» нужен сразу, посадку ждём на глиссаде.
        if (
            not flight.checked_in
            and not flight.pilot.state.on_ground
            and flight.pilot.phase in (
                PilotPhase.DESCENT, PilotPhase.APPROACH, PilotPhase.CLIMB, PilotPhase.CRUISE,
            )
        ):
            self._check_in_arrival(flight)
        if flight.pilot.phase is PilotPhase.APPROACH:
            self._on_approaching(flight)

    def _on_holding_short(self, flight: TowerFlight) -> None:
        if flight.arrival:
            return
        if flight.pilot.waiting_for is Clearance.LINEUP or (
            flight.pilot.phase is PilotPhase.TAXI_OUT and flight.pilot._chase.holding
        ):
            self._request_lineup(flight)

    def _on_approaching(self, flight: TowerFlight) -> None:
        if not flight.arrival:
            flight.arrival = True
        if not flight.checked_in:
            self._check_in_arrival(flight)
        self._request_landing(flight)

    def _on_go_around(self, flight: TowerFlight) -> None:
        flight.landing_cleared = False
        flight.requested_landing = False
        flight.continue_cleared = False
        flight.sequence_wait = ""
        if self.sequencer is not None:
            self.sequencer.leave_queue(flight.ident)
        if flight.commanded_go_around:
            flight.reported_go_around = True
            flight.commanded_go_around = False
            return
        if flight.reported_go_around:
            return
        flight.reported_go_around = True
        phrase = flight.radio.report_go_around(station=self.station)
        flight.last_request_tx = self._enqueue_ai(flight, phrase)
        flight.pending_request = "go_around"
        flight.last_request = phrase

    def _request_lineup(self, flight: TowerFlight) -> None:
        if flight.requested_lineup or flight.lineup_cleared:
            return
        flight.requested_lineup = True
        if not flight.checked_in:
            self._check_in_departure(flight)
        phrase = flight.radio.ready_preliminary(station=self.station, runway=flight.runway)
        flight.last_request_tx = self._enqueue_ai(flight, phrase)
        flight.pending_request = "ready_preliminary"
        flight.last_request = phrase
        self._join_departure(flight)
        if self.auto_respond:
            flight.auto_issue = "lineup"

    def _request_takeoff(self, flight: TowerFlight) -> None:
        if flight.requested_takeoff or flight.takeoff_cleared:
            return
        flight.requested_takeoff = True
        if not flight.checked_in:
            self._check_in_departure(flight)
        phrase = flight.radio.ready_executive(station=self.station, runway=flight.runway)
        flight.last_request_tx = self._enqueue_ai(flight, phrase)
        flight.pending_request = "ready_executive"
        flight.last_request = phrase
        self._join_departure(flight)
        if self.auto_respond:
            flight.auto_issue = "takeoff"

    def _request_landing(self, flight: TowerFlight) -> None:
        if flight.requested_landing or flight.landing_cleared:
            return
        if flight.pilot.phase is not PilotPhase.APPROACH:
            return
        flight.requested_landing = True
        phrase = flight.radio.request_landing(station=self.station, runway=flight.runway)
        flight.last_request_tx = self._enqueue_ai(flight, phrase)
        flight.pending_request = "request_landing"
        flight.last_request = phrase
        self._join_arrival(flight)
        if self.auto_respond:
            flight.auto_issue = "landing"

    def _check_in_departure(self, flight: TowerFlight) -> None:
        if flight.checked_in:
            return
        flight.checked_in = True
        phrase = flight.radio.check_in_tower(station=self.station, runway=flight.runway)
        self._enqueue_ai(flight, phrase)

    def _check_in_arrival(self, flight: TowerFlight) -> None:
        if flight.checked_in:
            return
        flight.checked_in = True
        phrase = flight.radio.check_in_tower(
            station=self.station, runway=flight.runway, arrival=True,
        )
        self._enqueue_ai(flight, phrase)

    def _report_vacated(self, flight: TowerFlight) -> None:
        if flight.reported_vacated or not flight.arrival:
            return
        if flight.pilot.phase is PilotPhase.CLIMB:
            return
        flight.reported_vacated = True
        phrase = flight.radio.report_runway_vacated(
            station=self.station, runway=flight.runway,
        )
        flight.last_request_tx = self._enqueue_ai(flight, phrase)
        flight.pending_request = "runway_vacated"
        flight.last_request = phrase
        if self.auto_respond:
            flight.auto_issue = "contact_ground"

    def _runway_vacated(self, flight: TowerFlight) -> bool:
        if not flight.arrival or flight.reported_vacated:
            return False
        pilot = flight.pilot
        if pilot.phase is PilotPhase.ARRIVED:
            return True
        if pilot.phase in (PilotPhase.TAXI_IN, PilotPhase.LANDING) and pilot.state.on_ground:
            return self._off_runway(pilot)
        return False

    def _off_runway(self, pilot: Pilot) -> bool:
        runway = pilot.plan.arrival_runway
        dist = meters(pilot.state.lat, pilot.state.lon, runway.lat, runway.lon)
        if dist < 80.0:
            return False
        # Поперечное смещение от оси: после съезда больше полуширины полосы.
        from ..airspace import angle_diff, bearing_deg
        bearing = bearing_deg(runway.lat, runway.lon, pilot.state.lat, pilot.state.lon)
        along = angle_diff(bearing, runway.heading_deg)
        if along > 90.0:
            return False
        lateral = abs(dist * _sin_deg(along))
        return lateral >= VACATE_LATERAL_M

    def _speak_and_readback(self, flight: TowerFlight, ins: AtcInstruction, template: str) -> None:
        flight.last_instruction = ins
        if self._request_unfinished(flight):
            self._deferred.append(("ins", flight.ident, ins, template))
            return
        self._emit_instruction(flight, ins, template)

    def _emit_instruction(self, flight: TowerFlight, ins: AtcInstruction, template: str) -> None:
        display, speech = self._render(flight, template)
        self._enqueue_atc(flight, display)
        readback = flight.radio.readback(ins)
        flight.last_readback_tx = self._enqueue_ai(flight, readback)
        flight.last_instruction = ins
        flight.last_readback = readback
        flight.last_atc_display = display
        flight.last_atc_speech = speech
        self.atc_log.append((flight.ident, ins.kind, display))
        if ins.kind == "contact" and ins.freq is not None:
            # Частоту меняем после readback: повтор ещё звучит на вышке.
            if abs(float(ins.freq) - self.radar_freq) < 0.02 and not flight.arrival:
                flight.radar_handed_off = True
            else:
                flight.handed_off = True

    def _tx_unfinished(self, tx: Optional[RadioTransmission]) -> bool:
        if tx is None:
            return False
        return any(item is tx for item in self.bus.pending()) or any(
            item is tx for item in self.bus.active()
        )

    def _contact_unfinished(self, flight: TowerFlight) -> bool:
        return self._tx_unfinished(flight.last_readback_tx)

    def _flush_ground_checkin(self) -> None:
        for flight in list(self.flights.values()):
            if not flight.handed_off or flight.ground_checked_in:
                continue
            if self._contact_unfinished(flight):
                continue
            flight.radio.tune(self.ground_freq)
            self._handoff_ground(flight)

    def _handoff_ground(self, flight: TowerFlight) -> None:
        flight.ground_checked_in = True
        ground = self.ground
        if ground is not None and flight.ident not in getattr(ground, "flights", {}):
            try:
                ground.add(
                    flight.pilot,
                    stand=flight.pilot.plan.arrival_stand.name,
                    runway=flight.runway,
                    radio=flight.radio,
                    arrival=True,
                )
            except ValueError:
                pass
        phrase = flight.radio.check_in_ground(
            station=self.ground_station,
            stand=flight.pilot.plan.arrival_stand.name,
        )
        state = flight.pilot.state
        enqueue_ai_phrase(
            self.bus,
            self.ground_freq,
            phrase,
            lat=state.lat,
            lon=state.lon,
            alt_ft=state.alt_ft,
            now=self.now,
        )

    def _request_unfinished(self, flight: TowerFlight) -> bool:
        tx = flight.last_request_tx
        if tx is None:
            return False
        return any(item is tx for item in self.bus.pending()) or any(
            item is tx for item in self.bus.active()
        )

    def _flush_auto(self) -> None:
        if not self.auto_respond:
            return
        for flight in list(self.flights.values()):
            kind = flight.auto_issue
            if (
                not kind
                or self._request_unfinished(flight)
                or self._tx_unfinished(flight.last_readback_tx)
            ):
                continue
            flight.auto_issue = ""
            if kind == "lineup" and not flight.lineup_cleared:
                self._auto_or_wait(flight, "lineup")
            elif kind == "takeoff" and not flight.takeoff_cleared:
                self._auto_or_wait(flight, "takeoff")
            elif kind == "landing" and not flight.landing_cleared:
                self._auto_or_wait(flight, "landing")
            elif kind == "contact_ground" and not flight.handed_off:
                self.issue_contact_ground(flight.ident)
            elif kind == "contact_radar" and not flight.radar_handed_off:
                self.issue_contact_radar(flight.ident)
        self._flush_sequence_wait()

    def _flush_deferred(self) -> None:
        kept: List[Tuple] = []
        for item in self._deferred:
            ident = item[1]
            flight = self.flights.get(ident)
            if flight is None:
                continue
            if self._request_unfinished(flight):
                kept.append(item)
                continue
            if item[0] == "standby":
                _kind, _ident, display, speech = item
                self._enqueue_atc(flight, display)
                flight.last_atc_display = display
                flight.last_atc_speech = speech
            else:
                _kind, _ident, ins, template = item
                self._emit_instruction(flight, ins, template)
        self._deferred = kept

    def _flush_handoff(self) -> None:
        if not self.auto_respond:
            return
        for flight in list(self.flights.values()):
            if (
                flight.reported_vacated
                and not flight.handed_off
                and not flight.auto_issue
                and not self._request_unfinished(flight)
                and not self._tx_unfinished(flight.last_readback_tx)
            ):
                self.issue_contact_ground(flight.ident)

    def _flush_radar_handoff(self) -> None:
        if not self.auto_respond or self.radar is None:
            return
        for flight in list(self.flights.values()):
            if flight.arrival or flight.radar_handed_off or flight.auto_issue:
                continue
            if flight.pilot.state.on_ground:
                continue
            if flight.pilot.phase not in (PilotPhase.TAKEOFF, PilotPhase.CLIMB):
                continue
            if self._request_unfinished(flight) or self._tx_unfinished(flight.last_readback_tx):
                continue
            if (
                flight.last_instruction is not None
                and flight.last_instruction.kind == "contact"
            ):
                continue
            self.issue_contact_radar(flight.ident)

    def _radar_contact_unfinished(self, flight: TowerFlight) -> bool:
        return self._tx_unfinished(flight.last_readback_tx)

    def _flush_radar_checkin(self) -> None:
        for flight in list(self.flights.values()):
            if not flight.radar_handed_off or flight.radar_checked_in:
                continue
            if self._radar_contact_unfinished(flight):
                continue
            flight.radio.tune(self.radar_freq)
            self._handoff_radar(flight)

    def _handoff_radar(self, flight: TowerFlight) -> None:
        flight.radar_checked_in = True
        radar = self.radar
        if radar is not None and flight.ident not in getattr(radar, "flights", {}):
            try:
                radar.add(
                    flight.pilot,
                    runway=flight.runway,
                    radio=flight.radio,
                    arrival=False,
                )
            except ValueError as exc:
                if "уже на связи" not in str(exc):
                    flight.radar_checked_in = False
                    raise

    def _ensure_strips(self, pilot: Pilot) -> None:
        seq = self.sequencer
        if seq is None:
            return
        dep = pilot.plan.departure_runway
        arr = pilot.plan.arrival_runway
        strips = list(seq.strips)
        seen = {runway_family(strip.name) for strip in strips}
        for runway, other in ((dep, arr), (arr, dep)):
            family = runway_family(runway.name)
            if family in seen:
                continue
            seen.add(family)
            pair = meters(dep.lat, dep.lon, arr.lat, arr.lon) > 500.0
            strips.append(RunwayStrip(
                runway.name, runway.lat, runway.lon, runway.heading_deg,
                length_m=(
                    meters(runway.lat, runway.lon, other.lat, other.lon)
                    if pair else RUNWAY_DEFAULT_LENGTH_M
                ),
                opposite_lat=other.lat if pair else None,
                opposite_lon=other.lon if pair else None,
            ))
        seq.set_strips(strips)

    def _sync_sequence(self, flight: TowerFlight) -> None:
        seq = self.sequencer
        if seq is None:
            return
        requested = None
        if flight.arrival:
            requested = bool(
                flight.requested_landing or flight.landing_cleared
            ) and not flight.reported_vacated
            if flight.pilot.phase is PilotPhase.CLIMB:
                requested = False
        else:
            requested = bool(
                flight.requested_lineup or flight.lineup_cleared or flight.takeoff_cleared
            ) and flight.pilot.state.on_ground
        seq.observe_pilot(flight.pilot, requested=requested)
        if requested and flight.arrival:
            seq.join_arrival(flight.ident, runway=flight.runway)
        elif requested:
            seq.join_departure(flight.ident, runway=flight.runway)
        elif not requested:
            seq.leave_queue(flight.ident)
        reserved = bool(
            flight.landing_cleared or flight.lineup_cleared or flight.takeoff_cleared
        ) and not flight.reported_vacated
        if flight.pilot.phase is PilotPhase.CLIMB and flight.arrival:
            reserved = False
        # Вылет уже в воздухе: бронь полосы не держит следующую посадку.
        if (
            not flight.arrival
            and not flight.pilot.state.on_ground
            and flight.pilot.phase in (PilotPhase.TAKEOFF, PilotPhase.CLIMB, PilotPhase.CRUISE)
        ):
            reserved = False
        if reserved:
            seq.reserve(flight.ident)
        elif not requested:
            seq.release_reservation(flight.ident)

    def _join_departure(self, flight: TowerFlight) -> None:
        if self.sequencer is None:
            return
        self._sync_sequence(flight)
        self.sequencer.join_departure(flight.ident, runway=flight.runway)

    def _join_arrival(self, flight: TowerFlight) -> None:
        if self.sequencer is None:
            return
        self._sync_sequence(flight)
        self.sequencer.join_arrival(flight.ident, runway=flight.runway)

    def _sequence_allows(self, flight: TowerFlight, kind: str) -> bool:
        seq = self.sequencer
        if seq is None:
            return True
        if kind == "lineup":
            return seq.may_lineup(flight.ident, flight.runway)
        if kind == "takeoff":
            return seq.may_takeoff(flight.ident, flight.runway)
        if kind == "landing":
            return seq.may_land(flight.ident, flight.runway)
        return True

    def _standby_template(self, flight: TowerFlight) -> str:
        seq = self.sequencer
        if seq is None:
            return "{cs}, ожидайте"
        slot = seq.slot(flight.ident, flight.runway)
        if slot is None:
            return "{cs}, ожидайте"
        return "{cs}, " + slot.wait_template()

    def _auto_or_wait(self, flight: TowerFlight, kind: str) -> None:
        self._sync_sequence(flight)
        if self._sequence_allows(flight, kind):
            if kind == "lineup":
                self.issue_lineup(flight.ident)
            elif kind == "takeoff":
                self.issue_takeoff(flight.ident)
            elif kind == "landing":
                self.issue_landing(flight.ident)
            return
        flight.sequence_wait = kind
        self.issue_standby(flight.ident)

    def _flush_sequence_wait(self) -> None:
        if not self.auto_respond or self.sequencer is None:
            return
        for flight in list(self.flights.values()):
            kind = flight.sequence_wait
            if not kind:
                continue
            if self._request_unfinished(flight) or self._tx_unfinished(flight.last_readback_tx):
                continue
            self._sync_sequence(flight)
            if not self._sequence_allows(flight, kind):
                continue
            flight.sequence_wait = ""
            if kind == "lineup" and not flight.lineup_cleared:
                self.issue_lineup(flight.ident)
            elif kind == "takeoff" and not flight.takeoff_cleared:
                self.issue_takeoff(flight.ident)
            elif kind == "landing" and not flight.landing_cleared:
                self.issue_landing(flight.ident)

    def _maybe_vacate_instruction(self, flight: TowerFlight) -> None:
        if not flight.arrival or flight.vacate_issued or not flight.landing_cleared:
            return
        if flight.pilot.phase not in (PilotPhase.LANDING, PilotPhase.TAXI_IN):
            return
        if not flight.pilot.state.on_ground:
            return
        flight.vacate_issued = True
        taxiway = ""
        if self.sequencer is not None:
            slot = self.sequencer.slot(flight.ident, flight.runway)
            if slot is not None:
                taxiway = slot.exit_taxiway
            if not taxiway:
                taxiway = self.sequencer.exit_for(
                    flight.runway, lat=flight.pilot.state.lat, lon=flight.pilot.state.lon,
                )
        if taxiway:
            from .phraseology import taxiway_words
            shown, _spoken = taxiway_words(taxiway)
            template = f"{{cs}}, освобождайте по {shown}"
            ins = AtcInstruction("vacate", runway=flight.runway, taxiways=(taxiway,))
        else:
            template = "{cs}, освобождайте ВПП"
            ins = AtcInstruction("vacate", runway=flight.runway)
        self._speak_and_readback(flight, ins, template)

    def _render(self, flight: TowerFlight, template: str) -> Tuple[str, str]:
        ident = flight.radio.identity
        renderer = Renderer(ident.spoken, ident.number)
        return renderer.render(template)

    def _tx_freq(self, flight: TowerFlight) -> float:
        if flight.radio.freq is not None:
            return float(flight.radio.freq)
        return self.freq

    def _enqueue_atc(self, flight: TowerFlight, text: str) -> RadioTransmission:
        state = flight.pilot.state
        return self.bus.enqueue(
            self._tx_freq(flight),
            ROLE_ATC,
            self.station,
            text,
            lat=state.lat,
            lon=state.lon,
            alt_ft=state.alt_ft,
            aircraft_id=flight.ident,
            now=self.now,
        )

    def _enqueue_ai(self, flight: TowerFlight, phrase: AiPhrase) -> RadioTransmission:
        state = flight.pilot.state
        return enqueue_ai_phrase(
            self.bus,
            self._tx_freq(flight),
            phrase,
            lat=state.lat,
            lon=state.lon,
            alt_ft=state.alt_ft,
            now=self.now,
        )


def _sin_deg(angle: float) -> float:
    import math
    return math.sin(math.radians(angle))
