"""Диспетчер земли для AI-бортов: буксировка, руление, hold short, пересечение.

Цикл «игрок ↔ диспетчер» сюда не входит: ``Controller.on_pilot`` по-прежнему
работает только с самолётом пользователя. AI запрашивает разрешение через
``AiPilotRadio``, указание уходит в ``RadioBus`` русской фразой диспетчера,
борт повторяет его ``readback``. Движение начинается только после выданного
разрешения. На пересечении и на предварительном старте борт стоит, пока нет
«пересекайте ВПП» (выезд на исполнительный — задача #37). «Уступите борту»
держит ``give_way_hold`` и не подменяет эшелонирование ``separation``.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from ..phraseology.render import Renderer
from ..radio_bus import ROLE_ATC, RadioBus, RadioTransmission
from ..traffic.pilot import Clearance, Pilot, PilotEvent, PilotPhase, with_taxi_routes
from ..traffic.route import meters
from .callsign import spoken_callsign
from .phraseology import AiPhrase, AiPilotRadio, AtcInstruction, enqueue_ai_phrase

# Дальше этого уступающий уже не держит путь занятым названным бортом.
GIVE_WAY_CLEAR_M = 160.0
# Чужая точка на текущем плече ближе этого ещё занимает путь.
GIVE_WAY_LEAD_M = 80.0
# Совпадение текущей точки с hold short маршрутизатора.
HOLD_MATCH_M = 40.0
_HOLD_NAME_SKIP = frozenset({"HOLD", "TAXI", "STAND", "PUSHBACK", "LINEUP", "START", "END"})
_GROUND_PHASES = frozenset({
    PilotPhase.PARKED,
    PilotPhase.PUSHBACK,
    PilotPhase.TAXI_OUT,
    PilotPhase.TAXI_IN,
    PilotPhase.LINEUP,
    PilotPhase.ARRIVED,
    PilotPhase.LANDING,
})

def _clean_runway(rwy: str) -> str:
    return str(rwy or "").strip().upper().replace(" ", "")


def _same_runway(left: str, right: str) -> bool:
    """Одна полоса: тот же конец или встречный (06C и 24C)."""
    from ..navdata.taxi_route import _same_runway as matched
    return bool(matched(left, right))


@dataclass
class GroundFlight:
    """Один AI-борт на земле: пилот, радио и выданные разрешения."""

    pilot: Pilot
    radio: AiPilotRadio
    route: object | None = None
    stand: str = ""
    runway: str = ""
    startup_cleared: bool = False
    pushback_cleared: bool = False
    taxi_cleared: bool = False
    pending_request: str = ""
    requested_push: bool = False
    requested_taxi: bool = False
    hold_runway: str = ""
    hold_role: str = ""
    issued_hold: str = ""
    crossed: set = field(default_factory=set)
    give_way_to: str = ""
    arrival: bool = False
    last_instruction: Optional[AtcInstruction] = None
    last_request: Optional[AiPhrase] = None
    last_readback: Optional[AiPhrase] = None
    last_atc_display: str = ""
    last_atc_speech: str = ""
    last_request_tx: Optional[RadioTransmission] = None
    auto_issue: str = ""
    event_cursor: int = 0

    @property
    def ident(self) -> str:
        return self.pilot.plan.ident

    @property
    def callsign(self) -> str:
        return self.pilot.plan.callsign


class GroundAtc:
    """Наземный диспетчер AI. Частота — орган руления, очередь — ``RadioBus``."""

    def __init__(
        self,
        bus: RadioBus,
        *,
        freq: float = 121.8,
        station: str = "Шереметьево-Руление",
        qnh: int = 1013,
        auto_respond: bool = False,
        clock_start: float = 0.0,
        sequencer=None,
    ) -> None:
        self.bus = bus
        self.freq = float(freq)
        self.station = " ".join(str(station or "").split())
        self.qnh = int(qnh)
        self.auto_respond = bool(auto_respond)
        self.now = float(clock_start)
        self.flights: Dict[str, GroundFlight] = {}
        self.atc_log: List[Tuple[str, str, str]] = []
        self._lock = threading.RLock()
        self._deferred: List[Tuple] = []
        self.sequencer = sequencer
        self.separation = None
        self.session_seed = 0
        self._pass_issued: dict[str, str] = {}
        self._pass_conflicts: set[tuple[str, str]] = set()
        self._priority_lock: dict[tuple[str, ...], str] = {}
        self._pair_yield: dict[tuple[str, str], tuple[str, float]] = {}
        self._continue_issued: set[str] = set()
        self.player_hold_for = ""
        self.player_release = False
        self.linked_pilots: dict = {}

    def add(
        self,
        pilot: Pilot,
        *,
        route=None,
        stand: str = "",
        runway: str = "",
        radio: Optional[AiPilotRadio] = None,
        arrival: bool = False,
    ) -> GroundFlight:
        """Поставить борт под управление. ``auto_clear`` снимается: без радио не едет."""
        with self._lock:
            return self._add(
                pilot, route=route, stand=stand, runway=runway, radio=radio, arrival=arrival,
            )

    def _add(
        self,
        pilot,
        *,
        route=None,
        stand: str = "",
        runway: str = "",
        radio: Optional[AiPilotRadio] = None,
        arrival: bool = False,
    ) -> GroundFlight:
        if pilot.plan.ident in self.flights:
            raise ValueError(f"борт {pilot.plan.ident} уже на связи")
        pilot.auto_clear = False
        if route is not None:
            try:
                if arrival:
                    pilot.plan = with_taxi_routes(pilot.plan, arrival=route)
                else:
                    pilot.plan = with_taxi_routes(pilot.plan, departure=route)
            except ValueError:
                route = None
            else:
                if arrival:
                    if pilot.phase in (PilotPhase.LANDING, PilotPhase.TAXI_IN):
                        pilot._arm_phase(pilot.phase)
                elif pilot.phase in (PilotPhase.PARKED, PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT):
                    pilot._arm_phase(pilot.phase)
        if radio is None:
            radio = AiPilotRadio(pilot.plan.callsign, airline=pilot.plan.airline)
        radio.tune(self.freq)
        if self.separation is not None:
            pilot.taxi_network = getattr(self.separation, "taxi_network", None)
        default_rwy = (
            pilot.plan.arrival_runway.name if arrival else pilot.plan.departure_runway.name
        )
        default_stand = (
            pilot.plan.arrival_stand.name if arrival else pilot.plan.stand.name
        )
        flight = GroundFlight(
            pilot=pilot,
            radio=radio,
            route=route,
            stand=str(stand or default_stand or ""),
            runway=_clean_runway(runway or default_rwy),
            arrival=bool(arrival),
        )
        self.flights[pilot.plan.ident] = flight
        return flight

    def remove(self, ident: str) -> None:
        """Снять борт с руления. Уступившие ему больше не ждут исчезнувший борт."""
        with self._lock:
            self.flights.pop(ident, None)
            self._deferred = [item for item in self._deferred if item[1] != ident]
            self._priority_lock = {
                key: value for key, value in self._priority_lock.items()
                if ident not in key
            }
            self._release_give_way()

    def flight(self, ident: str) -> GroundFlight:
        with self._lock:
            try:
                return self.flights[ident]
            except KeyError as exc:
                raise KeyError(f"борт {ident} не на связи с рулением") from exc

    def tick(self, dt: float, *, step_pilots: bool = True) -> None:
        """Шаг бортов (если нужно), разбор событий, уступка и очередь эфира."""
        if dt < 0.0:
            raise ValueError("dt: отрицательный шаг не двигает борт")
        with self._lock:
            self.now += float(dt)
            if step_pilots:
                for flight in self.flights.values():
                    if dt > 0.0:
                        flight.pilot.step(dt)
            self._observe()
            self.bus.tick(self.now)
            self._flush_radio()

    def after_traffic(self, dt: float) -> None:
        """После ``TrafficManager.tick``: события, уступка и эфир. Борта уже шагнули."""
        if dt < 0.0:
            raise ValueError("dt: отрицательный шаг не двигает борт")
        with self._lock:
            self.now += float(dt)
            self._observe()
            self.bus.tick(self.now)
            self._flush_radio()

    def observe(self) -> None:
        """Разобрать новые события пилотов и отпустить уступивших, если путь свободен."""
        with self._lock:
            self._observe()

    def drain_radio(self, *, step_s: float = 8.0, limit: int = 80) -> None:
        """Доиграть очередь эфира. Кинематику не двигает."""
        with self._lock:
            for _ in range(limit):
                self._flush_radio()
                waiting_auto = any(flight.auto_issue for flight in self.flights.values())
                if (
                    not self.bus.pending()
                    and not self.bus.active()
                    and not self._deferred
                    and not waiting_auto
                ):
                    return
                self.now += float(step_s)
                self.bus.tick(self.now)
            self._flush_radio()

    def issue_startup(self, ident: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            flight.startup_cleared = True
            ins = AtcInstruction("startup", qnh=self.qnh)
            self._speak_and_readback(
                flight, ins, f"{{cs}}, запуск разрешаю, {{qnh:{self.qnh}}}",
            )
            flight.pending_request = ""
            return ins

    def issue_pushback(self, ident: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            flight.pushback_cleared = True
            if flight.pilot.plan.pushback.points:
                flight.pilot.grant(Clearance.PUSHBACK)
            ins = AtcInstruction("pushback")
            self._speak_and_readback(flight, ins, "{cs}, буксировку разрешаю")
            flight.pending_request = ""
            return ins

    def issue_push_start(self, ident: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            flight.startup_cleared = True
            flight.pushback_cleared = True
            if flight.pilot.plan.pushback.points:
                flight.pilot.grant(Clearance.PUSHBACK)
            elif not flight.taxi_cleared:
                # Без выталкивания стоянка уходит в руление только по разрешению руления.
                pass
            ins = AtcInstruction("push_start", qnh=self.qnh)
            self._speak_and_readback(
                flight, ins, f"{{cs}}, буксировку и запуск разрешаю, {{qnh:{self.qnh}}}",
            )
            flight.pending_request = ""
            return ins

    def issue_taxi(self, ident: str, route=None) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            if route is not None:
                try:
                    wired = with_taxi_routes(flight.pilot.plan, departure=route)
                except ValueError:
                    route = None
                else:
                    flight.route = route
                    flight.pilot.plan = wired
                    if flight.pilot.phase in (PilotPhase.TAXI_OUT, PilotPhase.PUSHBACK, PilotPhase.PARKED):
                        flight.pilot._arm_phase(flight.pilot.phase)
            flight.taxi_cleared = True
            flight.pilot.grant(Clearance.TAXI)
            taxi_route = flight.route
            taxiways: Tuple[str, ...] = tuple(getattr(taxi_route, "taxiways", ()) or ())
            hold = ""
            holds = tuple(getattr(taxi_route, "hold_shorts", ()) or ())
            crossing = next((item for item in holds if getattr(item, "role", "") == "crossing"), None)
            if crossing is not None:
                hold = _clean_runway(getattr(crossing, "runway", ""))
            dest = flight.runway
            phrase = str(getattr(taxi_route, "phrase", "") or "")
            if phrase:
                body = f"{{cs}}, {phrase}, {{qnh:{self.qnh}}}"
            else:
                body = (
                    f"{{cs}}, рулите к предварительному старту ВПП {{rwy:{dest}}}, "
                    f"{{qnh:{self.qnh}}}"
                )
            ins = AtcInstruction(
                "taxi", runway=dest, taxiways=taxiways, hold_short_runway=hold, qnh=self.qnh,
            )
            self._speak_and_readback(flight, ins, body)
            flight.pending_request = ""
            return ins

    def issue_hold_short(self, ident: str, runway: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            rwy = _clean_runway(runway)
            flight.issued_hold = rwy
            ins = AtcInstruction("hold_short", runway=rwy, hold_short_runway=rwy)
            self._speak_and_readback(flight, ins, f"{{cs}}, стоп перед ВПП {{rwy:{rwy}}}")
            return ins

    def issue_cross(self, ident: str, runway: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            rwy = _clean_runway(runway)
            seq = self.sequencer
            if seq is not None and (
                seq.runway_busy(rwy, ignore=flight.ident)
                or seq.runway_reserved(rwy, ignore=flight.ident)
            ):
                raise ValueError("пересечение: ВПП занята")
            flight.crossed.add(rwy)
            ins = AtcInstruction("cross_runway", runway=rwy)
            self._speak_and_readback(flight, ins, f"{{cs}}, пересекайте ВПП {{rwy:{rwy}}}")
            self._maybe_release_crossing(flight)
            return ins

    def issue_pass_traffic(self, ident: str, other: str) -> AtcInstruction:
        """Уступить: «ожидайте, пропустите …». Повтор той же пары не звучит."""
        with self._lock:
            flight = self._flight(ident)
            other_label = self._other_label(other)
            key = f"{flight.ident}:{other_label}"
            if self._pass_issued.get(flight.ident) == other_label:
                flight.pilot.set_give_way(other_label, held=True)
                return flight.last_instruction or AtcInstruction("pass_traffic", give_way_to=other_label)
            self._pass_issued[flight.ident] = other_label
            self._continue_issued.discard(flight.ident)
            flight.give_way_to = other_label
            flight.pilot.set_give_way(other_label, held=True)
            ins = AtcInstruction("pass_traffic", give_way_to=other_label)
            self._speak_and_readback(
                flight, ins, f"{{cs}}, ожидайте, пропустите {other_label}",
            )
            return ins

    def issue_continue_taxi(self, ident: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            if ident in self._continue_issued and not flight.pilot.give_way_hold:
                return flight.last_instruction or AtcInstruction("continue_taxi")
            self._continue_issued.add(ident)
            self._pass_issued.pop(ident, None)
            flight.give_way_to = ""
            flight.pilot.set_give_way(held=False)
            ins = AtcInstruction("continue_taxi")
            self._speak_and_readback(flight, ins, "{cs}, продолжайте руление")
            return ins

    def issue_give_way(self, ident: str, other: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            found = self._find_other(other, skip=flight.ident)
            other_label = found.radio.callsign if found is not None else self._other_label(other)
            if found is not None:
                flight.give_way_to = other_label
                flight.pilot.set_give_way(other_label, held=True)
            else:
                # Нет такого борта на рулении: указание звучит, вечного hold нет.
                flight.give_way_to = ""
                flight.pilot.set_give_way(held=False)
            ins = AtcInstruction("give_way", give_way_to=other_label)
            self._speak_and_readback(flight, ins, f"{{cs}}, уступите борту {other_label}")
            return ins

    def issue_standby(self, ident: str) -> str:
        """Отказ без разрешения: борт остаётся ждать."""
        with self._lock:
            flight = self._flight(ident)
            display, speech = self._render(flight, "{cs}, ожидайте")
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

    def _flight(self, ident: str) -> GroundFlight:
        try:
            return self.flights[ident]
        except KeyError as exc:
            raise KeyError(f"борт {ident} не на связи с рулением") from exc

    def _observe(self) -> None:
        self._release_give_way()
        for flight in list(self.flights.values()):
            self._observe_flight(flight)
            if self.sequencer is not None:
                self.sequencer.observe_pilot(flight.pilot)
            self._maybe_release_crossing(flight)
        if self.separation is not None:
            self._resolve_deadlocks()

    def _flush_radio(self) -> None:
        self._flush_auto()
        self._flush_deferred()
        if self.bus.pending() and not self.bus.active():
            self.bus.tick(self.now)

    def _observe_flight(self, flight: GroundFlight) -> None:
        events = flight.pilot.events
        fresh = events[flight.event_cursor:]
        flight.event_cursor = len(events)
        if flight.arrival:
            # Прилёт после посадки тоже останавливается на hold short:
            # без разбора события борт с auto_clear=False встанет навсегда.
            for event in fresh:
                if event is PilotEvent.HOLDING_SHORT:
                    self._on_holding_short(flight)
            if flight.pilot._chase.holding and not flight.hold_runway:
                self._on_holding_short(flight)
            return
        for event in fresh:
            if event is PilotEvent.READY_FOR_PUSHBACK:
                self._request_push(flight)
            elif event is PilotEvent.READY_TO_TAXI:
                self._request_taxi(flight)
            elif event is PilotEvent.HOLDING_SHORT:
                self._on_holding_short(flight)
        if (
            flight.pilot.phase is PilotPhase.PARKED
            and flight.pilot.waiting_for is Clearance.PUSHBACK
            and not flight.requested_push
        ):
            self._request_push(flight)
        if (
            flight.pilot.waiting_for is Clearance.TAXI
            and not flight.requested_taxi
            and flight.pilot.phase in (PilotPhase.PARKED, PilotPhase.PUSHBACK)
        ):
            self._request_taxi(flight)

    def _request_push(self, flight: GroundFlight) -> None:
        if flight.requested_push or flight.pushback_cleared:
            return
        flight.requested_push = True
        kind = "push_start" if flight.pilot.plan.pushback.points else "taxi"
        if kind == "taxi":
            self._request_taxi(flight)
            return
        phrase = flight.radio.request(kind, station=self.station, stand=flight.stand)
        flight.last_request_tx = self._enqueue_ai(flight, phrase)
        flight.pending_request = kind
        flight.last_request = phrase
        if self.auto_respond:
            flight.auto_issue = "push_start"

    def _request_taxi(self, flight: GroundFlight) -> None:
        if flight.requested_taxi or flight.taxi_cleared:
            return
        flight.requested_taxi = True
        phrase = flight.radio.request_taxi(station=self.station, runway=flight.runway)
        flight.last_request_tx = self._enqueue_ai(flight, phrase)
        flight.pending_request = "taxi"
        flight.last_request = phrase
        if self.auto_respond:
            flight.auto_issue = "taxi"

    def _on_holding_short(self, flight: GroundFlight) -> None:
        hold = self._current_hold(flight)
        runway = ""
        role = ""
        if hold is not None:
            runway = _clean_runway(getattr(hold, "runway", ""))
            role = str(getattr(hold, "role", "") or "")
        if not runway:
            target = flight.pilot.taxi_target()
            name = _clean_runway(getattr(target, "name", "") if target is not None else "")
            if name and name not in _HOLD_NAME_SKIP:
                runway = name
        flight.hold_runway = runway
        flight.hold_role = role or (
            "destination" if flight.pilot.waiting_for is Clearance.LINEUP else "crossing"
        )
        if runway and flight.issued_hold != runway:
            self.issue_hold_short(flight.ident, runway)
        self._maybe_release_crossing(flight)

    def _maybe_release_crossing(self, flight: GroundFlight) -> None:
        if not flight.pilot._chase.holding:
            return
        if flight.hold_role == "destination" or flight.pilot.waiting_for is Clearance.LINEUP:
            # Предварительный старт: на ВПП без вышки (#37) не выезжаем.
            return
        runway = flight.hold_runway
        if not runway:
            return
        if not any(_same_runway(runway, item) for item in flight.crossed):
            return
        flight.pilot.release_hold()
        flight.hold_runway = ""
        flight.hold_role = ""

    def _current_hold(self, flight: GroundFlight):
        target = flight.pilot.taxi_target()
        holds = tuple(getattr(flight.route, "hold_shorts", ()) or ())
        if target is None or not holds:
            return None
        best = None
        best_d = HOLD_MATCH_M
        for item in holds:
            dist = meters(target.lat, target.lon, float(item.lat), float(item.lon))
            if dist <= best_d:
                best_d = dist
                best = item
        return best

    def _resolve_deadlocks(self) -> None:
        """Встречные и циклы: через несколько секунд один едет, другой ждёт."""
        from .taxi_priority import (
            DEADLOCK_DETECT_S,
            actor_from_pilot,
            deadlock_groups,
            pick_priority,
            pick_yielder,
        )
        from ..traffic.separation import PLAYER_IDENT

        sep = self.separation
        if sep is None or not self.auto_respond:
            return
        holds = {}
        raw = sep.current_holds() if hasattr(sep, "current_holds") else {}
        for ident, (blocker, reason) in raw.items():
            if reason in ("head-on", "corridor", "segment", "bubble", "node", "yield", "gap", "follow"):
                holds[ident] = blocker
        groups = deadlock_groups(holds)
        seen_pairs = {tuple(sorted(group)) for group in groups}
        # Кольцо — основной случай. Пара, которая стоит друг перед другом,
        # тоже разбирается: иначе коридор без замкнутого графа ждёт до снятия.
        for ident, blocker in holds.items():
            if not blocker:
                continue
            key = tuple(sorted((ident, blocker)))
            if key not in seen_pairs:
                groups.append([ident, blocker])
                seen_pairs.add(key)
        for group in groups:
            waited = [
                sep.wait_seconds(ident) for ident in group if ident != PLAYER_IDENT
            ]
            if not waited or max(waited) < DEADLOCK_DETECT_S:
                continue
            # Прилёт, который уже сел, едет раньше вылета, если стоит дольше 15 с.
            self._prefer_arrival(group, raw)
            actors = []
            pilots = []
            for ident in group:
                flight = self.flights.get(ident)
                pilot = flight.pilot if flight is not None else self.linked_pilots.get(ident)
                if pilot is None:
                    continue
                pilots.append(pilot)
            if len(pilots) < 2:
                continue
            crawling = max(waited) >= 25.0 and all(pilot.state.gs_kt <= 3.0 for pilot in pilots)
            if any(pilot.state.gs_kt > 1.2 for pilot in pilots) and not crawling:
                continue
            for pilot in pilots:
                other = next((item for item in pilots if item is not pilot), None)
                actors.append(actor_from_pilot(pilot, other=other))
            winner = pick_priority(actors, seed=self.session_seed, player_keeps_priority=True)
            if winner is None:
                continue
            # Решение о приоритете держим, пока конфликт не разошёлся.
            lock_key = tuple(sorted(pilot.plan.ident for pilot in pilots))
            locked = self._priority_lock.get(lock_key)
            if locked:
                held = next((actor for actor in actors if actor.ident == locked), None)
                if held is not None:
                    winner = held
                else:
                    self._priority_lock[lock_key] = winner.ident
            else:
                self._priority_lock[lock_key] = winner.ident
            # Цикл или цепочка: приоритет одному борту, остальные уступают ему.
            if len(pilots) > 2:
                self._release_cycle(winner, pilots)
                continue
            yielder = pick_yielder(actors, winner)
            if yielder is None:
                continue
            yielder_pilot = None
            if yielder.ident in self.flights:
                yielder_pilot = self.flights[yielder.ident].pilot
            else:
                yielder_pilot = self.linked_pilots.get(yielder.ident)
            if yielder_pilot is None:
                continue
            # Если выбранный «победитель» сам стоит за уступающим, меняем роли:
            # иначе передний ждёт заднего и оба стоят.
            winner_hold = raw.get(winner.ident, ("", ""))[0]
            if winner_hold == yielder.ident:
                winner, yielder = yielder, winner
                yielder_pilot = None
                if yielder.ident in self.flights:
                    yielder_pilot = self.flights[yielder.ident].pilot
                else:
                    yielder_pilot = self.linked_pilots.get(yielder.ident)
                if yielder_pilot is None:
                    continue
            pair = tuple(sorted((winner.ident, yielder.ident)))
            previous = self._pair_yield.get(pair)
            if previous is not None:
                held_yielder, held_at = previous
                active = any(
                    (self.flights.get(item).pilot.give_way_hold if item in self.flights else False)
                    for item in pair
                )
                # Первая уступка пары держится до конца сессии: обратную не выдаём.
                if held_yielder in pair and held_yielder != yielder.ident:
                    # Пока первая уступка жива или только что закончилась, обратную не выдаём.
                    winner_ident = next(item for item in pair if item != held_yielder)
                    winner = next(actor for actor in actors if actor.ident == winner_ident)
                    yielder = next(actor for actor in actors if actor.ident == held_yielder)
                    yielder_pilot = None
                    if yielder.ident in self.flights:
                        yielder_pilot = self.flights[yielder.ident].pilot
                    else:
                        yielder_pilot = self.linked_pilots.get(yielder.ident)
                    if yielder_pilot is None:
                        continue
            self._priority_lock[lock_key] = winner.ident
            winner_pilot = None
            if winner.ident in self.flights:
                winner_pilot = self.flights[winner.ident].pilot
            else:
                winner_pilot = self.linked_pilots.get(winner.ident)
            if winner_pilot is not None:
                winner_pilot.set_give_way(held=False)
            if self.separation is not None:
                self.separation.grant_priority(winner.ident, yielder.ident)
            if self.separation is not None:
                reverse = (
                    yielder.ident in self.separation._priority_over
                    and winner.ident in self.separation._priority_over.get(yielder.ident, ())
                )
            if reverse:
                # Встречный приоритет запирает обоих. Снимаем его и сдаём одного назад.
                self.separation.clear_priority(winner.ident, yielder.ident)
                self.separation.clear_priority(yielder.ident, winner.ident)
                self.separation.grant_priority(winner.ident, yielder.ident)
                if self._try_back_taxi(yielder_pilot):
                    yielder_pilot.set_give_way(held=False)
                    yielder_pilot.set_separation(hold=False, follow_gs_kt=None)
                else:
                    yielder_pilot.set_give_way(winner.callsign, held=True)
                continue
            conflict = (yielder.ident, winner.ident)
            self._pair_yield[tuple(sorted((yielder.ident, winner.ident)))] = (yielder.ident, float(self.now))
            if yielder.ident in self.flights:
                if conflict not in self._pass_conflicts:
                    self._pass_conflicts.add(conflict)
                    self.issue_pass_traffic(yielder.ident, winner.callsign)
                    self._maybe_reroute_yielder(self.flights[yielder.ident])
                else:
                    yielder_pilot.set_give_way(winner.callsign, held=True)
            else:
                yielder_pilot.set_give_way(winner.callsign, held=True)
            gap_now = meters(
                yielder_pilot.state.lat, yielder_pilot.state.lon,
                winner_pilot.state.lat, winner_pilot.state.lon,
            ) if winner_pilot is not None else 999.0
            if gap_now < 50.0:
                if self._try_back_taxi(yielder_pilot):
                    yielder_pilot.set_give_way(held=False)
                    yielder_pilot.set_separation(hold=False, follow_gs_kt=None)
                else:
                    yielder_pilot.set_give_way(winner.callsign, held=True)

    def _try_back_taxi(self, pilot: Pilot) -> bool:
        """Сдать назад только там, где разворот не уводит с рулёжной сети."""
        if self.separation is not None:
            pilot.taxi_network = getattr(self.separation, "taxi_network", None)
        if hasattr(pilot, "_back_taxi_room") and not pilot._back_taxi_room():
            # В тупике полный разворот нельзя, но короткий откат открывает зазор.
            pilot.back_taxi = True
            pilot.back_taxi_escape = True
            return True
        pilot.back_taxi = True
        pilot.back_taxi_escape = False
        return True

    def _prefer_arrival(self, group, raw) -> None:
        """Севший борт получает коридор, вылет ждёт."""
        from ..traffic.pilot import PilotPhase
        pilots = []
        for ident in group:
            flight = self.flights.get(ident)
            pilot = flight.pilot if flight is not None else self.linked_pilots.get(ident)
            if pilot is not None:
                pilots.append(pilot)
        arrivals = [pilot for pilot in pilots if pilot.phase is PilotPhase.TAXI_IN]
        departures = [pilot for pilot in pilots if pilot.phase is PilotPhase.TAXI_OUT]
        if not arrivals or not departures:
            return
        winner = arrivals[0]
        arrival_ids = {pilot.plan.ident for pilot in arrivals}
        for other in departures:
            blocker = ""
            if self.separation is not None:
                blocker, _reason = self.separation.hold_info(other.plan.ident)
            # Вылет уступает только тому прилёту, которого сам ждёт.
            if blocker and blocker not in arrival_ids:
                continue
            if self.separation is not None:
                self.separation.grant_priority(winner.plan.ident, other.plan.ident)
            other.set_give_way(winner.plan.callsign, held=True)
            winner.set_give_way(held=False)

    def _release_cycle(self, winner, pilots) -> None:
        """Один борт цикла едет, остальные ждут его и не держат друг друга."""
        winner_pilot = None
        if winner.ident in self.flights:
            winner_pilot = self.flights[winner.ident].pilot
        else:
            winner_pilot = self.linked_pilots.get(winner.ident)
        if winner_pilot is not None:
            winner_pilot.set_give_way(held=False)
            winner_pilot.back_taxi = False
        for pilot in pilots:
            if pilot.plan.ident == winner.ident:
                continue
            if self.separation is not None:
                self.separation.grant_priority(winner.ident, pilot.plan.ident)
            pilot.set_give_way(winner.callsign, held=True)
            if winner_pilot is not None:
                gap = meters(
                    pilot.state.lat, pilot.state.lon,
                    winner_pilot.state.lat, winner_pilot.state.lon,
                )
                if gap < 50.0:
                    if self._try_back_taxi(pilot):
                        pilot.set_give_way(held=False)
                        pilot.set_separation(hold=False, follow_gs_kt=None)
                    else:
                        pilot.set_give_way(winner.callsign, held=True)
            if pilot.plan.ident in self.flights:
                conflict = (pilot.plan.ident, winner.ident)
                if conflict not in self._pass_conflicts:
                    self._pass_conflicts.add(conflict)
                    self.issue_pass_traffic(pilot.plan.ident, winner.callsign)

    def _maybe_reroute_yielder(self, flight: GroundFlight) -> None:
        sep = self.separation
        router = getattr(sep, "taxi_router", None) if sep is not None else None
        if router is None:
            return
        other = self._find_other(flight.give_way_to, skip=flight.ident)
        if other is None:
            return
        gap = meters(
            flight.pilot.state.lat, flight.pilot.state.lon,
            other.pilot.state.lat, other.pilot.state.lon,
        )
        if gap >= 90.0:
            return
        # Без кармана уступающий ищет другой путь, иначе разъехаться нельзя.
        try:
            from ..traffic.stands import aircraft_fit
            width, _eq = aircraft_fit(flight.pilot.plan.icao_type)
            network = getattr(router, "network", None)
            nodes = getattr(network, "nodes", {}) or {}
            start = None
            best = 80.0
            for node_id, node in nodes.items():
                dist = meters(flight.pilot.state.lat, flight.pilot.state.lon, node.lat, node.lon)
                if dist <= best:
                    best = dist
                    start = int(node_id)
            if start is None:
                return
            avoid = ()
            if self.separation is not None and hasattr(self.separation, "_nearest_node"):
                node_id = self.separation._nearest_node(
                    other.pilot.state.lat, other.pilot.state.lon, 80.0,
                )
                if node_id is not None:
                    avoid = (int(node_id),)
            if flight.arrival:
                route = router.to_stand(
                    start, flight.pilot.plan.arrival_stand.name,
                    width=width, arrival_runway=flight.runway, avoid_nodes=avoid,
                )
            else:
                route = router.to_runway_from(
                    start, flight.runway, width=width, avoid_nodes=avoid,
                )
            if route is None:
                return
            from ..traffic.route import ground_route_from_taxi
            ground_route = ground_route_from_taxi(route)
            flight.pilot.replace_taxi_route(ground_route, arrival=flight.arrival)
            flight.route = route
            taxiways = tuple(getattr(route, "taxiways", ()) or ())
            if taxiways:
                shown = ", ".join(taxiways)
                ins = AtcInstruction("taxi", taxiways=taxiways, runway=flight.runway)
                self._speak_and_readback(flight, ins, f"{{cs}}, рулите по {shown}")
        except Exception:
            return

    def _release_give_way(self) -> None:
        for flight in self.flights.values():
            if (
                flight.pilot.phase is PilotPhase.TAXI_IN
                and flight.pilot.state.on_ground
                and self.separation is not None
                and hasattr(self.separation, "_on_any_runway")
            ):
                from ..traffic.separation import _contact_from_pilot
                if self.separation._on_any_runway(_contact_from_pilot(flight.pilot)):
                    if flight.pilot.give_way_hold:
                        flight.pilot.set_give_way(held=False)
                        flight.give_way_to = ""
                    continue
            if not flight.pilot.give_way_hold:
                continue
            other = self._find_other(
                flight.give_way_to or flight.pilot.give_way_to, skip=flight.ident,
            )
            if other is None:
                flight.pilot.set_give_way(held=False)
                flight.give_way_to = ""
                continue
            if other.pilot.give_way_hold:
                mate = self._find_other(
                    other.give_way_to or other.pilot.give_way_to, skip=other.ident,
                )
                if mate is flight:
                    pair = tuple(sorted((flight.ident, other.ident)))
                    locked = self._pair_yield.get(pair)
                    # Взаимное ожидание снимаем сразу, оставляя первую уступку.
                    if locked is not None and locked[0] == flight.ident:
                        other.pilot.set_give_way(held=False)
                        other.give_way_to = ""
                        continue
                    flight.pilot.set_give_way(held=False)
                    flight.give_way_to = ""
                    continue
            other_waits_us = False
            if self.separation is not None:
                blocker, _reason = self.separation.hold_info(other.ident)
                other_waits_us = blocker == flight.ident
            behind = False
            try:
                from ..airspace import angle_diff, bearing_deg
                bearing = bearing_deg(
                    flight.pilot.state.lat, flight.pilot.state.lon,
                    other.pilot.state.lat, other.pilot.state.lon,
                )
                behind = angle_diff(bearing, flight.pilot.state.heading_deg) > 100.0
            except Exception:
                behind = False
            gap_now = meters(
                flight.pilot.state.lat, flight.pilot.state.lon,
                other.pilot.state.lat, other.pilot.state.lon,
            )
            released = self._path_clear(flight.pilot, other.pilot)
            # Пока конфликт не разошёлся, удержание не снимаем и команду не повторяем.
            if flight.ident in self._pass_issued:
                # Команду не повторяем, пока названный борт не ушёл дальше 160 м.
                released = gap_now >= GIVE_WAY_CLEAR_M
            if released:
                pair = tuple(sorted((flight.ident, other.ident)))
                previous = self._pair_yield.get(pair)
                if previous is not None:
                    self._pair_yield[pair] = (previous[0], float(self.now))
                self._priority_lock = {
                    key: value for key, value in self._priority_lock.items()
                    if flight.ident not in key
                }
                if flight.ident in self._pass_issued:
                    self.issue_continue_taxi(flight.ident)
                else:
                    flight.pilot.set_give_way(held=False)
                    flight.give_way_to = ""

    def _path_clear(self, yielder: Pilot, other: Pilot) -> bool:
        if other.phase not in _GROUND_PHASES:
            return True
        dist = meters(
            yielder.state.lat, yielder.state.lon, other.state.lat, other.state.lon,
        )
        if dist < GIVE_WAY_CLEAR_M:
            return False
        target = yielder.taxi_target()
        if target is not None:
            lead = meters(other.state.lat, other.state.lon, target.lat, target.lon)
            if lead < GIVE_WAY_LEAD_M:
                return False
        return True

    def _find_other(self, raw: str, *, skip: str = "") -> Optional[GroundFlight]:
        key = " ".join(str(raw or "").split())
        if not key:
            return None
        spoken = spoken_callsign(key)
        for flight in self.flights.values():
            if skip and flight.ident == skip:
                continue
            labels = {
                flight.ident,
                flight.callsign,
                flight.radio.callsign,
                spoken_callsign(flight.callsign, flight.pilot.plan.airline).label,
            }
            if key in labels or spoken.label in labels:
                return flight
            other = spoken_callsign(flight.callsign, flight.pilot.plan.airline)
            if spoken.icao and spoken.icao == other.icao and spoken.number == other.number:
                return flight
        return None

    def _other_label(self, raw: str) -> str:
        found = self._find_other(raw)
        if found is not None:
            return found.radio.callsign
        spoken = spoken_callsign(raw)
        return spoken.label or " ".join(str(raw or "").split())

    def _speak_and_readback(self, flight: GroundFlight, ins: AtcInstruction, template: str) -> None:
        flight.last_instruction = ins
        if self._request_unfinished(flight):
            self._deferred.append(("ins", flight.ident, ins, template))
            return
        self._emit_instruction(flight, ins, template)

    def _emit_instruction(self, flight: GroundFlight, ins: AtcInstruction, template: str) -> None:
        display, speech = self._render(flight, template)
        self._enqueue_atc(flight, display)
        readback = flight.radio.readback(ins)
        self._enqueue_ai(flight, readback)
        flight.last_instruction = ins
        flight.last_readback = readback
        flight.last_atc_display = display
        flight.last_atc_speech = speech
        self.atc_log.append((flight.ident, ins.kind, display))

    def _request_unfinished(self, flight: GroundFlight) -> bool:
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
            if not kind or self._request_unfinished(flight):
                continue
            flight.auto_issue = ""
            if kind == "push_start" and not flight.pushback_cleared:
                self.issue_push_start(flight.ident)
            elif kind == "taxi" and not flight.taxi_cleared:
                self.issue_taxi(flight.ident)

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

    def _render(self, flight: GroundFlight, template: str) -> Tuple[str, str]:
        ident = flight.radio.identity
        renderer = Renderer(ident.spoken, ident.number)
        return renderer.render(template)

    def _tx_freq(self, flight: GroundFlight) -> float:
        if flight.radio.freq is not None:
            return float(flight.radio.freq)
        return self.freq

    def _enqueue_atc(self, flight: GroundFlight, text: str) -> RadioTransmission:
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

    def _enqueue_ai(self, flight: GroundFlight, phrase: AiPhrase) -> RadioTransmission:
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


def attach_routes(pilot: Pilot, route) -> Pilot:
    """Подставить маршрут руления #27 в план борта."""
    pilot.plan = with_taxi_routes(pilot.plan, departure=route)
    return pilot
