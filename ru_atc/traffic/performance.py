"""Характеристики типов ВС для кинематики AI-трафика.

Файл ``data/traffic/performance.yaml`` — номинальные цифры, не AFM.
Разбор здесь, шаг модели — в ``kinematics.py``.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from ..config import resolve_path
from ..model import MS_TO_KT

# Узел в м/с. Обратная величина к ``model.MS_TO_KT``, ей же Web API переводит ветер.
KT_TO_MPS = 1.0 / MS_TO_KT

_ICAO_OK = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_REQUIRED = ("A320", "B738", "A321", "SU95", "B77W", "E190")
_KINDS = ("narrow", "regional", "wide", "turboprop")

# Общие для класса: руление, радиус и Vmo, если у типа своё не задано.
_KIND = {
    "narrow": {
        "taxi_kt": 20.0,
        "taxi_slow_kt": 10.0,
        "pushback_kt": 3.0,
        "min_turn_radius_m": 25.0,
        "max_ias_kt": 350.0,
        "rotate_deg": 15.0,
        "air_accel_kt_s": 1.5,
        "air_decel_kt_s": 1.8,
    },
    "regional": {
        "taxi_kt": 18.0,
        "taxi_slow_kt": 10.0,
        "pushback_kt": 3.0,
        "min_turn_radius_m": 22.0,
        "max_ias_kt": 320.0,
        "rotate_deg": 10.0,
        "air_accel_kt_s": 1.5,
        "air_decel_kt_s": 1.8,
    },
    "wide": {
        "taxi_kt": 15.0,
        "taxi_slow_kt": 8.0,
        "pushback_kt": 3.0,
        "min_turn_radius_m": 45.0,
        "max_ias_kt": 340.0,
        "rotate_deg": 10.0,
        "air_accel_kt_s": 1.3,
        "air_decel_kt_s": 1.6,
    },
    "turboprop": {
        "taxi_kt": 15.0,
        "taxi_slow_kt": 8.0,
        "pushback_kt": 3.0,
        "min_turn_radius_m": 18.0,
        "max_ias_kt": 250.0,
        "rotate_deg": 8.0,
        "air_accel_kt_s": 1.0,
        "air_decel_kt_s": 1.2,
    },
}

_FIELDS = (
    "name", "kind", "v2_kt", "vr_kt", "vref_kt",
    "initial_climb_ias_kt", "climb_ias_kt", "climb_mach", "climb_fpm",
    "cruise_tas_kt", "cruise_mach", "ceiling_ft",
    "descent_ias_kt", "descent_mach", "descent_fpm", "max_descent_fpm",
    "terminal_ias_kt", "takeoff_distance_m", "landing_distance_m",
    "max_ias_kt", "min_turn_radius_m", "rotate_deg",
    "taxi_kt", "taxi_slow_kt", "pushback_kt",
    "air_accel_kt_s", "air_decel_kt_s",
)


@dataclass(frozen=True, slots=True)
class AircraftPerformance:
    """Номинальный тип. Скорости — узлы IAS, кроме ``cruise_tas_kt``."""

    icao: str
    name: str
    kind: str
    v2_kt: float
    vr_kt: float
    vref_kt: float
    initial_climb_ias_kt: float
    climb_ias_kt: float
    climb_mach: float | None
    climb_fpm: float
    cruise_tas_kt: float
    cruise_mach: float | None
    ceiling_ft: float
    descent_ias_kt: float
    descent_mach: float | None
    descent_fpm: float
    max_descent_fpm: float
    terminal_ias_kt: float
    takeoff_distance_m: float
    landing_distance_m: float
    max_ias_kt: float
    min_turn_radius_m: float
    rotate_deg: float
    taxi_kt: float
    taxi_slow_kt: float
    pushback_kt: float
    air_accel_kt_s: float
    air_decel_kt_s: float
    fallback: bool = False

    def ground_accel_kt_s(self) -> float:
        """Разгон на разбеге, уз/с. Из V2 и дистанции разбега, штиль, уровень моря."""
        return _speed_change_kt_s(self.v2_kt, self.takeoff_distance_m)

    def brake_kt_s(self) -> float:
        """Торможение на пробеге, уз/с. Из Vref и посадочной дистанции."""
        return _speed_change_kt_s(self.vref_kt, self.landing_distance_m)


@dataclass(frozen=True, slots=True)
class PerformanceCatalog:
    types: dict[str, AircraftPerformance]

    def get(self, icao: str) -> AircraftPerformance:
        """Тип по коду ICAO. Неизвестный — копия A320, чтобы новый CSL не ронял шаг."""
        key = _icao(icao)
        found = self.types.get(key)
        if found is not None:
            return found
        base = self.types["A320"]
        return replace(base, icao=key, name=f"типовой ({key})", fallback=True)

    def icaos(self) -> tuple[str, ...]:
        return tuple(sorted(self.types))


_CACHE: PerformanceCatalog | None = None


def performance_path() -> Path:
    return resolve_path("data/traffic/performance.yaml")


def load_performance(path: Path | str | None = None) -> PerformanceCatalog:
    """Прочитать справочник. Без пути — файл по умолчанию, он кешируется."""
    global _CACHE
    if path is None:
        if _CACHE is None:
            _CACHE = read_performance(performance_path())
        return _CACHE
    return read_performance(Path(path))


def read_performance(path: Path) -> PerformanceCatalog:
    """Разобрать YAML. Ошибка — ``ValueError`` по-русски, без половины справочника."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"характеристики ВС не в UTF-8: {path}") from exc
    except OSError as exc:
        raise ValueError(f"характеристики ВС не читаются: {path}") from exc
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"характеристики ВС: неверный YAML ({path.name})") from exc
    if not isinstance(raw, dict):
        raise ValueError("характеристики ВС: корень — объект YAML")
    types_raw = raw.get("types")
    if not isinstance(types_raw, dict) or not types_raw:
        raise ValueError("характеристики ВС: нужен непустой объект types")
    built: dict[str, AircraftPerformance] = {}
    for key, item in types_raw.items():
        perf = _type(key, item)
        if perf.icao in built:
            raise ValueError(f"тип {perf.icao} повторяется")
        built[perf.icao] = perf
    missing = [code for code in _REQUIRED if code not in built]
    if missing:
        raise ValueError("в характеристиках нет типа " + ", ".join(missing))
    return PerformanceCatalog(built)


