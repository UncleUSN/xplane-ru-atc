"""Очерёдность ВПП: вылет и посадка игрока вместе с AI.

Правила простые и устойчивые, без оптимизатора:

* на полосе строго один борт — игрок и AI считаются одинаково;
* борт на короткой прямой имеет приоритет перед вылетом;
* посадки упорядочены по дистанции до порога;
* вылеты — по времени постановки в очередь (предварительный → исполнительный → взлёт);
* между посадками полоса должна быть свободна, между взлётом и посадкой — тоже;
* уход на второй круг, освобождение ВПП и снятие борта убирают его из очереди.

Геометрия полосы и имена РД — из apt.dat X-Plane. Частоты и курсы аэродрома
могут браться из ``airports.yaml``; запасные секторы — ``airspace.yaml``.
Внешние источники не используются.
"""
from __future__ import annotations

import math
import re
import threading
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ..airspace import angle_diff, bearing_deg
from ..phraseology.numbers import int_to_words
from ..traffic.route import meters
from ..traffic.separation import (
    FINAL_WINDOW_KM,
    PLAYER_IDENT,
    RUNWAY_DEFAULT_LENGTH_M,
    RUNWAY_HALF_WIDTH_M,
    RunwayStrip,
    TrafficContact,
    _near_strip,
    _on_final,
)
from .phraseology import taxiway_words

# Короткая прямая: ближе этого посадка важнее вылета.
SHORT_FINAL_M = 4000.0
# Дальше этого прилёт ещё не стоит в посадочной очереди, если сам не запросил.
ARRIVAL_WINDOW_M = FINAL_WINDOW_KM * 1000.0
# Посадку разрешаем, когда борт уже на заходе / конечном этапе.
LANDING_CLEAR_M = 15000.0
# Первый сход после пробега: ближе порога это вход, не освобождение.
MIN_EXIT_M = 700.0
# После этой дистанции от порога сход уже у дальнего конца.
MAX_EXIT_MARGIN_M = 250.0
# Поперечный сход с осевой — полоса свободна.
VACATE_LATERAL_M = 55.0
# Предварительный UUEE стоит ~61 м от порога на осевой: дальше этого HOLD уже на ВПП.
HOLD_PAST_M = 120.0

ROLE_DEPARTURE = "departure"
ROLE_ARRIVAL = "arrival"

STAGE_HOLD = "hold"
STAGE_LINEUP = "lineup"
STAGE_TAKEOFF = "takeoff"
STAGE_APPROACH = "approach"
STAGE_FINAL = "final"
STAGE_LANDING = "landing"
STAGE_VACATING = "vacating"
STAGE_OCCUPY = "occupy"

_STAGE_RU = {
    STAGE_HOLD: "на предварительном",
    STAGE_LINEUP: "на исполнительном",
    STAGE_TAKEOFF: "на взлёте",
    STAGE_APPROACH: "на заходе",
    STAGE_FINAL: "на конечном",
    STAGE_LANDING: "на ВПП",
    STAGE_VACATING: "на ВПП",
    STAGE_OCCUPY: "на ВПП",
}


def _clean_runway(rwy: str) -> str:
    return str(rwy or "").strip().upper().replace(" ", "")


_OPPOSITE_SIDE = {"L": "R", "R": "L"}
_RUNWAY_IDENT = re.compile(r"^(\d{2})([LRCWST]?)$")


def _split_runway(name: str) -> Tuple[Optional[int], str]:
    text = _clean_runway(name)
    match = _RUNWAY_IDENT.match(text)
    if match is None:
        return None, text
    number = int(match.group(1))
    if number < 1 or number > 36:
        return None, text
    return number, match.group(2)


def _canonical_end(name: str) -> str:
    """Меньший номер конца: 24R → 06L, 24L → 06R, 24C → 06C."""
    number, side = _split_runway(name)
    if number is None:
        return _clean_runway(name)
    if number > 18:
        number -= 18
        side = _OPPOSITE_SIDE.get(side, side)
    return f"{number:02d}{side}"


def runway_family(name: str) -> str:
    """Одна лента: 06L/24R, 06R/24L, 06C/24C. Параллельные не смешиваются."""
    canon = _canonical_end(name)
    number, side = _split_runway(canon)
    if number is None:
        return canon
    other = number + 18 if number <= 18 else number - 18
    other_side = _OPPOSITE_SIDE.get(side, side)
    return f"{number:02d}{side}/{other:02d}{other_side}"


def same_runway(left: str, right: str) -> bool:
    a = _clean_runway(left)
    b = _clean_runway(right)
    if not a or not b:
        return False
    if a == b:
        return True
    left_n, left_s = _split_runway(a)
    right_n, right_s = _split_runway(b)
    if left_n is None or right_n is None:
        return False
    if left_n == right_n:
        return left_s == right_s
    if (left_n - right_n) % 36 != 18:
        return False
    return _OPPOSITE_SIDE.get(left_s, left_s) == right_s


def _edge_runway_idents(name: str) -> Tuple[str, ...]:
    found: List[str] = []
    for part in str(name or "").replace(",", "/").split("/"):
        ident = _clean_runway(part)
        if ident and ident not in found:
            found.append(ident)
    return tuple(found)


