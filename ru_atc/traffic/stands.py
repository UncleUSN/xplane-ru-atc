"""Назначение стоянок AI-борту по классу ВС и авиакомпании.

Стоянки берутся из apt.dat (ряды 1300/1301): тип ``gate`` / ``tie-down`` /
``misc``, класс размаха A–F, допустимые типы и иногда коды авиакомпаний.
Ручные группы терминалов лежат в ``data/traffic/stands/<ICAO>.yaml`` и
важнее кодов из 1301. Нет файла или в apt.dat нет указанного номера —
аэропорт всё равно назначает стоянку по оставшимся правилам.

Прилёт бронирует стоянку заранее, пока борт ещё на заходе или рулит.
Вылет держит стартовую, пока не закончит буксировку и не уйдёт в руление.
Игрок на стоянке или рядом с ней занимает её так же, как AI: чужой борт
туда не ставится и не появляется.

В шлюзовом apt.dat у гейтов часто стоят шаблонные коды 1301 (BAW, AFR, KLM)
без российских компаний. Если запрошенной авиакомпании нет ни на одной
стоянке аэродрома, такие коды не отправляют борт в запас: стоянка
выбирается как общая, с приоритетом наименьшего подходящего класса.
Близкие и MARS-позиции одной стоянки взаимно блокируются. Пассажирский
лайнер не ставится на грузовой перрон и площадки общего назначения.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ..airspace import haversine_km
from ..config import resolve_path
from ..navdata.parse_apt import AptStand, equipment_fits, width_fits
from .airlines import load_airlines
from .performance import load_performance
from .pilot import PilotPhase, Stand

log = logging.getLogger(__name__)

BASE_AIRPORTS = ("UUEE", "UUDD", "UUWW", "ULLI")
PLAYER_IDENT = "player"
DEFAULT_PLAYER_RADIUS_M = 25.0
# Соседние независимые гейты обычно в 32–48 м. Пары MARS и вторые позиции
# одной стоянки на реальном apt.dat лежат в 2–24 м.
DEFAULT_CONFLICT_RADIUS_M = 25.0
# Ключ стоянки: имя в apt.dat не уникально (у UUDD две «90» и три «Ramp»).
_WIDTH_ORDER = "ABCDEF"
_RAMP_RANK = {"gate": 0, "tie-down": 1, "tie_down": 1, "misc": 2, "hangar": 3}
_PASSENGER_RAMPS = frozenset({"gate", "tie-down", "tie_down", "misc"})
_SKIP_OPERATIONS = frozenset({"cargo", "general_aviation", "military"})
_CARGO_NAME = re.compile(r"cargo", re.IGNORECASE)
_WILDCARD_AIRLINE = "*"
_ICAO = re.compile(r"^[A-Z0-9]{3,7}$")
_AIRLINE = re.compile(r"^[A-Z0-9]{3}$")
_TYPE = re.compile(r"^[A-Z0-9]{2,4}$")
_LEADING_NUM = re.compile(r"^(\d+)")
_ROOT_FIELDS = frozenset({
    "icao", "player_radius_m", "terminals", "rules", "exclude",
})
_GROUP_FIELDS = frozenset({"names", "prefixes", "ranges", "patterns"})
_RULE_FIELDS = frozenset({"airlines", "terminals", "types", "stands"})
_EXCLUDE_FIELDS = frozenset({"names", "prefixes", "ranges", "patterns", "operations"})

# Размах по Doc 8643, если тип есть в справочнике характеристик или рядом с ним.
_TYPE_WIDTH = {
    "CRJ2": "B",
    "E170": "C", "E190": "C", "E195": "C", "SU95": "C",
    "A319": "C", "A320": "C", "A20N": "C", "A321": "C", "A21N": "C",
    "B738": "C", "B38M": "C",
    "AT72": "C", "AT76": "C",
    "B763": "D", "A310": "D",
    "A333": "E", "A340": "E", "B772": "E", "B77W": "E",
}
_KIND_WIDTH = {
    "regional": "C",
    "narrow": "C",
    "wide": "E",
    "turboprop": "C",
}
_KIND_EQUIPMENT = {
    "regional": "jets",
    "narrow": "jets",
    "wide": "heavy",
    "turboprop": "turboprops",
}
_TYPE_EQUIPMENT = {
    "CRJ2": "jets",
    "AT72": "turboprops",
    "AT76": "turboprops",
    "A310": "heavy",
    "A333": "heavy",
    "A340": "heavy",
    "B763": "heavy",
    "B772": "heavy",
    "B77W": "heavy",
}

_HOLD_DEPARTURE = frozenset({PilotPhase.PARKED, PilotPhase.PUSHBACK})
_HOLD_ARRIVAL_RESERVE = frozenset({
    PilotPhase.PARKED,
    PilotPhase.PUSHBACK,
    PilotPhase.TAXI_OUT,
    PilotPhase.LINEUP,
    PilotPhase.TAKEOFF,
    PilotPhase.CLIMB,
    PilotPhase.CRUISE,
    PilotPhase.DESCENT,
    PilotPhase.APPROACH,
    PilotPhase.LANDING,
    PilotPhase.TAXI_IN,
})
_HOLD_ARRIVAL_OCCUPY = frozenset({PilotPhase.ARRIVED})


@dataclass(frozen=True, slots=True)
class StandKey:
    """Устойчивый ключ стоянки внутри одного аэропорта."""

    index: int
    name: str
    lat: float
    lon: float


@dataclass(frozen=True, slots=True)
class StandGroup:
    """Именованная группа: терминал или исключение."""

    name: str
    names: tuple[str, ...] = ()
    prefixes: tuple[str, ...] = ()
    ranges: tuple[tuple[int, int], ...] = ()
    patterns: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StandRule:
    """Кому какая группа. Пустой ``types`` — любой тип компании."""

    airlines: tuple[str, ...]
    terminals: tuple[str, ...]
    types: tuple[str, ...] = ()
    stands: StandGroup | None = None


@dataclass(frozen=True, slots=True)
class AirportStandOverrides:
    """Разобранный ``data/traffic/stands/<ICAO>.yaml``."""

    icao: str
    player_radius_m: float
    terminals: dict[str, StandGroup]
    rules: tuple[StandRule, ...]
    exclude: StandGroup | None = None
    exclude_operations: tuple[str, ...] = ()
    source: str = ""


@dataclass
class _Hold:
    ident: str
    reserved: bool


@dataclass
class StandAllocator:
    """Занятость стоянок одного аэродрома и подбор свободной."""

    icao: str
    stands: tuple[AptStand, ...]
    overrides: AirportStandOverrides | None = None
    player_radius_m: float = DEFAULT_PLAYER_RADIUS_M
    conflict_radius_m: float = DEFAULT_CONFLICT_RADIUS_M
    _holds: dict[int, _Hold] = field(default_factory=dict)
    _by_ident: dict[str, set[int]] = field(default_factory=dict)
    _player: tuple[float, float] | None = None
    _resolved: dict[str, tuple[int, ...]] = field(default_factory=dict)
    _conflicts: dict[int, tuple[int, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.icao = (self.icao or "").strip().upper()
        self.stands = tuple(self.stands)
        if self.overrides is not None:
            self.player_radius_m = float(self.overrides.player_radius_m)
            self._resolved = {
                name: tuple(self._match_group(group))
                for name, group in self.overrides.terminals.items()
            }
            missing = [
                name for name, indexes in self._resolved.items() if not indexes
            ]
            if missing:
                log.info(
                    "%s: в apt.dat нет стоянок терминалов %s — группы пропущены",
                    self.icao, ", ".join(missing),
                )
        self._conflicts = self._build_conflicts()

    @classmethod
    def from_airport(cls, airport, overrides: AirportStandOverrides | None = None,
                     *, load_overrides: bool = True) -> "StandAllocator":
        icao = str(getattr(airport, "icao", "") or "").upper()
        stands = tuple(getattr(airport, "stands", ()) or ())
        if overrides is None and load_overrides and icao:
            overrides = load_stand_overrides(icao)
        return cls(icao=icao, stands=stands, overrides=overrides)

    @classmethod
    def from_stands(cls, icao: str, stands, overrides: AirportStandOverrides | None = None,
                    *, load_overrides: bool = True) -> "StandAllocator":
        code = str(icao or "").strip().upper()
        if overrides is None and load_overrides and code:
            overrides = load_stand_overrides(code)
        return cls(icao=code, stands=tuple(stands), overrides=overrides)

    def key_of(self, stand: AptStand) -> StandKey:
        index = self._index_of(stand)
        return StandKey(index, stand.name, stand.lat, stand.lon)

    def stand_at(self, index: int) -> AptStand:
        return self.stands[index]

    def find(self, name: str = "", lat: float | None = None,
             lon: float | None = None) -> AptStand | None:
        """Стоянка по координатам плана, иначе первое совпадение имени."""
        if lat is not None and lon is not None:
            best = None
            best_m = 8.0
            for stand in self.stands:
                dist = _meters(lat, lon, stand.lat, stand.lon)
                if dist <= best_m:
                    best_m = dist
                    best = stand
            if best is not None:
                return best
        want = str(name or "").strip()
        if not want:
            return None
        for stand in self.stands:
            if stand.name == want:
                return stand
        return None

    def set_player(self, lat: float | None, lon: float | None, *,
                   on_ground: bool = True) -> None:
        """Позиция игрока. В воздухе стоянки не занимает."""
        if not on_ground or lat is None or lon is None:
            self._player = None
            return
        self._player = (float(lat), float(lon))

    def player_blocks(self, stand: AptStand) -> bool:
        if self._player is None:
            return False
        return _meters(self._player[0], self._player[1], stand.lat, stand.lon) <= self.player_radius_m

    def holder(self, stand: AptStand | int) -> str | None:
        index = stand if isinstance(stand, int) else self._index_of(stand)
        hold = self._holds.get(index)
        if hold is not None:
            return hold.ident
        if self.player_blocks(self.stands[index]):
            return PLAYER_IDENT
        return self._conflict_holder(index)

    def is_free(self, stand: AptStand | int, *, ignore: str = "") -> bool:
        index = stand if isinstance(stand, int) else self._index_of(stand)
        hold = self._holds.get(index)
        if hold is not None and hold.ident != ignore:
            return False
        if ignore != PLAYER_IDENT and self.player_blocks(self.stands[index]):
            return False
        if self._conflict_holder(index, ignore=ignore) is not None:
            return False
        return True

    def occupy(self, ident: str, stand: AptStand, *, reserved: bool = False) -> None:
        """Занять или забронировать стоянку. Чужая занятость — ``ValueError``."""
        code = _ident(ident)
        index = self._index_of(stand)
        if not self.is_free(index, ignore=code):
            holder = self.holder(index) or "?"
            raise ValueError(f"стоянка {stand.name} уже занята бортом {holder}")
        self._release_index(index)
        self._holds[index] = _Hold(code, reserved)
        self._by_ident.setdefault(code, set()).add(index)

    def reserve(self, ident: str, stand: AptStand) -> None:
        self.occupy(ident, stand, reserved=True)

    def release(self, ident: str, stand: AptStand | None = None) -> None:
        code = _ident(ident)
        if stand is None:
            for index in list(self._by_ident.get(code, ())):
                self._release_index(index)
            return
        index = self._index_of(stand)
        hold = self._holds.get(index)
        if hold is not None and hold.ident == code:
            self._release_index(index)

    def release_departure(self, ident: str) -> None:
        """Вылет закончил буксировку: стартовая свободна, бронь прилёта остаётся."""
        code = _ident(ident)
        for index in list(self._by_ident.get(code, ())):
            hold = self._holds.get(index)
            if hold is not None and not hold.reserved:
                self._release_index(index)

    def assign_arrival(self, ident: str, *, airline: str = "", icao_type: str = "",
                       reserve: bool = True) -> AptStand | None:
        """Стоянка прилёта. ``None`` — свободной подходящей нет."""
        stand = self.pick(airline=airline, icao_type=icao_type, ignore=ident)
        if stand is None:
            return None
        if reserve:
            self.reserve(ident, stand)
        return stand

    def assign_departure(self, ident: str, *, airline: str = "", icao_type: str = "",
                         occupy: bool = True, accept=None) -> AptStand | None:
        """Стартовая стоянка вылета. ``None`` — свободной подходящей нет."""
        stand = self.pick(
            airline=airline, icao_type=icao_type, ignore=ident, accept=accept,
        )
        if stand is None:
            return None
        if occupy:
            self.occupy(ident, stand, reserved=False)
        return stand

    def pick(self, *, airline: str = "", icao_type: str = "",
             ignore: str = "", accept=None) -> AptStand | None:
        """Свободная стоянка без брони. Порядок: YAML, 1301, общие, запас.

        Если кода компании нет ни на одной стоянке аэродрома, чужие коды 1301
        не понижают гейт: он идёт в общий пул вместе со стоянками без кодов.
        ``accept`` — дополнительный фильтр (например, дальняя от игрока).
        """
        airline_code = _airline_code(airline)
        width, equipment = aircraft_fit(icao_type)
        pools = self._candidate_pools(airline_code, icao_type)
        for pool in pools:
            chosen = self._best(
                pool, width, equipment, ignore=ignore, accept=accept,
            )
            if chosen is not None:
                return chosen
        return None

    def bind_pilot(self, pilot) -> None:
        """Закрепить стоянки уже собранного плана. Конфликт не роняет менеджер."""
        plan = pilot.plan
        ident = plan.ident
        phase = pilot.phase
        try:
            if phase in _HOLD_DEPARTURE:
                stand = self.find(plan.stand.name, plan.stand.lat, plan.stand.lon)
                if stand is not None and self.is_free(stand, ignore=ident):
                    self.occupy(ident, stand, reserved=False)
            arrival = self.find(
                plan.arrival_stand.name, plan.arrival_stand.lat, plan.arrival_stand.lon,
            )
            if arrival is None:
                return
            if phase in _HOLD_ARRIVAL_OCCUPY:
                if self.is_free(arrival, ignore=ident):
                    self.occupy(ident, arrival, reserved=False)
            elif phase in _HOLD_ARRIVAL_RESERVE:
                same = (
                    phase in _HOLD_DEPARTURE
                    and plan.stand.name == plan.arrival_stand.name
                    and abs(plan.stand.lat - plan.arrival_stand.lat) < 1e-7
                    and abs(plan.stand.lon - plan.arrival_stand.lon) < 1e-7
                )
                if same:
                    return
                if self.is_free(arrival, ignore=ident):
                    self.reserve(ident, arrival)
        except (ValueError, IndexError):
            log.info("стоянка борта %s не закреплена", ident)

    def sync_pilot(self, pilot) -> None:
        """Обновить бронь после шага: вылет освобождает стоянку, прилёт садится."""
        ident = pilot.plan.ident
        phase = pilot.phase
        if phase not in _HOLD_DEPARTURE:
            self.release_departure(ident)
        arrival = self.find(
            pilot.plan.arrival_stand.name,
            pilot.plan.arrival_stand.lat,
            pilot.plan.arrival_stand.lon,
        )
        if arrival is None:
            return
        if phase in _HOLD_ARRIVAL_OCCUPY:
            if self.is_free(arrival, ignore=ident):
                self.occupy(ident, arrival, reserved=False)
        elif phase in _HOLD_ARRIVAL_RESERVE:
            held = self._by_ident.get(ident, set())
            index = self._index_of(arrival)
            if index not in held and self.is_free(arrival, ignore=ident):
                self.reserve(ident, arrival)

    def terminal_names(self, terminal: str) -> tuple[str, ...]:
        indexes = self._resolved.get(str(terminal or "").strip(), ())
        return tuple(self.stands[i].name for i in indexes)

    def terminal_of(self, stand: AptStand) -> str:
        index = self._index_of(stand)
        for name, indexes in self._resolved.items():
            if index in indexes:
                return name
        return ""

    def _candidate_pools(self, airline: str, icao_type: str) -> list[list[int]]:
        preferred: list[int] = []
        coded: list[int] = []
        common: list[int] = []
        fallback: list[int] = []
        rule_indexes = self._rule_indexes(airline, icao_type)
        # Шаблонные BAW/AFR/KLM без российской компании не должны запирать
        # гейты класса C в низком fallback, пока «общие» — только D/E/F и Cargo.
        honor_codes = self._airport_has_airline_code(airline)
        passenger: list[int] = []
        for index, stand in enumerate(self.stands):
            if not self._usable(stand, passenger=True):
                continue
            passenger.append(index)
            if index in rule_indexes:
                preferred.append(index)
                continue
            if honor_codes and airline and stand.airlines and airline in stand.airlines:
                coded.append(index)
                continue
            if not stand.airlines or not honor_codes:
                common.append(index)
                continue
            fallback.append(index)
        # Пассажирскому лайнеру не отдаём Cargo, GA и ангар: лучше None.
        return [preferred, coded, common, fallback, passenger]

    def _airport_has_airline_code(self, airline: str) -> bool:
        if not airline:
            return False
        return any(airline in stand.airlines for stand in self.stands)

    def _rule_indexes(self, airline: str, icao_type: str) -> set[int]:
        if self.overrides is None or not airline:
            return set()
        kind = str(icao_type or "").strip().upper()
        specific: set[int] = set()
        wildcard: set[int] = set()
        for rule in self.overrides.rules:
            matched_specific = airline in rule.airlines
            matched_wildcard = _WILDCARD_AIRLINE in rule.airlines
            if not matched_specific and not matched_wildcard:
                continue
            if rule.types and kind not in rule.types:
                continue
            found: set[int] = set()
            for terminal in rule.terminals:
                found.update(self._resolved.get(terminal, ()))
            if rule.stands is not None:
                found.update(self._match_group(rule.stands))
            if matched_specific:
                specific.update(found)
            elif matched_wildcard:
                wildcard.update(found)
        return specific or wildcard

    def _best(self, indexes: list[int], width: str, equipment: str,
              *, ignore: str, accept=None) -> AptStand | None:
        ranked: list[tuple] = []
        for index in indexes:
            stand = self.stands[index]
            if not self.is_free(index, ignore=ignore):
                continue
            if not width_fits(stand.width, width):
                continue
            if equipment and not equipment_fits(stand.equipment, equipment):
                continue
            if accept is not None and not accept(stand):
                continue
            ranked.append((_rank(stand, width), index))
        if not ranked:
            return None
        ranked.sort()
        return self.stands[ranked[0][1]]

    def _usable(self, stand: AptStand, *, passenger: bool) -> bool:
        if self._excluded(stand):
            return False
        ramp = (stand.ramp_type or "").strip().lower()
        if passenger and ramp not in _PASSENGER_RAMPS:
            return False
        operations = (stand.operations or "").strip().lower()
        if passenger and operations in _SKIP_OPERATIONS:
            return False
        # В UUWW у стоянок «Cargo» в шлюзовом apt.dat ошибочно стоит airline.
        if passenger and _CARGO_NAME.search(stand.name or ""):
            return False
        if self.overrides and operations and operations in self.overrides.exclude_operations:
            return False
        return True

    def _excluded(self, stand: AptStand) -> bool:
        if self.overrides is None or self.overrides.exclude is None:
            return False
        return self._index_of(stand) in set(self._match_group(self.overrides.exclude))

    def _match_group(self, group: StandGroup) -> list[int]:
        found: list[int] = []
        seen: set[int] = set()
        compiled = [_compile_pattern(item) for item in group.patterns]
        for index, stand in enumerate(self.stands):
            name = stand.name.strip()
            if not name:
                continue
            hit = False
            if name in group.names:
                hit = True
            elif any(name.startswith(prefix) for prefix in group.prefixes):
                hit = True
            elif _in_ranges(name, group.ranges):
                hit = True
            elif any(pattern.fullmatch(name) for pattern in compiled):
                hit = True
            if hit and index not in seen:
                seen.add(index)
                found.append(index)
        return found

    def _index_of(self, stand: AptStand) -> int:
        for index, item in enumerate(self.stands):
            if item is stand:
                return index
        for index, item in enumerate(self.stands):
            if (item.name == stand.name and item.lat == stand.lat
                    and item.lon == stand.lon):
                return index
        raise IndexError(f"стоянка {stand.name} не из этого аэродрома")

    def _release_index(self, index: int) -> None:
        hold = self._holds.pop(index, None)
        if hold is None:
            return
        owned = self._by_ident.get(hold.ident)
        if owned is not None:
            owned.discard(index)
            if not owned:
                self._by_ident.pop(hold.ident, None)

    def _build_conflicts(self) -> dict[int, tuple[int, ...]]:
        radius = float(self.conflict_radius_m)
        found: dict[int, list[int]] = {index: [] for index in range(len(self.stands))}
        for left in range(len(self.stands)):
            a = self.stands[left]
            for right in range(left + 1, len(self.stands)):
                b = self.stands[right]
                if _meters(a.lat, a.lon, b.lat, b.lon) <= radius:
                    found[left].append(right)
                    found[right].append(left)
        return {index: tuple(neighbors) for index, neighbors in found.items()}

    def _conflict_holder(self, index: int, *, ignore: str = "") -> str | None:
        """Кто держит близкую MARS-позицию. Свой же борт на соседе тоже блок."""
        for other in self._conflicts.get(index, ()):
            hold = self._holds.get(other)
            if hold is not None:
                return hold.ident
            if ignore != PLAYER_IDENT and self.player_blocks(self.stands[other]):
                return PLAYER_IDENT
        return None


_CACHE: dict[str, AirportStandOverrides | None] = {}


def stands_dir() -> Path:
    return resolve_path("data/traffic/stands")


def stand_overrides_path(icao: str) -> Path:
    return stands_dir() / f"{str(icao or '').strip().upper()}.yaml"


def load_stand_overrides(icao: str, path: Path | str | None = None) -> AirportStandOverrides | None:
    """Переопределения аэропорта. Нет файла — ``None``, битый файл — ``ValueError``."""
    code = str(icao or "").strip().upper()
    if path is None:
        if code in _CACHE:
            return _CACHE[code]
        file = stand_overrides_path(code)
        if not file.is_file():
            _CACHE[code] = None
            return None
        loaded = read_stand_overrides(file)
        _CACHE[code] = loaded
        return loaded
    return read_stand_overrides(Path(path))


def read_stand_overrides(path: Path) -> AirportStandOverrides:
    """Разобрать YAML. Ошибка — ``ValueError`` по-русски."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"стоянки: файл не в UTF-8: {path}") from exc
    except OSError as exc:
        raise ValueError(f"стоянки: файл не читается: {path}") from exc
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"стоянки: неверный YAML ({path.name})") from exc
    if not isinstance(raw, dict):
        raise ValueError("стоянки: корень — объект YAML")
    unknown = set(raw) - _ROOT_FIELDS
    if unknown:
        raise ValueError(f"стоянки: неизвестное поле {sorted(unknown)[0]}")
    icao = str(raw.get("icao") or path.stem).strip().upper()
    if not _ICAO.fullmatch(icao):
        raise ValueError(f"стоянки: ICAO {icao!r} не годится")
    if path.stem.upper() != icao:
        raise ValueError(f"стоянки: ICAO {icao} не совпадает с именем {path.name}")
    radius = raw.get("player_radius_m", DEFAULT_PLAYER_RADIUS_M)
    player_radius = _radius(radius)
    terminals_raw = raw.get("terminals")
    if terminals_raw is None:
        terminals_raw = {}
    if not isinstance(terminals_raw, dict):
        raise ValueError(f"{icao}: terminals — объект групп")
    terminals = {
        str(name).strip(): _group(icao, str(name).strip(), item)
        for name, item in terminals_raw.items()
    }
    if any(not name for name in terminals):
        raise ValueError(f"{icao}: пустое имя терминала")
    rules = tuple(_rule(icao, item, terminals) for item in _rules_list(icao, raw.get("rules")))
    exclude = None
    exclude_ops: tuple[str, ...] = ()
    if raw.get("exclude") is not None:
        exclude, exclude_ops = _exclude(icao, raw.get("exclude"))
    return AirportStandOverrides(
        icao=icao,
        player_radius_m=player_radius,
        terminals=terminals,
        rules=rules,
        exclude=exclude,
        exclude_operations=exclude_ops,
        source=str(path),
    )