def _speed_change_kt_s(speed_kt: float, distance_m: float) -> float:
    """Постоянное ускорение от 0 до ``speed_kt`` на дистанции ``distance_m``."""
    speed = speed_kt * KT_TO_MPS
    return (speed * speed / (2.0 * distance_m)) / KT_TO_MPS


def _icao(value) -> str:
    if not isinstance(value, str):
        raise ValueError("код типа ICAO — строка")
    key = value.strip().upper()
    if not 2 <= len(key) <= 4 or any(ch not in _ICAO_OK for ch in key):
        raise ValueError(f"код типа ICAO {value!r}: 2–4 латинских буквы или цифры")
    return key


def _type(key, item) -> AircraftPerformance:
    code = _icao(key)
    if not isinstance(item, dict):
        raise ValueError(f"{code}: нужен объект")
    unknown = set(item) - set(_FIELDS)
    if unknown:
        raise ValueError(f"{code}: неизвестное поле {sorted(unknown)[0]}")
    kind = item.get("kind")
    if kind not in _KINDS:
        raise ValueError(f"{code}: kind — {' / '.join(_KINDS)}")
    merged = dict(_KIND[kind])
    for field, value in item.items():
        if value is not None:
            merged[field] = value
    name = merged.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{code}: нужно имя")
    v2 = _num(merged.get("v2_kt"), f"{code}: v2_kt", 90, 220)
    vr_raw = merged.get("vr_kt")
    vr = v2 - 5.0 if vr_raw is None else _num(vr_raw, f"{code}: vr_kt", 80, 220)
    if vr > v2:
        raise ValueError(f"{code}: Vr больше V2")
    vref = _num(merged.get("vref_kt"), f"{code}: vref_kt", 70, 200)
    initial = _num(merged.get("initial_climb_ias_kt"), f"{code}: initial_climb_ias_kt", 100, 250)
    if initial + 0.1 < vr:
        raise ValueError(f"{code}: скорость начального набора ниже Vr")
    climb_ias = _num(merged.get("climb_ias_kt"), f"{code}: climb_ias_kt", 120, 360)
    climb_mach = _mach(merged.get("climb_mach"), f"{code}: climb_mach")
    climb_fpm = _num(merged.get("climb_fpm"), f"{code}: climb_fpm", 400, 6000)
    cruise_tas = _num(merged.get("cruise_tas_kt"), f"{code}: cruise_tas_kt", 150, 600)
    cruise_mach = _mach(merged.get("cruise_mach"), f"{code}: cruise_mach")
    ceiling = _num(merged.get("ceiling_ft"), f"{code}: ceiling_ft", 15000, 50000)
    descent_ias = _num(merged.get("descent_ias_kt"), f"{code}: descent_ias_kt", 140, 360)
    descent_mach = _mach(merged.get("descent_mach"), f"{code}: descent_mach")
    descent_fpm = _num(merged.get("descent_fpm"), f"{code}: descent_fpm", 400, 5000)
    max_descent = _num(merged.get("max_descent_fpm"), f"{code}: max_descent_fpm", 400, 6000)
    if max_descent + 0.1 < descent_fpm:
        raise ValueError(f"{code}: максимальное снижение меньше обычного")
    terminal = _num(merged.get("terminal_ias_kt"), f"{code}: terminal_ias_kt", 120, 280)
    takeoff_m = _num(merged.get("takeoff_distance_m"), f"{code}: takeoff_distance_m", 400, 6000)
    landing_m = _num(merged.get("landing_distance_m"), f"{code}: landing_distance_m", 400, 6000)
    max_ias = _num(merged.get("max_ias_kt"), f"{code}: max_ias_kt", 180, 420)
    if climb_ias > max_ias + 0.1 or descent_ias > max_ias + 0.1:
        raise ValueError(f"{code}: скорость набора или снижения выше Vmo")
    radius = _num(merged.get("min_turn_radius_m"), f"{code}: min_turn_radius_m", 8, 80)
    rotate = _num(merged.get("rotate_deg"), f"{code}: rotate_deg", 4, 18)
    taxi = _num(merged.get("taxi_kt"), f"{code}: taxi_kt", 5, 40)
    taxi_slow = _num(merged.get("taxi_slow_kt"), f"{code}: taxi_slow_kt", 3, 30)
    if taxi_slow > taxi + 0.1:
        raise ValueError(f"{code}: медленное руление быстрее обычного")
    push = _num(merged.get("pushback_kt"), f"{code}: pushback_kt", 1, 8)
    air_accel = _num(merged.get("air_accel_kt_s"), f"{code}: air_accel_kt_s", 0.3, 4)
    air_decel = _num(merged.get("air_decel_kt_s"), f"{code}: air_decel_kt_s", 0.3, 4)
    perf = AircraftPerformance(
        icao=code, name=name.strip(), kind=kind,
        v2_kt=v2, vr_kt=vr, vref_kt=vref,
        initial_climb_ias_kt=initial, climb_ias_kt=climb_ias, climb_mach=climb_mach,
        climb_fpm=climb_fpm, cruise_tas_kt=cruise_tas, cruise_mach=cruise_mach,
        ceiling_ft=ceiling, descent_ias_kt=descent_ias, descent_mach=descent_mach,
        descent_fpm=descent_fpm, max_descent_fpm=max_descent, terminal_ias_kt=terminal,
        takeoff_distance_m=takeoff_m, landing_distance_m=landing_m,
        max_ias_kt=max_ias, min_turn_radius_m=radius, rotate_deg=rotate,
        taxi_kt=taxi, taxi_slow_kt=taxi_slow, pushback_kt=push,
        air_accel_kt_s=air_accel, air_decel_kt_s=air_decel,
    )
    accel = perf.ground_accel_kt_s()
    brake = perf.brake_kt_s()
    if not 1.2 <= accel <= 5.5:
        raise ValueError(f"{code}: разбег даёт неправдоподобное ускорение {accel:.2f} уз/с")
    if not 1.2 <= brake <= 5.5:
        raise ValueError(f"{code}: пробег даёт неправдоподобное торможение {brake:.2f} уз/с")
    return perf


def _num(value, name: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: нужно число")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"{name}: нужно конечное число")
    if not lo <= number <= hi:
        raise ValueError(f"{name}: вне {lo:g}..{hi:g}")
    return number


def _mach(value, name: str) -> float | None:
    if value is None:
        return None
    return _num(value, name, 0.4, 0.92)