def strips_from_apt(airport) -> Tuple[RunwayStrip, ...]:
    """Полосы аэродрома из разобранного apt.dat. 06C и 24C — одна лента."""
    found: Dict[str, RunwayStrip] = {}
    for runway in getattr(airport, "runways", ()) or ():
        ident = _clean_runway(getattr(runway, "ident", "") or getattr(runway, "name", ""))
        if not ident:
            continue
        family = runway_family(ident)
        if family in found:
            continue
        found[family] = RunwayStrip(
            ident,
            float(runway.lat),
            float(runway.lon),
            float(getattr(runway, "heading_true", 0.0) or 0.0),
            length_m=float(getattr(runway, "length_m", 0.0) or RUNWAY_DEFAULT_LENGTH_M),
            opposite_lat=float(getattr(runway, "opposite_lat", 0.0) or 0.0) or None,
            opposite_lon=float(getattr(runway, "opposite_lon", 0.0) or 0.0) or None,
        )
    return tuple(found.values())


def strips_from_cache_rows(rows: Iterable) -> Tuple[RunwayStrip, ...]:
    """Полосы из кэша навданных X-Plane. Встречный конец — по полю opposite."""
    items = list(rows or ())
    by_ident = {}
    for row in items:
        ident = _clean_runway(row["ident"] if not hasattr(row, "ident") else row.ident)
        if ident:
            by_ident[ident] = row
    found: Dict[str, RunwayStrip] = {}
    for ident, row in by_ident.items():
        family = runway_family(ident)
        if family in found:
            continue
        lat = float(row["lat"] if not hasattr(row, "lat") else row.lat)
        lon = float(row["lon"] if not hasattr(row, "lon") else row.lon)
        heading = float(
            (row["heading_true"] if not hasattr(row, "heading_true") else row.heading_true) or 0.0
        )
        length = float(
            (row["length_m"] if not hasattr(row, "length_m") else row.length_m)
            or RUNWAY_DEFAULT_LENGTH_M
        )
        opposite = _clean_runway(
            row["opposite"] if not hasattr(row, "opposite") else (row.opposite or "")
        )
        other = by_ident.get(opposite)
        if other is None:
            for other_ident, other_row in by_ident.items():
                if other_ident != ident and same_runway(other_ident, ident):
                    other = other_row
                    break
        found[family] = RunwayStrip(
            ident, lat, lon, heading, length_m=length,
            opposite_lat=None if other is None else float(
                other["lat"] if not hasattr(other, "lat") else other.lat
            ),
            opposite_lon=None if other is None else float(
                other["lon"] if not hasattr(other, "lon") else other.lon
            ),
        )
    return tuple(found.values())


def strip_for(name: str, strips: Sequence[RunwayStrip]) -> Optional[RunwayStrip]:
    want = _clean_runway(name)
    for strip in strips:
        if same_runway(strip.name, want):
            # Порог — запрошенный конец, курс посадки с него.
            if _clean_runway(strip.name) == want:
                return strip
            other_lat, other_lon = strip.other_end()
            heading = (strip.heading_deg + 180.0) % 360.0
            return RunwayStrip(
                want, other_lat, other_lon, heading,
                length_m=strip.length_m,
                opposite_lat=strip.lat, opposite_lon=strip.lon,
            )
    return None


def exit_taxiway(
    network,
    runway: str,
    *,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    strips: Sequence[RunwayStrip] = (),
) -> str:
    """Имя РД схода с apt.dat. Пустая строка — сход неизвестен."""
    if network is None:
        return ""
    strip = strip_for(runway, strips) if strips else None
    nodes = getattr(network, "nodes", {}) or {}
    edges = list(getattr(network, "edges", ()) or ())
    family = runway_family(runway)
    runway_nodes = set()
    for edge in edges:
        if getattr(edge, "kind", "") != "runway":
            continue
        name = str(getattr(edge, "name", "") or "")
        idents = _edge_runway_idents(name)
        if idents:
            if not any(same_runway(ident, runway) or runway_family(ident) == family for ident in idents):
                continue
        else:
            compact = name.replace(" ", "").upper()
            ends = [part for part in family.split("/") if part]
            if ends and not any(part == compact or compact == part for part in ends):
                continue
        runway_nodes.add(int(edge.start_id))
        runway_nodes.add(int(edge.end_id))
    if not runway_nodes:
        return ""
    thr_lat = strip.lat if strip is not None else lat
    thr_lon = strip.lon if strip is not None else lon
    length = strip.length_m if strip is not None else RUNWAY_DEFAULT_LENGTH_M
    if thr_lat is None or thr_lon is None:
        return ""
    candidates: List[Tuple[float, float, str]] = []
    seen = set()
    for edge in edges:
        if getattr(edge, "kind", "") == "runway":
            continue
        twy = str(getattr(edge, "name", "") or "").strip()
        if not twy:
            continue
        ends = (int(edge.start_id), int(edge.end_id))
        on = [node_id for node_id in ends if node_id in runway_nodes]
        off = [node_id for node_id in ends if node_id not in runway_nodes]
        if not on or not off:
            continue
        node = nodes.get(on[0])
        far = nodes.get(off[0])
        if node is None or far is None:
            continue
        dist = meters(float(thr_lat), float(thr_lon), float(node.lat), float(node.lon))
        if dist < MIN_EXIT_M or dist > length - MAX_EXIT_MARGIN_M:
            continue
        # Сход уводит с оси: дальняя точка дальше от полосы, чем узел на ВПП.
        if strip is not None:
            other_lat, other_lon = strip.other_end()
            _along_n, cross_n = _along_cross(
                float(node.lat), float(node.lon),
                strip.lat, strip.lon, other_lat, other_lon,
            )
            _along_f, cross_f = _along_cross(
                float(far.lat), float(far.lon),
                strip.lat, strip.lon, other_lat, other_lon,
            )
            if cross_f + 5.0 < cross_n:
                continue
            leave = cross_f
        else:
            leave = meters(float(node.lat), float(node.lon), float(far.lat), float(far.lon))
        key = (round(dist, 0), twy)
        if key in seen:
            continue
        seen.add(key)
        candidates.append((dist, -leave, twy))
    if not candidates:
        return ""
    # Ближайший сход после минимального пробега; при равной дистанции — тот,
    # что дальше уводит от оси.
    candidates.sort()
    if lat is not None and lon is not None:
        ahead = [
            item for item in candidates
            if meters(float(lat), float(lon), float(thr_lat), float(thr_lon)) <= item[0] + 80.0
        ]
        if ahead:
            return ahead[0][2]
    return candidates[0][2]