def list_stand_override_files(directory: Path | str | None = None) -> tuple[Path, ...]:
    root = Path(directory) if directory is not None else stands_dir()
    if not root.is_dir():
        return ()
    return tuple(sorted(root.glob("*.yaml")))


def validate_stand_overrides_dir(directory: Path | str | None = None) -> tuple[AirportStandOverrides, ...]:
    """Проверить все YAML в каталоге. Нужен тестам и загрузке при старте."""
    loaded = []
    for path in list_stand_override_files(directory):
        loaded.append(read_stand_overrides(path))
    return tuple(loaded)


def aircraft_width_code(icao_type: str) -> str:
    """Класс размаха A–F для подбора стоянки 1301."""
    kind = str(icao_type or "").strip().upper()
    if kind in _TYPE_WIDTH:
        return _TYPE_WIDTH[kind]
    try:
        perf = load_performance().get(kind) if kind else None
    except Exception:
        perf = None
    if perf is not None:
        return _KIND_WIDTH.get(perf.kind, "C")
    return "C"


def aircraft_equipment(icao_type: str) -> str:
    """Тип стоянки apt.dat: ``heavy`` / ``jets`` / ``turboprops`` / ``props``."""
    kind = str(icao_type or "").strip().upper()
    if kind in _TYPE_EQUIPMENT:
        return _TYPE_EQUIPMENT[kind]
    try:
        perf = load_performance().get(kind) if kind else None
    except Exception:
        perf = None
    if perf is not None:
        return _KIND_EQUIPMENT.get(perf.kind, "jets")
    return "jets"


