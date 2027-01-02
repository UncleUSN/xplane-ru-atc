"""Диспетчер круга и подхода для AI-бортов в воздухе.

Цикл «игрок ↔ диспетчер» сюда не входит: ``Controller.on_pilot`` по-прежнему
работает только с самолётом пользователя. AI выходит на связь через
``AiPilotRadio``, указание уходит в ``RadioBus`` русской фразой диспетчера,
борт повторяет его ``readback`` и выполняет высоту, курс, скорость,
ожидание, полёт прямо на точку и захват ILS. Частоты круга, подхода и
вышки читаются из ``airports.yaml`` через ``Airspace`` (``airspace.yaml``
держит только запасные секторы РЦ). Передача Круг ↔ Подход ↔ Вышка
меняет рабочую частоту после повтора. Эшелонирование ``separation`` не
меняется.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from ..phraseology.render import Renderer
from ..radio_bus import ROLE_ATC, RadioBus, RadioTransmission
from ..traffic.pilot import Pilot, PilotEvent, PilotPhase
from ..traffic.route import RoutePoint
from .phraseology import AiPhrase, AiPilotRadio, AtcInstruction, enqueue_ai_phrase

_AIR_PHASES = frozenset({
    PilotPhase.TAKEOFF, PilotPhase.CLIMB, PilotPhase.CRUISE,
    PilotPhase.DESCENT, PilotPhase.APPROACH,
})


def _clean_runway(rwy: str) -> str:
    return str(rwy or "").strip().upper().replace(" ", "")


def _norm_fix(name: str) -> str:
    return str(name or "").strip().upper()


def fl_to_ft(level: int) -> float:
    """Эшелон 70 → 7000 футов. Давление стандартное, как у модели высоты."""
    number = int(level)
    if number < 1 or number > 600:
        raise ValueError("эшелон вне диапазона 1..600")
    return float(number) * 100.0


def plan_fixes(plan) -> Dict[str, RoutePoint]:
    """Именованные точки плана: набор, крейсер, снижение, заход, уход."""
    found: Dict[str, RoutePoint] = {}
    for seq in (plan.climb, plan.cruise, plan.descent, plan.approach, plan.missed):
        for point in seq:
            key = _norm_fix(getattr(point, "name", ""))
            if key and key not in found:
                found[key] = point
    return found


def units_from_airport(airport) -> Dict[str, Tuple[str, float]]:
    """Позывной и частота круга, подхода и вышки одного аэродрома."""
    out: Dict[str, Tuple[str, float]] = {}
    if airport is None:
        return out
    for role in ("radar", "approach", "tower"):
        unit = airport.unit(role) if hasattr(airport, "unit") else None
        if unit is None:
            continue
        out[role] = (str(unit.callsign), float(unit.freq))
    return out


@dataclass
class ApproachFlight:
    """Один AI-борт на круге или подходе: пилот, радио и выданные указания."""

    pilot: Pilot
    radio: AiPilotRadio
    runway: str = ""
    arrival: bool = True
    checked_in: bool = False
    handed_off: bool = False
    peer_checked_in: bool = False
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
    assigned_level: Optional[int] = None
    assigned_alt_ft: Optional[int] = None
    assigned_heading: Optional[int] = None
    assigned_speed: Optional[int] = None
    hold_fix: str = ""
    direct_fix: str = ""
    approach_cleared: bool = False
    fixes: Dict[str, RoutePoint] = field(default_factory=dict)

    @property
    def ident(self) -> str:
        return self.pilot.plan.ident

    @property
    def callsign(self) -> str:
        return self.pilot.plan.callsign


class ApproachAtc:
    """Круг или подход AI. Частота — свой орган, очередь — ``RadioBus``."""

    def __init__(
        self,
        bus: RadioBus,
        *,
        freq: float = 120.675,
        station: str = "Шереметьево-Круг",
        role: str = "radar",
        tower=None,
        tower_freq: float = 131.5,
        tower_station: str = "Шереметьево-Старт",
        peer=None,
        peer_freq: Optional[float] = None,
        peer_station: str = "",
        auto_respond: bool = False,
        clock_start: float = 0.0,
        fixes: Optional[Dict[str, RoutePoint]] = None,
        sequencer=None,
    ) -> None:
        self.bus = bus
        self.freq = float(freq)
        self.station = " ".join(str(station or "").split())
        role_key = str(role or "radar").strip().lower()
        self.role = role_key if role_key in ("radar", "approach") else "radar"
        self.tower = tower
        self.tower_freq = float(tower_freq)
        self.tower_station = " ".join(str(tower_station or "").split())
        self.peer = peer
        self.peer_freq = None if peer_freq is None else float(peer_freq)
        self.peer_station = " ".join(str(peer_station or "").split())
        self.auto_respond = bool(auto_respond)
        self.now = float(clock_start)
        self.flights: Dict[str, ApproachFlight] = {}
        self.atc_log: List[Tuple[str, str, str]] = []
        self.fixes: Dict[str, RoutePoint] = {
            _norm_fix(name): point for name, point in (fixes or {}).items()
        }
        self._lock = threading.RLock()
        self._deferred: List[Tuple] = []
        self.sequencer = sequencer

    @classmethod
    def from_airspace(
        cls,
        bus: RadioBus,
        airspace,
        icao: str = "UUEE",
        *,
        role: str = "radar",
        tower=None,
        peer=None,
        auto_respond: bool = False,
        clock_start: float = 0.0,
    ) -> "ApproachAtc":
        """Собрать орган по частотам аэродрома из загруженного ``Airspace``."""
        airport = airspace.airports[str(icao).upper()]
        units = units_from_airport(airport)
        role_key = str(role or "radar").strip().lower()
        if role_key not in units:
            raise ValueError(f"{icao}: нет органа {role_key}")
        station, freq = units[role_key]
        tower_station, tower_freq = units.get("tower", ("", 0.0))
        peer_role = "approach" if role_key == "radar" else "radar"
        peer_station, peer_freq = units.get(peer_role, ("", None))
        return cls(
            bus,
            freq=freq,
            station=station,
            role=role_key,
            tower=tower,
            tower_freq=tower_freq or 131.5,
            tower_station=tower_station or station,
            peer=peer,
            peer_freq=peer_freq,
            peer_station=peer_station,
            auto_respond=auto_respond,
            clock_start=clock_start,
        )

    def add(
        self,
        pilot: Pilot,
        *,
        runway: str = "",
        radio: Optional[AiPilotRadio] = None,
        arrival: Optional[bool] = None,
        fixes: Optional[Dict[str, RoutePoint]] = None,
    ) -> ApproachFlight:
        """Поставить борт под управление. ``auto_clear`` снимается: без радио не садится."""
        with self._lock:
            return self._add(
                pilot, runway=runway, radio=radio, arrival=arrival, fixes=fixes,
            )

    def _add(
        self,
        pilot,
        *,
        runway: str = "",
        radio: Optional[AiPilotRadio] = None,
        arrival: Optional[bool] = None,
        fixes: Optional[Dict[str, RoutePoint]] = None,
    ) -> ApproachFlight:
        if pilot.plan.ident in self.flights:
            raise ValueError(f"борт {pilot.plan.ident} уже на связи")
        if pilot.state.on_ground or pilot.phase not in _AIR_PHASES:
            raise ValueError("круг и подход: борт должен быть в воздухе")
        pilot.auto_clear = False
        if arrival is None:
            arrival = pilot.phase in (
                PilotPhase.DESCENT, PilotPhase.APPROACH, PilotPhase.CRUISE,
            ) or bool(getattr(pilot, "_going_around", False)) or (
                PilotEvent.GO_AROUND in pilot.events
            )
        if radio is None:
            radio = AiPilotRadio(pilot.plan.callsign, airline=pilot.plan.airline)
        radio.tune(self.freq)
        default_rwy = (
            pilot.plan.arrival_runway.name if arrival else pilot.plan.departure_runway.name
        )
        catalog = plan_fixes(pilot.plan)
        catalog.update(self.fixes)
        if fixes:
            catalog.update({_norm_fix(name): point for name, point in fixes.items()})
        flight = ApproachFlight(
            pilot=pilot,
            radio=radio,
            runway=_clean_runway(runway or default_rwy),
            arrival=bool(arrival),
            event_cursor=len(pilot.events),
            fixes=catalog,
        )
        self.flights[pilot.plan.ident] = flight
        self._check_in(flight)
        return flight

    def remove(self, ident: str) -> None:
        with self._lock:
            self.flights.pop(ident, None)
            self._deferred = [item for item in self._deferred if item[1] != ident]

    def flight(self, ident: str) -> ApproachFlight:
        with self._lock:
            try:
                return self.flights[ident]
            except KeyError as exc:
                raise KeyError(f"борт {ident} не на связи с {self._role_ru()}") from exc

    def tick(self, dt: float, *, step_pilots: bool = True) -> None:
        """Шаг бортов (если нужно), разбор событий и очередь эфира."""
        if dt < 0.0:
            raise ValueError("dt: отрицательный шаг не двигает борт")
        with self._lock:
            self.now += float(dt)
            if step_pilots:
                for flight in self.flights.values():
                    if dt > 0.0 and not self._other_owns(flight):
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
                waiting_auto = any(flight.auto_issue for flight in self.flights.values())
                waiting_handoff = any(
                    flight.handed_off and not flight.peer_checked_in
                    for flight in self.flights.values()
                )
                if (
                    not self.bus.pending()
                    and not self.bus.active()
                    and not self._deferred
                    and not waiting_auto
                    and not waiting_handoff
                ):
                    return
                self.now += float(step_s)
                self.bus.tick(self.now)
            self._flush_radio()

    def issue_climb(
        self,
        ident: str,
        *,
        altitude_ft: Optional[int] = None,
        level: Optional[int] = None,
        heading: Optional[int] = None,
        speed_kt: Optional[int] = None,
    ) -> AtcInstruction:
        with self._lock:
            return self._issue_vertical(
                ident, climb=True, altitude_ft=altitude_ft, level=level,
                heading=heading, speed_kt=speed_kt,
            )

    def issue_descend(
        self,
        ident: str,
        *,
        altitude_ft: Optional[int] = None,
        level: Optional[int] = None,
        heading: Optional[int] = None,
        speed_kt: Optional[int] = None,
        qnh: Optional[int] = None,
    ) -> AtcInstruction:
        with self._lock:
            return self._issue_vertical(
                ident, climb=False, altitude_ft=altitude_ft, level=level,
                heading=heading, speed_kt=speed_kt, qnh=qnh,
            )

    def issue_heading(self, ident: str, heading: int) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            self._require_air(flight)
            hdg = int(heading) % 360
            hdg = 360 if hdg == 0 else hdg
            flight.pilot.assign_heading(hdg)
            flight.assigned_heading = hdg
            flight.direct_fix = ""
            flight.hold_fix = ""
            flight.approach_cleared = False
            ins = AtcInstruction("heading", heading=hdg)
            self._speak_and_readback(flight, ins, f"{{cs}}, курс {{hdg:{hdg}}}")
            return ins

    def issue_speed(self, ident: str, speed_kt: int) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            self._require_air(flight)
            knots = int(speed_kt)
            flight.pilot.assign_speed(knots)
            flight.assigned_speed = knots
            ins = AtcInstruction("speed", speed_kt=knots)
            self._speak_and_readback(flight, ins, f"{{cs}}, скорость {knots}")
            return ins

    def issue_hold(self, ident: str, fix: str, *, inbound_deg: Optional[float] = None) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            self._require_air(flight)
            point = self._fix(flight, fix)
            flight.pilot.assign_hold(point, inbound_deg=inbound_deg)
            flight.hold_fix = _norm_fix(fix)
            flight.direct_fix = ""
            flight.approach_cleared = False
            ins = AtcInstruction("hold", hold_fix=_norm_fix(fix))
            self._speak_and_readback(flight, ins, f"{{cs}}, ожидайте {{fix:{_norm_fix(fix)}}}")
            return ins

    def issue_direct(self, ident: str, fix: str) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            self._require_air(flight)
            point = self._fix(flight, fix)
            if flight.pilot.atc.hold_fix is not None:
                flight.pilot.release_air_hold()
            flight.pilot.assign_direct(point)
            flight.direct_fix = _norm_fix(fix)
            flight.hold_fix = ""
            flight.approach_cleared = False
            ins = AtcInstruction("direct", direct_fix=_norm_fix(fix))
            self._speak_and_readback(flight, ins, f"{{cs}}, прямо на {{fix:{_norm_fix(fix)}}}")
            return ins

    def issue_vector_ils(
        self,
        ident: str,
        heading: int,
        *,
        altitude_ft: Optional[int] = None,
        runway: str = "",
    ) -> AtcInstruction:
        """Векторение на курс перехвата. Заход ещё не разрешён."""
        with self._lock:
            flight = self._flight(ident)
            self._require_air(flight)
            if runway:
                flight.runway = _clean_runway(runway)
            hdg = int(heading) % 360
            hdg = 360 if hdg == 0 else hdg
            flight.pilot.assign_heading(hdg)
            flight.assigned_heading = hdg
            flight.direct_fix = ""
            flight.hold_fix = ""
            flight.approach_cleared = False
            if altitude_ft is not None:
                flight.pilot.assign_altitude(int(altitude_ft))
                flight.assigned_alt_ft = int(altitude_ft)
            ins = AtcInstruction(
                "heading", heading=hdg, altitude_ft=flight.assigned_alt_ft, runway=flight.runway,
            )
            if altitude_ft is not None:
                body = f"{{cs}}, курс {{hdg:{hdg}}}, снижайтесь до высоты {{alt:{int(altitude_ft)}}}"
            else:
                body = f"{{cs}}, курс {{hdg:{hdg}}}, векторение на заход ВПП {{rwy:{flight.runway}}}"
            self._speak_and_readback(flight, ins, body)
            return ins

    def issue_approach(
        self,
        ident: str,
        *,
        runway: str = "",
        approach: str = "ILS",
        altitude_ft: Optional[int] = None,
    ) -> AtcInstruction:
        with self._lock:
            flight = self._flight(ident)
            self._require_air(flight)
            if runway:
                flight.runway = _clean_runway(runway)
            if altitude_ft is not None:
                flight.pilot.assign_altitude(int(altitude_ft))
                flight.assigned_alt_ft = int(altitude_ft)
            flight.pilot.clear_approach()
            flight.approach_cleared = True
            kind = str(approach or "ILS").strip() or "ILS"
            ins = AtcInstruction(
                "approach", approach=kind, runway=flight.runway, altitude_ft=flight.assigned_alt_ft,
            )
            body = f"{{cs}}, заход {kind} ВПП {{rwy:{flight.runway}}} разрешаю"
            if altitude_ft is not None:
                body = (
                    f"{{cs}}, снижайтесь до высоты {{alt:{int(altitude_ft)}}}, "
                    f"заход {kind} ВПП {{rwy:{flight.runway}}} разрешаю"
                )
            self._speak_and_readback(flight, ins, body)
            return ins

    def issue_contact(
        self,
        ident: str,
        *,
        station: str,
        freq: float,
    ) -> AtcInstruction:
        """Передача на названный орган. Частота меняется после повтора."""
        with self._lock:
            flight = self._flight(ident)
            if flight.handed_off and flight.last_instruction is not None:
                return flight.last_instruction
            ins = AtcInstruction("contact", station=station, freq=float(freq))
            self._speak_and_readback(
                flight, ins, f"{{cs}}, работайте с {station} {{freq:{float(freq)}}}",
            )
            return ins

    def issue_contact_tower(self, ident: str) -> AtcInstruction:
        with self._lock:
            return self._issue_contact_locked(
                ident, station=self.tower_station, freq=self.tower_freq,
            )

    def issue_contact_peer(self, ident: str) -> AtcInstruction:
        with self._lock:
            if self.peer_freq is None or not self.peer_station:
                raise ValueError("нет соседнего органа круга или подхода")
            return self._issue_contact_locked(
                ident, station=self.peer_station, freq=self.peer_freq,
            )

    def issue_contact_radar(self, ident: str) -> AtcInstruction:
        """С подхода — на круг, с круга — отказ, если сосед не задан."""
        with self._lock:
            if self.role == "radar":
                raise ValueError("борт уже на круге")
            if self.peer_freq is None:
                raise ValueError("нет частоты круга")
            return self._issue_contact_locked(
                ident, station=self.peer_station, freq=self.peer_freq,
            )

    def issue_contact_approach(self, ident: str) -> AtcInstruction:
        with self._lock:
            if self.role == "approach":
                raise ValueError("борт уже на подходе")
            if self.peer_freq is None:
                raise ValueError("нет частоты подхода")
            return self._issue_contact_locked(
                ident, station=self.peer_station, freq=self.peer_freq,
            )

    def issue_standby(self, ident: str) -> str:
        with self._lock:
            flight = self._flight(ident)
            if flight.handed_off:
                raise ValueError("борт уже передан другому органу")
            display, speech = self._render(flight, "{cs}, ожидайте")
            if self._request_unfinished(flight) or self._readback_unfinished(flight):
                self._deferred.append(("standby", flight.ident, display, speech))
            else:
                self._enqueue_atc(flight, display)
                flight.last_atc_display = display
                flight.last_atc_speech = speech
            flight.pending_request = ""
            return display

    def radio_texts(self) -> List[str]:
        return [tx.text for tx in self.bus.journal()]

    def _issue_contact_locked(self, ident: str, *, station: str, freq: float) -> AtcInstruction:
        flight = self._flight(ident)
        if flight.handed_off and flight.last_instruction is not None:
            return flight.last_instruction
        ins = AtcInstruction("contact", station=station, freq=float(freq))
        self._speak_and_readback(
            flight, ins, f"{{cs}}, работайте с {station} {{freq:{float(freq)}}}",
        )
        return ins

    def _issue_vertical(
        self,
        ident: str,
        *,
        climb: bool,
        altitude_ft: Optional[int],
        level: Optional[int],
        heading: Optional[int],
        speed_kt: Optional[int],
        qnh: Optional[int] = None,
    ) -> AtcInstruction:
        flight = self._flight(ident)
        self._require_air(flight)
        if altitude_ft is None and level is None:
            raise ValueError("нужна высота или эшелон")
        if level is not None:
            target = fl_to_ft(int(level))
        else:
            target = float(int(altitude_ft))
        current = float(flight.pilot.state.alt_ft)
        if climb and target < current - 280.0:
            raise ValueError("набор: цель ниже текущей высоты")
        if not climb and target > current + 280.0:
            raise ValueError("снижение: цель выше текущей высоты")
        if level is not None:
            flight.assigned_level = int(level)
            flight.assigned_alt_ft = int(target)
        else:
            flight.assigned_level = None
            flight.assigned_alt_ft = int(altitude_ft)
        flight.pilot.assign_altitude(target)
        if heading is not None:
            hdg = int(heading) % 360
            hdg = 360 if hdg == 0 else hdg
            flight.pilot.assign_heading(hdg)
            flight.assigned_heading = hdg
            flight.direct_fix = ""
            flight.hold_fix = ""
            flight.approach_cleared = False
        if speed_kt is not None:
            flight.pilot.assign_speed(int(speed_kt))
            flight.assigned_speed = int(speed_kt)
        kind = "climb" if climb else "descend"
        ins = AtcInstruction(
            kind,
            altitude_ft=None if level is not None else int(altitude_ft),
            level=None if level is None else int(level),
            heading=flight.assigned_heading if heading is not None else None,
            speed_kt=None if speed_kt is None else int(speed_kt),
            qnh=qnh,
        )
        if climb:
            if level is not None:
                body = f"{{cs}}, набирайте {{fl:{int(level)}}}"
            else:
                body = f"{{cs}}, набирайте {{alt:{int(altitude_ft)}}}"
        else:
            if level is not None:
                body = f"{{cs}}, снижайтесь до {{fla:{int(level)}}}"
            else:
                body = f"{{cs}}, снижайтесь до высоты {{alt:{int(altitude_ft)}}}"
            if qnh is not None:
                body += f", {{qnh:{int(qnh)}}}"
        if heading is not None:
            body += f", курс {{hdg:{flight.assigned_heading}}}"
        if speed_kt is not None:
            body += f", скорость {int(speed_kt)}"
        self._speak_and_readback(flight, ins, body)
        return ins

    def _flight(self, ident: str) -> ApproachFlight:
        try:
            return self.flights[ident]
        except KeyError as exc:
            raise KeyError(f"борт {ident} не на связи с {self._role_ru()}") from exc

    def _role_ru(self) -> str:
        return "подходом" if self.role == "approach" else "кругом"

    def _require_air(self, flight: ApproachFlight) -> None:
        if flight.pilot.state.on_ground:
            raise ValueError("команда в воздухе: борт на земле")
        if flight.handed_off:
            raise ValueError("борт уже передан другому органу")

    def _fix(self, flight: ApproachFlight, name: str) -> RoutePoint:
        key = _norm_fix(name)
        if not key:
            raise ValueError("точка не названа")
        point = flight.fixes.get(key) or self.fixes.get(key)
        if point is None:
            raise ValueError(f"точка {key} неизвестна")
        return point

    def _other_owns(self, flight: ApproachFlight) -> bool:
        """После передачи шаг кинематики делает принимающий орган."""
        if not flight.handed_off:
            return False
        if self.tower is not None and flight.ident in getattr(self.tower, "flights", {}):
            return True
        if self.peer is not None and flight.ident in getattr(self.peer, "flights", {}):
            return True
        return False

    def _observe(self) -> None:
        for flight in list(self.flights.values()):
            self._observe_flight(flight)
            if self.sequencer is not None:
                self.sequencer.observe_pilot(flight.pilot)

    def _flush_radio(self) -> None:
        # Сначала отложенное указание, потом автопередача: иначе «работайте»
        # обгоняет ещё не выданное разрешение захода.
        self._flush_deferred()
        self._flush_auto()
        self._flush_peer_checkin()
        if self.bus.pending() and not self.bus.active():
            self.bus.tick(self.now)

    def _observe_flight(self, flight: ApproachFlight) -> None:
        events = flight.pilot.events
        fresh = events[flight.event_cursor:]
        flight.event_cursor = len(events)
        if any(event is PilotEvent.GO_AROUND for event in fresh):
            # Уход: снова разрешаем заход, иначе борт так и останется в наборе.
            flight.approach_cleared = False
            flight.auto_issue = ""
            flight.handed_off = False
            flight.peer_checked_in = False
        if not self.auto_respond or not flight.arrival or flight.handed_off:
            return
        airborne = not flight.pilot.state.on_ground
        phase = flight.pilot.phase
        if (
            airborne
            and not flight.approach_cleared
            and not flight.pilot.atc.approach_cleared
            and phase in (
                PilotPhase.CRUISE, PilotPhase.DESCENT, PilotPhase.APPROACH, PilotPhase.CLIMB,
            )
            and not flight.auto_issue
        ):
            # После ухода ждём набор, иначе сразу развернём на глиссаду у земли.
            agl = flight.pilot.state.alt_ft - flight.pilot.state.ground_ft
            going_around = bool(getattr(flight.pilot, "_going_around", False))
            missed_done = True
            if going_around:
                chase = getattr(flight.pilot, "_chase", None)
                missed_done = bool(chase is not None and getattr(chase, "done", False))
                # Набрали высоту ухода и ушли за полосу — можно строить повторный заход,
                # даже если последняя точка ухода ещё не захвачена.
                ga_t = getattr(flight.pilot, "_ga_t", None)
                ga_age = float(getattr(flight.pilot, "t", 0.0) or 0.0) - float(
                    0.0 if ga_t is None else ga_t
                )
                runway = flight.pilot.plan.arrival_runway
                from ..traffic.route import meters
                dist = meters(
                    flight.pilot.state.lat, flight.pilot.state.lon, runway.lat, runway.lon,
                )
                # Над полосой и сразу после ухода заход не выдаём: иначе борт
                # снова проходит порог на высоте ухода и уходит ещё раз.
                if agl < 800.0 or ga_age < 40.0:
                    missed_done = False
                else:
                    missed_done = True
            # На уходе сначала долетаем опубликованный уход, иначе заход
            # перебивает набор и борт крутит повтор разрешений.
            if (phase is not PilotPhase.CLIMB or agl >= 800.0) and (not going_around or missed_done):
                flight.auto_issue = "approach"
        established = flight.pilot.atc.established or (
            phase is PilotPhase.APPROACH and flight.pilot._ils_established()
        )
        if established and not flight.auto_issue:
            flight.auto_issue = "contact_tower"

    def _check_in(self, flight: ApproachFlight) -> None:
        if flight.checked_in:
            return
        flight.checked_in = True
        state = flight.pilot.state
        if self.role == "approach":
            phrase = flight.radio.check_in_approach(
                station=self.station, altitude_ft=int(round(state.alt_ft)),
            )
        elif flight.arrival:
            phrase = flight.radio.check_in_approach(
                station=self.station, altitude_ft=int(round(state.alt_ft)),
            )
        else:
            phrase = flight.radio.check_in_radar(
                station=self.station,
                altitude_ft=int(round(state.alt_ft)),
                climbing_to_ft=int(flight.pilot.plan.cruise_alt_ft),
            )
        flight.last_request_tx = self._enqueue_ai(flight, phrase)
        flight.pending_request = "check_in"
        flight.last_request = phrase

    def _speak_and_readback(self, flight: ApproachFlight, ins: AtcInstruction, template: str) -> None:
        flight.last_instruction = ins
        if self._request_unfinished(flight) or self._readback_unfinished(flight):
            self._deferred.append(("ins", flight.ident, ins, template))
            return
        self._emit_instruction(flight, ins, template)

    def _emit_instruction(self, flight: ApproachFlight, ins: AtcInstruction, template: str) -> None:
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
            flight.handed_off = True

    def _tx_unfinished(self, tx: Optional[RadioTransmission]) -> bool:
        if tx is None:
            return False
        return any(item is tx for item in self.bus.pending()) or any(
            item is tx for item in self.bus.active()
        )

    def _contact_unfinished(self, flight: ApproachFlight) -> bool:
        return self._tx_unfinished(flight.last_readback_tx)

    def _flush_peer_checkin(self) -> None:
        for flight in list(self.flights.values()):
            if not flight.handed_off or flight.peer_checked_in:
                continue
            if self._contact_unfinished(flight):
                continue
            ins = flight.last_instruction
            freq = float(ins.freq) if ins is not None and ins.freq is not None else self.freq
            station = ins.station if ins is not None else ""
            flight.radio.tune(freq)
            self._handoff_peer(flight, station=station, freq=freq)

    def _handoff_peer(self, flight: ApproachFlight, *, station: str, freq: float) -> None:
        flight.peer_checked_in = True
        target = None
        arrival = flight.arrival
        if self.tower is not None and abs(freq - self.tower_freq) < 0.02:
            target = self.tower
            arrival = True
        elif self.peer is not None and self.peer_freq is not None and abs(freq - self.peer_freq) < 0.02:
            target = self.peer
        if target is not None and flight.ident not in getattr(target, "flights", {}):
            try:
                if target is self.tower:
                    target.add(
                        flight.pilot,
                        runway=flight.runway,
                        radio=flight.radio,
                        arrival=True,
                    )
                else:
                    target.add(
                        flight.pilot,
                        runway=flight.runway,
                        radio=flight.radio,
                        arrival=arrival,
                    )
            except ValueError as exc:
                if "уже на связи" not in str(exc):
                    flight.peer_checked_in = False
                    raise
        if target is self.tower:
            # Вышка сама ставит «на посадочном», второй выход не дублируем.
            return
        if target is not None:
            return
        # Принимающего органа нет: всё равно выходим на связь на новой частоте.
        if "Старт" in station or "Вышка" in station:
            phrase = flight.radio.check_in_tower(
                station=station, runway=flight.runway, arrival=True,
            )
        elif "Подход" in station:
            phrase = flight.radio.check_in_approach(
                station=station, altitude_ft=int(round(flight.pilot.state.alt_ft)),
            )
        else:
            phrase = flight.radio.check_in_radar(
                station=station, altitude_ft=int(round(flight.pilot.state.alt_ft)),
            )
        state = flight.pilot.state
        enqueue_ai_phrase(
            self.bus,
            freq,
            phrase,
            lat=state.lat,
            lon=state.lon,
            alt_ft=state.alt_ft,
            now=self.now,
        )

    def _request_unfinished(self, flight: ApproachFlight) -> bool:
        tx = flight.last_request_tx
        if tx is None:
            return False
        return any(item is tx for item in self.bus.pending()) or any(
            item is tx for item in self.bus.active()
        )

    def _readback_unfinished(self, flight: ApproachFlight) -> bool:
        return self._tx_unfinished(flight.last_readback_tx)

    def _flush_auto(self) -> None:
        if not self.auto_respond:
            return
        for flight in list(self.flights.values()):
            kind = flight.auto_issue
            if not kind or self._request_unfinished(flight) or self._readback_unfinished(flight):
                continue
            flight.auto_issue = ""
            if kind == "approach" and not flight.approach_cleared and not flight.handed_off:
                try:
                    altitude = None
                    if getattr(flight.pilot, "_going_around", False):
                        altitude = int(round(flight.pilot.rejoin_altitude_ft()))
                    self.issue_approach(flight.ident, runway=flight.runway, altitude_ft=altitude)
                except ValueError:
                    continue
            elif kind == "contact_tower" and not flight.handed_off:
                self.issue_contact_tower(flight.ident)

    def _flush_deferred(self) -> None:
        kept: List[Tuple] = []
        for item in self._deferred:
            ident = item[1]
            flight = self.flights.get(ident)
            if flight is None:
                continue
            if self._request_unfinished(flight) or self._readback_unfinished(flight):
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

    def _render(self, flight: ApproachFlight, template: str) -> Tuple[str, str]:
        ident = flight.radio.identity
        renderer = Renderer(ident.spoken, ident.number)
        return renderer.render(template)

    def _tx_freq(self, flight: ApproachFlight) -> float:
        if flight.radio.freq is not None:
            return float(flight.radio.freq)
        return self.freq

    def _enqueue_atc(self, flight: ApproachFlight, text: str) -> RadioTransmission:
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

    def _enqueue_ai(self, flight: ApproachFlight, phrase: AiPhrase) -> RadioTransmission:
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