def _along_cross(
    lat: float, lon: float, lat1: float, lon1: float, lat2: float, lon2: float,
) -> Tuple[float, float]:
    north1 = (lat1 - lat) * 111320.0
    east1 = (lon1 - lon) * 111320.0 * math.cos(math.radians(lat))
    north2 = (lat2 - lat) * 111320.0
    east2 = (lon2 - lon) * 111320.0 * math.cos(math.radians(lat))
    dx, dy = east2 - east1, north2 - north1
    length_sq = dx * dx + dy * dy
    if length_sq < 1.0:
        return 0.0, math.hypot(east1, north1)
    raw_t = -(east1 * dx + north1 * dy) / length_sq
    along = raw_t * math.sqrt(length_sq)
    east = east1 + raw_t * dx
    north = north1 + raw_t * dy
    return along, math.hypot(east, north)


def number_words(n: int) -> str:
    return int_to_words(int(n))


def stage_ru(stage: str) -> str:
    return _STAGE_RU.get(stage, "на заходе")


@dataclass
class SequenceAircraft:
    """Снимок участника очереди. Игрок — такой же борт, ident ``player``."""

    ident: str
    callsign: str = ""
    icao_type: str = ""
    is_player: bool = False
    lat: float = 0.0
    lon: float = 0.0
    heading_deg: float = 0.0
    gs_kt: float = 0.0
    on_ground: bool = True
    alt_ft: float = 0.0
    runway: str = ""
    role: str = ""
    stage: str = ""
    distance_m: float = 0.0
    joined_at: float = 0.0
    requested: bool = False
    occupying: bool = False
    reserved: bool = False
    gone: bool = False

    @property
    def type_label(self) -> str:
        text = str(self.icao_type or "").strip().upper()
        return text or "борт"


@dataclass(frozen=True)
class SequenceSlot:
    """Место борта в очереди одной полосы."""

    ident: str
    runway: str
    number: int
    total: int
    ahead_ident: str = ""
    ahead_type: str = ""
    ahead_stage: str = ""
    occupying: bool = False
    runway_busy: bool = False
    short_final: bool = False
    may_lineup: bool = False
    may_takeoff: bool = False
    may_land: bool = False
    wait: bool = False
    role: str = ""
    stage: str = ""
    exit_taxiway: str = ""

    def traffic_clause(self) -> str:
        if not self.ahead_ident:
            return ""
        kind = self.ahead_type or "борт"
        where = stage_ru(self.ahead_stage)
        return f"за {kind} {where}"

    def wait_template(self) -> str:
        """Шаблон без позывного: «номер два, за A320 на конечном, ожидайте»."""
        parts: List[str] = []
        if self.number >= 1:
            parts.append(f"номер {number_words(self.number)}")
        clause = self.traffic_clause()
        if clause:
            parts.append(clause)
        parts.append("ожидайте")
        return ", ".join(parts)

    def vacate_template(self) -> str:
        if self.exit_taxiway:
            shown, _spoken = taxiway_words(self.exit_taxiway)
            return f"освобождайте по {shown}"
        return "освобождайте ВПП"