def aircraft_fit(icao_type: str) -> tuple[str, str]:
    return aircraft_width_code(icao_type), aircraft_equipment(icao_type)


def as_pilot_stand(stand: AptStand) -> Stand:
    """Точка плана пилота из стоянки apt.dat."""
    return Stand(stand.lat, stand.lon, stand.heading, stand.name)


def airline_icao(code: str) -> str:
    """ICAO компании по ICAO, IATA или алиасу. Неизвестное — пустая строка или сам код."""
    raw = str(code or "").strip()
    if not raw:
        return ""
    try:
        found = load_airlines().get(raw)
    except Exception:
        found = None
    if found is not None:
        return found.icao
    upper = raw.upper()
    return upper if _AIRLINE.fullmatch(upper) else ""


def _rank(stand: AptStand, width: str) -> tuple:
    cap = (stand.width or "").strip().upper()
    need = (width or "").strip().upper()
    if cap in _WIDTH_ORDER and need in _WIDTH_ORDER:
        excess = _WIDTH_ORDER.index(cap) - _WIDTH_ORDER.index(need)
    elif not cap:
        excess = 6
    else:
        excess = 5
    ramp = _RAMP_RANK.get((stand.ramp_type or "").strip().lower(), 4)
    return (excess, ramp, stand.name, stand.lat, stand.lon)


