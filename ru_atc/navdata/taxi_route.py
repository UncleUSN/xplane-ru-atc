"""Маршрут руления поверх ``TaxiNetwork``.

Поиск — A* по направленным проездам. Стоимость ребра — его длина. Одностороннее
ребро и так ведёт только в одну сторону. Класс ширины отсекает рулёжку, которая
уже самолёта: пустая буква на ребре ``runway`` при этом не разрешение ехать по полосе.

Ребро ``runway`` занимается только чтобы пересечь ВПП. Вдоль оси (курс ребра в
пределах ``ALONG_MAX_DEG`` от курса полосы или обратного) длинный участок закрыт.
Короткий переход не длиннее ``CROSSING_MAX_M`` между двумя рулёжками — пересечение,
даже если он чуть вдоль оси: так узлы одного перекрёстка часто стоят на осевой.
Два ребра ``runway`` подряд нельзя. Короткий съезд короче ``CROSSING_MAX_M``
флаг «мы на полосе» не снимает: иначе тупик у осевой снова открывал бы следующий кусок.

К ВПП назначения маршрут кончается на предварительном старте. Горячая зона 1204
висит на ребре, поэтому держится тот его конец, с которого в зону въезжают.
С противоположной стороны предварительный — другой конец того же ребра.
Зона противоположного конца той же полосы (06C и 24C) держит так же.
Чужую ВПП зона не закрывает: её проезжаем, а точка hold short остаётся на въезде.

Стоянка к сети не привязана. Подвод — к узлу в пределах ``JOIN_MAX_M``; если все
дальше, берётся ближайшая группа. Если нос смотрит не на выбранный узел, перед
рулением прямое выталкивание против курса стоянки на ``PUSHBACK_M`` (или короче,
если узел прямо позади и ближе). Длину самолёта подставит кинематика (#28):
здесь расстояние постоянное.

Фраза собирается тем же ``Renderer``, что и остальной эфир. ВПП звучит как
«24 центральная», рулёжка — фонетическим алфавитом: «по Альфа, Браво».

Фазы полёта (#29) и дистанция до чужого борта (#32) сюда не входят.
"""
from __future__ import annotations

import heapq
import math
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple, Union

from ..airspace import angle_diff, bearing_deg, destination, haversine_km
from ..phraseology.names import PHONETIC
from ..phraseology.numbers import int_to_words
from ..phraseology.render import Renderer
from .parse_apt import (
    AptRunway, AptStand, AptTaxiEdge, AptTaxiNode, TaxiLink, TaxiNetwork, width_fits,
)

# Курс ребра и ось ВПП ближе этого угла — едем вдоль полосы, а не пересекаем.
ALONG_MAX_DEG = 30.0
# Короткий кусок осевой между двумя рулёжками — ещё пересечение, не руление по ВПП.
CROSSING_MAX_M = 100.0
# Дальше этого подвод к узлу уже не «у стоянки»: ищем в ближайшей группе.
JOIN_MAX_M = 200.0
JOIN_BAND_M = 100.0
# Узлы у порога, если у ВПП нет ни зоны 1204, ни ребра runway.
THRESHOLD_SLACK_M = 80.0
# Выталкивание, пока нет длины ВС из кинематики.
PUSHBACK_M = 50.0
# Нос дальше этого угла от узла — вперёд не выехать, нужен тягач.
PUSHBACK_BEHIND_DEG = 90.0
# Узел в этом конусе позади носа — выталкиваем к нему, а не дальше заданной длины.
PUSHBACK_CONE_DEG = 45.0

_IDENT = re.compile(r"^(\d{2})[LRCWST]?$")
_TAXI_NAME = re.compile(r"^([A-Za-z]+)(\d+)?$")
_OPPOSITE_SIDE = {"L": "R", "R": "L", "C": "C", "W": "W", "S": "S", "T": "T", "": ""}
_VIRTUAL = -1


def _meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return haversine_km(lat1, lon1, lat2, lon2) * 1000.0