class RunwaySequencer:
    """Одна очередь на семейство полос. Потокобезопасна."""

    def __init__(
        self,
        *,
        strips: Sequence[RunwayStrip] = (),
        taxi_network=None,
        clock_start: float = 0.0,
    ) -> None:
        self.strips: Tuple[RunwayStrip, ...] = tuple(strips)
        self.taxi_network = taxi_network
        self.now = float(clock_start)
        self._lock = threading.RLock()
        self._aircraft: Dict[str, SequenceAircraft] = {}
        self._join_seq = 0

    def set_strips(self, strips: Sequence[RunwayStrip]) -> None:
        with self._lock:
            self.strips = tuple(strips)

    def set_taxi_network(self, taxi_network) -> None:
        with self._lock:
            self.taxi_network = taxi_network

    def tick(self, dt: float) -> None:
        if dt < 0.0:
            raise ValueError("dt: отрицательный шаг не двигает очередь")
        with self._lock:
            self.now += float(dt)

    def remove(self, ident: str) -> None:
        with self._lock:
            self._aircraft.pop(str(ident), None)

    def clear(self) -> None:
        with self._lock:
            self._aircraft.clear()

    def aircraft(self, ident: str) -> Optional[SequenceAircraft]:
        with self._lock:
            item = self._aircraft.get(str(ident))
            return None if item is None else SequenceAircraft(**item.__dict__)

    def observe(self, craft: SequenceAircraft) -> SequenceAircraft:
        """Обновить снимок. Новый борт получает время постановки."""
        with self._lock:
            return self._observe(craft)

    def observe_player(
        self,
        contact: Optional[TrafficContact],
        *,
        runway: str = "",
        role: str = "",
        stage: str = "",
        icao_type: str = "",
        callsign: str = "",
        requested: bool = False,
    ) -> Optional[SequenceAircraft]:
        with self._lock:
            if contact is None:
                self._aircraft.pop(PLAYER_IDENT, None)
                return None
            craft = SequenceAircraft(
                ident=PLAYER_IDENT,
                callsign=callsign or PLAYER_IDENT,
                icao_type=icao_type,
                is_player=True,
                lat=float(contact.lat),
                lon=float(contact.lon),
                heading_deg=float(contact.heading_deg),
                gs_kt=float(contact.gs_kt),
                on_ground=bool(contact.on_ground),
                alt_ft=float(contact.alt_ft),
                runway=_clean_runway(runway or contact.runway),
                role=role,
                stage=stage,
                requested=requested,
            )
            return self._observe(craft)

    def observe_pilot(self, pilot, *, requested: Optional[bool] = None) -> SequenceAircraft:
        """Снимок AI-пилота: фаза, полоса и тип из плана."""
        from ..traffic.pilot import PilotPhase

        state = pilot.state
        phase = pilot.phase
        arrival = phase in (
            PilotPhase.DESCENT, PilotPhase.APPROACH, PilotPhase.LANDING,
            PilotPhase.TAXI_IN, PilotPhase.ARRIVED,
        )
        from ..traffic.pilot import PilotEvent
        returning = bool(getattr(pilot, "_going_around", False)) or (
            phase is PilotPhase.CLIMB and PilotEvent.GO_AROUND in getattr(pilot, "events", ())
        )
        if returning:
            arrival = True
        if phase in (
            PilotPhase.PARKED, PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT,
            PilotPhase.LINEUP, PilotPhase.TAKEOFF,
        ):
            arrival = False
        dep = str(getattr(pilot.plan, "departure_airport", "") or "").strip().upper()
        arr = str(getattr(pilot.plan, "arrival_airport", "") or "").strip().upper()
        if dep and arr and dep != arr and phase in (
            PilotPhase.CLIMB, PilotPhase.CRUISE, PilotPhase.DESCENT,
        ) and not returning:
            # Вылет на другой аэродром не становится прилётом, даже если
            # фаза когда-то ушла в снижение.
            arrival = False
        runway = (
            pilot.plan.arrival_runway.name if arrival else pilot.plan.departure_runway.name
        )
        role = ROLE_ARRIVAL if arrival else ROLE_DEPARTURE
        stage = _stage_from_pilot(pilot, arrival=arrival)
        craft = SequenceAircraft(
            ident=pilot.plan.ident,
            callsign=pilot.plan.callsign,
            icao_type=pilot.plan.icao_type,
            is_player=False,
            lat=float(state.lat),
            lon=float(state.lon),
            heading_deg=float(state.heading_deg),
            gs_kt=float(state.gs_kt),
            on_ground=bool(state.on_ground),
            alt_ft=float(state.alt_ft),
            runway=_clean_runway(runway),
            role=role,
            stage=stage,
            requested=bool(requested) if requested is not None else False,
        )
        with self._lock:
            prev = self._aircraft.get(craft.ident)
            if requested is None:
                craft.requested = _infer_pilot_requested(pilot, arrival=arrival)
            if prev is not None:
                craft.reserved = prev.reserved
            if phase is PilotPhase.CLIMB and (returning or (prev is not None and prev.role == ROLE_ARRIVAL)):
                # Уход: из посадочной очереди выходит, но остаётся прилётом рядом
                # с полосой — вылет не занимает ВПП, пока борт не ушёл на круг.
                craft.role = ROLE_ARRIVAL
                craft.requested = False
                craft.stage = STAGE_APPROACH
            elif phase is PilotPhase.CLIMB and not arrival:
                craft.requested = False
            return self._observe(craft)

    def join_departure(self, ident: str, *, runway: str = "") -> None:
        with self._lock:
            item = self._require(ident)
            item.role = ROLE_DEPARTURE
            item.requested = True
            if runway:
                item.runway = _clean_runway(runway)
            if not item.stage:
                item.stage = STAGE_HOLD

    def join_arrival(self, ident: str, *, runway: str = "") -> None:
        with self._lock:
            item = self._require(ident)
            item.role = ROLE_ARRIVAL
            item.requested = True
            if runway:
                item.runway = _clean_runway(runway)
            if item.stage not in (STAGE_FINAL, STAGE_LANDING, STAGE_VACATING):
                item.stage = item.stage or STAGE_APPROACH

    def leave_queue(self, ident: str) -> None:
        """Снять запрос, борт ещё может занимать полосу физически."""
        with self._lock:
            item = self._aircraft.get(str(ident))
            if item is None:
                return
            item.requested = False
            item.reserved = False

    def reserve(self, ident: str) -> None:
        """Закрепить полосу за бортом после исполнительного, взлёта или посадки."""
        with self._lock:
            item = self._aircraft.get(str(ident))
            if item is None:
                return
            item.reserved = True
            item.requested = True

    def release_reservation(self, ident: str) -> None:
        with self._lock:
            item = self._aircraft.get(str(ident))
            if item is None:
                return
            item.reserved = False

    def runway_reserved(self, runway: str, *, ignore: str = "") -> bool:
        with self._lock:
            return self._reservation(runway, ignore=ignore) is not None

    def slot(self, ident: str, runway: str = "") -> Optional[SequenceSlot]:
        with self._lock:
            item = self._aircraft.get(str(ident))
            if item is None:
                return None
            rwy = _clean_runway(runway or item.runway)
            return self._slot(item, rwy)

    def queue(self, runway: str) -> List[SequenceSlot]:
        with self._lock:
            rwy = _clean_runway(runway)
            ordered = self._ordered(rwy)
            return [self._slot(item, rwy) for item in ordered]

    def occupant(self, runway: str, *, ignore: str = "") -> Optional[SequenceAircraft]:
        with self._lock:
            return self._occupant(runway, ignore=ignore)

    def runway_busy(self, runway: str, *, ignore: str = "") -> bool:
        return self.occupant(runway, ignore=ignore) is not None

    def may_lineup(self, ident: str, runway: str = "") -> bool:
        slot = self.slot(ident, runway)
        return bool(slot and slot.may_lineup)

    def may_takeoff(self, ident: str, runway: str = "") -> bool:
        slot = self.slot(ident, runway)
        return bool(slot and slot.may_takeoff)

    def may_land(self, ident: str, runway: str = "") -> bool:
        slot = self.slot(ident, runway)
        return bool(slot and slot.may_land)

    def exit_for(self, runway: str, *, lat: Optional[float] = None, lon: Optional[float] = None) -> str:
        with self._lock:
            return exit_taxiway(
                self.taxi_network, runway, lat=lat, lon=lon, strips=self.strips,
            )

    def snapshot(self) -> List[SequenceAircraft]:
        with self._lock:
            return [SequenceAircraft(**item.__dict__) for item in self._aircraft.values()]

    def _require(self, ident: str) -> SequenceAircraft:
        key = str(ident)
        item = self._aircraft.get(key)
        if item is None:
            self._join_seq += 1
            item = SequenceAircraft(ident=key, joined_at=float(self._join_seq))
            self._aircraft[key] = item
        return item

    def _observe(self, craft: SequenceAircraft) -> SequenceAircraft:
        ident = str(craft.ident)
        prev = self._aircraft.get(ident)
        if prev is None:
            self._join_seq += 1
            craft.joined_at = float(self._join_seq)
        else:
            craft.joined_at = prev.joined_at
            if not craft.role:
                craft.role = prev.role
            if not craft.runway:
                craft.runway = prev.runway
            if not craft.icao_type:
                craft.icao_type = prev.icao_type
            if not craft.callsign:
                craft.callsign = prev.callsign
            if not craft.reserved:
                craft.reserved = prev.reserved
        strip = self._strip(craft.runway)
        if strip is not None:
            craft.distance_m = meters(craft.lat, craft.lon, strip.lat, strip.lon)
            # Предварительный у порога ещё не занимает полосу: иначе очередь
            # считает hold short выездом на ВПП. На полотне борт занимает ВПП
            # даже если фаза ещё «предварительный».
            craft.occupying = self._occupies(craft, strip)
            if craft.occupying and craft.on_ground:
                if craft.role == ROLE_ARRIVAL or craft.stage in (STAGE_LANDING, STAGE_VACATING):
                    craft.stage = STAGE_VACATING if craft.gs_kt < 40.0 else STAGE_LANDING
                elif craft.stage not in (STAGE_LINEUP, STAGE_TAKEOFF):
                    craft.stage = STAGE_OCCUPY
            elif not craft.on_ground and craft.role == ROLE_ARRIVAL:
                contact = _as_contact(craft)
                if strip is not None and (
                    _on_final(contact, strip) or craft.distance_m <= SHORT_FINAL_M
                ):
                    craft.stage = STAGE_FINAL
                elif craft.stage not in (STAGE_FINAL,):
                    craft.stage = craft.stage or STAGE_APPROACH
        else:
            craft.distance_m = 0.0
            # Без геометрии полосы занятость — исполнительный, пробег или взлёт на земле.
            craft.occupying = bool(
                craft.on_ground and craft.stage in (
                    STAGE_LINEUP, STAGE_TAKEOFF, STAGE_LANDING, STAGE_VACATING, STAGE_OCCUPY,
                )
            )
        # Ушёл на второй круг или вышел из зоны — запрос посадки снимается,
        # когда борт снова далеко и не на глиссаде.
        if (
            craft.role == ROLE_ARRIVAL
            and not craft.on_ground
            and craft.stage == STAGE_APPROACH
            and craft.distance_m > ARRIVAL_WINDOW_M
            and prev is not None
            and prev.stage in (STAGE_FINAL, STAGE_LANDING)
        ):
            craft.requested = False
        self._aircraft[ident] = craft
        return SequenceAircraft(**craft.__dict__)

    def _strip(self, runway: str) -> Optional[RunwayStrip]:
        if not runway:
            return self.strips[0] if len(self.strips) == 1 else None
        found = strip_for(runway, self.strips)
        if found is not None:
            return found
        return None

    def _occupies(self, craft: SequenceAircraft, strip: RunwayStrip) -> bool:
        if not craft.on_ground:
            return False
        contact = _as_contact(craft)
        # Чужая назначенная полоса не отменяет геометрию: заезд на параллельную
        # ВПП занимает именно ту ленту, на которой борт стоит.
        if craft.stage == STAGE_HOLD and not craft.reserved:
            # Предварительный у UUEE лежит на осевой у порога: занимаем полосу
            # только когда борт уже ушёл вглубь полотна.
            return self._on_pavement(craft, strip, min_along=HOLD_PAST_M)
        return _near_strip(contact, strip)

    def _on_pavement(
        self, craft: SequenceAircraft, strip: RunwayStrip, *, min_along: float = 0.0,
    ) -> bool:
        other_lat, other_lon = strip.other_end()
        along, cross = _along_cross(
            craft.lat, craft.lon, strip.lat, strip.lon, other_lat, other_lon,
        )
        length = max(strip.length_m, meters(strip.lat, strip.lon, other_lat, other_lon))
        return min_along <= along <= length and abs(cross) <= RUNWAY_HALF_WIDTH_M

    def _on_short_final(self, craft: SequenceAircraft, strip: RunwayStrip) -> bool:
        if craft.on_ground or craft.role != ROLE_ARRIVAL:
            return False
        if craft.distance_m <= 80.0:
            return False
        if craft.distance_m > SHORT_FINAL_M:
            return False
        contact = _as_contact(craft)
        if _on_final(contact, strip):
            return True
        # Игрок фазы пилота не имеет: достаточно курса посадки и коридора.
        if angle_diff(craft.heading_deg, strip.heading_deg) > 40.0:
            return False
        from_thr = bearing_deg(strip.lat, strip.lon, craft.lat, craft.lon)
        reciprocal = (strip.heading_deg + 180.0) % 360.0
        return angle_diff(from_thr, reciprocal) <= 45.0

    def _occupies_runway(self, craft: SequenceAircraft, runway: str) -> bool:
        """Физическая занятость именно этой полосы, не общий флаг своей ВПП."""
        strip = self._strip(runway) if runway else None
        if strip is not None:
            return self._occupies(craft, strip)
        return bool(
            craft.occupying
            and craft.runway
            and runway
            and same_runway(craft.runway, runway)
        )

    def _in_queue(self, craft: SequenceAircraft, runway: str) -> bool:
        if craft.gone:
            return False
        occupies_this = self._occupies_runway(craft, runway) if runway else bool(craft.occupying)
        if craft.runway and runway and not same_runway(craft.runway, runway):
            # Другая назначенная полоса: в эту очередь только при заезде на её полотно.
            return occupies_this
        if occupies_this or craft.occupying or craft.reserved:
            return True
        if not craft.requested:
            return False
        if craft.role == ROLE_ARRIVAL:
            if craft.on_ground and craft.stage in (STAGE_VACATING, STAGE_LANDING):
                return True
            return (not craft.on_ground) and craft.distance_m <= ARRIVAL_WINDOW_M + 500.0
        if craft.role == ROLE_DEPARTURE:
            return bool(craft.on_ground)
        return False

    def _ordered(self, runway: str) -> List[SequenceAircraft]:
        strip = self._strip(runway)
        members = [
            item for item in self._aircraft.values()
            if self._in_queue(item, runway)
        ]
        occupant = self._occupant(runway)
        reserved = [
            item for item in members
            if item.reserved and (occupant is None or item.ident != occupant.ident)
        ]
        reserved.sort(key=lambda item: (item.joined_at, item.ident))
        arrivals = [
            item for item in members
            if item.role == ROLE_ARRIVAL and not item.occupying and not item.on_ground
            and not item.reserved
        ]
        departures = [
            item for item in members
            if item.role == ROLE_DEPARTURE and not item.occupying and not item.reserved
        ]
        others = [
            item for item in members
            if item not in arrivals and item not in departures and item not in reserved and (
                occupant is None or item.ident != occupant.ident
            )
        ]
        arrivals.sort(key=lambda item: (item.distance_m, item.joined_at, item.ident))
        departures.sort(key=lambda item: (item.joined_at, item.ident))
        ordered: List[SequenceAircraft] = []
        if occupant is not None:
            ordered.append(occupant)
        ordered.extend(reserved)
        # Короткая прямая всегда раньше вылета.
        short = []
        rest_arr = []
        if strip is not None:
            for item in arrivals:
                if self._on_short_final(item, strip):
                    short.append(item)
                else:
                    rest_arr.append(item)
        else:
            rest_arr = list(arrivals)
        ordered.extend(short)
        # Прилёт в окне разрешения посадки раньше очереди на предварительном:
        # иначе вылет займёт полосу перед бортом на конечном.
        close_arr = [item for item in rest_arr if item.distance_m <= LANDING_CLEAR_M]
        far_arr = [item for item in rest_arr if item.distance_m > LANDING_CLEAR_M]
        ordered.extend(close_arr)
        ordered.extend(departures)
        ordered.extend(far_arr)
        for item in others:
            if item not in ordered:
                ordered.append(item)
        # Уникальность с сохранением порядка.
        seen = set()
        unique: List[SequenceAircraft] = []
        for item in ordered:
            if item.ident in seen:
                continue
            seen.add(item.ident)
            unique.append(item)
        return unique

    def _occupant(self, runway: str, *, ignore: str = "") -> Optional[SequenceAircraft]:
        strip = self._strip(runway)
        busy: List[SequenceAircraft] = []
        for item in self._aircraft.values():
            if ignore and item.ident == ignore:
                continue
            if strip is not None and self._occupies(item, strip):
                busy.append(item)
            elif item.occupying and item.runway and same_runway(item.runway, runway):
                busy.append(item)
        if not busy:
            return None
        busy.sort(key=lambda item: (item.joined_at, item.ident))
        return busy[0]

    def _reservation(self, runway: str, *, ignore: str = "") -> Optional[SequenceAircraft]:
        held: List[SequenceAircraft] = []
        for item in self._aircraft.values():
            if ignore and item.ident == ignore:
                continue
            if not item.reserved:
                continue
            if item.runway and runway and not same_runway(item.runway, runway):
                continue
            held.append(item)
        if not held:
            return None
        held.sort(key=lambda item: (item.joined_at, item.ident))
        return held[0]

    def _slot(self, item: SequenceAircraft, runway: str) -> SequenceSlot:
        ordered = self._ordered(runway)
        idents = [craft.ident for craft in ordered]
        if item.ident in idents:
            number = idents.index(item.ident) + 1
        else:
            number = len(idents) + 1
        ahead = ordered[number - 2] if number >= 2 and number - 2 < len(ordered) else None
        occupant = self._occupant(runway, ignore=item.ident)
        reserved = self._reservation(runway, ignore=item.ident)
        strip = self._strip(runway)
        short = False
        if strip is not None:
            short = any(
                craft.ident != item.ident and self._on_short_final(craft, strip)
                for craft in self._aircraft.values()
            )
        busy = occupant is not None or reserved is not None
        first = number == 1
        inbound_close = False
        if strip is not None:
            for craft in self._aircraft.values():
                if craft.ident == item.ident or craft.role != ROLE_ARRIVAL or craft.on_ground:
                    continue
                if craft.distance_m > LANDING_CLEAR_M or craft.alt_ft > 4500.0:
                    continue
                if runway and craft.runway and not same_runway(craft.runway, runway):
                    continue
                if angle_diff(craft.heading_deg, strip.heading_deg) > 40.0:
                    continue
                from_thr = bearing_deg(strip.lat, strip.lon, craft.lat, craft.lon)
                reciprocal = (strip.heading_deg + 180.0) % 360.0
                if angle_diff(from_thr, reciprocal) > 45.0:
                    continue
                inbound_close = True
                break
        may_lineup = (
            item.role == ROLE_DEPARTURE
            and item.requested
            and first
            and not busy
            and not short
            and not inbound_close
            and item.stage in (STAGE_HOLD, "")
        )
        may_takeoff = (
            item.role == ROLE_DEPARTURE
            and first
            and not busy
            and not short
            and item.stage in (STAGE_LINEUP, STAGE_TAKEOFF, STAGE_OCCUPY)
        )
        # На исполнительном полоса уже «своя»: occupant ignore себя, busy ложь.
        # Короткая прямая не запирает уже выехавший борт: иначе взлёт и посадка
        # ждут друг друга.
        if item.occupying and item.role == ROLE_DEPARTURE:
            may_takeoff = (not busy) and item.stage in (
                STAGE_LINEUP, STAGE_TAKEOFF, STAGE_OCCUPY,
            )
            may_lineup = False
        elif item.reserved and item.role == ROLE_DEPARTURE and item.stage in (
            STAGE_LINEUP, STAGE_TAKEOFF, STAGE_OCCUPY,
        ):
            may_takeoff = not busy
            may_lineup = False
        dist_ok = item.distance_m <= LANDING_CLEAR_M or item.stage in (STAGE_FINAL, STAGE_APPROACH)
        may_land = (
            item.role == ROLE_ARRIVAL
            and item.requested
            and first
            and not busy
            and not item.on_ground
            and dist_ok
        )
        if item.reserved and item.role == ROLE_ARRIVAL and not item.on_ground:
            may_land = (not busy) and dist_ok
        wait = not (may_lineup or may_takeoff or may_land) and (
            item.requested or item.occupying
        )
        if item.role == ROLE_DEPARTURE and item.stage == STAGE_LINEUP and not may_takeoff:
            wait = True
        exit_name = ""
        if item.role == ROLE_ARRIVAL and item.on_ground:
            exit_name = exit_taxiway(
                self.taxi_network, runway or item.runway,
                lat=item.lat, lon=item.lon, strips=self.strips,
            )
        return SequenceSlot(
            ident=item.ident,
            runway=runway or item.runway,
            number=number,
            total=max(len(ordered), number),
            ahead_ident="" if ahead is None else ahead.ident,
            ahead_type="" if ahead is None else ahead.type_label,
            ahead_stage="" if ahead is None else (ahead.stage or STAGE_APPROACH),
            occupying=item.occupying,
            runway_busy=busy,
            short_final=short,
            may_lineup=may_lineup,
            may_takeoff=may_takeoff,
            may_land=may_land,
            wait=wait,
            role=item.role,
            stage=item.stage,
            exit_taxiway=exit_name,
        )


