"""Маршрут руления поверх ``TaxiNetwork``.

Поиск — A* по направленным проездам. Стоимость ребра — его длина. Одностороннее
ребро и так ведёт только в одну сторону. Класс ширины отсекает рулёжку, которая
уже самолёта: пустая буква на ребре ``runway`` при этом не разрешение ехать по полосе.

Ребро ``runway`` занимается только чтобы пересечь ВПП. Вдоль оси (курс ребра в
пределах ``ALONG_MAX_DEG`` от курса полосы или обратного) длинный участок закрыт.
Короткий переход не длиннее ``CROSSING_MAX_M`` между двумя рулёжками — пересечение,
даже если он чуть вдоль оси: так узлы одного перекрёстка часто стоят на осевой.
Два ребра ``runway`` подряд нельзя. Короткий тупик у осевой флаг «мы на полосе»
не снимает. Короткий съезд, с которого рулёжка продолжается, снимает: иначе
на крупном аэродроме, где узлы стоят чаще чем через 100 м, второе пересечение
уже не построить. Поперёк оси ребро длиннее ``CROSSING_LONG_M`` — уже не
пересечение, а проезд по полосе. Вдоль оси (разные рулёжки на концах, как
Браво 10 и Браво 3 на 10L/28R) ребро берётся только если другой рулёжки нет.

К ВПП назначения маршрут кончается на предварительном старте. Горячая зона 1204
ищется по точному имени конца и только у его порога. Если зона есть и на рулёжке,
и на ребре ``runway``, предварительный — рулёжный конец рулёжного ребра: узел
на осевой целью не становится. Ребро ``runway`` с зоной берётся, только когда
рулёжной зоны этого конца нет. 06C и 24C друг друга не подменяют.
Чужую ВПП проезжаем как пересечение, точка hold short остаётся на въезде.
Полосу прибытия тоже можно пересечь, вдоль неё — нет.

Стоянка к сети не привязана. Подвод — к ближайшему достижимому узлу рулёжки в
пределах ``JOIN_MAX_M``. Узел, который касается ребра ``runway`` или лежит
ближе ``RUNWAY_JOIN_CLEAR_M`` к оси ВПП, стоянку не принимает, даже если от него
есть рулёжка и он ближе. Более дальний узел внутри радиуса не берётся,
даже если прямая до него короче пути по графу. Точка без рёбер внутри радиуса
сеть не закрывает.
Если все связанные узлы дальше, берётся ближайшая группа; связный тупик радиус
не раздвигает. Если нос смотрит не на выбранный узел, перед рулением
прямое выталкивание против курса стоянки на ``PUSHBACK_M`` (или короче,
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
from ..phraseology.names import PHONETIC, latin_to_speech
from ..phraseology.numbers import int_to_words
from ..phraseology.render import Renderer
from .parse_apt import (
    AptRunway, AptStand, AptTaxiEdge, AptTaxiNode, TaxiLink, TaxiNetwork, width_fits,
)

# Курс ребра и ось ВПП ближе этого угла — едем вдоль полосы, а не пересекаем.
ALONG_MAX_DEG = 30.0
# Короткий кусок осевой между двумя рулёжками — ещё пересечение, не руление по ВПП.
CROSSING_MAX_M = 100.0
# Поперёк оси длиннее этого — уже не пересечение, а проезд по полосе.
CROSSING_LONG_M = 300.0
# Дальше этого подвод к узлу уже не «у стоянки»: ищем в ближайшей группе.
JOIN_MAX_M = 200.0
JOIN_BAND_M = 100.0
# Лишний метр подвода дороже любого реального пути по перрону: берём ближайший узел.
JOIN_PRIORITY = 10_000.0
# Зоны этого конца у порога. Противоположный конец полосы (обычно километры) сюда не входит.
HOLD_END_SLACK_M = 450.0
# Узлы у порога, если у этого конца ВПП нет зоны 1204.
THRESHOLD_SLACK_M = 80.0
# Ширина ВПП в модели не хранится. 30 м — половина ряда 100 (60 м) на этих
# полях, 20 м — запас на обочину. Ближе этого к оси стоянку не подводим.
RUNWAY_JOIN_CLEAR_M = 30.0 + 20.0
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


def _segment_distance_m(lat: float, lon: float, lat1: float, lon1: float,
                        lat2: float, lon2: float) -> float:
    """Кратчайшее расстояние до отрезка оси, м. Короткий отрезок не ось."""
    north1 = (lat1 - lat) * 111320.0
    east1 = (lon1 - lon) * 111320.0 * math.cos(math.radians(lat))
    north2 = (lat2 - lat) * 111320.0
    east2 = (lon2 - lon) * 111320.0 * math.cos(math.radians(lat))
    dx, dy = east2 - east1, north2 - north1
    length_sq = dx * dx + dy * dy
    if length_sq < 100.0 * 100.0:
        return math.inf
    # Точка стоянки — начало координат. t зажат на отрезке.
    t = max(0.0, min(1.0, -(east1 * dx + north1 * dy) / length_sq))
    east = east1 + t * dx
    north = north1 + t * dy
    return math.hypot(east, north)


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
        self._centerlines: List[Tuple[float, float, float, float]] = []
        seen_axes = set()
        for runway in runways:
            ident = (runway.ident or "").strip().upper()
            if not ident:
                continue
            self._axis[ident] = float(runway.heading_true) % 360.0
            self._threshold[ident] = (runway.lat, runway.lon)
            ends = (
                (round(runway.lat, 6), round(runway.lon, 6)),
                (round(runway.opposite_lat, 6), round(runway.opposite_lon, 6)),
            )
            if ends[0] == ends[1]:
                continue
            key = tuple(sorted(ends))
            if key in seen_axes:
                continue
            seen_axes.add(key)
            self._centerlines.append((runway.lat, runway.lon, runway.opposite_lat, runway.opposite_lon))
        self._taxi_nodes: Set[int] = set()
        self._runway_nodes: Set[int] = set()
        self._twy_names: Dict[int, Set[str]] = {}
        for edge in network.edges:
            if edge.kind == "runway":
                self._runway_nodes.add(edge.start_id)
                self._runway_nodes.add(edge.end_id)
                continue
            self._taxi_nodes.add(edge.start_id)
            self._taxi_nodes.add(edge.end_id)
            name = (edge.name or "").strip()
            if not name:
                continue
            for node_id in (edge.start_id, edge.end_id):
                self._twy_names.setdefault(node_id, set()).add(name)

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
        goals, block_ids = self._goal_set(ident, width)
        if not goals:
            return None
        # Сначала без проезда вдоль осевой. Откат по ВПП — только если рулёжки нет.
        for allow_along in (False, True):
            for pool in self._join_pools(place.lat, place.lon):
                starts, depart = self._departures_for(place, pool)
                if not starts:
                    continue
                found = self._search(starts, goals, width, ident, block_dest=True, finish=None,
                                     block_ids=block_ids, allow_along=allow_along)
                if found is None:
                    continue
                nodes, links, cost = found
                return self._assemble(place, ident, nodes, links, cost, depart, direction="out")
        return None

    def to_stand(self, start_node: int, stand: Union[AptStand, str], *,
                 width: str = "", arrival_runway: str = "") -> Optional[TaxiRoute]:
        """Узел сети (сход с ВПП) → стоянка. Вдоль полосы прибытия не едем, пересечь её можно."""
        place = self._resolve_stand(stand)
        if place is None or start_node not in self.network.nodes:
            return None
        ident = (arrival_runway or "").strip().upper()
        for allow_along in (False, True):
            for pool in self._join_pools(place.lat, place.lon):
                found = self._search(
                    [(start_node, 0.0, 0.0)], {node.node_id for node in pool}, width, ident,
                    block_dest=False, finish=(place.lat, place.lon), block_ids=set(),
                    allow_along=allow_along)
                if found is None:
                    continue
                nodes, links, cost = found
                return self._assemble(place, ident, nodes, links, cost, {}, direction="in")
        return None

    def _resolve_stand(self, stand: Union[AptStand, str]) -> Optional[AptStand]:
        if isinstance(stand, AptStand):
            return stand
        return self.network.stand_named(str(stand))

    def _goal_set(self, ident: str, width: str) -> Tuple[Set[int], Set[int]]:
        """Узлы предварительного и id рёбер, в которые въезжать уже нельзя.

        Зона 1204 этого точного конца (06C не заменяет 24C) и только та, что у
        его порога. Рулёжная зона важнее зоны на ребре ``runway``: иначе цель —
        дальний узел осевой, а рулёжка у порога в кластер не попадает.
        Класс ширины на такое ребро не проходит — пусто, а не объезд по полосе.
        Зоны нет вовсе — ближайшие к порогу узлы рулёжки, не осевой.
        """
        zones = [edge for edge in self.network.edges if self._zone_exact(edge, ident)]
        taxi_zones = [edge for edge in zones if edge.kind != "runway"]
        pool = taxi_zones or [edge for edge in zones if edge.kind == "runway"]
        if not pool:
            return set(self._threshold_goals(ident)), set()
        fitting = [edge for edge in pool if width_fits(edge.width, width)]
        if not fitting:
            return set(), set()
        cluster = self._near_threshold_edges(ident, fitting)
        goals = self._hold_nodes(cluster, ident)
        if not goals and taxi_zones:
            # У рулёжной зоны оба конца на осевой — не подменять её полосой.
            return set(), set()
        return set(goals), {id(edge) for edge in cluster}

    def _zone_exact(self, edge: AptTaxiEdge, ident: str) -> bool:
        want = ident.strip().upper()
        for zone in edge.zones:
            for item in zone.runways:
                if item.strip().upper() == want:
                    return True
        return False

    def _hold_nodes(self, edges: Sequence[AptTaxiEdge], ident: str) -> List[int]:
        """Предварительный — рулёжный конец зоны, не узел на осевой этой ВПП.

        «На осевой» — конец ребра ``runway`` с именем этого конца. Чужая полоса
        узел не делает осевой: иначе предварительный уезжает за линию ожидания.
        Оба конца на этой осевой — держим тот, откуда рулёжка уходит на перрон.
        Оба на рулёжке — как раньше, с той стороны, откуда в зону въезжают.
        """
        found: List[int] = []
        seen: Set[int] = set()
        open_edges: List[AptTaxiEdge] = []
        for edge in edges:
            ends = [node_id for node_id in (edge.start_id, edge.end_id)
                    if node_id in self.network.nodes]
            on = [node_id for node_id in ends if self._on_this_runway(node_id, ident)]
            off = [node_id for node_id in ends if node_id not in on]
            if len(off) == 1 and on:
                chosen = off
            elif not on:
                open_edges.append(edge)
                continue
            else:
                # Оба конца на осевой: зона нарисована между теми же узлами, что и ВПП.
                # Держим тот, откуда рулёжка продолжается на перрон.
                apron = [node_id for node_id in ends if self._taxiway_beyond(node_id, edge)]
                if len(apron) == 1:
                    chosen = apron
                else:
                    open_edges.append(edge)
                    continue
            for node_id in chosen:
                if node_id not in seen:
                    seen.add(node_id)
                    found.append(node_id)
        for node_id in self._entrances(open_edges):
            if node_id in seen:
                continue
            seen.add(node_id)
            found.append(node_id)
        if found or any(edge.kind != "runway" for edge in edges):
            return found
        # Зоны только на осевой: другого конца нет, держим вход в ребро.
        return self._entrances(edges)

    def _on_this_runway(self, node_id: int, ident: str) -> bool:
        for edge in self.network.edges:
            if edge.kind != "runway" or node_id not in (edge.start_id, edge.end_id):
                continue
            names = _edge_runway_idents(edge.name)
            if not names or any(_same_runway(item, ident) for item in names):
                return True
        return False

    def _taxiway_beyond(self, node_id: int, edge: AptTaxiEdge) -> bool:
        """С узла есть рулёжка, кроме самого ребра зоны."""
        for link in self.network.outgoing(node_id):
            if link.kind != "runway" and link.edge is not edge:
                return True
        for other in self.network.edges:
            if other is edge or other.kind == "runway":
                continue
            if other.start_id == node_id or other.end_id == node_id:
                return True
        return False

    def _entrances(self, edges: Sequence[AptTaxiEdge]) -> List[int]:
        wanted = {id(edge) for edge in edges}
        found: List[int] = []
        seen: Set[int] = set()
        for node_id in self.network.nodes:
            for link in self.network.outgoing(node_id):
                if id(link.edge) not in wanted:
                    continue
                if node_id not in seen:
                    seen.add(node_id)
                    found.append(node_id)
                break
        return found

    def _near_threshold_edges(self, ident: str, edges: Sequence[AptTaxiEdge]) -> List[AptTaxiEdge]:
        point = self._threshold.get(ident)
        if point is None:
            return list(edges)
        scored = [(self._edge_threshold_m(edge, point), edge) for edge in edges]
        nearest = min(dist for dist, _edge in scored)
        return [edge for dist, edge in scored if dist <= nearest + HOLD_END_SLACK_M]

    def _edge_threshold_m(self, edge: AptTaxiEdge, point: Tuple[float, float]) -> float:
        best = math.inf
        for node_id in (edge.start_id, edge.end_id):
            node = self.network.nodes.get(node_id)
            if node is None:
                continue
            best = min(best, _meters(node.lat, node.lon, point[0], point[1]))
        return best

    def _threshold_goals(self, ident: str) -> List[int]:
        point = self._threshold.get(ident)
        if point is None or not self.network.nodes:
            return []
        lat, lon = point
        pool = [node for node in self.network.nodes.values() if not self._runway_only(node.node_id)]
        if not pool:
            return []
        ranked = sorted(pool, key=lambda node: self._node_meters(node, lat, lon))
        nearest = self._node_meters(ranked[0], lat, lon)
        return [node.node_id for node in ranked
                if self._node_meters(node, lat, lon) <= nearest + THRESHOLD_SLACK_M]

    def _runway_only(self, node_id: int) -> bool:
        """На узле есть осевая и нет ни одной рулёжки."""
        return node_id in self._runway_nodes and node_id not in self._taxi_nodes

    def _off_runway(self, node: AptTaxiNode) -> bool:
        """Узел не касается ребра ``runway`` и не лежит на полотне ВПП."""
        if node.node_id in self._runway_nodes:
            return False
        return not self._on_pavement(node)

    def _on_pavement(self, node: AptTaxiNode) -> bool:
        for lat1, lon1, lat2, lon2 in self._centerlines:
            if _segment_distance_m(node.lat, node.lon, lat1, lon1, lat2, lon2) <= RUNWAY_JOIN_CLEAR_M:
                return True
        return False

    def _join_pools(self, lat: float, lon: float):
        """Одна группа: узлы в пределах ``JOIN_MAX_M`` либо ближайшая, если все дальше.

        Узел без рёбер в радиусе не прячет сеть, которая начинается чуть дальше.
        Связный тупик (односторонний проезд не туда) радиус не раздвигает:
        прямая через перрон до дальнего узла — не подвод.
        """
        ranked_all = sorted(
            ((self._node_meters(node, lat, lon), node) for node in self.network.nodes.values()),
            key=lambda item: item[0])
        if not ranked_all:
            return
        # Подвод — к узлу рулёжки вне полосы. Осевая с одним выездом (ULLI, узел 75
        # и ребро B4) ближе перрона не перебивает. Точки без рёбер сеть не прячут.
        taxi = [item for item in ranked_all
                if item[1].node_id in self._taxi_nodes and self._off_runway(item[1])]
        if taxi:
            ranked = taxi
        else:
            # Без рулёжки остаётся висячая точка (фрагмент без рёбер), не осевая.
            ranked = [item for item in ranked_all if item[1].node_id not in self._runway_nodes]
        if not ranked:
            return
        nearest = ranked[0][0]
        cut = self.join_max_m if nearest <= self.join_max_m else nearest + JOIN_BAND_M
        pool = [node for dist, node in ranked if dist <= cut + 1e-6]
        if pool:
            yield pool

    def _departures_for(self, stand: AptStand, nodes: Sequence[AptTaxiNode]
                        ) -> Tuple[List[Tuple[int, float, float]], Dict[int, _Depart]]:
        starts: List[Tuple[int, float, float]] = []
        meta: Dict[int, _Depart] = {}
        for node in nodes:
            depart = self._departure(stand, node)
            meta[node.node_id] = depart
            dist = self._node_meters(node, stand.lat, stand.lon)
            starts.append((node.node_id, depart.cost, dist))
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

    def _search(self, starts: Sequence[Tuple[int, float, float]], goals: Set[int], width: str,
                dest: str, block_dest: bool, finish: Optional[Tuple[float, float]],
                block_ids: Set[int], allow_along: bool = False
                ) -> Optional[Tuple[List[int], List[TaxiLink], float]]:
        """``starts`` — (узел, реальная цена подвода, метры до узла).

        Метры до узла умножаются на ``JOIN_PRIORITY`` и в длину маршрута не входят:
        из нескольких достижимых узлов берётся ближайший к стоянке. На заруливании
        та же добавка висит на последнем прямом участке до стоянки.
        """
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
        real_cost: Dict[Tuple[int, bool], float] = {}
        parent: Dict[Tuple[int, bool], Optional[Tuple[Tuple[int, bool], Optional[TaxiLink]]]] = {}
        heap: List[Tuple[float, int, int, bool, float]] = []
        counter = 0
        for node_id, real, join_m in starts:
            if node_id not in self.network.nodes:
                continue
            state = (node_id, False)
            priority = join_m * JOIN_PRIORITY + real
            if priority >= best.get(state, math.inf):
                continue
            best[state] = priority
            real_cost[state] = real
            parent[state] = None
            heapq.heappush(heap, (priority + heuristic(node_id), counter, node_id, False, priority))
            counter += 1
        if not heap:
            return None

        while heap:
            _score, _seq, node_id, on_runway, priority = heapq.heappop(heap)
            state = (node_id, on_runway)
            if priority != best.get(state):
                continue
            if node_id == _VIRTUAL or (finish is None and node_id in goals):
                nodes, links = self._rebuild(parent, state)
                return nodes, links, real_cost[state]
            if finish is not None and node_id in goals:
                gap = heuristic(node_id)
                nxt = (_VIRTUAL, False)
                # Ближний к стоянке узел важнее более короткого пути к дальнему.
                nxt_priority = priority + gap * JOIN_PRIORITY + gap
                if nxt_priority < best.get(nxt, math.inf):
                    best[nxt] = nxt_priority
                    real_cost[nxt] = real_cost[state] + gap
                    parent[nxt] = (state, None)
                    heapq.heappush(heap, (nxt_priority, counter, _VIRTUAL, False, nxt_priority))
                    counter += 1
            for link in self.network.outgoing(node_id):
                if not self._usable(link, width, dest, on_runway, block_dest, block_ids,
                                    allow_along):
                    continue
                nxt_on = self._still_on_runway(link, on_runway)
                nxt_state = (link.end_id, nxt_on)
                length = self.network.length_m(link)
                nxt_priority = priority + length
                if nxt_priority >= best.get(nxt_state, math.inf):
                    continue
                best[nxt_state] = nxt_priority
                real_cost[nxt_state] = real_cost[state] + length
                parent[nxt_state] = (state, link)
                heapq.heappush(heap, (
                    nxt_priority + heuristic(link.end_id), counter, link.end_id, nxt_on, nxt_priority))
                counter += 1
        return None

    def _still_on_runway(self, link: TaxiLink, on_runway: bool) -> bool:
        if link.kind == "runway":
            return True
        if not on_runway:
            return False
        # Длинная рулёжка — точно съезд. Короткая снимает флаг, только если она не тупик.
        if self.network.length_m(link) > CROSSING_MAX_M:
            return False
        return not self._taxiway_continues(link)

    def _taxiway_continues(self, link: TaxiLink) -> bool:
        """С конца съезда есть другая рулёжка, не возврат на тот же узел и не снова ВПП."""
        for nxt in self.network.outgoing(link.end_id):
            if nxt.end_id == link.start_id:
                continue
            if nxt.kind != "runway":
                return True
        return False

    def _usable(self, link: TaxiLink, width: str, dest: str, on_runway: bool,
                block_dest: bool, block_ids: Set[int], allow_along: bool = False) -> bool:
        if not width_fits(link.width, width):
            return False
        if block_dest and dest:
            if id(link.edge) in block_ids:
                return False
            # На ВПП назначения не выезжаем даже коротким куском: предварительный перед ней.
            if self._is_dest_pavement(link, dest):
                return False
        if link.kind != "runway":
            return True
        # Вдоль осевой — только если другой рулёжки нет (повторный поиск).
        if self._is_along_runway(link):
            return allow_along
        # Уже на полосе: пересечение не продолжаем вторым ребром runway.
        if on_runway:
            return False
        return self._is_crossing(link)

    def _is_along_runway(self, link: TaxiLink) -> bool:
        """Ребро runway вдоль оси — проезд между рулёжками, не пересечение в одной точке.

        Короткий кусок одной и той же рулёжки (имя совпало на обоих концах) остаётся
        пересечением. Браво 10 на узле 77 и Браво 3 на узле 76 — разные рулёжки:
        94 м между ними едут по 10L/28R.
        """
        if link.kind != "runway":
            return False
        axis = self._axis_for_link(link)
        length = self.network.length_m(link)
        if axis is None:
            return length > CROSSING_MAX_M
        start = self.network.nodes[link.start_id]
        end = self.network.nodes[link.end_id]
        bearing = bearing_deg(start.lat, start.lon, end.lat, end.lon)
        aligned = (angle_diff(bearing, axis) <= ALONG_MAX_DEG
                   or angle_diff(bearing, (axis + 180.0) % 360.0) <= ALONG_MAX_DEG)
        if not aligned:
            return False
        shared = self._twy_names.get(link.start_id, set()) & self._twy_names.get(link.end_id, set())
        return not (shared and length <= CROSSING_MAX_M)

    def _is_dest_pavement(self, link: TaxiLink, ident: str) -> bool:
        if link.kind != "runway" or not ident:
            return False
        return any(_same_runway(item, ident) for item in _edge_runway_idents(link.name))

    def _is_crossing(self, link: TaxiLink) -> bool:
        start = self.network.nodes[link.start_id]
        end = self.network.nodes[link.end_id]
        bearing = bearing_deg(start.lat, start.lon, end.lat, end.lon)
        axis = self._axis_for_link(link)
        # Кусок осевой, у которого ни один конец не на рулёжке, — не переход.
        if link.start_id not in self._taxi_nodes and link.end_id not in self._taxi_nodes:
            return False
        length = self.network.length_m(link)
        if axis is not None:
            aligned = (angle_diff(bearing, axis) <= ALONG_MAX_DEG
                       or angle_diff(bearing, (axis + 180.0) % 360.0) <= ALONG_MAX_DEG)
            if not aligned:
                return length <= CROSSING_LONG_M
        return length <= CROSSING_MAX_M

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
                # Соседний узел того же пересечения второй точкой не становится.
                if any(item.role == "crossing" and _same_runway(item.runway, ident)
                       and item.node_id in (link.start_id, link.end_id) for item in holds):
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
            # ВПП назначения (и её встречный конец) — не пересечение.
            if dest and _same_runway(ident, dest):
                continue
            # 06C/24C на одном ребре — одна точка ожидания, не два конца.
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
            return head_d, latin_to_speech(head_s)
        return f"{head_d} {tail_d}", latin_to_speech(f"{head_s} {tail_s}")

    def _route_clause(self, parts: Sequence[Tuple[str, str]]) -> Tuple[str, str]:
        disp: List[str] = []
        speech: List[str] = []
        seen_twy = False
        for kind, value in self._phrase_order(parts):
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

    def _phrase_order(self, parts: Sequence[Tuple[str, str]]) -> List[Tuple[str, str]]:
        """«по» стоит перед первой рулёжкой, а не после hold short на безымянном ребре.

        Путь «без имени, зона 10L, Браво» иначе звучит «перед ВПП 10 левая ожидать, по Браво».
        """
        ordered = list(parts)
        first = next((index for index, (kind, _value) in enumerate(ordered) if kind == "twy"), None)
        if first is None or first == 0:
            return ordered
        lead = ordered[:first]
        if any(kind != "hold" for kind, _value in lead):
            return ordered
        return [ordered[first], *lead, *ordered[first + 1:]]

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