def _meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return haversine_km(lat1, lon1, lat2, lon2) * 1000.0


def _ident(value: str) -> str:
    code = str(value or "").strip()
    if not code:
        raise ValueError("стоянка: пустой id борта")
    return code


def _airline_code(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    resolved = airline_icao(raw)
    return resolved or raw.upper()


def _radius(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("стоянки: player_radius_m — число метров")
    number = float(value)
    if number != number or not 5.0 <= number <= 200.0:
        raise ValueError("стоянки: player_radius_m вне 5..200")
    return number


def _rules_list(icao: str, raw) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{icao}: rules — список")
    return raw


def _group(icao: str, name: str, item) -> StandGroup:
    if not name:
        raise ValueError(f"{icao}: пустое имя группы")
    if not isinstance(item, dict):
        raise ValueError(f"{icao}: группа {name} — объект")
    unknown = set(item) - _GROUP_FIELDS
    if unknown:
        raise ValueError(f"{icao}: {name}: неизвестное поле {sorted(unknown)[0]}")
    names = _string_list(icao, f"{name}.names", item.get("names"))
    prefixes = _string_list(icao, f"{name}.prefixes", item.get("prefixes"))
    patterns = _string_list(icao, f"{name}.patterns", item.get("patterns"))
    ranges = _ranges(icao, f"{name}.ranges", item.get("ranges"))
    if not (names or prefixes or ranges or patterns):
        raise ValueError(f"{icao}: группа {name} пустая")
    for pattern in patterns:
        _compile_pattern(pattern)
    return StandGroup(name, names, prefixes, ranges, patterns)


def _rule(icao: str, item, terminals: dict[str, StandGroup]) -> StandRule:
    if not isinstance(item, dict):
        raise ValueError(f"{icao}: правило — объект")
    unknown = set(item) - _RULE_FIELDS
    if unknown:
        raise ValueError(f"{icao}: правило: неизвестное поле {sorted(unknown)[0]}")
    airlines = tuple(_airline_token(icao, code) for code in _string_list(icao, "rules.airlines", item.get("airlines")))
    if not airlines:
        raise ValueError(f"{icao}: правило без airlines")
    groups = tuple(_string_list(icao, "rules.terminals", item.get("terminals")))
    for terminal in groups:
        if terminal not in terminals:
            raise ValueError(f"{icao}: правило ссылается на неизвестный терминал {terminal}")
    types = tuple(_type_token(icao, code) for code in _string_list(icao, "rules.types", item.get("types")))
    stands = None
    if item.get("stands") is not None:
        stands = _group(icao, "rules.stands", item.get("stands"))
    if not groups and stands is None:
        raise ValueError(f"{icao}: правило без terminals и stands")
    return StandRule(airlines=airlines, terminals=groups, types=types, stands=stands)


def _exclude(icao: str, item) -> tuple[StandGroup | None, tuple[str, ...]]:
    if not isinstance(item, dict):
        raise ValueError(f"{icao}: exclude — объект")
    unknown = set(item) - _EXCLUDE_FIELDS
    if unknown:
        raise ValueError(f"{icao}: exclude: неизвестное поле {sorted(unknown)[0]}")
    operations = tuple(
        token.strip().lower()
        for token in _string_list(icao, "exclude.operations", item.get("operations"))
    )
    group_fields = {key: item.get(key) for key in _GROUP_FIELDS if item.get(key)}
    group = _group(icao, "exclude", group_fields) if group_fields else None
    return group, operations


def _string_list(icao: str, field: str, raw) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise ValueError(f"{icao}: {field} — список строк")
    out = []
    seen = set()
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            raise ValueError(f"{icao}: {field} — строка или номер")
        text = str(item).strip()
        if not text:
            raise ValueError(f"{icao}: {field} — пустая строка")
        if text in seen:
            continue
        seen.add(text)
        out.append(text)
    return tuple(out)


def _ranges(icao: str, field: str, raw) -> tuple[tuple[int, int], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{icao}: {field} — список диапазонов")
    out = []
    for item in raw:
        if isinstance(item, dict):
            start, end = item.get("from"), item.get("to")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            start, end = item
        else:
            raise ValueError(f"{icao}: {field} — пара [от, до]")
        try:
            lo = int(start)
            hi = int(end)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{icao}: {field} — целые номера") from exc
        if lo > hi:
            lo, hi = hi, lo
        if lo < 0:
            raise ValueError(f"{icao}: {field} — отрицательный номер")
        out.append((lo, hi))
    return tuple(out)


def _airline_token(icao: str, value: str) -> str:
    code = str(value or "").strip().upper()
    if code == _WILDCARD_AIRLINE:
        return code
    if not _AIRLINE.fullmatch(code):
        raise ValueError(f"{icao}: код авиакомпании {value!r} — 3 символа")
    return code


def _type_token(icao: str, value: str) -> str:
    code = str(value or "").strip().upper()
    if not _TYPE.fullmatch(code):
        raise ValueError(f"{icao}: тип ВС {value!r} не годится")
    return code


def _in_ranges(name: str, ranges: tuple[tuple[int, int], ...]) -> bool:
    match = _LEADING_NUM.match(name.strip())
    if match is None:
        return False
    number = int(match.group(1))
    return any(lo <= number <= hi for lo, hi in ranges)


def _compile_pattern(pattern: str) -> re.Pattern:
    text = str(pattern or "").strip()
    if not text:
        raise ValueError("стоянки: пустой шаблон")
    # YAML пишет glob: ``85*``, ``*Ramp*``. Звёздочка — любые знаки имени.
    escaped = re.escape(text).replace(r"\*", ".*").replace(r"\?", ".")
    try:
        return re.compile(escaped, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"стоянки: шаблон {pattern!r} не разбирается") from exc