def _designator_heading(ident: str) -> Optional[float]:
    match = _IDENT.match(ident.strip().upper())
    if not match:
        return None
    number = int(match.group(1))
    if number < 1 or number > 36:
        return None
    return float((number * 10) % 360)


def _edge_runway_idents(name: str) -> Tuple[str, ...]:
    found: List[str] = []
    for part in re.split(r"[/,\s]+", (name or "").strip().upper()):
        if _IDENT.match(part) and part not in found:
            found.append(part)
    return tuple(found)


def _same_runway(left: str, right: str) -> bool:
    """06C и 24C — одна полоса. 24L и 24R — параллельные, не одна."""
    a = (left or "").strip().upper()
    b = (right or "").strip().upper()
    if not a or not b:
        return False
    if a == b:
        return True
    if not _IDENT.match(a) or not _IDENT.match(b):
        return False
    na, nb = int(a[:2]), int(b[:2])
    sa, sb = a[2:], b[2:]
    if na == nb:
        return sa == sb
    if (na - nb) % 36 != 18:
        return False
    return _OPPOSITE_SIDE.get(sa, sa) == sb


def _taxiway_words(name: str) -> Tuple[str, str]:
    """'A' → ('Альфа', 'альфа'); 'M4' → ('Майк 4', 'майк четыре')."""
    text = name.strip()
    match = _TAXI_NAME.match(text)
    if not match:
        return text, text
    letters, number = match.group(1), match.group(2)
    disp: List[str] = []
    speech: List[str] = []
    for ch in letters.upper():
        word = PHONETIC.get(ch)
        if word is None:
            return text, text
        disp.append(word[:1].upper() + word[1:])
        speech.append(word)
    shown = " ".join(disp)
    spoken = " ".join(speech)
    if number is not None:
        shown = f"{shown} {int(number)}"
        spoken = f"{spoken} {int_to_words(int(number))}"
    return shown, spoken


@dataclass(frozen=True)
class HoldShort:
    """Точка, где останавливаются перед зоной. ``role`` — предварительный или пересечение."""

    node_id: int
    lat: float
    lon: float
    runway: str
    role: str


@dataclass(frozen=True)
class Pushback:
    """Прямой ход хвостом против курса носа и разворот носом на руление.

    ``distance_m`` — сколько выталкивать. Если узел сети ближе и лежит прямо
    позади, ход короче ``PUSHBACK_M``, чтобы не проскочить узел.
    """

    lat: float
    lon: float
    nose_heading: float
    motion_heading: float
    end_heading: float
    distance_m: float
    join_node_id: int


@dataclass(frozen=True)
class TaxiPoint:
    """Точка маршрута. ``node_id`` пустой у стоянки и у точки выталкивания."""

    lat: float
    lon: float
    node_id: Optional[int]
    role: str
    heading: Optional[float] = None


@dataclass(frozen=True)
class TaxiRoute:
    """Путь от стоянки до предварительного или обратно.

    ``node_ids`` — узлы графа по порядку, ``links[i]`` ведёт из ``node_ids[i]``
    в ``node_ids[i + 1]``. ``taxiways`` — имена рулёжек без подряд идущих повторов
    и без имени ВПП. ``phrase`` — текст на экран, ``phrase_speech`` — для синтеза.
    """

    icao: str
    stand_name: str
    runway: str
    node_ids: Tuple[int, ...]
    links: Tuple[TaxiLink, ...]
    taxiways: Tuple[str, ...]
    hold_shorts: Tuple[HoldShort, ...]
    pushback: Optional[Pushback]
    join_node_id: Optional[int]
    points: Tuple[TaxiPoint, ...]
    distance_m: float
    phrase: str
    phrase_speech: str


@dataclass
class _Depart:
    cost: float
    lat: float
    lon: float
    travel_m: float
    motion_heading: float
    push: bool


