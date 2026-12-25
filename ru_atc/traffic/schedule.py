"""Расписания и плотность трафика по времени суток.

Офлайн-профили лежат в ``data/traffic/schedules/<ICAO>.yaml``.
Нет файла аэропорта — берётся ``default.yaml``, ICAO подставляется
из запроса. Живых лицензируемых источников нет: веса правдоподобные.

Час суток считается по местному времени аэропорта. На вход можно
дать ``local_time_sec`` (секунды от местной полуночи) или
``zulu_time_sec`` плюс ``utc_offset_hours`` профиля.

Генератор детерминирован при фиксированном ``seed``: ``random.Random(seed)``.
Плотность ``0`` даёт ноль рейсов, ``100`` — базовый профиль, ``200`` —
удвоенную интенсивность. Значение вне ``0..200`` загрузчик конфига
и генератор ограничивают диапазоном. Дробный процент округляется
до целого; любое строго положительное значение меньше половины
процента даёт ``1``, чтобы трафик не выключался молча.

Иностранный перевозчик не ставится на внутрироссийский рейс:
оба конца должны быть российскими ICAO. Российская компания
летает и внутри страны, и за рубеж.
"""
from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from ..config import resolve_path
from .airlines import BASE_AIRPORTS, AirlineCatalog, is_russian_carrier, load_airlines

DAY_SEC = 86400.0
DEFAULT_DENSITY_PERCENT = 100
MIN_DENSITY_PERCENT = 0
MAX_DENSITY_PERCENT = 200
FALLBACK_STEM = "default"
FALLBACK_ICAO = "DEFAULT"
_ICAO = re.compile(r"^[A-Z0-9]{4}$")
_AIRLINE = re.compile(r"^[A-Z0-9]{3}$")
_TYPE = re.compile(r"^[A-Z0-9]{2,4}$")
_HAULS = frozenset({"short", "medium", "long"})
_REGIONS = frozenset({"domestic", "international"})
_WIDE = frozenset({"A310", "A333", "A340", "B763", "B772", "B77W"})
_REGIONAL = frozenset({"CRJ2", "SU95", "E170", "E190", "E195", "AT72", "AT76"})
_ROOT_FIELDS = frozenset({
    "icao", "name", "timezone", "utc_offset_hours", "base_movements_per_hour",
    "hourly", "flow", "routes", "airlines", "types",
})
_FLOW_FIELDS = frozenset({"departure_share", "hourly"})
_ROUTE_FIELDS = frozenset({
    "other", "weight", "duration_min", "inbound_bearing_deg",
    "outbound_bearing_deg", "haul", "region",
})
# Номера рейсов, которые уже в воздухе или на земле этого окна, не повторяются.
_ACTIVE_PAD_SEC = 30 * 60
# Соседние государства с ICAO на U. Калининград UMKK — Россия, остальной UM — Беларусь.
_NON_RUSSIAN_U_PREFIXES = ("UA", "UB", "UC", "UD", "UG", "UK", "UT")


@dataclass(frozen=True, slots=True)
class Route:
    """Одно направление: чужой аэродром, вес и геометрия подхода."""

    other: str
    weight: float
    duration_min: int
    inbound_bearing_deg: float
    outbound_bearing_deg: float
    haul: str
    region: str


@dataclass(frozen=True, slots=True)
class ScheduleProfile:
    """Разобранный профиль аэропорта или запасной ``default.yaml``."""

    icao: str
    name: str
    timezone: str
    utc_offset_hours: float
    base_movements_per_hour: float
    hourly: tuple[float, ...]
    departure_share: float
    departure_share_hourly: tuple[float, ...]
    routes: tuple[Route, ...]
    airlines: tuple[tuple[str, float], ...]
    types: dict[str, tuple[tuple[str, float], ...]]
    fallback: bool = False
    source: str = ""

    def hour_multiplier(self, hour: int) -> float:
        return self.hourly[_hour(hour)]

    def departure_share_at(self, hour: int) -> float:
        return self.departure_share_hourly[_hour(hour)]


