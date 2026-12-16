"""Траектория AI из участков CIFP.

Правильно строятся IF, TF, CF, DF, CA, VA, VI и RF. Остальные пути
упрощены и помечены: прямая, короткая дуга или одна точка вместо
ожидания и процедурного разворота. Ограничение высоты и скорости
переносится на точку. Курсы с буквой ``T`` — истинные, остальные
магнитные: к ним прибавляется склонение, по умолчанию ноль.

Финал захода — луч 3° от высоты пролёта порога и точка выравнивания.
Набор CA/VA кончается на высоте по градиенту набора, а не через
фиксированные мили. Схема кэша навигации от этого не меняется:
геометрия читается из файла CIFP, а не из сводной таблицы процедур.
"""
from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

from ..airspace import angle_diff, bearing_deg, destination, haversine_km
from ..traffic.kinematics import (
    FLARE_AGL_FT,
    GLIDESLOPE_DEG,
    INITIAL_CLIMB_FT,
    SpeedSegment,
    approach_altitude_ft,
    climb_fpm_available,
    scheduled_speed,
    tas_from_ias,
)
from ..traffic.route import RoutePoint, meters
from .parse_apt import _runway_ends
from .parse_cifp import CifpRunway, ProcedureLeg, parse_cifp_records
from .parse_nav import parse_fix_file, parse_nav_file

log = logging.getLogger(__name__)

NM_KM = 1.852
FT_PER_NM = 6076.12
# Между минимумом TERPS (200 фут/м.миля) и обычным набором реактивного.
CLIMB_FT_PER_NM = 500.0
DESCENT_FT_PER_NM = 300.0
# Стандартный пролёт порога, если в записи RWY его нет.
DEFAULT_TCH_FT = 50.0
# Точка за порогом, как у геометрического круга: луч не тянет борт в бетон.
POST_THRESHOLD_M = 1500.0
MIN_FINAL_M = 8000.0
_FINAL_STEP_M = 2000.0

# IF/TF/CF/DF/CA/VA/VI/RF — по геометрии участка. Остальное упрощено.
PROPER = frozenset({"IF", "TF", "CF", "DF", "CA", "VA", "VI", "RF"})
_SIMPLIFIED = {
    "FA": "FA упрощён: курс от точки до высоты",
    "FC": "FC упрощён: курс от точки на заданную дальность",
    "FD": "FD упрощён: курс от точки до удаления DME",
    "FM": "FM упрощён: курс до ручного конца, 10 м. миль",
    "CD": "CD упрощён: курс до удаления DME",
    "CI": "CI упрощён: курс до перехвата следующего участка",
    "CR": "CR упрощён: курс до радиала",
    "AF": "AF упрощён: дуга DME по rho, без входного радиала",
    "VD": "VD упрощён: курс до удаления DME",
    "VM": "VM упрощён: курс до ручного конца, 10 м. миль",
    "VR": "VR упрощён: курс до радиала",
    "PI": "PI упрощён: процедурный разворот сведён к выходу и возврату",
    "HA": "HA упрощён: ожидание сведено к точке",
    "HF": "HF упрощён: ожидание сведено к точке",
    "HM": "HM упрощён: ожидание сведено к точке",
}

# Часть схемы задаёт поле перехода (RWxx, ALL, имя), не цифра типа.
# В CIFP X-Plane 12 тип 5 бывает и переходом ВПП, и общей частью.
_APPROACH_RANK = {
    "I": 0, "J": 1, "H": 2, "R": 3, "P": 4, "L": 5, "X": 6, "B": 7,
    "U": 8, "D": 9, "S": 10, "V": 11, "T": 12, "Q": 13, "N": 14, "F": 15, "G": 16,
}
_RUNWAY = re.compile(r"^(?:RW)?0?(\d{1,2})([LRC])?$", re.I)
_IDENT_RUNWAY = re.compile(r"(\d{2}[LRC]?)")


def norm_runway(value: str) -> str:
    """``RW24C``, ``24C`` и ``6`` становятся ``24C`` / ``06``."""
    match = _RUNWAY.match((value or "").strip().upper())
    if not match:
        return ""
    side = (match.group(2) or "").upper()
    return f"{int(match.group(1)):02d}{side}"


def opposite_runway(ident: str) -> str:
    """Встречный конец: 24C и 06C, 01 и 19, левая меняется с правой."""
    name = norm_runway(ident)
    if not name:
        return ""
    number = int(name[:2])
    side = name[2:]
    other = (number + 18) % 36
    if other == 0:
        other = 36
    swap = {"L": "R", "R": "L", "C": "C"}
    return f"{other:02d}{swap.get(side, side)}"


def runway_in_ident(ident: str) -> str:
    """``I24C`` и ``R10LY`` содержат конец ВПП. Имя без цифр — пусто."""
    match = _IDENT_RUNWAY.search((ident or "").upper())
    if not match:
        return ""
    return norm_runway(match.group(1))


@dataclass(frozen=True)
class RunwayEnd:
    airport: str
    ident: str
    lat: float
    lon: float
    heading_deg: float
    elevation_ft: float
    tch_ft: float = DEFAULT_TCH_FT


@dataclass
class FixBook:
    """Идентификатор точки → координаты. Регион уточняет, если он задан."""

    _by_region: dict[tuple[str, str], tuple[float, float]] = field(default_factory=dict)
    _any: dict[str, tuple[float, float]] = field(default_factory=dict)

    def add(self, ident: str, lat: float, lon: float, region: str = "", *, replace: bool = False) -> None:
        name = (ident or "").strip().upper()
        if not name:
            return
        area = (region or "").strip().upper()
        if area:
            key = (name, area)
            if replace or key not in self._by_region:
                self._by_region[key] = (lat, lon)
        if replace or name not in self._any:
            self._any[name] = (lat, lon)

    def resolve(self, ident: str, region: str = "") -> Optional[tuple[float, float]]:
        name = (ident or "").strip().upper()
        if not name:
            return None
        area = (region or "").strip().upper()
        if area and (name, area) in self._by_region:
            return self._by_region[(name, area)]
        return self._any.get(name)


@dataclass(frozen=True)
class TrackPoint:
    """Точка построенного пути. В пилота уходит ``route()``."""

    lat: float
    lon: float
    name: str = ""
    alt_ft: Optional[float] = None
    alt_min_ft: Optional[float] = None
    alt_max_ft: Optional[float] = None
    ias_max_kt: Optional[float] = None
    ias_min_kt: Optional[float] = None
    path_term: str = ""
    simplified: bool = False
    role: str = ""
    segment: str = ""
    fly_over: bool = False

    def route(self) -> RoutePoint:
        cap = self.ias_max_kt if self.ias_max_kt and 40.0 <= self.ias_max_kt <= 400.0 else None
        floor = self.ias_min_kt if self.ias_min_kt and 40.0 <= self.ias_min_kt <= 400.0 else None
        alt = self.alt_ft
        if alt is not None and not -2000.0 <= alt <= 200000.0:
            alt = None
        return RoutePoint(self.lat, self.lon, self.name, alt, cap, floor, self.fly_over)


@dataclass(frozen=True)
class BuiltPath:
    airport: str
    kind: str
    ident: str
    runway: str
    points: tuple[TrackPoint, ...]
    missed: tuple[TrackPoint, ...] = ()
    notes: tuple[str, ...] = ()
    tch_ft: float = DEFAULT_TCH_FT


@dataclass(frozen=True)
class FlightTrajectory:
    """Списки точек фаз. Пустой список — фаза остаётся как была у плана."""

    climb: tuple[RoutePoint, ...] = ()
    cruise: tuple[RoutePoint, ...] = ()
    descent: tuple[RoutePoint, ...] = ()
    approach: tuple[RoutePoint, ...] = ()
    missed: tuple[RoutePoint, ...] = ()
    sid_name: str = ""
    star_name: str = ""
    approach_name: str = ""
    notes: tuple[str, ...] = ()
    sid: Optional[BuiltPath] = None
    star: Optional[BuiltPath] = None
    approach_path: Optional[BuiltPath] = None
    tch_ft: float = DEFAULT_TCH_FT