def _as_contact(craft: SequenceAircraft) -> TrafficContact:
    phase = None
    try:
        from ..traffic.pilot import PilotPhase
        if craft.stage in (STAGE_FINAL, STAGE_APPROACH):
            phase = PilotPhase.APPROACH
        elif craft.stage in (STAGE_LANDING, STAGE_VACATING):
            phase = PilotPhase.LANDING
        elif craft.stage == STAGE_LINEUP:
            phase = PilotPhase.LINEUP
        elif craft.stage == STAGE_TAKEOFF:
            phase = PilotPhase.TAKEOFF
    except Exception:
        phase = None
    return TrafficContact(
        ident=craft.ident,
        lat=craft.lat,
        lon=craft.lon,
        heading_deg=craft.heading_deg,
        gs_kt=craft.gs_kt,
        on_ground=craft.on_ground,
        alt_ft=craft.alt_ft,
        phase=phase,
        runway=craft.runway,
        is_player=craft.is_player,
        vacating=craft.stage in (STAGE_LANDING, STAGE_VACATING),
    )


def _infer_pilot_requested(pilot, *, arrival: bool) -> bool:
    """Очередь без явного запроса: борт на прямой, пробеге или у предварительного."""
    from ..traffic.pilot import Clearance, PilotPhase

    phase = pilot.phase
    if arrival:
        if phase in (PilotPhase.TAXI_IN, PilotPhase.ARRIVED):
            return False
        if phase is PilotPhase.CLIMB:
            return False
        return phase in (PilotPhase.APPROACH, PilotPhase.LANDING, PilotPhase.DESCENT)
    if phase in (PilotPhase.LINEUP, PilotPhase.TAKEOFF) and pilot.state.on_ground:
        return True
    if phase is PilotPhase.TAXI_OUT and (
        pilot.waiting_for is Clearance.LINEUP or getattr(pilot._chase, "holding", False)
    ):
        return True
    return False