@dataclass(frozen=True, slots=True)
class Intensity:
    """Целевая интенсивность часа: движения, интервал, доли вылета и прилёта."""

    hour: int
    density_percent: int
    movements_per_hour: float
    interval_sec: float
    departure_share: float
    arrival_share: float
    expected_departures: float
    expected_arrivals: float


@dataclass(frozen=True, slots=True)
class ScheduledFlight:
    """Один запланированный рейс генератора."""

    ident: str
    kind: str
    airline: str
    flight_number: str
    callsign: str
    spoken: str
    icao_type: str
    origin: str
    destination: str
    scheduled_sec: float
    scheduled_hour: int
    duration_min: int
    haul: str
    region: str
    approach_bearing_deg: float
    operator: str
    livery: str | None
    has_livery: bool


_CACHE: dict[str, ScheduleProfile] = {}


def schedules_dir() -> Path:
    return resolve_path("data/traffic/schedules")


def schedule_path(icao: str) -> Path:
    return schedules_dir() / f"{str(icao or '').strip().upper()}.yaml"


def fallback_schedule_path() -> Path:
    return schedules_dir() / f"{FALLBACK_STEM}.yaml"


def clamp_density_percent(value) -> int:
    """Плотность в ``0..200``. Кривое значение — снова ``100``.

    Округление половин вверх: ``0.5`` → ``1``, не банковское ``0``.
    Строго положительное значение ниже ``0.5`` тоже становится ``1``:
    выключает трафик только явный ``0``.
    """
    if isinstance(value, bool) or value is None:
        return DEFAULT_DENSITY_PERCENT
    try:
        number = float(value)
    except (TypeError, ValueError):
        return DEFAULT_DENSITY_PERCENT
    if number != number or math.isinf(number):
        return DEFAULT_DENSITY_PERCENT
    if number < MIN_DENSITY_PERCENT:
        return MIN_DENSITY_PERCENT
    if number > MAX_DENSITY_PERCENT:
        return MAX_DENSITY_PERCENT
    rounded = int(math.floor(number + 0.5))
    if number > 0.0 and rounded == 0:
        return 1
    return rounded


def is_russian_icao(code: str) -> bool:
    """Российский аэродромный ICAO: буква U, без чужих префиксов ``UA``…``UT``."""
    icao = str(code or "").strip().upper()
    if not _ICAO.fullmatch(icao) or not icao.startswith("U"):
        return False
    if icao.startswith("UM") and icao != "UMKK":
        return False
    return not any(icao.startswith(prefix) for prefix in _NON_RUSSIAN_U_PREFIXES)


def is_russian_cabotage(origin: str, destination: str) -> bool:
    """Оба конца во внутрироссийском сообщении."""
    return is_russian_icao(origin) and is_russian_icao(destination)


def normalize_density_percent(value) -> int:
    """То же, что ``clamp_density_percent``: имя для загрузчика конфига."""
    return clamp_density_percent(value)


def local_seconds(
    *,
    local_time_sec: float | None = None,
    zulu_time_sec: float | None = None,
    utc_offset_hours: float = 0.0,
) -> float:
    """Секунды от местной полуночи аэропорта.

    ``local_time_sec`` важнее: это уже местные часы сима.
    Иначе ``zulu_time_sec`` сдвигается на смещение профиля.
    """
    if local_time_sec is not None:
        return _wrap_day(_as_seconds(local_time_sec, "local_time_sec"))
    if zulu_time_sec is not None:
        zulu = _as_seconds(zulu_time_sec, "zulu_time_sec")
        offset = float(utc_offset_hours) * 3600.0
        return _wrap_day(zulu + offset)
    raise ValueError("нужно local_time_sec или zulu_time_sec")