class TaxiRouter:
    """Маршруты одного аэродрома. ``runways`` дают ось и порог; без них ось берётся из имени ребра."""

    def __init__(self, network: TaxiNetwork, runways: Sequence[AptRunway] = (),
                 join_max_m: float = JOIN_MAX_M, pushback_m: float = PUSHBACK_M):
        self.network = network
        self.join_max_m = join_max_m
        self.pushback_m = pushback_m
        self._axis: Dict[str, float] = {}
        self._threshold: Dict[str, Tuple[float, float]] = {}
        for runway in runways:
            ident = (runway.ident or "").strip().upper()
            if not ident:
                continue
            self._axis[ident] = float(runway.heading_true) % 360.0
            self._threshold[ident] = (runway.lat, runway.lon)
        self._taxi_nodes: Set[int] = set()
        for edge in network.edges:
            if edge.kind == "runway":
                continue
            self._taxi_nodes.add(edge.start_id)
            self._taxi_nodes.add(edge.end_id)

    @classmethod
    def from_airport(cls, airport, **kwargs) -> "TaxiRouter":
        return cls(TaxiNetwork.from_airport(airport), airport.runways, **kwargs)

    def to_runway(self, stand: Union[AptStand, str], runway: str, *,
                  width: str = "") -> Optional[TaxiRoute]:
        """Стоянка → предварительный старт ``runway``. Нет пути — ``None``."""
        place = self._resolve_stand(stand)
        ident = (runway or "").strip().upper()
        if place is None or not ident:
            return None
        goals = self._goals(ident, width)
        if not goals:
            return None
        starts, depart = self._departures(place)
        if not starts:
            return None
        found = self._search(starts, goals, width, ident, block_dest=True, finish=None,
                             forbid_pavement=set())
        if found is None:
            return None
        nodes, links, cost = found
        return self._assemble(place, ident, nodes, links, cost, depart, direction="out")

    def to_stand(self, start_node: int, stand: Union[AptStand, str], *,
                 width: str = "", arrival_runway: str = "") -> Optional[TaxiRoute]:
        """Узел сети (сход с ВПП) → стоянка. По полосе прибытия вдоль не едем."""
        place = self._resolve_stand(stand)
        if place is None or start_node not in self.network.nodes:
            return None
        candidates = self._join_candidates(place.lat, place.lon)
        if not candidates:
            return None
        ident = (arrival_runway or "").strip().upper()
        forbid = {ident} if ident else set()
        found = self._search(
            [(start_node, 0.0)], {node.node_id for node in candidates}, width, ident,
            block_dest=False, finish=(place.lat, place.lon), forbid_pavement=forbid)
        if found is None:
            return None
        nodes, links, cost = found
        return self._assemble(place, ident, nodes, links, cost, {}, direction="in")

    def _resolve_stand(self, stand: Union[AptStand, str]) -> Optional[AptStand]:
        if isinstance(stand, AptStand):
            return stand
        return self.network.stand_named(str(stand))

    def _goals(self, ident: str, width: str) -> Set[int]:
        """Предварительные: узлы, откуда следующий проезд входит в зону этой ВПП.

        Зона есть, но этот класс ширины в неё не проходит — пусто, а не объезд
        к порогу по полосе. Зоны нет вовсе — ближайшие к порогу узлы сети.
        """
        any_entrance = self._entrances(ident, "")
        if any_entrance:
            return set(self._entrances(ident, width))
        return set(self._threshold_goals(ident))

    def _entrances(self, ident: str, width: str) -> List[int]:
        found: List[int] = []
        seen: Set[int] = set()
        for node_id in self.network.nodes:
            for link in self.network.outgoing(node_id):
                if not self._is_boundary(link.edge, ident):
                    continue
                if not width_fits(link.width, width):
                    continue
                if node_id not in seen:
                    seen.add(node_id)
                    found.append(node_id)
                break
        return found

    def _is_boundary(self, edge: AptTaxiEdge, ident: str) -> bool:
        for zone in edge.zones:
            for item in zone.runways:
                if _same_runway(item, ident):
                    return True
        if edge.kind != "runway":
            return False
        return any(_same_runway(item, ident) for item in _edge_runway_idents(edge.name))

    def _threshold_goals(self, ident: str) -> List[int]:
        point = self._threshold.get(ident)
        if point is None or not self.network.nodes:
            return []
        lat, lon = point
        ranked = sorted(
            ((self._node_meters(node, lat, lon), node.node_id) for node in self.network.nodes.values()),
            key=lambda item: item[0])
        nearest = ranked[0][0]
        return [node_id for dist, node_id in ranked if dist <= nearest + THRESHOLD_SLACK_M]

    def _join_candidates(self, lat: float, lon: float) -> List[AptTaxiNode]:
        ranked = sorted(self.network.nodes.values(), key=lambda node: self._node_meters(node, lat, lon))
        if not ranked:
            return []
        near = [node for node in ranked if self._node_meters(node, lat, lon) <= self.join_max_m]
        if near:
            return near
        # Все узлы далеко от стоянки: не цепляемся к одному тупику, если рядом есть другой.
        nearest = self._node_meters(ranked[0], lat, lon)
        band = [node for node in ranked if self._node_meters(node, lat, lon) <= nearest + JOIN_BAND_M]
        return band or ranked[:1]

    def _departures(self, stand: AptStand) -> Tuple[List[Tuple[int, float]], Dict[int, _Depart]]:
        starts: List[Tuple[int, float]] = []
        meta: Dict[int, _Depart] = {}
        for node in self._join_candidates(stand.lat, stand.lon):
            depart = self._departure(stand, node)
            meta[node.node_id] = depart
            starts.append((node.node_id, depart.cost))
        return starts, meta

    def _departure(self, stand: AptStand, node: AptTaxiNode) -> _Depart:
        dist = self._node_meters(node, stand.lat, stand.lon)
        bearing_to = bearing_deg(stand.lat, stand.lon, node.lat, node.lon) if dist >= 1.0 else stand.heading
        if self.pushback_m <= 0 or angle_diff(stand.heading, bearing_to) <= PUSHBACK_BEHIND_DEG:
            return _Depart(dist, stand.lat, stand.lon, 0.0, stand.heading, False)
        tail = (stand.heading + 180.0) % 360.0
        # Узел прямо за хвостом и ближе заданного хода — останавливаем выталкивание на нём.
        if dist >= 1.0 and angle_diff(tail, bearing_to) <= PUSHBACK_CONE_DEG:
            travel = min(self.pushback_m, dist)
        else:
            travel = self.pushback_m
        lat, lon = stand.lat, stand.lon
        if travel >= 1.0:
            lat, lon = destination(stand.lat, stand.lon, tail, travel / 1000.0)
        gap = _meters(lat, lon, node.lat, node.lon)
        return _Depart(travel + gap, lat, lon, travel, tail, True)

    def _search(self, starts: Sequence[Tuple[int, float]], goals: Set[int], width: str,
                dest: str, block_dest: bool, finish: Optional[Tuple[float, float]],
                forbid_pavement: Set[str]) -> Optional[Tuple[List[int], List[TaxiLink], float]]:
        if not starts or not goals:
            return None
        goal_pos = [
            (self.network.nodes[node_id].lat, self.network.nodes[node_id].lon)
            for node_id in goals if node_id in self.network.nodes]
        if not goal_pos:
            return None

        def heuristic(node_id: int) -> float:
            if node_id == _VIRTUAL:
                return 0.0
            if finish is not None:
                node = self.network.nodes[node_id]
                return _meters(node.lat, node.lon, finish[0], finish[1])
            node = self.network.nodes[node_id]
            return min(_meters(node.lat, node.lon, lat, lon) for lat, lon in goal_pos)

        best: Dict[Tuple[int, bool], float] = {}
        parent: Dict[Tuple[int, bool], Optional[Tuple[Tuple[int, bool], Optional[TaxiLink]]]] = {}
        heap: List[Tuple[float, int, int, bool, float]] = []
        counter = 0
        for node_id, cost in starts:
            if node_id not in self.network.nodes:
                continue
            state = (node_id, False)
            if cost >= best.get(state, math.inf):
                continue
            best[state] = cost
            parent[state] = None
            heapq.heappush(heap, (cost + heuristic(node_id), counter, node_id, False, cost))
            counter += 1
        if not heap:
            return None

        while heap:
            _score, _seq, node_id, on_runway, cost = heapq.heappop(heap)
            state = (node_id, on_runway)
            if cost != best.get(state):
                continue
            if node_id == _VIRTUAL or (finish is None and node_id in goals):
                nodes, links = self._rebuild(parent, state)
                return nodes, links, cost
            if finish is not None and node_id in goals:
                gap = heuristic(node_id)
                nxt = (_VIRTUAL, False)
                nxt_cost = cost + gap
                if nxt_cost < best.get(nxt, math.inf):
                    best[nxt] = nxt_cost
                    parent[nxt] = (state, None)
                    heapq.heappush(heap, (nxt_cost, counter, _VIRTUAL, False, nxt_cost))
                    counter += 1
            for link in self.network.outgoing(node_id):
                if not self._usable(link, width, dest, on_runway, block_dest, forbid_pavement):
                    continue
                nxt_on = self._still_on_runway(link, on_runway)
                nxt_state = (link.end_id, nxt_on)
                nxt_cost = cost + self.network.length_m(link)
                if nxt_cost >= best.get(nxt_state, math.inf):
                    continue
                best[nxt_state] = nxt_cost
                parent[nxt_state] = (state, link)
                heapq.heappush(heap, (
                    nxt_cost + heuristic(link.end_id), counter, link.end_id, nxt_on, nxt_cost))
                counter += 1
        return None

    def _still_on_runway(self, link: TaxiLink, on_runway: bool) -> bool:
        if link.kind == "runway":
            return True
        # Тупик у осевой не считается выездом: иначе с него можно взять следующий кусок ВПП.
        return on_runway and self.network.length_m(link) <= CROSSING_MAX_M

    def _usable(self, link: TaxiLink, width: str, dest: str, on_runway: bool,
                block_dest: bool, forbid_pavement: Set[str]) -> bool:
        if not width_fits(link.width, width):
            return False
        if block_dest and dest and self._is_boundary(link.edge, dest):
            return False
        if link.kind != "runway":
            return True
        # Уже съехали на полосу — второй кусок был бы рулением вдоль, даже короткий.
        if on_runway:
            return False
        if self._pavement_forbidden(link, forbid_pavement):
            return False
        return self._is_crossing(link)

    def _pavement_forbidden(self, link: TaxiLink, forbid: Set[str]) -> bool:
        if not forbid:
            return False
        idents = list(_edge_runway_idents(link.name))
        for zone in link.zones:
            idents.extend(zone.runways)
        return any(_same_runway(ident, banned) for ident in idents for banned in forbid if banned)

    def _is_crossing(self, link: TaxiLink) -> bool:
        start = self.network.nodes[link.start_id]
        end = self.network.nodes[link.end_id]
        bearing = bearing_deg(start.lat, start.lon, end.lat, end.lon)
        axis = self._axis_for_link(link)
        # Пересечение соединяет рулёжки. Кусок осевой без съезда — не переход.
        if link.start_id not in self._taxi_nodes or link.end_id not in self._taxi_nodes:
            return False
        if axis is not None:
            aligned = (angle_diff(bearing, axis) <= ALONG_MAX_DEG
                       or angle_diff(bearing, (axis + 180.0) % 360.0) <= ALONG_MAX_DEG)
            if not aligned:
                return True
        return self.network.length_m(link) <= CROSSING_MAX_M

    def _axis_for_link(self, link: TaxiLink) -> Optional[float]:
        idents: List[str] = list(_edge_runway_idents(link.name))
        for zone in link.zones:
            for ident in zone.runways:
                if ident not in idents:
                    idents.append(ident)
        for ident in idents:
            if ident in self._axis:
                return self._axis[ident]
        for ident in idents:
            heading = _designator_heading(ident)
            if heading is not None:
                return heading
        return None

    def _rebuild(self, parent, state: Tuple[int, bool]) -> Tuple[List[int], List[TaxiLink]]:
        nodes: List[int] = []
        links: List[TaxiLink] = []
        cursor: Optional[Tuple[int, bool]] = state
        while cursor is not None:
            node_id, _on = cursor
            if node_id != _VIRTUAL:
                nodes.append(node_id)
            prev = parent.get(cursor)
            if prev is None:
                break
            cursor, link = prev
            if link is not None:
                links.append(link)
        nodes.reverse()
        links.reverse()
        return nodes, links

    def _assemble(self, stand: AptStand, runway: str, nodes: List[int], links: List[TaxiLink],
                  cost: float, depart: Dict[int, _Depart], direction: str) -> Optional[TaxiRoute]:
        if not nodes:
            return None
        join_id = nodes[0] if direction == "out" else nodes[-1]
        leaving = depart.get(nodes[0]) if direction == "out" else None
        pushback = None
        origin_lat, origin_lon = stand.lat, stand.lon
        origin_heading = stand.heading
        if leaving is not None and leaving.push:
            origin_lat, origin_lon = leaving.lat, leaving.lon
            end_heading = self._nose_after(stand, origin_lat, origin_lon, join_id, links)
            pushback = Pushback(
                leaving.lat, leaving.lon, stand.heading, leaving.motion_heading, end_heading,
                leaving.travel_m, join_id)
            origin_heading = end_heading
        holds, parts = self._holds_and_parts(links, runway)
        # На вылете зона назначения в путь не входит: предварительный — последний узел.
        if direction == "out":
            last = self.network.nodes[nodes[-1]]
            holds.append(HoldShort(last.node_id, last.lat, last.lon, runway, "destination"))
        phrase, speech = self._phrase(direction, runway, stand.name, parts)
        phrase = re.sub(r"\s+", " ", phrase).strip()
        speech = re.sub(r"\s+", " ", speech).strip()
        points = self._points(stand, nodes, links, holds, pushback, origin_lat, origin_lon,
                              origin_heading, direction)
        return TaxiRoute(
            self.network.icao, stand.name, runway if direction == "out" else "",
            tuple(nodes), tuple(links),
            tuple(value for kind, value in parts if kind == "twy"),
            tuple(holds), pushback, join_id, points, cost, phrase, speech)

    def _nose_after(self, stand: AptStand, lat: float, lon: float, join_id: int,
                    links: Sequence[TaxiLink]) -> float:
        if links:
            start = self.network.nodes[links[0].start_id]
            end = self.network.nodes[links[0].end_id]
            if _meters(start.lat, start.lon, end.lat, end.lon) >= 1.0:
                return bearing_deg(start.lat, start.lon, end.lat, end.lon)
        join = self.network.nodes[join_id]
        if _meters(lat, lon, join.lat, join.lon) >= 1.0:
            return bearing_deg(lat, lon, join.lat, join.lon)
        return stand.heading

    def _holds_and_parts(self, links: Sequence[TaxiLink], dest: str
                         ) -> Tuple[List[HoldShort], List[Tuple[str, str]]]:
        holds: List[HoldShort] = []
        parts: List[Tuple[str, str]] = []
        emitted = ""
        open_runways: List[str] = []
        for link in links:
            name = link.name.strip() if link.kind != "runway" else ""
            if name and name != emitted:
                parts.append(("twy", name))
                emitted = name
            runways = self._crossing_runways(link, dest)
            for ident in runways:
                if any(_same_runway(ident, opened) for opened in open_runways):
                    continue
                node = self.network.nodes[link.start_id]
                holds.append(HoldShort(node.node_id, node.lat, node.lon, ident, "crossing"))
                parts.append(("hold", ident))
            open_runways = runways
        return holds, parts

    def _crossing_runways(self, link: TaxiLink, dest: str) -> List[str]:
        raw: List[str] = []
        for zone in link.zones:
            raw.extend(zone.runways)
        if link.kind == "runway":
            raw.extend(_edge_runway_idents(link.name))
        found: List[str] = []
        for ident in raw:
            ident = ident.strip().upper()
            if not ident:
                continue
            if dest and _same_runway(ident, dest):
                continue
            if any(_same_runway(ident, prev) for prev in found):
                continue
            found.append(ident)
        return found

    def _phrase(self, direction: str, runway: str, stand_name: str,
                parts: Sequence[Tuple[str, str]]) -> Tuple[str, str]:
        if direction == "out":
            head_d, head_s = Renderer("", "").render(
                f"рулите к предварительному старту ВПП {{rwy:{runway}}}")
        else:
            name = (stand_name or "").strip()
            if not name:
                head_d = head_s = "рулите на стоянку"
            else:
                spoken = int_to_words(int(name)) if name.isdigit() else name
                head_d = f"рулите на стоянку {name}"
                head_s = f"рулите на стоянку {spoken}"
        tail_d, tail_s = self._route_clause(parts)
        if not tail_d:
            return head_d, head_s
        return f"{head_d} {tail_d}", f"{head_s} {tail_s}"

    def _route_clause(self, parts: Sequence[Tuple[str, str]]) -> Tuple[str, str]:
        disp: List[str] = []
        speech: List[str] = []
        seen_twy = False
        for kind, value in parts:
            if kind == "twy":
                shown, spoken = _taxiway_words(value)
                if not seen_twy:
                    shown = "по " + shown
                    spoken = "по " + spoken
                    seen_twy = True
                disp.append(shown)
                speech.append(spoken)
            else:
                shown, spoken = Renderer("", "").render(f"перед ВПП {{rwy:{value}}} ожидать")
                disp.append(shown)
                speech.append(spoken)
        return ", ".join(disp), ", ".join(speech)

    def _points(self, stand: AptStand, nodes: Sequence[int], links: Sequence[TaxiLink],
                holds: Sequence[HoldShort], pushback: Optional[Pushback], origin_lat: float,
                origin_lon: float, origin_heading: float, direction: str) -> Tuple[TaxiPoint, ...]:
        hold_nodes = {item.node_id for item in holds}
        points: List[TaxiPoint] = []
        if direction == "out":
            points.append(TaxiPoint(stand.lat, stand.lon, None, "stand", stand.heading))
            if pushback is not None and pushback.distance_m >= 1.0:
                points.append(TaxiPoint(
                    pushback.lat, pushback.lon, None, "pushback", pushback.end_heading))
        prev_lat, prev_lon = origin_lat, origin_lon
        prev_heading = origin_heading
        for index, node_id in enumerate(nodes):
            node = self.network.nodes[node_id]
            heading = prev_heading
            if direction == "in" and index == 0 and links:
                nxt = self.network.nodes[links[0].end_id]
                if _meters(node.lat, node.lon, nxt.lat, nxt.lon) >= 1.0:
                    heading = bearing_deg(node.lat, node.lon, nxt.lat, nxt.lon)
            elif _meters(prev_lat, prev_lon, node.lat, node.lon) >= 1.0:
                heading = bearing_deg(prev_lat, prev_lon, node.lat, node.lon)
            role = "hold" if node_id in hold_nodes else "taxi"
            # На вылете предварительный — последний узел, даже если зона не на ребре пути.
            if direction == "out" and index == len(nodes) - 1:
                role = "hold"
            points.append(TaxiPoint(node.lat, node.lon, node_id, role, heading))
            prev_lat, prev_lon, prev_heading = node.lat, node.lon, heading
        if direction == "in":
            heading = prev_heading
            if _meters(prev_lat, prev_lon, stand.lat, stand.lon) >= 1.0:
                heading = bearing_deg(prev_lat, prev_lon, stand.lat, stand.lon)
            points.append(TaxiPoint(stand.lat, stand.lon, None, "stand", heading))
        return tuple(points)

    def _node_meters(self, node: AptTaxiNode, lat: float, lon: float) -> float:
        return _meters(node.lat, node.lon, lat, lon)