def _stage_from_pilot(pilot, *, arrival: bool) -> str:
    from ..traffic.pilot import Clearance, PilotPhase

    phase = pilot.phase
    if phase is PilotPhase.LINEUP:
        return STAGE_LINEUP
    if phase is PilotPhase.TAKEOFF:
        return STAGE_TAKEOFF
    if phase is PilotPhase.TAXI_OUT:
        if pilot.waiting_for is Clearance.LINEUP or getattr(pilot._chase, "holding", False):
            return STAGE_HOLD
        return STAGE_HOLD
    if phase is PilotPhase.APPROACH:
        return STAGE_FINAL if getattr(pilot.atc, "established", False) else STAGE_APPROACH
    if phase is PilotPhase.LANDING:
        return STAGE_LANDING
    if phase in (PilotPhase.TAXI_IN, PilotPhase.ARRIVED):
        return STAGE_VACATING
    if phase in (PilotPhase.CLIMB, PilotPhase.CRUISE, PilotPhase.DESCENT):
        return STAGE_APPROACH if arrival else STAGE_TAKEOFF
    if arrival:
        return STAGE_APPROACH
    return STAGE_HOLD


def player_stage_from_phase(phase, *, on_ground: bool, on_final: bool = False) -> str:
    """Фаза игрока из трекера диспетчера → этап очереди."""
    name = getattr(phase, "value", phase)
    text = str(name or "")
    if text in ("lineup", "LINEUP"):
        return STAGE_LINEUP
    if text in ("takeoff", "TAKEOFF"):
        return STAGE_TAKEOFF
    if text in ("taxi_out", "TAXI_OUT", "parked", "PARKED"):
        return STAGE_HOLD
    if text in ("approach", "APPROACH"):
        return STAGE_FINAL if on_final else STAGE_APPROACH
    if text in ("landing", "LANDING"):
        return STAGE_LANDING
    if text in ("taxi_in", "TAXI_IN", "arrived", "ARRIVED"):
        return STAGE_VACATING
    if text in ("descent", "DESCENT"):
        return STAGE_APPROACH
    if on_ground:
        return STAGE_HOLD
    return STAGE_APPROACH