def hour_of_day(
    *,
    local_time_sec: float | None = None,
    zulu_time_sec: float | None = None,
    utc_offset_hours: float = 0.0,
) -> int:
    """Местный час 0..23 по времени сима."""
    seconds = local_seconds(
        local_time_sec=local_time_sec,
        zulu_time_sec=zulu_time_sec,
        utc_offset_hours=utc_offset_hours,
    )
    return int(seconds // 3600) % 24


def intensity_at(
    profile: ScheduleProfile,
    hour: int,
    density_percent=DEFAULT_DENSITY_PERCENT,
) -> Intensity:
    """Интенсивность часа: рейсы/час и средний интервал между событиями."""
    hour = _hour(hour)
    density = clamp_density_percent(density_percent)
    factor = density / 100.0
    movements = profile.base_movements_per_hour * profile.hour_multiplier(hour) * factor
    if movements <= 0.0:
        interval = math.inf
    else:
        interval = 3600.0 / movements
    dep_share = profile.departure_share_at(hour)
    arr_share = 1.0 - dep_share
    return Intensity(
        hour=hour,
        density_percent=density,
        movements_per_hour=movements,
        interval_sec=interval,
        departure_share=dep_share,
        arrival_share=arr_share,
        expected_departures=movements * dep_share,
        expected_arrivals=movements * arr_share,
    )


def load_schedule(icao: str, path: Path | str | None = None) -> ScheduleProfile:
    """Профиль аэропорта. Нет файла — запасной ``default.yaml``."""
    code = str(icao or "").strip().upper()
    if not _ICAO.fullmatch(code):
        raise ValueError(f"расписание: ICAO {icao!r} не годится")
    if path is not None:
        profile = read_schedule(Path(path), catalog=load_airlines())
        if profile.icao not in {code, FALLBACK_ICAO}:
            raise ValueError(f"расписание: ICAO {profile.icao} не совпадает с запросом {code}")
        if profile.icao == FALLBACK_ICAO:
            return replace(profile, icao=code, fallback=True)
        return profile
    cached = _CACHE.get(code)
    if cached is not None:
        return cached
    file = schedule_path(code)
    catalog = load_airlines()
    if file.is_file():
        loaded = read_schedule(file, catalog=catalog)
        _CACHE[code] = loaded
        return loaded
    fallback_file = fallback_schedule_path()
    if not fallback_file.is_file():
        raise ValueError(f"расписание: нет файла {code}.yaml и нет {FALLBACK_STEM}.yaml")
    base = _CACHE.get(FALLBACK_ICAO)
    if base is None:
        base = read_schedule(fallback_file, catalog=catalog, allow_fallback_icao=True)
        _CACHE[FALLBACK_ICAO] = base
    loaded = replace(base, icao=code, fallback=True)
    _CACHE[code] = loaded
    return loaded


def read_schedule(
    path: Path,
    *,
    catalog: AirlineCatalog | None = None,
    allow_fallback_icao: bool = False,
) -> ScheduleProfile:
    """Разобрать YAML. Ошибка — ``ValueError`` по-русски."""
    catalog = catalog if catalog is not None else load_airlines()
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"расписание: файл не в UTF-8: {path}") from exc
    except OSError as exc:
        raise ValueError(f"расписание: файл не читается: {path}") from exc
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"расписание: неверный YAML ({path.name})") from exc
    if not isinstance(raw, dict):
        raise ValueError("расписание: корень — объект YAML")
    unknown = set(raw) - _ROOT_FIELDS
    if unknown:
        raise ValueError(f"расписание: неизвестное поле {sorted(unknown)[0]}")
    icao = str(raw.get("icao") or path.stem).strip().upper()
    fallback_file = path.stem.lower() == FALLBACK_STEM
    if fallback_file or allow_fallback_icao:
        if icao not in {FALLBACK_ICAO, path.stem.upper()}:
            raise ValueError(f"расписание: запасной файл должен иметь icao: {FALLBACK_ICAO}")
        icao = FALLBACK_ICAO
    else:
        if not _ICAO.fullmatch(icao):
            raise ValueError(f"расписание: ICAO {icao!r} не годится")
        if path.stem.upper() != icao:
            raise ValueError(f"расписание: ICAO {icao} не совпадает с именем {path.name}")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{icao}: нужно имя аэропорта")
    timezone = raw.get("timezone")
    if not isinstance(timezone, str) or not timezone.strip():
        raise ValueError(f"{icao}: нужен часовой пояс")
    offset = _offset(icao, raw.get("utc_offset_hours"))
    base = _positive(icao, "base_movements_per_hour", raw.get("base_movements_per_hour"))
    hourly = _hourly_map(icao, "hourly", raw.get("hourly"), lo=0.0, hi=3.0)
    flow_raw = raw.get("flow")
    if not isinstance(flow_raw, dict):
        raise ValueError(f"{icao}: нужен объект flow")
    unknown_flow = set(flow_raw) - _FLOW_FIELDS
    if unknown_flow:
        raise ValueError(f"{icao}: flow: неизвестное поле {sorted(unknown_flow)[0]}")
    dep_share = _share(icao, "flow.departure_share", flow_raw.get("departure_share"))
    if flow_raw.get("hourly") is None:
        dep_hourly = tuple(dep_share for _ in range(24))
    else:
        dep_hourly = _hourly_map(icao, "flow.hourly", flow_raw.get("hourly"), lo=0.05, hi=0.95)
    routes = tuple(_route(icao, item) for item in _routes_list(icao, raw.get("routes")))
    if not routes:
        raise ValueError(f"{icao}: нужен непустой список routes")
    others = [item.other for item in routes]
    if len(set(others)) != len(others):
        raise ValueError(f"{icao}: направление повторяется")
    if icao != FALLBACK_ICAO and icao in others:
        raise ValueError(f"{icao}: маршрут сам на себя")
    _check_route_regions(icao, routes)
    airlines = _weight_map(icao, "airlines", raw.get("airlines"), _AIRLINE)
    types = _types_map(icao, raw.get("types"), airlines)
    _check_catalog(icao, catalog, airlines, types, fallback=(icao == FALLBACK_ICAO))
    if icao in BASE_AIRPORTS:
        missing = [code for code in BASE_AIRPORTS if code != icao and code not in others]
        if missing:
            raise ValueError(f"{icao}: нет взаимных рейсов с " + ", ".join(missing))
    peak = max(hourly[7], hourly[8], hourly[9], hourly[17], hourly[18], hourly[19])
    night = min(hourly[1], hourly[2], hourly[3], hourly[4])
    if peak <= night:
        raise ValueError(f"{icao}: пиковые часы должны быть плотнее ночных")
    return ScheduleProfile(
        icao=icao,
        name=name.strip(),
        timezone=timezone.strip(),
        utc_offset_hours=offset,
        base_movements_per_hour=base,
        hourly=hourly,
        departure_share=dep_share,
        departure_share_hourly=dep_hourly,
        routes=routes,
        airlines=airlines,
        types=types,
        fallback=(icao == FALLBACK_ICAO),
        source=str(path),
    )


