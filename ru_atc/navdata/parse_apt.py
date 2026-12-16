"""apt.dat 1200 (и старые 1050–1130): заголовок аэродрома, ВПП, частоты, сеть руления и стоянки.

Ряд 100: восемь общих полей (код и семь параметров), затем по девять полей
на конец. Идентификатор — первое поле конца, широта и долгота — два следующих.
Числа вроде длины концевой полосы безопасности (``43``, ``76``) идентификатором
не считаются: они стоят между концами и тоже похожи на ``01``.
Если в записи есть ряды 1050–1056, ряды 50–56 того же аэродрома игнорируются,
как это делает X-Plane.
Идентификатор: ``1302 icao_id``, если он есть, иначе код в заголовке ряда 1.

Сеть руления (спецификация APT 1130/1200):

* 1201 — узел: широта, долгота, роль (``dest`` / ``init`` / ``both`` / ``junc``), id, имя.
* 1202 — ребро: id начала, id конца, ``twoway`` или ``oneway`` (только от начала к концу),
  ``runway`` либо ``taxiway`` / ``taxiway_A``…``taxiway_F`` (буква — максимальный класс размаха),
  имя рулёжки или пары ВПП.
* 1204 — горячая зона предыдущего ребра 1202: ``arrival``, ``departure`` или ``ils``
  и концы ВПП через запятую. Ряды 1203 и 1205 зону не обрывают.
  1206 — маршруты аэродромной техники, в граф самолёта не входят.
* 1300 — стоянка: курс носа, тип (``gate`` / ``hangar`` / ``misc`` / ``tie-down``),
  типы ВС через ``|``, имя. 1301 следом: класс A–F, вид работ, коды авиакомпаний.
  Ряд 15 — старая стоянка. Любой ряд 1300, даже кривой, её отменяет.
  Сам ряд 15 открытую стоянку 1300 не закрывает: 1301 после него всё ещё её.

Поиск пути, запрет руления вдоль ВПП, точка hold short и выталкивание сюда не входят:
их строит ``taxi_route`` поверх готового ``TaxiNetwork``.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from ..airspace import bearing_deg, haversine_km
from .parse_nav import iter_data_lines

_RUNWAY = re.compile(r"^\d{2}[LRCWST]?$", re.I)
_ICAO = re.compile(r"^[A-Z0-9]{3,7}$")
_AIRLINE = re.compile(r"^[A-Z0-9]{2,4}$")

APT_KIND = {
    1050: "atis", 1051: "unicom", 1052: "delivery", 1053: "ground",
    1054: "tower", 1055: "approach", 1056: "departure",
    50: "atis", 51: "unicom", 52: "delivery", 53: "ground",
    54: "tower", 55: "approach", 56: "departure",
}

_HEADERS = {1, 16, 17}
_NODE_USAGE = {"dest", "init", "both", "junc"}
_ZONE_KINDS = {"arrival", "departure", "ils"}
_WIDTH_ORDER = "ABCDEF"
_OPS = {"none", "general_aviation", "airline", "cargo", "military"}
_EQUIPMENT = {"heavy", "jets", "turboprops", "props", "helos", "fighters", "all"}
_RAMP_TYPES = {
    "gate": "gate",
    "hangar": "hangar",
    "misc": "misc",
    "tie-down": "tie-down",
    "tie_down": "tie-down",
    "tiedown": "tie-down",
}


@dataclass
class AptRunway:
    ident: str
    lat: float
    lon: float
    opposite: str
    opposite_lat: float
    opposite_lon: float
    heading_true: float
    length_m: float


@dataclass
class AptComm:
    code: int
    kind: str
    mhz: float
    name: str


@dataclass
class AptTaxiNode:
    """Узел сети. ``node_id`` — номер из apt.dat, на него ссылаются рёбра."""

    node_id: int
    lat: float
    lon: float
    usage: str
    name: str


@dataclass(frozen=True)
class AptTaxiZone:
    """Горячая зона ребра: прибытие, вылет или критическая зона ILS."""

    kind: str
    runways: Tuple[str, ...]


@dataclass
class AptTaxiEdge:
    """Ребро 1202. ``oneway`` — проезд только от ``start_id`` к ``end_id``."""

    start_id: int
    end_id: int
    oneway: bool
    kind: str
    width: str
    name: str
    zones: List[AptTaxiZone] = field(default_factory=list)


@dataclass
class AptStand:
    """Стоянка 1300. ``heading`` — истинный курс носа. Класс и авиакомпании — из 1301.

    ``width`` пустой, если ряда 1301 не было. ``equipment`` пустой — ограничение
    по типу ВС не задано (старый ряд 15 или строка без списка).
    """

    lat: float
    lon: float
    heading: float
    ramp_type: str
    equipment: Tuple[str, ...]
    name: str
    width: str = ""
    operations: str = ""
    airlines: Tuple[str, ...] = ()


@dataclass
class AptAirport:
    icao: str
    name: str
    elev_ft: float
    lat: Optional[float]
    lon: Optional[float]
    runways: List[AptRunway] = field(default_factory=list)
    comms: List[AptComm] = field(default_factory=list)
    transition_alt_ft: Optional[int] = None
    source: str = ""
    taxi_nodes: List[AptTaxiNode] = field(default_factory=list)
    taxi_edges: List[AptTaxiEdge] = field(default_factory=list)
    stands: List[AptStand] = field(default_factory=list)


@dataclass(frozen=True)
class TaxiLink:
    """Один проезд по ребру. У двустороннего ребра два таких объекта."""

    start_id: int
    end_id: int
    edge: AptTaxiEdge

    @property
    def oneway(self) -> bool:
        return self.edge.oneway

    @property
    def kind(self) -> str:
        return self.edge.kind

    @property
    def width(self) -> str:
        return self.edge.width

    @property
    def name(self) -> str:
        return self.edge.name

    @property
    def zones(self) -> List[AptTaxiZone]:
        return self.edge.zones


def width_fits(limit: str, aircraft: str) -> bool:
    """Класс ``aircraft`` не шире предела ``limit`` (A уже, F шире).

    Пустой предел — старое ребро ``taxiway`` без буквы или стоянка без 1301 —
    никого не отсекает. Неизвестная буква тоже не отсекает.
    """
    cap = (limit or "").strip().upper()
    need = (aircraft or "").strip().upper()
    if not cap or not need:
        return True
    if cap not in _WIDTH_ORDER or need not in _WIDTH_ORDER:
        return True
    return _WIDTH_ORDER.index(need) <= _WIDTH_ORDER.index(cap)


def equipment_fits(equipment: Iterable[str], kind: str) -> bool:
    """Пустой список и ``all`` — стоянка принимает этот тип ВС."""
    allowed = {item.strip().lower() for item in equipment if item and item.strip()}
    if not allowed or "all" in allowed:
        return True
    return (kind or "").strip().lower() in allowed


def zones_match(zones: Iterable[AptTaxiZone], runway: str,
                kinds: Iterable[str] = ("arrival", "departure", "ils")) -> bool:
    """Ребро в горячей зоне этого конца ВПП."""
    want = (runway or "").strip().upper()
    if not want:
        return False
    allowed = {item.strip().lower() for item in kinds}
    for zone in zones:
        if zone.kind in allowed and want in zone.runways:
            return True
    return False


class TaxiNetwork:
    """Граф руления одного аэродрома.

    ``outgoing`` отдаёт все направления, в том числе рёбра ``runway`` и горячие зоны.
    Запрет ехать вдоль ВПП, выбор точки hold short и сам поиск пути — в ``taxi_route``.
    Стоянка к узлу ребром не привязана: в apt.dat ряд 1300 тоже не соединён с сетью.
    """

    def __init__(self, icao: str, nodes: Iterable[AptTaxiNode],
                 edges: Iterable[AptTaxiEdge], stands: Iterable[AptStand]):
        self.icao = (icao or "").upper()
        self.nodes: Dict[int, AptTaxiNode] = {}
        for node in nodes:
            self.nodes.setdefault(node.node_id, node)
        self.edges: List[AptTaxiEdge] = list(edges)
        self.stands: List[AptStand] = list(stands)
        self._out: Dict[int, List[TaxiLink]] = {}
        for edge in self.edges:
            if edge.start_id not in self.nodes or edge.end_id not in self.nodes:
                continue
            if edge.start_id == edge.end_id:
                continue
            self._out.setdefault(edge.start_id, []).append(
                TaxiLink(edge.start_id, edge.end_id, edge))
            if not edge.oneway:
                self._out.setdefault(edge.end_id, []).append(
                    TaxiLink(edge.end_id, edge.start_id, edge))

    @classmethod
    def from_airport(cls, airport: AptAirport) -> "TaxiNetwork":
        return cls(airport.icao, airport.taxi_nodes, airport.taxi_edges, airport.stands)

    def outgoing(self, node_id: int) -> List[TaxiLink]:
        """Куда можно уехать с узла. Ребро с битой ссылкой и петля сюда не попадают."""
        return list(self._out.get(node_id, ()))

    def length_m(self, link: TaxiLink) -> float:
        start = self.nodes[link.start_id]
        end = self.nodes[link.end_id]
        return haversine_km(start.lat, start.lon, end.lat, end.lon) * 1000.0

    def active_edges(self, runway: str,
                     kinds: Iterable[str] = ("arrival", "departure", "ils")) -> List[AptTaxiEdge]:
        """Рёбра, помеченные горячей зоной этого конца ВПП."""
        return [edge for edge in self.edges if zones_match(edge.zones, runway, kinds)]

    def nodes_named(self, name: str) -> List[AptTaxiNode]:
        want = name.strip()
        return [node for node in self.nodes.values() if node.name == want]

    def stand_named(self, name: str) -> Optional[AptStand]:
        want = name.strip()
        for stand in self.stands:
            if stand.name == want:
                return stand
        return None

    def stands_matching(self, width: str = "", equipment: str = "",
                        airline: str = "") -> List[AptStand]:
        """Стоянки, куда проходит класс, тип ВС и авиакомпания.

        Пустой список авиакомпаний у стоянки — она не закреплена за перевозчиком.
        """
        code = airline.strip().upper()
        found: List[AptStand] = []
        for stand in self.stands:
            if not width_fits(stand.width, width):
                continue
            if equipment and not equipment_fits(stand.equipment, equipment):
                continue
            if code and stand.airlines and code not in stand.airlines:
                continue
            found.append(stand)
        return found


def comm_mhz(code: int, raw: str) -> Optional[float]:
    try:
        value = int(float(raw))
    except ValueError:
        return None
    if 1050 <= code <= 1056:
        if not 100000 <= value <= 999999:
            return None
        return value / 1000.0
    if 50 <= code <= 56:
        if not 10000 <= value <= 99999:
            return None
        return value / 100.0
    return None


def _heading(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    # Курс конца — куда взлетают с этого порога: от него к противоположному.
    # Обратное направление было бы курсом встречного конца (06L читался бы как 255).
    return bearing_deg(lat1, lon1, lat2, lon2)


def _length_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return haversine_km(lat1, lon1, lat2, lon2) * 1000.0


def _coord(lat_token: str, lon_token: str) -> Optional[Tuple[float, float]]:
    try:
        lat = float(lat_token)
        lon = float(lon_token)
    except ValueError:
        return None
    if not math.isfinite(lat) or not math.isfinite(lon):
        return None
    if not -90.0 <= lat <= 90.0 or not -180.0 <= lon <= 180.0:
        return None
    return lat, lon


def _true_heading(token: str) -> Optional[float]:
    try:
        value = float(token)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return value % 360.0


def _node_id(token: str) -> Optional[int]:
    if not token.isdigit():
        return None
    return int(token)


# Код ряда и семь общих полей уже отрезаны. Дальше два конца по девять полей:
# идентификатор, широта, долгота, смещение порога, КПБ, маркировка, огни захода,
# огни зоны приземления, огни REIL.
_RUNWAY_END_FIELDS = 9


def _runway_end_at(tokens: List[str], index: int):
    if index + 2 >= len(tokens):
        return None
    ident = tokens[index].upper()
    if not _RUNWAY.match(ident):
        return None
    try:
        lat = float(tokens[index + 1])
        lon = float(tokens[index + 2])
    except ValueError:
        return None
    if not math.isfinite(lat) or not math.isfinite(lon):
        return None
    if not -90.0 <= lat <= 90.0 or not -180.0 <= lon <= 180.0:
        return None
    return ident, lat, lon


def _runway_ends(tokens: List[str]) -> Optional[tuple]:
    """Два конца ряда 100. Сначала фиксированные места 0 и 9.

    Поиск «любой токен похож на ``06L``» принимает длину КПБ (``43``, ``76``)
    за встречный конец: у UUWW полоса 01/19 превращалась в 01/43.
    Старый короткий ряд, где на месте 9 идентификатора нет, разбирается поиском.
    """
    if len(tokens) >= _RUNWAY_END_FIELDS * 2:
        first = _runway_end_at(tokens, 0)
        second = _runway_end_at(tokens, _RUNWAY_END_FIELDS)
        if first and second:
            return first, second
    indexes = [i for i, token in enumerate(tokens) if _RUNWAY.match(token)]
    if len(indexes) < 2:
        return None
    first, second = _runway_end_at(tokens, indexes[0]), _runway_end_at(tokens, indexes[1])
    if not first or not second:
        return None
    return first, second


def _runway_list(text: str) -> Tuple[str, ...]:
    found: List[str] = []
    seen = set()
    for part in text.split(","):
        ident = part.strip().upper()
        if not ident or ident in seen or not _RUNWAY.match(ident):
            continue
        seen.add(ident)
        found.append(ident)
    return tuple(found)


def _edge_kind(token: str) -> Optional[Tuple[str, str]]:
    text = token.strip().lower()
    if text == "runway":
        return "runway", ""
    if text == "taxiway":
        return "taxiway", ""
    prefix = "taxiway_"
    if text.startswith(prefix) and len(text) == len(prefix) + 1 and text[-1] in "abcdef":
        return "taxiway", text[-1].upper()
    return None


def _equipment_and_name(tokens: Sequence[str]) -> Tuple[Tuple[str, ...], str]:
    if not tokens:
        return (), ""
    pieces = [item.strip().lower() for item in tokens[0].split("|") if item.strip()]
    if pieces and all(item in _EQUIPMENT for item in pieces):
        return tuple(pieces), " ".join(tokens[1:]).strip()
    return (), " ".join(tokens).strip()


def _parse_node(parts: List[str]) -> Optional[AptTaxiNode]:
    if len(parts) < 5:
        return None
    coord = _coord(parts[1], parts[2])
    if coord is None:
        return None
    usage = parts[3].lower()
    if usage not in _NODE_USAGE:
        return None
    node_id = _node_id(parts[4])
    if node_id is None:
        return None
    return AptTaxiNode(node_id, coord[0], coord[1], usage, " ".join(parts[5:]).strip())


def _parse_edge(parts: List[str]) -> Optional[AptTaxiEdge]:
    if len(parts) < 5:
        return None
    start = _node_id(parts[1])
    end = _node_id(parts[2])
    if start is None or end is None:
        return None
    direction = parts[3].lower()
    if direction not in ("twoway", "oneway"):
        return None
    kind_width = _edge_kind(parts[4])
    if kind_width is None:
        return None
    kind, width = kind_width
    return AptTaxiEdge(start, end, direction == "oneway", kind, width, " ".join(parts[5:]).strip())


def _attach_zone(edge: Optional[AptTaxiEdge], parts: List[str]) -> None:
    if edge is None or len(parts) < 3:
        return
    kind = parts[1].lower()
    if kind not in _ZONE_KINDS:
        return
    runways = _runway_list(" ".join(parts[2:]))
    if not runways:
        return
    edge.zones.append(AptTaxiZone(kind, runways))


def _parse_stand(parts: List[str]) -> Optional[AptStand]:
    if len(parts) < 5:
        return None
    coord = _coord(parts[1], parts[2])
    heading = _true_heading(parts[3])
    if coord is None or heading is None:
        return None
    ramp_type = _RAMP_TYPES.get(parts[4].lower())
    if ramp_type is None:
        return None
    equipment, name = _equipment_and_name(parts[5:])
    return AptStand(coord[0], coord[1], heading, ramp_type, equipment, name)


def _parse_legacy_stand(parts: List[str]) -> Optional[AptStand]:
    if len(parts) < 4:
        return None
    coord = _coord(parts[1], parts[2])
    heading = _true_heading(parts[3])
    if coord is None or heading is None:
        return None
    return AptStand(coord[0], coord[1], heading, "misc", (), " ".join(parts[4:]).strip())


def _apply_stand_meta(stand: Optional[AptStand], parts: List[str]) -> None:
    if stand is None or len(parts) < 2:
        return
    tokens = parts[1:]
    index = 0
    if len(tokens[0]) == 1 and tokens[0].upper() in _WIDTH_ORDER:
        stand.width = tokens[0].upper()
        index = 1
    if index < len(tokens) and tokens[index].lower() in _OPS:
        stand.operations = tokens[index].lower()
        index += 1
    airlines = list(stand.airlines)
    seen = set(airlines)
    for token in tokens[index:]:
        code = token.strip().upper()
        if not _AIRLINE.match(code) or code in seen:
            continue
        seen.add(code)
        airlines.append(code)
    stand.airlines = tuple(airlines)


def _append_node(current: dict, parts: List[str]) -> None:
    node = _parse_node(parts)
    if node is None or node.node_id in current["node_ids"]:
        return
    current["node_ids"].add(node.node_id)
    current["taxi_nodes"].append(node)


def _append_edge(current: dict, parts: List[str]) -> None:
    edge = _parse_edge(parts)
    # Кривой 1202 не должен оставить открытым предыдущее ребро: следующий 1204
    # прилип бы не к тому сегменту.
    current["edge"] = edge
    if edge is not None:
        current["taxi_edges"].append(edge)


def _flush(current: Optional[dict]) -> Optional[AptAirport]:
    if not current:
        return None
    icao = (current.get("icao_id") or current.get("header_id") or "").upper()
    if not _ICAO.match(icao):
        return None
    comms: List[AptComm] = current["comms"]
    if any(item.code >= 1050 for item in comms):
        comms = [item for item in comms if item.code >= 1050]
    lat, lon = current.get("view_lat"), current.get("view_lon")
    if lat is None and current["thresholds"]:
        lats = [p[0] for p in current["thresholds"]]
        lons = [p[1] for p in current["thresholds"]]
        lat, lon = sum(lats) / len(lats), sum(lons) / len(lons)
    # Любая строка 1300 — уже новый формат. Кривой 1300 не возвращает ряд 15.
    if current.get("has_1300"):
        stands = list(current["stands"])
    else:
        stands = list(current["legacy_stands"])
    return AptAirport(
        icao=icao, name=current.get("name") or icao, elev_ft=float(current.get("elev") or 0),
        lat=lat, lon=lon, runways=list(current["runways"]), comms=comms,
        transition_alt_ft=current.get("transition_alt"), source=current.get("source") or "",
        taxi_nodes=list(current["taxi_nodes"]), taxi_edges=list(current["taxi_edges"]),
        stands=stands,
    )


def _new_airport(parts: List[str], source: str) -> dict:
    header_id = parts[4].upper() if len(parts) > 4 else ""
    try:
        elev = float(parts[1])
    except (ValueError, IndexError):
        elev = 0.0
    return {
        "header_id": header_id, "elev": elev, "name": " ".join(parts[5:]) or header_id,
        "comms": [], "runways": [], "thresholds": [], "source": source,
        "taxi_nodes": [], "taxi_edges": [], "stands": [], "legacy_stands": [],
        "node_ids": set(), "edge": None, "stand": None, "has_1300": False,
    }


def parse_apt_lines(lines: Iterable[str], source: str = "") -> Iterator[AptAirport]:
    current: Optional[dict] = None
    for line in lines:
        parts = line.split()
        if not parts or not parts[0].isdigit():
            continue
        code = int(parts[0])
        if code in _HEADERS:
            done = _flush(current)
            if done:
                yield done
            current = _new_airport(parts, source)
            continue
        if current is None:
            continue
        # 1200 — только заголовок блока «дальше сеть». 1204 относится к открытому ребру.
        # 1203/1205 — контрольные точки того же ребра, их координаты маршруту не нужны.
        if code == 1200:
            continue
        if code == 1204:
            _attach_zone(current.get("edge"), parts)
            continue
        if code in (1203, 1205):
            continue
        if code == 1201:
            current["edge"] = None
            current["stand"] = None
            _append_node(current, parts)
            continue
        if code == 1202:
            current["stand"] = None
            _append_edge(current, parts)
            continue
        if code == 1206:
            current["edge"] = None
            current["stand"] = None
            continue
        if code == 1300:
            current["edge"] = None
            current["has_1300"] = True
            stand = _parse_stand(parts)
            current["stand"] = stand
            if stand is not None:
                current["stands"].append(stand)
            continue
        if code == 15:
            current["edge"] = None
            # Ряд 15 — другой список. Не закрывать 1300: 1301 следом всё ещё её.
            legacy = _parse_legacy_stand(parts)
            if legacy is not None:
                current["legacy_stands"].append(legacy)
            continue
        if code == 1301:
            current["edge"] = None
            _apply_stand_meta(current.get("stand"), parts)
            continue
        current["edge"] = None
        current["stand"] = None
        if code == 100 and len(parts) >= 18:
            ends = _runway_ends(parts[8:])
            if not ends:
                continue
            (id1, lat1, lon1), (id2, lat2, lon2) = ends
            length = _length_m(lat1, lon1, lat2, lon2)
            current["runways"].append(AptRunway(
                id1, lat1, lon1, id2, lat2, lon2, _heading(lat1, lon1, lat2, lon2), length))
            current["runways"].append(AptRunway(
                id2, lat2, lon2, id1, lat1, lon1, _heading(lat2, lon2, lat1, lon1), length))
            current["thresholds"].extend([(lat1, lon1), (lat2, lon2)])
        elif code == 14 and len(parts) >= 3:
            try:
                current["view_lat"] = float(parts[1])
                current["view_lon"] = float(parts[2])
            except ValueError:
                pass
        elif code == 1302 and len(parts) >= 3:
            key = parts[1].lower()
            value = " ".join(parts[2:])
            if key in ("icao_id", "icao"):
                current["icao_id"] = value.strip().upper()
            elif key.startswith("transition_alt"):
                try:
                    feet = int(float(value.split()[0]))
                except ValueError:
                    feet = 0
                if 1000 <= feet <= 18000:
                    current["transition_alt"] = feet
        elif code in APT_KIND and len(parts) >= 2:
            mhz = comm_mhz(code, parts[1])
            if mhz is None or not 108.0 <= mhz <= 137.0:
                continue
            current["comms"].append(AptComm(code, APT_KIND[code], mhz, " ".join(parts[2:])))
    done = _flush(current)
    if done:
        yield done


def parse_apt_text(text: str, source: str = "") -> List[AptAirport]:
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped in ("I", "A", "99"):
            continue
        lines.append(stripped)
    return list(parse_apt_lines(lines, source))


def parse_apt_file(path, source: str = "") -> Iterator[AptAirport]:
    with open(path, encoding="utf-8", errors="replace") as handle:
        yield from parse_apt_lines(iter_data_lines(handle), source or str(path))
