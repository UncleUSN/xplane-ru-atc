"""Маршрут, который фаза отдаёт кинематике точкой за точкой.

Кинематика догоняет одну координату. Если точку не сменить после прохода,
борт разворачивается назад. Здесь только ломаная и точки ожидания: поиск
пути по графу apt.dat — это #27. Его ``TaxiRoute`` подставляется без импорта
того модуля: у точек есть ``lat``/``lon`` и роль, у ожидания — ``lat``/``lon``.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..airspace import haversine_km

# Роли ведущих точек #27, которые руление уже не догоняет: борт на них стоит
# или только что закончил выталкивание.
_LEADING = frozenset({"stand", "pushback"})


def meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return haversine_km(lat1, lon1, lat2, lon2) * 1000.0


@dataclass(frozen=True, slots=True)
class Lights:
    """Пять ламп протокола v1. Кадр несёт цель: огни переключаются сразу."""

    taxi: bool = False
    landing: bool = False
    beacon: bool = True
    strobe: bool = False
    nav: bool = True

    def as_dict(self) -> dict:
        return {
            "taxi": self.taxi,
            "landing": self.landing,
            "beacon": self.beacon,
            "strobe": self.strobe,
            "nav": self.nav,
        }


@dataclass(frozen=True, slots=True)
class RoutePoint:
    """Точка ломаной. ``alt_ft`` — высота, к которой идёт участок, не земля.

    ``ias_kt`` — не быстрее этого (ограничение «не выше»). ``ias_min_kt`` —
    не медленнее. Оба пустые — скорость берёт фаза из расписания. Ниже FL100
    потолок 250 узлов всё равно режет ``scheduled_speed`` и ``constrained_ias``.
    """

    lat: float
    lon: float
    name: str = ""
    alt_ft: float | None = None
    ias_kt: float | None = None
    ias_min_kt: float | None = None
    fly_over: bool = False

    def __post_init__(self) -> None:
        if not -90.0 <= float(self.lat) <= 90.0:
            raise ValueError("широта точки маршрута вне -90..90")
        if not -180.0 <= float(self.lon) <= 180.0:
            raise ValueError("долгота точки маршрута вне -180..180")
        alt = self.alt_ft
        if alt is not None and not -2000.0 <= float(alt) <= 200000.0:
            raise ValueError("высота точки маршрута вне -2000..200000 футов")
        for value in (self.ias_kt, self.ias_min_kt):
            if value is not None and not 40.0 <= float(value) <= 400.0:
                raise ValueError("скорость точки маршрута вне 40..400 узлов")


@dataclass(frozen=True, slots=True)
class GroundRoute:
    """Ломаная носом вперёд и точки, где надо остановиться.

    Выталкивание — отдельный такой маршрут: модель не умеет задний ход,
    нос смотрит вдоль первого плеча, путевая положительная.
    """

    points: tuple[RoutePoint, ...]
    hold_shorts: tuple[RoutePoint, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "points", tuple(self.points))
        object.__setattr__(self, "hold_shorts", tuple(self.hold_shorts))


def _point_of(raw) -> RoutePoint:
    name = getattr(raw, "name", None)
    if not name:
        name = getattr(raw, "role", "") or getattr(raw, "runway", "") or ""
    alt = getattr(raw, "alt_ft", None)
    return RoutePoint(float(raw.lat), float(raw.lon), str(name), None if alt is None else float(alt))


def _dedupe(points: list[RoutePoint]) -> tuple[RoutePoint, ...]:
    kept: list[RoutePoint] = []
    for point in points:
        if any(meters(point.lat, point.lon, prev.lat, prev.lon) < 5.0 for prev in kept):
            continue
        kept.append(point)
    return tuple(kept)


def pushback_route_from_taxi(route) -> GroundRoute:
    """Конец выталкивания из маршрута #27.

    Берётся точка с ролью ``pushback``, иначе ``route.pushback``, если ход
    длиннее метра. Пустой маршрут — стоянка сразу переходит к рулению.
    Нос фаза довернёт на эту точку: назад модель не едет.
    """
    for raw in getattr(route, "points", ()) or ():
        if str(getattr(raw, "role", "")) == "pushback":
            return GroundRoute((_point_of(raw),))
    push = getattr(route, "pushback", None)
    if push is None:
        return GroundRoute(())
    distance = float(getattr(push, "distance_m", 0.0) or 0.0)
    if distance < 1.0:
        return GroundRoute(())
    return GroundRoute((RoutePoint(float(push.lat), float(push.lon), "pushback"),))


def ground_route_from_taxi(route) -> GroundRoute:
    """Руление из маршрута #27: точки и ожидания, без ведущей стоянки.

    Первые точки с ролью ``stand`` и ``pushback`` выкидываются — борт уже
    там. Конечная стоянка заруливания остаётся. Роль ``hold`` и список
    ``hold_shorts`` становятся точками остановки. Имена рулёжек и фраза
    живут на самом ``TaxiRoute``, фазе они не нужны, чтобы ехать.
    """
    raw_points = list(getattr(route, "points", ()) or ())
    if not raw_points:
        raise ValueError("маршрут руления: нужен список точек")
    start = 0
    while start < len(raw_points) and str(getattr(raw_points[start], "role", "")) in _LEADING:
        start += 1
    chosen = raw_points[start:] or raw_points
    points = tuple(_point_of(raw) for raw in chosen)
    holds: list[RoutePoint] = []
    # Сначала hold_shorts с именем ВПП: иначе дедуп оставляет роль «hold»
    # с точки маршрута и диспетчер говорит «стоп перед ВПП HOLD».
    for raw in getattr(route, "hold_shorts", ()) or ():
        point = _point_of(raw)
        runway = str(getattr(raw, "runway", "") or "").strip()
        if runway:
            point = RoutePoint(point.lat, point.lon, runway, point.alt_ft)
        holds.append(point)
    for raw in chosen:
        if str(getattr(raw, "role", "")) == "hold":
            holds.append(_point_of(raw))
    return GroundRoute(points, _dedupe(holds))