def list_schedule_files(directory: Path | str | None = None) -> tuple[Path, ...]:
    root = Path(directory) if directory is not None else schedules_dir()
    if not root.is_dir():
        return ()
    return tuple(sorted(root.glob("*.yaml")))


def validate_schedules_dir(
    directory: Path | str | None = None,
    *,
    catalog: AirlineCatalog | None = None,
) -> tuple[ScheduleProfile, ...]:
    """Проверить все YAML в каталоге. Нужен тестам и загрузке при старте."""
    catalog = catalog if catalog is not None else load_airlines()
    loaded = []
    for path in list_schedule_files(directory):
        allow = path.stem.lower() == FALLBACK_STEM
        loaded.append(read_schedule(path, catalog=catalog, allow_fallback_icao=allow))
    return tuple(loaded)


class ScheduleGenerator:
    """Детерминированный генератор рейсов одного аэропорта."""

    def __init__(
        self,
        icao: str,
        *,
        seed: int | None = None,
        density_percent=DEFAULT_DENSITY_PERCENT,
        profile: ScheduleProfile | None = None,
        catalog: AirlineCatalog | None = None,
        csl_names: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self.icao = str(icao or "").strip().upper()
        if not _ICAO.fullmatch(self.icao):
            raise ValueError(f"расписание: ICAO {icao!r} не годится")
        self.seed = seed
        self.density_percent = clamp_density_percent(density_percent)
        self.profile = profile if profile is not None else load_schedule(self.icao)
        self.catalog = catalog if catalog is not None else load_airlines()
        self.csl_names = tuple(csl_names or ())
        self._rng = random.Random(seed)
        self._active: list[tuple[str, float]] = []
        self._time_base = 0.0
        self._last_hour: int | None = None

    def reset(self, seed: int | None = None) -> None:
        """Сбросить ГПСЧ и занятые позывные. Без seed остаётся прежний."""
        if seed is not None:
            self.seed = seed
        self._rng = random.Random(self.seed)
        self._active = []
        self._time_base = 0.0
        self._last_hour = None

    def intensity(
        self,
        hour: int | None = None,
        *,
        local_time_sec: float | None = None,
        zulu_time_sec: float | None = None,
    ) -> Intensity:
        if hour is None:
            hour = hour_of_day(
                local_time_sec=local_time_sec,
                zulu_time_sec=zulu_time_sec,
                utc_offset_hours=self.profile.utc_offset_hours,
            )
        return intensity_at(self.profile, hour, self.density_percent)

    def generate_hour(self, hour: int) -> tuple[ScheduledFlight, ...]:
        """Рейсы одного местного часа."""
        return self.generate_window(hour, hours=1)

    def generate_window(self, start_hour: int, hours: int = 1) -> tuple[ScheduledFlight, ...]:
        """Рейсы нескольких часов подряд, с переходом через полночь."""
        if hours < 0:
            raise ValueError("окно расписания: отрицательное число часов")
        if self.density_percent <= 0 or hours == 0:
            return ()
        found: list[ScheduledFlight] = []
        start = _hour(start_hour)
        hour = start
        for _ in range(int(hours)):
            found.extend(self._generate_hour(hour))
            hour = (hour + 1) % 24
        found.sort(key=lambda item: (
            (item.scheduled_hour - start) % 24,
            item.scheduled_sec,
            item.callsign,
        ))
        return tuple(found)

    def generate_day(self) -> tuple[ScheduledFlight, ...]:
        return self.generate_window(0, hours=24)

    def generate_at(
        self,
        *,
        local_time_sec: float | None = None,
        zulu_time_sec: float | None = None,
        hours: int = 1,
    ) -> tuple[ScheduledFlight, ...]:
        """Рейсы окна, начиная с часа, который даёт время сима."""
        hour = hour_of_day(
            local_time_sec=local_time_sec,
            zulu_time_sec=zulu_time_sec,
            utc_offset_hours=self.profile.utc_offset_hours,
        )
        return self.generate_window(hour, hours=hours)

    def _generate_hour(self, hour: int) -> list[ScheduledFlight]:
        if self._last_hour is not None and hour <= self._last_hour:
            self._time_base += DAY_SEC
        self._last_hour = hour
        plan = intensity_at(self.profile, hour, self.density_percent)
        count = _event_count(plan.movements_per_hour, self._rng)
        if count <= 0:
            return []
        interval = 3600.0 / count
        flights: list[ScheduledFlight] = []
        hour_start = hour * 3600.0
        for index in range(count):
            jitter = self._rng.uniform(-0.25, 0.25) * interval
            when = hour_start + (index + 0.5) * interval + jitter
            when = min(max(when, hour_start), hour_start + 3599.0)
            kind = "departure" if self._rng.random() < plan.departure_share else "arrival"
            flight = self._one_flight(kind, when, hour)
            if flight is not None:
                flights.append(flight)
        flights.sort(key=lambda item: (item.scheduled_sec, item.callsign))
        return flights

    def _one_flight(self, kind: str, when: float, hour: int) -> ScheduledFlight | None:
        route = _pick_route(self.profile.routes, self.icao, self._rng)
        if route is None:
            return None
        airline_code, icao_type = self._pick_airline_type(route)
        if not airline_code or not icao_type:
            return None
        airline = self.catalog.by_icao(airline_code)
        spoken = airline.spoken if airline is not None else airline_code
        stamp = self._time_base + when
        number = self._unique_number(airline_code, stamp, route.duration_min)
        if not number:
            return None
        callsign = f"{airline_code}{number}"
        self._active.append((callsign, stamp + route.duration_min * 60.0 + _ACTIVE_PAD_SEC))
        match = self.catalog.pick_livery(
            airline_code, icao_type, csl_names=self.csl_names or None,
        )
        operator = match.operator
        if not operator and airline is not None:
            mapping = airline.bluebell if airline.bluebell.operators else airline.xcsl
            operator = mapping.operators[0] if mapping.operators else airline.icao
        if kind == "departure":
            origin, destination = self.icao, route.other
            bearing = route.outbound_bearing_deg
        else:
            origin, destination = route.other, self.icao
            bearing = route.inbound_bearing_deg
        return ScheduledFlight(
            ident=callsign.lower(),
            kind=kind,
            airline=airline_code,
            flight_number=number,
            callsign=callsign,
            spoken=spoken,
            icao_type=icao_type,
            origin=origin,
            destination=destination,
            scheduled_sec=when,
            scheduled_hour=hour,
            duration_min=route.duration_min,
            haul=route.haul,
            region=route.region,
            approach_bearing_deg=bearing,
            operator=operator,
            livery=match.livery,
            has_livery=not match.fallback,
        )

    def _pick_airline_type(self, route: Route) -> tuple[str, str]:
        pool = []
        weights = []
        cabotage = is_russian_cabotage(self.icao, route.other)
        for code, weight in self.profile.airlines:
            if cabotage and not is_russian_carrier(code):
                continue
            types = self._types_for(code, route)
            if not types:
                continue
            pool.append(code)
            weights.append(weight)
        if not pool:
            return "", ""
        airline_code = _weighted(self._rng, pool, weights)
        types = self._types_for(airline_code, route)
        kinds = [item[0] for item in types]
        type_weights = [item[1] for item in types]
        return airline_code, _weighted(self._rng, kinds, type_weights)

    def _types_for(self, airline_code: str, route: Route) -> tuple[tuple[str, float], ...]:
        listed = self.profile.types.get(airline_code)
        if listed:
            pool = listed
        else:
            found = self.catalog.by_icao(airline_code)
            if found is None:
                return ()
            pool = tuple((kind, 1.0) for kind in found.types)
        preferred = _prefer_types(pool, route.haul)
        return preferred or pool

    def _unique_number(self, airline: str, when: float, duration_min: int) -> str:
        self._expire(when)
        busy = {item[0] for item in self._active}
        for _ in range(80):
            number = str(self._rng.randint(1, 9999))
            callsign = f"{airline}{number}"
            if callsign not in busy:
                return number
        for number in range(1, 10000):
            callsign = f"{airline}{number}"
            if callsign not in busy:
                return str(number)
        return ""

    def _expire(self, when: float) -> None:
        self._active = [item for item in self._active if item[1] > when]


def generate_flights(
    icao: str,
    *,
    seed: int | None = None,
    density_percent=DEFAULT_DENSITY_PERCENT,
    hour: int | None = None,
    hours: int = 1,
    local_time_sec: float | None = None,
    zulu_time_sec: float | None = None,
) -> tuple[ScheduledFlight, ...]:
    """Короткий вход: один генератор, одно окно."""
    gen = ScheduleGenerator(icao, seed=seed, density_percent=density_percent)
    if hour is not None:
        return gen.generate_window(hour, hours=hours)
    if local_time_sec is None and zulu_time_sec is None:
        return gen.generate_window(8, hours=hours)
    return gen.generate_at(
        local_time_sec=local_time_sec,
        zulu_time_sec=zulu_time_sec,
        hours=hours,
    )


def density_from_config(cfg: dict | None) -> int:
    """Плотность из загруженного конфига. Нет ключа — 100."""
    traffic = (cfg or {}).get("traffic") if isinstance(cfg, dict) else None
    if not isinstance(traffic, dict):
        return DEFAULT_DENSITY_PERCENT
    return clamp_density_percent(traffic.get("density_percent", DEFAULT_DENSITY_PERCENT))


def _event_count(expected: float, rng: random.Random) -> int:
    if expected <= 0.0:
        return 0
    base = math.floor(expected)
    frac = expected - base
    if rng.random() < frac:
        return base + 1
    return base


def _prefer_types(
    pool: tuple[tuple[str, float], ...], haul: str,
) -> tuple[tuple[str, float], ...]:
    if haul == "long":
        wide = tuple(item for item in pool if item[0] in _WIDE)
        if wide:
            return wide
        return tuple(item for item in pool if item[0] not in _REGIONAL) or pool
    if haul == "short":
        short = tuple(item for item in pool if item[0] not in _WIDE)
        return short or pool
    medium = tuple(item for item in pool if item[0] not in _WIDE)
    return medium or pool


def _pick_route(routes: tuple[Route, ...], airport: str, rng: random.Random) -> Route | None:
    pool = [item for item in routes if item.other != airport]
    if not pool:
        return None
    return _weighted(rng, pool, [item.weight for item in pool])


def _weighted(rng: random.Random, items, weights):
    total = float(sum(weights))
    if total <= 0.0:
        return items[0]
    pick = rng.random() * total
    acc = 0.0
    for item, weight in zip(items, weights):
        acc += float(weight)
        if pick <= acc:
            return item
    return items[-1]


def _hour(value) -> int:
    try:
        hour = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("час суток — целое 0..23") from exc
    if not 0 <= hour <= 23:
        raise ValueError("час суток вне 0..23")
    return hour


def _wrap_day(seconds: float) -> float:
    return float(seconds) % DAY_SEC


def _as_seconds(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} — число секунд")
    number = float(value)
    if number != number or math.isinf(number) or number < 0:
        raise ValueError(f"{name} — неотрицательные секунды")
    return number


def _offset(icao: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{icao}: utc_offset_hours — число часов")
    number = float(value)
    if number != number or not -12.0 <= number <= 14.0:
        raise ValueError(f"{icao}: utc_offset_hours вне −12..14")
    return number


def _positive(icao: str, field: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{icao}: {field} — число")
    number = float(value)
    if number != number or number <= 0:
        raise ValueError(f"{icao}: {field} должен быть больше нуля")
    return number


def _share(icao: str, field: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{icao}: {field} — доля 0..1")
    number = float(value)
    if number != number or not 0.05 <= number <= 0.95:
        raise ValueError(f"{icao}: {field} вне 0.05..0.95")
    return number


def _hourly_map(icao: str, field: str, raw, *, lo: float, hi: float) -> tuple[float, ...]:
    if not isinstance(raw, dict):
        raise ValueError(f"{icao}: {field} — объект часов 0..23")
    found: dict[int, float] = {}
    for key, value in raw.items():
        try:
            hour = int(key)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{icao}: {field}: час {key!r} не годится") from exc
        if not 0 <= hour <= 23:
            raise ValueError(f"{icao}: {field}: час {hour} вне 0..23")
        if hour in found:
            raise ValueError(f"{icao}: {field}: час {hour} повторяется")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{icao}: {field}: час {hour} — число")
        number = float(value)
        if number != number or not lo <= number <= hi:
            raise ValueError(f"{icao}: {field}: час {hour} вне {lo}..{hi}")
        found[hour] = number
    missing = [hour for hour in range(24) if hour not in found]
    if missing:
        raise ValueError(f"{icao}: {field}: нет часа {missing[0]}")
    extra = set(found) - set(range(24))
    if extra:
        raise ValueError(f"{icao}: {field}: лишний час {sorted(extra)[0]}")
    return tuple(found[hour] for hour in range(24))


def _routes_list(icao: str, raw) -> list:
    if not isinstance(raw, list):
        raise ValueError(f"{icao}: routes — список")
    return raw


def _route(icao: str, item) -> Route:
    if not isinstance(item, dict):
        raise ValueError(f"{icao}: маршрут — объект")
    unknown = set(item) - _ROUTE_FIELDS
    if unknown:
        raise ValueError(f"{icao}: маршрут: неизвестное поле {sorted(unknown)[0]}")
    other = str(item.get("other") or "").strip().upper()
    if not _ICAO.fullmatch(other):
        raise ValueError(f"{icao}: направление {item.get('other')!r} не ICAO")
    weight = _positive(icao, f"{other}.weight", item.get("weight"))
    duration = item.get("duration_min")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        raise ValueError(f"{icao}: {other}: duration_min — минуты")
    minutes = int(duration)
    if minutes != duration or not 15 <= minutes <= 900:
        raise ValueError(f"{icao}: {other}: duration_min вне 15..900")
    inbound = _bearing(icao, other, "inbound_bearing_deg", item.get("inbound_bearing_deg"))
    outbound = _bearing(icao, other, "outbound_bearing_deg", item.get("outbound_bearing_deg"))
    haul = str(item.get("haul") or "").strip().lower()
    if haul not in _HAULS:
        raise ValueError(f"{icao}: {other}: haul — short, medium или long")
    region = str(item.get("region") or "").strip().lower()
    if region not in _REGIONS:
        raise ValueError(f"{icao}: {other}: region — domestic или international")
    return Route(
        other=other,
        weight=weight,
        duration_min=minutes,
        inbound_bearing_deg=inbound,
        outbound_bearing_deg=outbound,
        haul=haul,
        region=region,
    )


def _check_route_regions(icao: str, routes: tuple[Route, ...]) -> None:
    """Сверить разметку domestic/international с российскими ICAO."""
    home_ru = icao == FALLBACK_ICAO or is_russian_icao(icao)
    if not home_ru:
        return
    for route in routes:
        other_ru = is_russian_icao(route.other)
        if route.region == "domestic" and not other_ru:
            raise ValueError(f"{icao}: domestic {route.other} не российский ICAO")
        if route.region == "international" and other_ru:
            raise ValueError(f"{icao}: international {route.other} внутри РФ")


def _bearing(icao: str, other: str, field: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{icao}: {other}: {field} — градусы")
    number = float(value) % 360.0
    if number != number:
        raise ValueError(f"{icao}: {other}: {field} не число")
    return number


def _weight_map(icao: str, field: str, raw, pattern: re.Pattern) -> tuple[tuple[str, float], ...]:
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{icao}: нужен непустой объект {field}")
    out = []
    seen = set()
    for key, value in raw.items():
        code = str(key or "").strip().upper()
        if not pattern.fullmatch(code):
            raise ValueError(f"{icao}: {field}: код {key!r} не годится")
        if code in seen:
            raise ValueError(f"{icao}: {field}: код {code} повторяется")
        seen.add(code)
        weight = _positive(icao, f"{field}.{code}", value)
        out.append((code, weight))
    out.sort(key=lambda item: item[0])
    return tuple(out)


def _types_map(icao: str, raw, airlines: tuple[tuple[str, float], ...]) -> dict[str, tuple[tuple[str, float], ...]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{icao}: types — объект авиакомпаний")
    known = {code for code, _weight in airlines}
    built: dict[str, tuple[tuple[str, float], ...]] = {}
    for key, item in raw.items():
        code = str(key or "").strip().upper()
        if code not in known:
            raise ValueError(f"{icao}: types: компания {code} нет в airlines")
        built[code] = _weight_map(icao, f"types.{code}", item, _TYPE)
    missing = [code for code, _weight in airlines if code not in built]
    if missing:
        raise ValueError(f"{icao}: нет типов для компании {missing[0]}")
    return built


def _check_catalog(icao, catalog: AirlineCatalog, airlines, types, *, fallback: bool) -> None:
    for code, _weight in airlines:
        found = catalog.by_icao(code)
        if found is None:
            raise ValueError(f"{icao}: компании {code} нет в airlines.yaml")
        if not fallback and icao in BASE_AIRPORTS and not found.serves(icao):
            raise ValueError(f"{icao}: компания {code} не обслуживает этот аэропорт")
        for kind, _type_weight in types.get(code, ()):
            if not found.flies(kind):
                raise ValueError(f"{icao}: у {code} нет типа {kind}")