def altitude_aim(leg: ProcedureLeg) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Цель, нижняя и верхняя границы.

    ``+`` — не ниже первой, ``-`` — не выше, пусто и ``@`` — пересечь первую.
    ``B`` — между двумя высотами. ``C`` — не ниже второй. ``G``/``I``/``X`` —
    пересечь первую, высота глиссады или угла лежит во второй. ``H``/``J`` —
    не ниже первой. ``V`` — не ниже первой и на высоте угла из второй.
    ``Y`` — не выше первой и на высоте угла из второй.
    """
    first, second = leg.alt1_ft, leg.alt2_ft
    code = (leg.alt_desc or "").upper()
    if code == "@":
        code = ""
    if code == "+" and first is not None:
        return first, first, None
    if code == "-" and first is not None:
        return first, None, first
    if code == "B" and first is not None and second is not None:
        low, high = sorted((first, second))
        return (low + high) / 2.0, low, high
    if code == "C" and second is not None:
        return second, second, None
    if code == "H" and first is not None:
        return first, first, None
    if code == "J" and first is not None:
        return first, first, None
    if code == "V":
        if first is not None and second is not None:
            aim = second if second >= first else first
            return aim, first, None
        if first is not None:
            return first, first, None
        if second is not None:
            return second, None, None
        return None, None, None
    if code == "Y":
        if first is not None and second is not None:
            return min(first, second), None, first
        if first is not None:
            return first, None, first
        if second is not None:
            return second, None, None
        return None, None, None
    # G, I, X и пустой код: пересечь первую. Вторая — высота глиссады или угла.
    if code in ("G", "I", "X", "H", "J", "") or code not in ("+", "-", "B", "C", "V", "Y"):
        if first is not None:
            if code in ("H", "J"):
                return first, first, None
            return first, None, None
        if second is not None and code in ("G", "I", "H", "J", "X", "V"):
            floor = second if code in ("H", "J") else None
            return second, floor, None
    if first is not None:
        return first, None, None
    return None, None, None


def speed_limits(leg: ProcedureLeg) -> tuple[Optional[float], Optional[float]]:
    """Пара (не быстрее, не медленнее).

    Плюс — не медленнее, минус — не быстрее. Пустой код и ``@`` — ровно эта
    скорость: и пол, и потолок.
    """
    if leg.speed_kt is None:
        return None, None
    desc = (leg.speed_desc or "").upper()
    if desc == "+":
        return None, leg.speed_kt
    if desc == "-":
        return leg.speed_kt, None
    return leg.speed_kt, leg.speed_kt


def true_course(leg: ProcedureLeg, mag_var_deg: float, fallback: Optional[float] = None) -> Optional[float]:
    """Истинный курс участка. Магнитный сдвигается на склонение (восток — плюс)."""
    if leg.course_deg is None:
        return fallback
    if leg.course_true:
        return leg.course_deg % 360.0
    return (leg.course_deg + mag_var_deg) % 360.0


def _segment_role(transition: str) -> str:
    """Часть схемы по полю перехода, не по цифре типа.

    В CIFP X-Plane 12 и SID, и STAR часто имеют тип 5. Тип 5 при переходе
    ``RWxx`` — это переход ВПП, при ``ALL`` — общая часть на все концы.
    Одна запись попадает только в одну корзину, иначе путь рисуется дважды.
    Именованный переход (не ВПП и не ALL) — переход в район полёта.
    """
    raw = (transition or "").strip().upper()
    if _names_runway(raw):
        return "runway"
    if raw in ("", "ALL"):
        return "common"
    return "enroute"


def _transition_body(transition: str) -> str:
    raw = (transition or "").strip().upper()
    return raw[2:] if raw.startswith("RW") else raw


def _names_runway(transition: str) -> bool:
    """Переход называет конец ВПП, а не ALL и не имя точки."""
    raw = (transition or "").strip().upper()
    if raw in ("", "ALL"):
        return False
    body = _transition_body(raw)
    if body.endswith("B") and body[:-1].isdigit():
        return True
    return bool(norm_runway(raw))


def _transition_rank(transition: str, runway: str) -> Optional[int]:
    """0 — этот конец, 1 — ``RW24B`` или номер без буквы, 2 — ALL.

    ``RW24B`` — оба параллельных конца 24L и 24R, без центрального.
    ``RW24`` без буквы подходит и 24, и 24L/C/R. Чужой конец не подходит.
    """
    runway = norm_runway(runway)
    raw = (transition or "").strip().upper()
    if not runway:
        return None
    if raw in ("", "ALL"):
        return 2
    body = _transition_body(raw)
    if body.endswith("B") and body[:-1].isdigit():
        number = f"{int(body[:-1]):02d}"
        if runway[:2] == number and len(runway) > 2 and runway[2] in ("L", "R"):
            return 1
        return None
    got = norm_runway(raw)
    if not got:
        return None
    if got == runway:
        return 0
    if len(got) == 2 and runway.startswith(got):
        return 1
    return None


def approach_serves(ident: str, runway: str) -> bool:
    """Имя захода без цифр подходит любой ВПП. ``I24B`` — 24L и 24R, ``I24`` — все 24."""
    runway = norm_runway(runway)
    match = re.search(r"(\d{2})([LRCB])?", (ident or "").upper())
    if not match or not runway:
        return True
    number, side = match.group(1), match.group(2) or ""
    if not runway.startswith(number):
        return False
    if side == "":
        return True
    if side == "B":
        return len(runway) > 2 and runway[2] in ("L", "R")
    return runway.endswith(side)


def _groups(legs: Sequence[ProcedureLeg], kind: str) -> dict[str, list[tuple[str, str, list[ProcedureLeg]]]]:
    buckets: dict[tuple[str, str, str], list[ProcedureLeg]] = {}
    for leg in legs:
        if leg.kind != kind:
            continue
        key = (leg.ident, leg.route_type, leg.transition)
        buckets.setdefault(key, []).append(leg)
    by_ident: dict[str, list[tuple[str, str, list[ProcedureLeg]]]] = {}
    for (ident, route_type, transition), rows in buckets.items():
        rows.sort(key=lambda item: (item.seq, item.fix))
        by_ident.setdefault(ident, []).append((route_type, transition, rows))
    return by_ident


def _last_fixed(rows: Sequence[ProcedureLeg], fixes: FixBook) -> Optional[tuple[float, float]]:
    for leg in reversed(rows):
        found = fixes.resolve(leg.fix, leg.fix_region) if leg.fix else None
        if found:
            return found
        found = fixes.resolve(leg.center_fix, leg.center_region) if leg.center_fix else None
        if found:
            return found
    return None


def _first_fixed(rows: Sequence[ProcedureLeg], fixes: FixBook) -> Optional[tuple[float, float]]:
    for leg in rows:
        found = fixes.resolve(leg.fix, leg.fix_region) if leg.fix else None
        if found:
            return found
    return None


def _pick_by_bearing(
    parts: Sequence[tuple[str, str, list[ProcedureLeg]]],
    fixes: FixBook,
    origin: Optional[tuple[float, float]],
    direction: Optional[float],
    *,
    at_start: bool,
) -> Optional[tuple[str, str, list[ProcedureLeg]]]:
    if not parts:
        return None
    ordered = sorted(parts, key=lambda item: (item[1], item[0]))
    if direction is None or origin is None:
        return ordered[0]
    best = ordered[0]
    best_error = 999.0
    for part in ordered:
        point = _first_fixed(part[2], fixes) if at_start else _last_fixed(part[2], fixes)
        if point is None:
            error = 180.0
        else:
            error = angle_diff(bearing_deg(origin[0], origin[1], point[0], point[1]), direction)
        if error < best_error - 0.05:
            best = part
            best_error = error
    return best


def _split_parts(parts: Sequence[tuple[str, str, list[ProcedureLeg]]]) -> dict[str, list]:
    """Каждая запись — в одной корзине. Поле перехода важнее цифры типа."""
    buckets: dict[str, list] = {"runway": [], "common": [], "enroute": []}
    for route_type, transition, rows in parts:
        buckets[_segment_role(transition)].append((route_type, transition, rows))
    return buckets


def select_sid(
    legs: Sequence[ProcedureLeg],
    runway: str,
    fixes: FixBook,
    direction_deg: Optional[float] = None,
    origin: Optional[tuple[float, float]] = None,
) -> Optional[tuple[str, list[tuple[str, list[ProcedureLeg]]]]]:
    """SID этой ВПП: переход ВПП, общая часть, переход в район полёта.

    Тип 5 с ``RWxx`` — переход ВПП, как в CIFP X-Plane 12. ``ALL`` — общая
    часть и не повторяет переход ВПП. Нет перехода в район — схему выбирает
    пеленг с аэродрома на последнюю точку, а не алфавит.
    """
    runway = norm_runway(runway)
    best = None
    best_key = None
    for ident, parts in _groups(legs, "sid").items():
        buckets = _split_parts(parts)
        runway_parts = []
        for route_type, transition, rows in buckets["runway"]:
            rank = _transition_rank(transition, runway)
            if rank is None:
                continue
            runway_parts.append((rank, route_type, transition, rows))
        common = list(buckets["common"])
        enroutes = list(buckets["enroute"])
        common_part = _pick_by_bearing(common, fixes, origin, None, at_start=False)
        enroute = _pick_by_bearing(enroutes, fixes, origin, direction_deg, at_start=False)
        if not runway_parts:
            # Нет своего конца: общая часть (ALL) одна на все ВПП, без второго прохода.
            if common_part is None:
                continue
            chosen_runway = (2, common_part[0], common_part[1], common_part[2])
            common_part = None
        else:
            runway_parts.sort(key=lambda item: (item[0], item[1], item[2]))
            chosen_runway = runway_parts[0]
        error = 0.0
        if direction_deg is not None and origin is not None:
            if enroute is not None:
                point = _scoring_point(enroute[2], fixes, origin)
            else:
                point = _scoring_point(chosen_runway[3], fixes, origin)
                if common_part is not None:
                    later = _scoring_point(common_part[2], fixes, origin)
                    if _far_from(origin, later):
                        point = later
            error = _direction_error(origin, direction_deg, point)
        rnav = 0 if chosen_runway[1] in "456" else 1
        # Точный конец важнее RW24B и ALL, при прочих равных.
        key = (error, chosen_runway[0], rnav, ident)
        if best_key is None or key < best_key:
            best_key = key
            ordered = [("runway", chosen_runway[3])]
            if common_part is not None:
                ordered.append(("common", common_part[2]))
            if enroute is not None:
                ordered.append(("enroute", enroute[2]))
            best = (ident, ordered)
    return best


def select_star(
    legs: Sequence[ProcedureLeg],
    runway: str,
    fixes: FixBook,
    inbound_deg: Optional[float] = None,
    origin: Optional[tuple[float, float]] = None,
) -> Optional[tuple[str, list[tuple[str, list[ProcedureLeg]]]]]:
    """STAR: переход со стороны рейса, общая часть, переход к ВПП.

    Тип 5 с ``RWxx`` или ``RWxxB`` — переход ВПП. ``ALL`` — общая часть
    на каждый конец и в путь попадает один раз. Нет перехода в район —
    схему выбирает пеленг на первую точку входа, не на пороге.
    """
    runway = norm_runway(runway)
    best = None
    best_key = None
    for ident, parts in _groups(legs, "star").items():
        buckets = _split_parts(parts)
        runway_parts = []
        for route_type, transition, rows in buckets["runway"]:
            rank = _transition_rank(transition, runway)
            if rank is None:
                continue
            runway_parts.append((rank, route_type, rows))
        enroutes = list(buckets["enroute"])
        common = list(buckets["common"])
        enroute = _pick_by_bearing(enroutes, fixes, origin, inbound_deg, at_start=True)
        common_part = _pick_by_bearing(common, fixes, origin, None, at_start=True)
        if not runway_parts:
            if common_part is None:
                continue
            runway_rows = common_part[2]
            runway_type = common_part[0]
            common_part = None
            runway_rank = 2
        else:
            runway_parts.sort(key=lambda item: item[0])
            runway_rank = runway_parts[0][0]
            runway_type = runway_parts[0][1]
            runway_rows = runway_parts[0][2]
        error = 0.0
        if inbound_deg is not None and origin is not None:
            if enroute is not None:
                chunks = [enroute[2]]
            else:
                # Нет перехода в район: вход — первая дальняя точка общей части и ВПП.
                chunks = []
                if common_part is not None:
                    chunks.append(common_part[2])
                chunks.append(runway_rows)
            error = _direction_error(origin, inbound_deg, _entry_point(chunks, fixes, origin))
        rnav = 0 if runway_type in "456" else 1
        key = (error, runway_rank, rnav, ident)
        if best_key is None or key < best_key:
            best_key = key
            ordered = []
            if enroute is not None:
                ordered.append(("enroute", enroute[2]))
            if common_part is not None:
                ordered.append(("common", common_part[2]))
            ordered.append(("runway", runway_rows))
            best = (ident, ordered)
    return best


def select_approach(
    legs: Sequence[ProcedureLeg],
    runway: str,
    fixes: FixBook,
    inbound_deg: Optional[float] = None,
    origin: Optional[tuple[float, float]] = None,
) -> Optional[tuple[str, list[ProcedureLeg], list[ProcedureLeg], list[ProcedureLeg]]]:
    """Заход на эту ВПП. ILS раньше RNAV, RNAV раньше VOR и NDB.

    Возвращает имя, переход (фидер), участки до MAP и участки ухода.
    """
    runway = norm_runway(runway)
    best = None
    best_key = None
    for ident, parts in _groups(legs, "approach").items():
        if not approach_serves(ident, runway):
            continue
        finals = []
        feeders = []
        missed: list[ProcedureLeg] = []
        for route_type, transition, rows in parts:
            if route_type == "Z":
                missed.extend(rows)
                continue
            if route_type == "A":
                feeders.append((route_type, transition, rows))
                continue
            rank = _transition_rank(transition, runway)
            if rank is None:
                continue
            finals.append((rank, route_type, rows))
        if not finals:
            continue
        finals.sort(key=lambda item: (item[0], item[1]))
        route_type = finals[0][1]
        body, after_map = _split_missed(finals[0][2])
        missed_rows = list(after_map) + missed
        feeder = _pick_by_bearing(feeders, fixes, origin, inbound_deg, at_start=True)
        feeder_rows = list(feeder[2]) if feeder is not None else []
        key = (_APPROACH_RANK.get(route_type, 50), ident)
        if best_key is None or key < best_key:
            best_key = key
            best = (ident, feeder_rows, body, missed_rows)
    return best


def _split_missed(rows: Sequence[ProcedureLeg]) -> tuple[list[ProcedureLeg], list[ProcedureLeg]]:
    body: list[ProcedureLeg] = []
    missed: list[ProcedureLeg] = []
    passed = False
    for leg in rows:
        if passed or leg.missed_leg:
            missed.append(leg)
            passed = True
            continue
        body.append(leg)
        if leg.missed_point:
            passed = True
    return body, missed


class _Cursor:
    def __init__(self, alt_ft: float, course: Optional[float] = None) -> None:
        self.lat: Optional[float] = None
        self.lon: Optional[float] = None
        self.alt_ft = alt_ft
        self.course = course


class _Builder:
    def __init__(
        self,
        fixes: FixBook,
        mag_var_deg: float,
        elevation_ft: float,
        course: Optional[float] = None,
        climb_gradient: Optional[Callable[[float], float]] = None,
    ) -> None:
        self.fixes = fixes
        self.mag_var = mag_var_deg
        self.climb_gradient = climb_gradient
        self.cursor = _Cursor(elevation_ft, course)
        self.points: list[TrackPoint] = []
        self.notes: list[str] = []
        self._seen: set[str] = set()
        self._missed_opened = False

    def note(self, text: str) -> None:
        if text and text not in self._seen:
            self._seen.add(text)
            self.notes.append(text)

    def build(self, tagged: Sequence[tuple[ProcedureLeg, str]]) -> None:
        for index, (leg, segment) in enumerate(tagged):
            nxt = tagged[index + 1][0] if index + 1 < len(tagged) else None
            self._one(leg, nxt, segment)

    def _one(self, leg: ProcedureLeg, nxt: Optional[ProcedureLeg], segment: str) -> None:
        self._opening_missed = segment == "missed" and not self._missed_opened
        if segment == "missed":
            self._missed_opened = True
        term = leg.path_term or "TF"
        simplified = term not in PROPER
        if simplified:
            self.note(_SIMPLIFIED.get(term, f"{term} упрощён: прямая к точке"))
        method = getattr(self, f"_leg_{term.lower()}", None)
        if method is None:
            self._straight(leg, segment, simplified=True)
            return
        method(leg, nxt, segment, simplified)

    def _course_of(self, leg: ProcedureLeg) -> Optional[float]:
        return true_course(leg, self.mag_var, self.cursor.course)

    def _place(self, leg: ProcedureLeg) -> Optional[tuple[float, float]]:
        if not leg.fix:
            return None
        return self.fixes.resolve(leg.fix, leg.fix_region)

    def _emit(
        self,
        lat: float,
        lon: float,
        leg: Optional[ProcedureLeg],
        segment: str,
        *,
        name: str = "",
        simplified: bool = False,
        role: str = "fix",
        course: Optional[float] = None,
    ) -> None:
        aim, low, high = altitude_aim(leg) if leg is not None else (None, None, None)
        cap, floor = speed_limits(leg) if leg is not None else (None, None)
        if aim is not None:
            self.cursor.alt_ft = aim
        if (
            self.points
            and role == "fix"
            and meters(self.points[-1].lat, self.points[-1].lon, lat, lon) < 20.0
        ):
            previous = self.points[-1]
            self.points[-1] = TrackPoint(
                lat, lon,
                name or previous.name,
                aim if aim is not None else previous.alt_ft,
                low if low is not None else previous.alt_min_ft,
                high if high is not None else previous.alt_max_ft,
                cap if cap is not None else previous.ias_max_kt,
                floor if floor is not None else previous.ias_min_kt,
                leg.path_term if leg is not None else previous.path_term,
                simplified or previous.simplified,
                role,
                segment or previous.segment,
                previous.fly_over or (leg.fly_over if leg is not None else False),
            )
        else:
            self.points.append(TrackPoint(
                lat, lon, name, aim, low, high, cap, floor,
                leg.path_term if leg is not None else "",
                simplified, role, segment,
                leg.fly_over if leg is not None else False,
            ))
        self.cursor.lat = lat
        self.cursor.lon = lon
        if course is not None:
            self.cursor.course = course % 360.0

    def _have_start(self) -> bool:
        return self.cursor.lat is not None and self.cursor.lon is not None

    def _leg_if(self, leg, _nxt, segment, simplified) -> None:
        place = self._place(leg)
        if place is None:
            self.note(f"IF {leg.fix or '?'}: точки нет, участок пропущен")
            return
        self._emit(place[0], place[1], leg, segment, name=leg.fix, simplified=simplified)

    def _leg_tf(self, leg, _nxt, segment, simplified) -> None:
        self._straight(leg, segment, simplified)

    def _leg_df(self, leg, _nxt, segment, simplified) -> None:
        # DF — прямая от текущей точки к заданной, без путевого угла в записи.
        self._straight(leg, segment, simplified)

    def _straight(self, leg, segment, simplified) -> None:
        place = self._place(leg)
        if place is None:
            self.note(f"{leg.path_term} {leg.fix or '?'}: точки нет, участок пропущен")
            return
        course = None
        if self._have_start():
            course = bearing_deg(self.cursor.lat, self.cursor.lon, place[0], place[1])
        self._emit(place[0], place[1], leg, segment, name=leg.fix, simplified=simplified, course=course)

    def _leg_cf(self, leg, _nxt, segment, simplified) -> None:
        place = self._place(leg)
        course = self._course_of(leg)
        if place is None:
            self.note(f"CF {leg.fix or '?'}: точки нет, участок пропущен")
            return
        if course is None:
            self._straight(leg, segment, simplified)
            return
        # Только первый участок ухода, от порога. Дальше курс ведёт на опубликованную точку.
        if segment == "missed" and self._opening_missed and self._have_start():
            self._missed_cf(leg, place, course, segment, simplified)
            return
        if self._have_start():
            back = (course + 180.0) % 360.0
            dist = haversine_km(place[0], place[1], self.cursor.lat, self.cursor.lon)
            seen = bearing_deg(place[0], place[1], self.cursor.lat, self.cursor.lon)
            along = dist * math.cos(math.radians((seen - back + 540.0) % 360.0 - 180.0))
            if along < 0.3:
                along = 2.0 * NM_KM
            lead = destination(place[0], place[1], back, along)
            if meters(lead[0], lead[1], self.cursor.lat, self.cursor.lon) > 40.0:
                self._emit(lead[0], lead[1], leg, segment, name="", simplified=simplified, role="intercept", course=course)
        self._emit(place[0], place[1], leg, segment, name=leg.fix, simplified=simplified, course=course)

    def _missed_cf(self, leg, place, course, segment, simplified) -> None:
        """Первый участок ухода: от порога вперёд, если точка сбоку или сзади.

        Следующие участки сюда не попадают: они кончаются на своей точке,
        даже если для этого надо развернуться обратно к полю.
        """
        start = (self.cursor.lat, self.cursor.lon)
        heading = self.cursor.course if self.cursor.course is not None else course
        along = _along_m(start, heading, place)
        to_fix = bearing_deg(start[0], start[1], place[0], place[1])
        # Точка впереди по полосе — летим на неё. Сбоку и сзади полосу не разворачиваем.
        if along > 800.0 and angle_diff(to_fix, heading) < 70.0:
            self._emit(place[0], place[1], leg, segment, name=leg.fix, simplified=simplified, course=course)
            return
        climb = destination(start[0], start[1], heading, 2.0 * NM_KM)
        self._emit(climb[0], climb[1], leg, segment, name="", simplified=simplified, role="climb", course=heading)
        join = destination(climb[0], climb[1], course, 3.0 * NM_KM)
        if _along_m(start, heading, join) < _along_m(start, heading, climb) - 50.0:
            join = destination(climb[0], climb[1], heading, 3.0 * NM_KM)
            course = heading
        near_fix = meters(join[0], join[1], place[0], place[1]) < 800.0
        self._emit(
            join[0], join[1], leg, segment,
            name=leg.fix if near_fix else "", simplified=simplified, course=course,
        )

    def _leg_ca(self, leg, _nxt, segment, simplified) -> None:
        self._until_altitude(leg, segment, simplified)

    def _leg_va(self, leg, _nxt, segment, simplified) -> None:
        # VA — курс носа, CA — путевой. Без ветра геометрия одна.
        self._until_altitude(leg, segment, simplified)

    def _gradient(self, delta_ft: float, leg: ProcedureLeg) -> float:
        """Футы на милю. Знак угла схемы учитывается, только если он совпадает с набором или снижением."""
        angle = leg.vertical_angle_deg
        if angle is not None and abs(angle) >= 0.2 and delta_ft * angle > 0:
            coded = abs(math.tan(math.radians(angle))) * FT_PER_NM
            if coded >= 80.0:
                return coded
        if delta_ft < 0:
            return DESCENT_FT_PER_NM
        if self.climb_gradient is not None:
            try:
                value = float(self.climb_gradient(self.cursor.alt_ft))
            except (TypeError, ValueError):
                value = CLIMB_FT_PER_NM
            if value >= 80.0:
                return value
        return CLIMB_FT_PER_NM

    def _until_altitude(self, leg, segment, simplified) -> None:
        if not self._have_start():
            self.note(f"{leg.path_term}: нет точки старта")
            return
        course = self._course_of(leg)
        if course is None:
            self.note(f"{leg.path_term}: нет курса, участок пропущен")
            return
        aim, _, _ = altitude_aim(leg)
        target = self.cursor.alt_ft if aim is None else aim
        delta = target - self.cursor.alt_ft
        # Уже на высоте — участок кончился здесь. Фиксированных миль нет.
        if abs(delta) <= 40.0:
            self._emit(
                self.cursor.lat, self.cursor.lon, leg, segment,
                name=leg.fix or leg.path_term, simplified=simplified, course=course,
            )
            return
        distance_nm = abs(delta) / self._gradient(delta, leg)
        lat, lon = destination(self.cursor.lat, self.cursor.lon, course, distance_nm * NM_KM)
        self._emit(lat, lon, leg, segment, name=leg.fix or leg.path_term, simplified=simplified, course=course)

    def _leg_vi(self, leg, nxt, segment, simplified) -> None:
        self._to_intercept(leg, nxt, segment, simplified)

    def _leg_ci(self, leg, nxt, segment, simplified) -> None:
        self._to_intercept(leg, nxt, segment, simplified)

    def _to_intercept(self, leg, nxt, segment, simplified) -> None:
        if not self._have_start():
            self.note(f"{leg.path_term}: нет точки старта")
            return
        heading = self._course_of(leg)
        if heading is None:
            self.note(f"{leg.path_term}: нет курса")
            return
        hit = self._intercept(heading, nxt)
        if hit is None:
            self.note(f"{leg.path_term}: перехват не сошёлся, 5 м. миль по курсу")
            hit = destination(self.cursor.lat, self.cursor.lon, heading, 5.0 * NM_KM)
        self._emit(hit[0], hit[1], leg, segment, name=leg.fix or leg.path_term, simplified=simplified, course=heading)

    def _intercept(self, heading: float, nxt: Optional[ProcedureLeg]) -> Optional[tuple[float, float]]:
        if nxt is None or not self._have_start():
            return None
        course = true_course(nxt, self.mag_var, None)
        fix = self.fixes.resolve(nxt.fix, nxt.fix_region) if nxt.fix else None
        if course is not None and fix is not None:
            return self._ray_cross_line(heading, fix, course)
        if nxt.recommended_navaid and nxt.theta_deg is not None:
            navaid = self.fixes.resolve(nxt.recommended_navaid)
            if navaid is not None:
                radial = nxt.theta_deg % 360.0 if nxt.theta_true else (nxt.theta_deg + self.mag_var) % 360.0
                return self._ray_cross_line(heading, navaid, radial)
        if fix is not None:
            return self._ray_nearest(heading, fix)
        return None

    def _local(self, lat: float, lon: float) -> tuple[float, float]:
        lat0, lon0 = self.cursor.lat, self.cursor.lon
        north = (lat - lat0) * 111320.0
        east = (lon - lon0) * 111320.0 * math.cos(math.radians(lat0))
        return east, north

    def _world(self, east: float, north: float) -> tuple[float, float]:
        lat0, lon0 = self.cursor.lat, self.cursor.lon
        lat = lat0 + north / 111320.0
        scale = 111320.0 * max(0.2, math.cos(math.radians(lat0)))
        return lat, lon0 + east / scale

    def _ray_cross_line(self, heading: float, fix: tuple[float, float], course: float) -> Optional[tuple[float, float]]:
        fx, fy = self._local(fix[0], fix[1])
        hx, hy = math.sin(math.radians(heading)), math.cos(math.radians(heading))
        dx, dy = math.sin(math.radians(course)), math.cos(math.radians(course))
        det = hx * dy - hy * dx
        if abs(det) < 1e-8:
            return None
        distance = (fx * dy - fy * dx) / det
        if distance < 80.0 or distance > 40.0 * NM_KM * 1000.0:
            return None
        along = (hx * distance - fx) * dx + (hy * distance - fy) * dy
        # Положительное — точка уже за фиксом по курсу участка. Это не перехват.
        if along > 150.0:
            return None
        return self._world(hx * distance, hy * distance)

    def _ray_nearest(self, heading: float, fix: tuple[float, float]) -> Optional[tuple[float, float]]:
        """Ближайшая к точке позиция на луче курса. Это перехват DF/TF, если луч мимо не уходит."""
        fx, fy = self._local(fix[0], fix[1])
        hx, hy = math.sin(math.radians(heading)), math.cos(math.radians(heading))
        distance = fx * hx + fy * hy
        if distance < 80.0 or distance > 40.0 * NM_KM * 1000.0:
            return None
        return self._world(hx * distance, hy * distance)

    def _leg_rf(self, leg, _nxt, segment, simplified) -> None:
        end = self._place(leg)
        if end is None:
            self.note(f"RF {leg.fix or '?'}: точки нет, участок пропущен")
            return
        if not self._have_start():
            self._emit(end[0], end[1], leg, segment, name=leg.fix, simplified=simplified)
            return
        center = self.fixes.resolve(leg.center_fix, leg.center_region) if leg.center_fix else None
        radius_m = (leg.arc_radius_nm or 0.0) * NM_KM * 1000.0
        turn = leg.turn if leg.turn in ("L", "R") else ""
        start = (self.cursor.lat, self.cursor.lon)
        if center is None and radius_m > 50.0 and turn:
            center = _center_from_radius(start, end, radius_m, turn)
        if center is None:
            self.note("RF: нет центра дуги, участок заменён прямой")
            self._straight(leg, segment, True)
            return
        radius = meters(center[0], center[1], end[0], end[1])
        if radius < 30.0:
            self._emit(end[0], end[1], leg, segment, name=leg.fix, simplified=simplified)
            return
        self._arc(center, start, end, turn, radius, leg, segment, simplified)

    def _leg_af(self, leg, _nxt, segment, simplified) -> None:
        end = self._place(leg)
        navaid = self.fixes.resolve(leg.recommended_navaid) if leg.recommended_navaid else None
        if end is None or navaid is None or not leg.rho_nm or not self._have_start():
            self._straight(leg, segment, True)
            return
        radius = leg.rho_nm * NM_KM * 1000.0
        turn = leg.turn if leg.turn in ("L", "R") else ""
        self._arc(navaid, (self.cursor.lat, self.cursor.lon), end, turn, radius, leg, segment, True)

    def _arc(self, center, start, end, turn, radius, leg, segment, simplified) -> None:
        b0 = bearing_deg(center[0], center[1], start[0], start[1])
        b1 = bearing_deg(center[0], center[1], end[0], end[1])
        right = (b1 - b0) % 360.0
        left = (b0 - b1) % 360.0
        if turn not in ("L", "R"):
            turn = "R" if right <= left else "L"
        sweep = right if turn == "R" else left
        step = min(10.0, max(2.0, math.degrees(800.0 / max(radius, 1.0))))
        count = 1 if sweep < 0.5 else max(1, min(64, int(math.ceil(sweep / step))))
        for index in range(1, count + 1):
            frac = index / count
            bearing = (b0 + sweep * frac) if turn == "R" else (b0 - sweep * frac)
            bearing %= 360.0
            if index == count:
                lat, lon = end
                name = leg.fix
                role = "fix"
            else:
                lat, lon = destination(center[0], center[1], bearing, radius / 1000.0)
                name = ""
                role = "arc"
            tangent = (bearing + 90.0) % 360.0 if turn == "R" else (bearing - 90.0) % 360.0
            self._emit(
                lat, lon, leg, segment, name=name, simplified=simplified, role=role, course=tangent,
            )

    def _leg_cr(self, leg, nxt, segment, simplified) -> None:
        # Радиала этого участка, не следующего: курс летим до неё.
        self._radial(leg, segment)

    def _leg_vr(self, leg, nxt, segment, simplified) -> None:
        self._radial(leg, segment)

    def _radial(self, leg, segment) -> None:
        if not self._have_start():
            self.note(f"{leg.path_term}: нет точки старта")
            return
        heading = self._course_of(leg)
        navaid = self.fixes.resolve(leg.recommended_navaid) if leg.recommended_navaid else None
        if heading is None or navaid is None or leg.theta_deg is None:
            self._along(leg, segment, leg.distance_nm or 5.0, True)
            return
        radial = leg.theta_deg % 360.0 if leg.theta_true else (leg.theta_deg + self.mag_var) % 360.0
        hit = self._ray_cross_line(heading, navaid, radial)
        if hit is None:
            self.note(f"{leg.path_term}: радиал не пересечён, 5 м. миль по курсу")
            hit = destination(self.cursor.lat, self.cursor.lon, heading, 5.0 * NM_KM)
        self._emit(hit[0], hit[1], leg, segment, name=leg.fix or leg.path_term, simplified=True, course=heading)

    def _leg_fa(self, leg, nxt, segment, simplified) -> None:
        place = self._place(leg)
        if place is not None:
            self._emit(place[0], place[1], leg, segment, name=leg.fix, simplified=True)
        self._until_altitude(leg, segment, True)

    def _leg_fc(self, leg, _nxt, segment, simplified) -> None:
        self._from_fix_distance(leg, segment, leg.distance_nm or 5.0)

    def _leg_fd(self, leg, _nxt, segment, simplified) -> None:
        self._from_fix_distance(leg, segment, leg.rho_nm or leg.distance_nm or 5.0)

    def _leg_fm(self, leg, _nxt, segment, simplified) -> None:
        self._from_fix_distance(leg, segment, leg.distance_nm or 10.0)

    def _from_fix_distance(self, leg, segment, distance_nm: float) -> None:
        place = self._place(leg)
        if place is not None:
            self.cursor.lat, self.cursor.lon = place
        self._along(leg, segment, distance_nm, True)

    def _leg_cd(self, leg, _nxt, segment, simplified) -> None:
        self._along(leg, segment, leg.rho_nm or leg.distance_nm or 5.0, True)

    def _leg_vd(self, leg, _nxt, segment, simplified) -> None:
        self._along(leg, segment, leg.rho_nm or leg.distance_nm or 5.0, True)

    def _leg_vm(self, leg, _nxt, segment, simplified) -> None:
        self._along(leg, segment, leg.distance_nm or 10.0, True)

    def _along(self, leg, segment, distance_nm: float, simplified: bool) -> None:
        if not self._have_start():
            self.note(f"{leg.path_term}: нет точки старта")
            return
        course = self._course_of(leg)
        if course is None:
            self.note(f"{leg.path_term}: нет курса")
            return
        lat, lon = destination(self.cursor.lat, self.cursor.lon, course, max(0.2, distance_nm) * NM_KM)
        self._emit(lat, lon, leg, segment, name=leg.fix or leg.path_term, simplified=simplified, course=course)

    def _leg_pi(self, leg, _nxt, segment, simplified) -> None:
        place = self._place(leg)
        if place is not None:
            self._emit(place[0], place[1], leg, segment, name=leg.fix, simplified=True)
        if not self._have_start():
            return
        course = self._course_of(leg) or self.cursor.course or 0.0
        distance = leg.distance_nm or 4.0
        turn = leg.turn if leg.turn in ("L", "R") else "R"
        side = 90.0 if turn == "R" else -90.0
        outbound = destination(self.cursor.lat, self.cursor.lon, course, distance * NM_KM)
        abeam = destination(outbound[0], outbound[1], (course + side) % 360.0, NM_KM)
        self._emit(outbound[0], outbound[1], leg, segment, name="", simplified=True, role="pi")
        self._emit(abeam[0], abeam[1], leg, segment, name="", simplified=True, role="pi")
        back = place or (self.points[0].lat, self.points[0].lon)
        self._emit(back[0], back[1], leg, segment, name=leg.fix, simplified=True)

    def _leg_ha(self, leg, nxt, segment, simplified) -> None:
        self._hold(leg, segment)

    def _leg_hf(self, leg, nxt, segment, simplified) -> None:
        self._hold(leg, segment)

    def _leg_hm(self, leg, nxt, segment, simplified) -> None:
        self._hold(leg, segment)

    def _hold(self, leg, segment) -> None:
        place = self._place(leg)
        if place is None and self._have_start():
            place = (self.cursor.lat, self.cursor.lon)
        if place is None:
            self.note(f"{leg.path_term}: нет точки ожидания")
            return
        self._emit(place[0], place[1], leg, segment, name=leg.fix or leg.path_term, simplified=True)


def _far_from(origin: Optional[tuple[float, float]], point: Optional[tuple[float, float]]) -> bool:
    if origin is None or point is None:
        return False
    return haversine_km(origin[0], origin[1], point[0], point[1]) >= 1.0


def _scoring_point(
    rows: Sequence[ProcedureLeg],
    fixes: FixBook,
    origin: Optional[tuple[float, float]],
) -> Optional[tuple[float, float]]:
    """Последняя точка схемы, которая не лежит на пороге.

    Точка в километре от порога даёт пеленг 0 и схема кажется уходящей на север.
    """
    fallback = None
    for leg in reversed(rows):
        found = fixes.resolve(leg.fix, leg.fix_region) if leg.fix else None
        if found is None and leg.center_fix:
            found = fixes.resolve(leg.center_fix, leg.center_region)
        if found is None:
            continue
        if fallback is None:
            fallback = found
        if _far_from(origin, found) or origin is None:
            return found
    return fallback


def _entry_point(
    chunks: Sequence[Sequence[ProcedureLeg]],
    fixes: FixBook,
    origin: Optional[tuple[float, float]],
) -> Optional[tuple[float, float]]:
    """Первая точка прилёта, которая не лежит на пороге.

    Вход STAR смотрит в сторону, откуда летит рейс. Точка на пороге
    даёт пеленг на север и схему выбирает алфавит.
    """
    fallback = None
    for rows in chunks:
        for leg in rows:
            found = fixes.resolve(leg.fix, leg.fix_region) if leg.fix else None
            if found is None and leg.center_fix:
                found = fixes.resolve(leg.center_fix, leg.center_region)
            if found is None:
                continue
            if fallback is None:
                fallback = found
            if _far_from(origin, found) or origin is None:
                return found
    return fallback


def _direction_error(
    origin: tuple[float, float],
    direction: float,
    point: Optional[tuple[float, float]],
) -> float:
    if not _far_from(origin, point) or point is None:
        return 180.0
    return angle_diff(bearing_deg(origin[0], origin[1], point[0], point[1]), direction)


def _along_m(origin: tuple[float, float], heading: float, point: tuple[float, float]) -> float:
    """Метры вперёд по курсу. Сзади — отрицательное число."""
    dist = haversine_km(origin[0], origin[1], point[0], point[1]) * 1000.0
    if dist < 1.0:
        return 0.0
    seen = bearing_deg(origin[0], origin[1], point[0], point[1])
    return dist * math.cos(math.radians((seen - heading + 540.0) % 360.0 - 180.0))


def _center_from_radius(start, end, radius_m: float, turn: str) -> Optional[tuple[float, float]]:
    """Центр дуги по двум точкам, радиусу и стороне разворота."""
    chord = meters(start[0], start[1], end[0], end[1])
    if chord < 1.0:
        return None
    radius = max(radius_m, chord / 2.0 + 1.0)
    half = chord / 2.0
    height = math.sqrt(max(radius * radius - half * half, 0.0))
    track = bearing_deg(start[0], start[1], end[0], end[1])
    mid = destination(start[0], start[1], track, half / 1000.0)
    side = 90.0 if turn == "R" else -90.0
    return destination(mid[0], mid[1], (track + side) % 360.0, height / 1000.0)


def build_tagged(
    tagged: Sequence[tuple[ProcedureLeg, str]],
    fixes: FixBook,
    *,
    elevation_ft: float,
    mag_var_deg: float = 0.0,
    origin: Optional[tuple[float, float]] = None,
    course_deg: Optional[float] = None,
    climb_gradient: Optional[Callable[[float], float]] = None,
) -> tuple[list[TrackPoint], list[str]]:
    """Построить цепочку. ``origin`` — порог, если первый участок сам точки не задаёт.

    ``climb_gradient`` — футы на милю на данной высоте, из характеристик ВС.
    Без него набор идёт по ``CLIMB_FT_PER_NM``, всё равно пропорционально высоте.
    """
    builder = _Builder(fixes, mag_var_deg, elevation_ft, course_deg, climb_gradient)
    if origin is not None:
        builder.cursor.lat, builder.cursor.lon = origin
    builder.build(tagged)
    if not builder.points and origin is not None:
        builder._emit(origin[0], origin[1], None, "runway", name="RW")
    return builder.points, builder.notes


def _dedupe(points: Sequence[TrackPoint]) -> list[TrackPoint]:
    kept: list[TrackPoint] = []
    for point in points:
        if (
            kept
            and point.role not in ("flare", "threshold")
            and meters(kept[-1].lat, kept[-1].lon, point.lat, point.lon) < 25.0
        ):
            continue
        kept.append(point)
    return kept


def _on_final(runway: RunwayEnd, lat: float, lon: float) -> Optional[float]:
    dist = meters(runway.lat, runway.lon, lat, lon)
    if dist < 500.0 or dist > 90000.0:
        return None
    recip = (runway.heading_deg + 180.0) % 360.0
    bearing = bearing_deg(runway.lat, runway.lon, lat, lon)
    if angle_diff(bearing, recip) > 12.0:
        return None
    return dist


def _beam_anchor_ft(runway: RunwayEnd) -> float:
    """Высота луча на пороге: превышение плюс высота пролёта порога."""
    tch = runway.tch_ft if runway.tch_ft is not None else DEFAULT_TCH_FT
    if tch < 0.0 or tch > 200.0:
        tch = DEFAULT_TCH_FT
    return runway.elevation_ft + tch


def _flare_distance_m(tch_ft: float) -> float:
    """Удаление, где луч 3° ещё на ``FLARE_AGL_FT``. Дальше — выравнивание."""
    per_m = approach_altitude_ft(1.0, 0.0)
    if per_m <= 0.0:
        return 0.0
    return max(0.0, (FLARE_AGL_FT - tch_ft) / per_m)


def stabilise_final(
    raw: Sequence[TrackPoint],
    runway: RunwayEnd,
    coded_angle: Optional[float] = None,
) -> tuple[TrackPoint, list[TrackPoint], list[str]]:
    """Луч 3° от не ближе 8 км, выравнивание и точка за порогом.

    Луч закреплён на высоте пролёта порога, не на бетоне. Кодированный
    угол, если он не 3°, остаётся в примечании: пилот ведёт глиссаду
    тремя градусами. За порогом цель — на высоте поля, как точка пробега.
    """
    notes: list[str] = []
    if coded_angle is not None and abs(abs(coded_angle) - GLIDESLOPE_DEG) > 0.2:
        notes.append(f"в схеме угол {coded_angle:.2f}°, финал построен по {GLIDESLOPE_DEG:.0f}°")
    anchor = _beam_anchor_ft(runway)
    tch = anchor - runway.elevation_ft
    found = [dist for point in raw if (dist := _on_final(runway, point.lat, point.lon)) is not None]
    gate_dist = max(found) if found else 0.0
    gate_dist = max(gate_dist, MIN_FINAL_M)
    recip = (runway.heading_deg + 180.0) % 360.0
    gate_lat, gate_lon = destination(runway.lat, runway.lon, recip, gate_dist / 1000.0)
    gate = TrackPoint(
        gate_lat, gate_lon, "gs", approach_altitude_ft(gate_dist, anchor),
        path_term="CF", role="gate", segment="final",
    )
    flare_m = _flare_distance_m(tch)
    points: list[TrackPoint] = []
    dist = gate_dist - _FINAL_STEP_M
    while dist > flare_m + 500.0:
        lat, lon = destination(runway.lat, runway.lon, recip, dist / 1000.0)
        points.append(TrackPoint(
            lat, lon, "", approach_altitude_ft(dist, anchor),
            path_term="CF", role="final", segment="final",
        ))
        dist -= _FINAL_STEP_M
    flat, flon = destination(runway.lat, runway.lon, recip, flare_m / 1000.0)
    points.append(TrackPoint(
        flat, flon, "flare", runway.elevation_ft + FLARE_AGL_FT,
        path_term="CF", role="flare", segment="final",
    ))
    points.append(TrackPoint(
        runway.lat, runway.lon, runway.ident or "threshold", anchor,
        path_term="CF", role="threshold", segment="final",
    ))
    roll_lat, roll_lon = destination(runway.lat, runway.lon, runway.heading_deg, POST_THRESHOLD_M / 1000.0)
    points.append(TrackPoint(
        roll_lat, roll_lon, "rollout", runway.elevation_ft,
        path_term="CF", role="rollout", segment="final",
    ))
    return gate, points, notes


def _coded_angle(legs: Sequence[ProcedureLeg]) -> Optional[float]:
    for leg in reversed(legs):
        if leg.vertical_angle_deg is not None:
            return leg.vertical_angle_deg
    return None


def _routes(points: Sequence[TrackPoint]) -> tuple[RoutePoint, ...]:
    return tuple(point.route() for point in _dedupe(points))


def assemble_flight(
    *,
    departure_airport: str,
    arrival_airport: str,
    departure_runway: str,
    arrival_runway: str,
    departure_legs: Sequence[ProcedureLeg],
    arrival_legs: Sequence[ProcedureLeg],
    fixes: FixBook,
    runways: dict[tuple[str, str], RunwayEnd],
    outbound_deg: Optional[float] = None,
    inbound_deg: Optional[float] = None,
    mag_var_deg: float = 0.0,
    climb_gradient: Optional[Callable[[float], float]] = None,
) -> FlightTrajectory:
    """SID в набор и крейсер, STAR в снижение, заход — глиссада и уход.

    Направление рейса выбирает переход. Нет схемы — соответствующий
    список пуст, и вызывающий оставляет прежние точки.
    """
    dep = runways.get((departure_airport.upper(), norm_runway(departure_runway)))
    arr = runways.get((arrival_airport.upper(), norm_runway(arrival_runway)))
    if dep is None or arr is None:
        return FlightTrajectory()
    notes: list[str] = []
    sid_path = None
    climb: list[TrackPoint] = []
    cruise: list[TrackPoint] = []
    sid_name = ""
    chosen_sid = select_sid(
        departure_legs, dep.ident, fixes, outbound_deg, (dep.lat, dep.lon))
    if chosen_sid is not None:
        sid_name, parts = chosen_sid
        tagged = [(leg, role) for role, rows in parts for leg in rows]
        built, sid_notes = build_tagged(
            tagged, fixes, elevation_ft=dep.elevation_ft, mag_var_deg=mag_var_deg,
            origin=(dep.lat, dep.lon), course_deg=dep.heading_deg,
            climb_gradient=climb_gradient,
        )
        notes.extend(sid_notes)
        climb = [point for point in built if point.segment in ("runway", "common")]
        cruise = [point for point in built if point.segment == "enroute"]
        sid_path = BuiltPath(dep.airport, "sid", sid_name, dep.ident, tuple(built), (), tuple(sid_notes))

    star_path = None
    star_points: list[TrackPoint] = []
    star_name = ""
    chosen_star = select_star(
        arrival_legs, arr.ident, fixes, inbound_deg, (arr.lat, arr.lon))
    if chosen_star is not None:
        star_name, parts = chosen_star
        tagged = [(leg, role) for role, rows in parts for leg in rows]
        built, star_notes = build_tagged(
            tagged, fixes, elevation_ft=arr.elevation_ft, mag_var_deg=mag_var_deg,
            origin=(arr.lat, arr.lon), course_deg=(arr.heading_deg + 180.0) % 360.0,
            climb_gradient=climb_gradient,
        )
        notes.extend(star_notes)
        star_points = built
        star_path = BuiltPath(arr.airport, "star", star_name, arr.ident, tuple(built), (), tuple(star_notes))

    approach_path = None
    approach_points: list[TrackPoint] = []
    missed_points: list[TrackPoint] = []
    descent_points: list[TrackPoint] = list(star_points)
    approach_name = ""
    chosen_app = select_approach(
        arrival_legs, arr.ident, fixes, inbound_deg, (arr.lat, arr.lon))
    if chosen_app is not None:
        approach_name, feeder, body, missed_legs = chosen_app
        tagged = [(leg, "feeder") for leg in feeder] + [(leg, "final") for leg in body]
        raw, app_notes = build_tagged(
            tagged, fixes, elevation_ft=arr.elevation_ft, mag_var_deg=mag_var_deg,
            course_deg=arr.heading_deg, climb_gradient=climb_gradient,
        )
        notes.extend(app_notes)
        gate, final_points, glide_notes = stabilise_final(raw, arr, _coded_angle(body))
        notes.extend(glide_notes)
        feeder_points = [point for point in raw if point.segment == "feeder"]
        descent_points.extend(feeder_points)
        descent_points = [
            point for point in descent_points
            if meters(point.lat, point.lon, gate.lat, gate.lon) > 400.0
        ]
        descent_points.append(gate)
        approach_points = final_points
        missed_built, missed_notes = build_tagged(
            [(leg, "missed") for leg in missed_legs], fixes,
            elevation_ft=arr.elevation_ft, mag_var_deg=mag_var_deg,
            origin=(arr.lat, arr.lon), course_deg=arr.heading_deg,
            climb_gradient=climb_gradient,
        )
        notes.extend(missed_notes)
        # Порог уже позади: точка ухода, совпавшая с ним, пилоту не нужна.
        missed_points = [
            point for point in missed_built
            if meters(point.lat, point.lon, arr.lat, arr.lon) > 200.0
        ]
        drawn = tuple(_dedupe([*feeder_points, gate, *final_points]))
        approach_path = BuiltPath(
            arr.airport, "approach", approach_name, arr.ident, drawn,
            tuple(missed_points), tuple(app_notes + glide_notes + missed_notes),
            arr.tch_ft,
        )
    elif star_points:
        # STAR есть, захода нет: снижение кончается последней точкой схемы.
        pass

    return FlightTrajectory(
        climb=_routes(climb),
        cruise=_routes(cruise),
        descent=_routes(descent_points),
        approach=_routes(approach_points),
        missed=_routes(missed_points),
        sid_name=sid_name,
        star_name=star_name,
        approach_name=approach_name,
        notes=tuple(notes),
        sid=sid_path,
        star=star_path,
        approach_path=approach_path,
        tch_ft=arr.tch_ft,
    )


def export_procedure(
    *,
    airport: str,
    kind: str,
    runway: str,
    legs: Sequence[ProcedureLeg],
    fixes: FixBook,
    runways: dict[tuple[str, str], RunwayEnd],
    direction_deg: Optional[float] = None,
    mag_var_deg: float = 0.0,
    procedure: str = "",
    climb_gradient: Optional[Callable[[float], float]] = None,
) -> BuiltPath:
    """Одна схема для выгрузки. ``procedure`` фиксирует имя, иначе выбор по ВПП."""
    airport = airport.upper()
    kind = kind.lower()
    runway_name = norm_runway(runway)
    end = runways.get((airport, runway_name))
    if end is None:
        raise ValueError(f"нет порога {airport} {runway_name}")
    origin = (end.lat, end.lon)
    pool = [leg for leg in legs if leg.airport == airport and leg.kind == kind]
    if procedure:
        pool = [leg for leg in pool if leg.ident == procedure.upper()]
        if not pool:
            raise ValueError(f"схемы {procedure} нет в {airport}")
    if kind == "sid":
        chosen = select_sid(pool, runway_name, fixes, direction_deg, origin)
        if chosen is None:
            raise ValueError(f"SID для ВПП {runway_name} не найден")
        ident, parts = chosen
        tagged = [(leg, role) for role, rows in parts for leg in rows]
        points, notes = build_tagged(
            tagged, fixes, elevation_ft=end.elevation_ft, mag_var_deg=mag_var_deg,
            origin=origin, course_deg=end.heading_deg, climb_gradient=climb_gradient,
        )
        return BuiltPath(airport, kind, ident, runway_name, tuple(points), (), tuple(notes), end.tch_ft)
    if kind == "star":
        chosen_star = select_star(pool, runway_name, fixes, direction_deg, origin)
        if chosen_star is None:
            raise ValueError(f"STAR для ВПП {runway_name} не найден")
        ident, parts = chosen_star
        tagged = [(leg, role) for role, rows in parts for leg in rows]
        points, notes = build_tagged(
            tagged, fixes, elevation_ft=end.elevation_ft, mag_var_deg=mag_var_deg,
            origin=origin, course_deg=(end.heading_deg + 180.0) % 360.0,
            climb_gradient=climb_gradient,
        )
        return BuiltPath(airport, kind, ident, runway_name, tuple(points), (), tuple(notes), end.tch_ft)
    chosen_app = select_approach(pool, runway_name, fixes, direction_deg, origin)
    if chosen_app is None:
        raise ValueError(f"заход на ВПП {runway_name} не найден")
    ident, feeder, body, missed_legs = chosen_app
    tagged = [(leg, "feeder") for leg in feeder] + [(leg, "final") for leg in body]
    raw, notes = build_tagged(
        tagged, fixes, elevation_ft=end.elevation_ft, mag_var_deg=mag_var_deg,
        course_deg=end.heading_deg, climb_gradient=climb_gradient,
    )
    gate, final_points, glide_notes = stabilise_final(raw, end, _coded_angle(body))
    notes.extend(glide_notes)
    missed, missed_notes = build_tagged(
        [(leg, "missed") for leg in missed_legs], fixes,
        elevation_ft=end.elevation_ft, mag_var_deg=mag_var_deg,
        origin=origin, course_deg=end.heading_deg, climb_gradient=climb_gradient,
    )
    notes.extend(missed_notes)
    missed = [point for point in missed if meters(point.lat, point.lon, end.lat, end.lon) > 200.0]
    drawn = _dedupe([point for point in raw if point.segment == "feeder"] + [gate] + final_points)
    return BuiltPath(
        airport, "approach", ident, runway_name, tuple(drawn), tuple(missed), tuple(notes), end.tch_ft,
    )


def path_geojson(path: BuiltPath) -> dict:
    """FeatureCollection: линия пути, точки с ограничениями и линия ухода."""
    features = []
    if len(path.points) >= 2:
        features.append({
            "type": "Feature",
            "properties": {
                "airport": path.airport,
                "kind": path.kind,
                "ident": path.ident,
                "runway": path.runway,
                "role": "path",
                "tch_ft": path.tch_ft,
                "notes": list(path.notes),
            },
            "geometry": {
                "type": "LineString",
                "coordinates": [[round(point.lon, 6), round(point.lat, 6)] for point in path.points],
            },
        })
    for point in path.points:
        if point.role == "arc" and not point.name:
            continue
        features.append(_point_feature(path, point))
    if len(path.missed) >= 2:
        features.append({
            "type": "Feature",
            "properties": {
                "airport": path.airport,
                "kind": path.kind,
                "ident": path.ident,
                "runway": path.runway,
                "role": "missed",
            },
            "geometry": {
                "type": "LineString",
                "coordinates": [[round(point.lon, 6), round(point.lat, 6)] for point in path.missed],
            },
        })
    for point in path.missed:
        features.append(_point_feature(path, point, missed=True))
    return {"type": "FeatureCollection", "features": features}


def _point_feature(path: BuiltPath, point: TrackPoint, missed: bool = False) -> dict:
    return {
        "type": "Feature",
        "properties": {
            "airport": path.airport,
            "kind": path.kind,
            "ident": path.ident,
            "runway": path.runway,
            "name": point.name,
            "role": "missed" if missed else (point.role or "fix"),
            "path_term": point.path_term,
            "simplified": point.simplified,
            "alt_ft": point.alt_ft,
            "alt_min_ft": point.alt_min_ft,
            "alt_max_ft": point.alt_max_ft,
            "ias_max_kt": point.ias_max_kt,
            "ias_min_kt": point.ias_min_kt,
            "segment": point.segment,
            "fly_over": point.fly_over,
        },
        "geometry": {
            "type": "Point",
            "coordinates": [round(point.lon, 6), round(point.lat, 6)],
        },
    }


def write_geojson(path: BuiltPath, destination_path: Path) -> None:
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    destination_path.write_text(
        json.dumps(path_geojson(path), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def index_runway(book: FixBook, runway: RunwayEnd) -> None:
    """Порог доступен и как ``24C``, и как ``RW24C`` — так пишут участок."""
    book.add(runway.ident, runway.lat, runway.lon, replace=True)
    book.add(f"RW{runway.ident}", runway.lat, runway.lon, replace=True)


def scan_airport_runways(path: Path, icao: str) -> Optional[tuple[float, list[RunwayEnd]]]:
    """Высота и концы одного ICAO. Рулёжная сеть не разбирается.

    Ряд 100 режется тем же разбором колонок, что и полный apt.dat:
    длина КПБ концом полосы не становится.
    """
    want = icao.upper()
    header = ""
    override = ""
    elev = 0.0
    found: list[RunwayEnd] = []
    active = False
    result: Optional[tuple[float, list[RunwayEnd]]] = None

    def close() -> None:
        nonlocal result
        code = (override or header).upper()
        if code == want and found:
            result = (elev, list(found))

    with open(path, encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            line = raw.strip()
            if len(line) < 2 or line[0] not in "1":
                continue
            if not (line.startswith("1 ") or line.startswith("16 ") or line.startswith("17 ")
                    or line.startswith("100 ") or line.startswith("1302 ")):
                continue
            parts = line.split()
            if not parts or not parts[0].isdigit():
                continue
            code = int(parts[0])
            if code in (1, 16, 17):
                if active:
                    close()
                header = parts[4].upper() if len(parts) > 4 else ""
                override = ""
                try:
                    elev = float(parts[1])
                except (ValueError, IndexError):
                    elev = 0.0
                found = []
                active = True
                continue
            if not active:
                continue
            if code == 1302 and len(parts) >= 3 and parts[1].lower() in ("icao_id", "icao"):
                override = parts[2].upper()
                continue
            if code != 100 or len(parts) < 18:
                continue
            ends = _runway_ends(parts[8:])
            if not ends:
                continue
            (id1, lat1, lon1), (id2, lat2, lon2) = ends
            length_km = haversine_km(lat1, lon1, lat2, lon2)
            if length_km <= 0.05:
                continue
            airport = (override or header).upper()
            found.append(RunwayEnd(
                airport, id1, lat1, lon1, bearing_deg(lat1, lon1, lat2, lon2), elev))
            found.append(RunwayEnd(
                airport, id2, lat2, lon2, bearing_deg(lat2, lon2, lat1, lon1), elev))
    if active:
        close()
    return result


def load_runway_table(path: Path) -> dict[tuple[str, str], RunwayEnd]:
    """Текстовая таблица порогов: аэропорт, конец, широта, долгота, курс, высота."""
    runways: dict[tuple[str, str], RunwayEnd] = {}
    if not path.is_file():
        return runways
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 6:
            continue
        airport = parts[0].upper()
        ident = norm_runway(parts[1])
        try:
            lat, lon, heading, elev = map(float, parts[2:6])
        except ValueError:
            continue
        end = RunwayEnd(airport, ident, lat, lon, heading % 360.0, elev)
        runways[(airport, ident)] = end
    return runways


def wanted_idents(legs: Iterable[ProcedureLeg]) -> set[str]:
    names: set[str] = set()
    for leg in legs:
        for ident in (leg.fix, leg.center_fix, leg.recommended_navaid):
            if ident:
                names.add(ident.upper())
        if leg.runway:
            names.add(leg.runway.upper())
            names.add(f"RW{leg.runway.upper()}")
        named = runway_in_ident(leg.ident)
        if named:
            names.add(named)
            names.add(f"RW{named}")
    return names


def take_fixes(path: Path, book: FixBook, wanted: set[str]) -> None:
    if not path.is_file() or not wanted:
        return
    for fix in parse_fix_file(path):
        if fix.ident in wanted:
            book.add(fix.ident, fix.lat, fix.lon, fix.region, replace=True)


def take_navaids(path: Path, book: FixBook, wanted: set[str]) -> None:
    if not path.is_file() or not wanted:
        return
    for navaid in parse_nav_file(path):
        if navaid.ident in wanted:
            book.add(navaid.ident, navaid.lat, navaid.lon, navaid.region)


def bundled_cifp_dir() -> Path:
    """Учебные схемы рядом с программой: ``data/cifp``."""
    from ..config import app_root
    return app_root() / "data" / "cifp"


def load_bundled_airport(icao: str):
    """Синтетический комплект из репозитория. Нет файла — ``None``."""
    folder = bundled_cifp_dir()
    path = folder / f"{icao.upper()}.dat"
    if not path.is_file():
        return None
    return load_airport(
        icao, path,
        fix_paths=[folder / "fixes.dat"],
        runway_table=folder / "runways.txt",
    )


def load_xplane_airport(root: Path, icao: str, mag_var_deg: float = 0.0):
    """Живой CIFP установки X-Plane. Нет файла аэродрома — ``None``.

    Точки и маяки читаются только те, что названы в схеме. Пороги — из
    ``apt.dat``, пакет выше в ``scenery_packs.ini`` перекрывает нижний.
    """
    from .sources import collect_sources

    sources = collect_sources(root)
    cifp = None
    code = icao.upper()
    for folder in sources.cifp_dirs:
        candidate = folder / f"{code}.dat"
        if candidate.is_file():
            cifp = candidate
            break
    if cifp is None:
        return None
    fix_paths = [item.path for item in sources.files if item.role in ("earth_fix", "user_fix")]
    nav_paths = [item.path for item in sources.files if item.role in ("earth_nav", "user_nav")]
    apt_paths = [item.path for item in sources.apt_files]
    loaded = load_airport(
        code, cifp, fix_paths=fix_paths, nav_paths=nav_paths, apt_paths=apt_paths,
        mag_var_deg=mag_var_deg)
    if not loaded[0] or not loaded[2]:
        return None
    return loaded


def gradient_from_performance(perf) -> Callable[[float], float]:
    """Футы на милю из набора типа: вертикаль и TAS на этой высоте, не постоянная дистанция."""

    def gradient(alt_ft: float) -> float:
        fpm = climb_fpm_available(perf, alt_ft)
        segment = SpeedSegment.INITIAL_CLIMB if alt_ft < INITIAL_CLIMB_FT else SpeedSegment.CLIMB
        tas = max(tas_from_ias(scheduled_speed(perf, segment, alt_ft).knots, alt_ft), 80.0)
        if fpm < 50.0:
            return CLIMB_FT_PER_NM
        return max(120.0, (fpm * 60.0) / tas)

    return gradient


def variation_from_runways(records: Sequence[CifpRunway]) -> Optional[float]:
    """Восточное склонение: истинный курс пары порогов минус магнитный из ``RWY:``.

    Плюс — восток. Курс ``0000`` и пустой курс в живом CIFP ничего не значат
    и не становятся склонением. Нет пары или курс уже истинный — ``None``.
    """
    located = {
        rec.ident: rec for rec in records
        if rec.lat is not None and rec.lon is not None
        and rec.bearing_deg is not None and abs(rec.bearing_deg) >= 0.5
        and not rec.bearing_true
    }
    samples: list[float] = []
    for ident, rec in located.items():
        other = located.get(opposite_runway(ident))
        if other is None or other.lat is None or other.lon is None:
            continue
        true = bearing_deg(rec.lat, rec.lon, other.lat, other.lon)
        var = (true - rec.bearing_deg + 180.0) % 360.0 - 180.0
        if abs(var) <= 40.0:
            samples.append(var)
    if not samples:
        return None
    return sum(samples) / len(samples)


def _nav_variation(code: int, raw: float) -> Optional[float]:
    """Склонение из колонки ``earth_nav.dat``. Восток — плюс.

    У VOR (код 3) это градусы. У ILS магнитный курс локатора умножен на 360
    и прибавлен к истинному: из пары достаётся склонение. Ноль и ``0000``
    порога сюда не подставляются.
    """
    if code == 3:
        if 0.5 <= abs(raw) <= 40.0:
            return raw
        return None
    if code not in (4, 5) or raw < 360.0:
        return None
    true = raw % 360.0
    magnetic = (raw - true) / 360.0
    var = (true - magnetic + 180.0) % 360.0 - 180.0
    if 0.5 <= abs(var) <= 40.0:
        return var
    return None


def variation_from_nav(paths: Sequence[Path], lat: Optional[float], lon: Optional[float]) -> Optional[float]:
    """Склонение ближайшего VOR или ILS. Дальше 120 км маяк не берём."""
    if lat is None or lon is None:
        return None
    best: Optional[float] = None
    best_km = 120.0
    for path in paths:
        if path is None or not Path(path).is_file():
            continue
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) < 7 or not parts[0].isdigit():
                    continue
                try:
                    code = int(parts[0])
                except ValueError:
                    continue
                if code not in (3, 4, 5):
                    continue
                try:
                    nlat, nlon, raw = float(parts[1]), float(parts[2]), float(parts[6])
                except ValueError:
                    continue
                var = _nav_variation(code, raw)
                if var is None:
                    continue
                dist = haversine_km(lat, lon, nlat, nlon)
                if dist < best_km:
                    best_km = dist
                    best = var
    return best


def regional_variation(lat: Optional[float], lon: Optional[float], icao: str = "") -> float:
    """Запас, когда в ``RWY:`` курс 0000 и рядом нет маяка.

    Москва и Санкт-Петербург — около +11° на восток. Иначе грубая оценка
    по долготе, не ноль: ноль здесь значил бы «склонения нет», а не запад.
    """
    prefix = (icao or "").strip().upper()[:2]
    if prefix in ("UU", "UL", "UW", "UM"):
        return 11.0
    if lat is not None and lon is not None and 54.0 <= lat <= 62.0 and 27.0 <= lon <= 42.0:
        return 11.0
    if lat is None or lon is None:
        return 11.0
    estimate = (lon - 5.0) * 0.25
    if abs(estimate) < 0.5:
        estimate = 0.5 if lon >= 0.0 else -0.5
    return max(-30.0, min(30.0, estimate))


def resolve_variation(
    records: Sequence[CifpRunway],
    *,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    icao: str = "",
    nav_paths: Sequence[Path] = (),
) -> float:
    """Склонение: пара порогов, затем маяк, затем район. Ноль из ``RWY:0000`` не возвращается."""
    runway = variation_from_runways(records)
    if runway is not None and abs(runway) >= 0.5:
        return runway
    radio = variation_from_nav(nav_paths, lat, lon)
    if radio is not None and abs(radio) >= 0.5:
        return radio
    return regional_variation(lat, lon, icao)


def runway_ends_from_records(
    airport: str,
    records: Sequence[CifpRunway],
    elevation_ft: float,
    mag_var_deg: float = 0.0,
) -> dict[tuple[str, str], RunwayEnd]:
    """Пороги из ``RWY:``. Пара концов даёт истинный курс, одиночный — магнитный плюс склонение."""
    located = {
        rec.ident: rec for rec in records
        if rec.lat is not None and rec.lon is not None
    }
    ends: dict[tuple[str, str], RunwayEnd] = {}
    for ident, rec in located.items():
        other = located.get(opposite_runway(ident))
        if other is not None and other.lat is not None and other.lon is not None:
            heading = bearing_deg(rec.lat, rec.lon, other.lat, other.lon)
        elif rec.bearing_deg is not None:
            heading = rec.bearing_deg if rec.bearing_true else (rec.bearing_deg + mag_var_deg) % 360.0
        else:
            continue
        tch = rec.tch_ft if rec.tch_ft is not None else DEFAULT_TCH_FT
        ends[(airport, ident)] = RunwayEnd(
            airport, ident, rec.lat, rec.lon, heading % 360.0, elevation_ft, tch,
        )
    return ends


def load_airport(
    icao: str,
    cifp_path: Path,
    *,
    fix_paths: Sequence[Path] = (),
    nav_paths: Sequence[Path] = (),
    apt_paths: Sequence[Path] = (),
    runway_table: Optional[Path] = None,
    mag_var_deg: float = 0.0,
) -> tuple[list[ProcedureLeg], FixBook, dict[tuple[str, str], RunwayEnd]]:
    """Участки одного аэродрома, точки, которые они называют, и пороги."""
    icao = icao.upper()
    text = Path(cifp_path).read_text(encoding="utf-8-sig", errors="replace")
    legs, rwy_records = parse_cifp_records(text, icao)
    legs = [leg for leg in legs if leg.airport == icao]
    book = FixBook()
    wanted = wanted_idents(legs)
    for path in nav_paths:
        take_navaids(path, book, wanted)
    for path in fix_paths:
        take_fixes(path, book, wanted)
    runways: dict[tuple[str, str], RunwayEnd] = {}
    if runway_table is not None:
        for key, end in load_runway_table(runway_table).items():
            if key[0] == icao:
                runways[key] = end
    for path in apt_paths:
        scanned = scan_airport_runways(path, icao)
        if not scanned:
            continue
        _elev, ends = scanned
        runways = {(end.airport, end.ident): end for end in ends}
    by_ident = {rec.ident: rec for rec in rwy_records}
    if runways:
        elev = next(iter(runways.values())).elevation_ft
        for key, end in list(runways.items()):
            rec = by_ident.get(end.ident)
            if rec is not None and rec.tch_ft is not None:
                runways[key] = replace(end, tch_ft=rec.tch_ft)
        for key, end in runway_ends_from_records(icao, rwy_records, elev, mag_var_deg).items():
            runways.setdefault(key, end)
    else:
        runways = runway_ends_from_records(icao, rwy_records, 0.0, mag_var_deg)
    for end in runways.values():
        index_runway(book, end)
    return legs, book, runways
