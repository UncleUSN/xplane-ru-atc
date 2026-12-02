"""Скриптовый трафик: сценарий YAML и кадры протокола v1.

Между точками линейно меняются широта, долгота, высота, путевая скорость
и тангаж. Время точки — часы сценария, не ``t_s`` симулятора: на провод
это поле не уходит, плагин сам ставит время приёма.

Курс на отрезке, у которого есть длина, — азимут от левой точки к правой.
На длинной прямой нос не уходит к следующему повороту: к новому азимуту
он доворачивает короткой дугой только у узла, не дольше четырёх секунд
и не больше половины соседних отрезков. Через 0°/360° дуга идёт коротким
путём. Если точки совпадают, курс идёт короткой дугой от одного заданного
значения к другому. После последней точки поза держится.

Шасси, закрылки, признак земли и огни — флаги точки, время которой уже
наступило. До следующей точки они не смешиваются.

Кадры — обычные ``spawn`` и ``update`` протокола v1. Пока сценарий
идёт, поток шлёт позу на частоте сценария и сам прокачивает сокет:
иначе пачка обновлений слиплась бы в один кадр, и плагин не смог бы
интерполировать борт между кадрами.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import yaml

from ..airspace import bearing_deg, haversine_km
from ..config import resolve_path
from .plugin_link import PluginLink, load_constants

log = logging.getLogger(__name__)

_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_CALLSIGN = re.compile(r"^[A-Z0-9]{1,8}$")
_ICAO = re.compile(r"^[A-Z0-9]{2,4}$")
_AIRLINE = re.compile(r"^[A-Z0-9]{3}$")
_LIGHTS = ("taxi", "landing", "beacon", "strobe", "nav")
_LIGHT_DEFAULTS = {
    "taxi": False,
    "landing": False,
    "beacon": True,
    "strobe": False,
    "nav": True,
}
# Короче метра — это стоянка или доворот на месте, курс берём из точки.
_STILL_M = 1.0
# Доворот у узла. Дальше по длинной прямой нос уже смотрит вдоль неё.
_TURN_WINDOW_S = 4.0
# Меньше градуса сглаживать нечего: это шум азимута, не поворот.
_HEADING_BLEND_DEG = 1.0


@dataclass(frozen=True)
class Lights:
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


@dataclass(frozen=True)
class Waypoint:
    t_s: float
    lat: float
    lon: float
    alt_ft: float
    gs_kt: float
    heading: float
    on_ground: bool
    gear: float
    flaps: float
    pitch: float
    lights: Lights


@dataclass(frozen=True)
class ScriptedAircraft:
    id: str
    icao_type: str
    callsign: str
    points: tuple[Waypoint, ...]
    airline: Optional[str] = None
    mode_s: Optional[int] = None
    role: Optional[str] = None
    note: Optional[str] = None


@dataclass(frozen=True)
class Scenario:
    aircraft: tuple[ScriptedAircraft, ...]
    hz: float
    airport: str = ""
    elevation_ft: Optional[float] = None

    @property
    def duration_s(self) -> float:
        return max(point.t_s for aircraft in self.aircraft for point in aircraft.points)


def poc_scenario_path() -> Path:
    """Файл сценария трёх бортов в Шереметьево."""
    return resolve_path("data/traffic/poc_uuee.yaml")


def describe(scenario: Scenario) -> str:
    """Одна строка для окна и журнала."""
    parts = []
    for aircraft in scenario.aircraft:
        if aircraft.note:
            parts.append(f"{aircraft.callsign} {aircraft.note}")
        else:
            parts.append(aircraft.callsign)
    where = scenario.airport or "UUEE"
    return f"Сценарий {where}: " + ", ".join(parts) + "."


def _scenario_file(path: Path | str) -> Path:
    """Файл сценария. Строка с ``\\`` — путь Windows, не имя с обратной чертой."""
    file = Path(path)
    if file.exists() or "\\" not in str(path):
        return file
    alt = Path(str(path).replace("\\", "/"))
    return alt if alt.exists() else file


def load_scenario(path: Path | str) -> Scenario:
    """Прочитать сценарий. Ошибка — ``ValueError`` по-русски, без частичного борта."""
    file = _scenario_file(path)
    try:
        # utf-8-sig: редактор Windows может сохранить сценарий с BOM.
        raw = yaml.safe_load(file.read_text(encoding="utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise ValueError(f"сценарий не в UTF-8: {file}") from exc
    except OSError as exc:
        raise ValueError(f"сценарий не читается: {file}") from exc
    if not isinstance(raw, dict):
        raise ValueError("сценарий — объект YAML")
    constants = load_constants()
    hz = _number(raw.get("hz", constants["update_hz_default"]), "hz",
                 constants["update_hz_min"], constants["update_hz_max"])
    aircraft_raw = raw.get("aircraft")
    if not isinstance(aircraft_raw, list) or not aircraft_raw:
        raise ValueError("в сценарии нужен непустой список aircraft")
    seen_ids: set[str] = set()
    seen_modes: set[int] = set()
    aircraft: list[ScriptedAircraft] = []
    for index, item in enumerate(aircraft_raw):
        built = _aircraft(item, index, constants)
        if built.id in seen_ids:
            raise ValueError(f"id {built.id} повторяется")
        seen_ids.add(built.id)
        if built.mode_s is not None:
            if built.mode_s in seen_modes:
                raise ValueError(f"mode_s {built.mode_s} повторяется")
            seen_modes.add(built.mode_s)
        aircraft.append(built)
    elevation = raw.get("elevation_ft")
    elev = None if elevation is None else _number(elevation, "elevation_ft", -2000, 20000)
    airport = raw.get("airport") or ""
    if not isinstance(airport, str):
        raise ValueError("airport — строка")
    return Scenario(tuple(aircraft), hz, airport.strip().upper(), elev)


def sample_aircraft(aircraft: ScriptedAircraft, t_s: float) -> Waypoint:
    """Поза борта в момент ``t_s``. До первой точки — первая, после последней — последняя."""
    points = aircraft.points
    if t_s <= points[0].t_s:
        return points[0]
    if t_s >= points[-1].t_s:
        return points[-1]
    index = 0
    for i, point in enumerate(points):
        if point.t_s <= t_s:
            index = i
        else:
            break
    left = points[index]
    if index >= len(points) - 1:
        return left
    right = points[index + 1]
    span = right.t_s - left.t_s
    u = 0.0 if span <= 0 else (t_s - left.t_s) / span
    lat = left.lat + (right.lat - left.lat) * u
    lon = _lerp_circle(left.lon, right.lon, u, 180.0)
    heading = _heading_at(points, index, t_s, u)
    return Waypoint(
        t_s=t_s,
        lat=lat,
        lon=lon,
        alt_ft=left.alt_ft + (right.alt_ft - left.alt_ft) * u,
        gs_kt=left.gs_kt + (right.gs_kt - left.gs_kt) * u,
        heading=heading % 360.0,
        on_ground=left.on_ground,
        gear=left.gear,
        flaps=left.flaps,
        pitch=left.pitch + (right.pitch - left.pitch) * u,
        lights=left.lights,
    )


def command_fields(aircraft: ScriptedAircraft, pose: Waypoint, *, spawn: bool) -> dict:
    """Поля ``spawn`` или ``update``. ``t_s`` сценария в кадр не кладётся."""
    body = {
        "id": aircraft.id,
        "lat": pose.lat,
        "lon": pose.lon,
        "alt_ft": pose.alt_ft,
        "heading": pose.heading % 360.0,
        "pitch": pose.pitch,
        "gs_kt": pose.gs_kt,
        "on_ground": pose.on_ground,
        "gear": pose.gear,
        "flaps": pose.flaps,
        "lights": pose.lights.as_dict(),
    }
    if spawn:
        body["icao_type"] = aircraft.icao_type
        body["callsign"] = aircraft.callsign
        if aircraft.airline:
            body["airline"] = aircraft.airline
        if aircraft.mode_s is not None:
            body["mode_s"] = aircraft.mode_s
    return body


class ScriptedTraffic:
    """Ведёт сценарий и отдаёт позы в ``PluginLink``.

    ``clock`` — монотонные секунды. ``start`` поднимает поток. Без ``start``
    кадр считается вызовом ``tick``: так тест не ждёт настоящие секунды.
    ``seek`` сдвигает только часы сценария, сокет не трогает.
    ``close`` останавливает поток и шлёт ``remove`` по каждому борту: пока
    сокет жив, борта не остаются в симе до таймаута. ``bye`` при выходе
    программы снимает их ещё раз.
    """

    def __init__(
        self,
        link: PluginLink,
        scenario: Scenario,
        *,
        clock: Callable[[], float] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        self.link = link
        self.scenario = scenario
        self.on_status = on_status
        self._clock = clock or time.monotonic
        self._origin = self._clock()
        self._spawned: set[str] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._tick_lock = threading.Lock()
        self._closed = False
        self._reported = False
        self._done = False

    def elapsed(self) -> float:
        return max(0.0, self._clock() - self._origin)

    def seek(self, elapsed_s: float) -> None:
        self._origin = self._clock() - float(elapsed_s)
        if elapsed_s < self.scenario.duration_s:
            self._done = False

    def start(self) -> None:
        if self._closed or self._thread is not None:
            return
        self._origin = self._clock()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="ru-atc-poc", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._tick_lock:
            self._closed = True
            spawned = list(self._spawned)
            self._spawned.clear()
        for ident in spawned:
            try:
                self.link.remove(ident)
            except Exception:
                log.exception("снятие борта %s", ident)

    def tick(self) -> None:
        """Один кадр: по спавну на борт, дальше ``update`` текущей позы."""
        with self._tick_lock:
            if self._closed:
                return
            self._tick_locked()

    def _tick_locked(self) -> None:
        now = self.elapsed()
        if not self._done and now >= self.scenario.duration_s:
            self._done = True
            log.info("Сценарий доигран (%.0f с), борта остаются на месте", self.scenario.duration_s)
        for aircraft in self.scenario.aircraft:
            pose = sample_aircraft(aircraft, now)
            first = aircraft.id not in self._spawned
            fields = command_fields(aircraft, pose, spawn=first)
            if first:
                self.link.spawn(fields)
                self._spawned.add(aircraft.id)
            else:
                self.link.update(fields)

    def status_text(self) -> str | None:
        """Один раз, когда плагин уже назвал ``csl`` и принял все борты сценария."""
        if self._reported:
            return None
        link = self.link
        if not link.up or link.csl not in ("ok", "none"):
            return None
        wanted = [aircraft.id for aircraft in self.scenario.aircraft]
        known = set(link.aircraft_ids)
        if any(ident not in known for ident in wanted):
            return None
        self._reported = True
        shown = ", ".join(link.aircraft_ids)
        return f"Плагин на связи, TCAS {link.tcas}, csl: {link.csl}, борта: {shown}"

    def _loop(self) -> None:
        period = 1.0 / self.scenario.hz
        next_at = self._clock()
        while not self._stop.is_set():
            try:
                self.tick()
                self.link.poll()
                text = self.status_text()
                if text:
                    log.info("%s", text)
                    if self.on_status is not None:
                        self.on_status(text)
            except Exception:
                log.exception("сценарий трафика")
            next_at += period
            delay = next_at - self._clock()
            if delay < 0:
                next_at = self._clock()
                delay = 0
            if self._stop.wait(delay):
                break


def _aircraft(item, index: int, constants: dict) -> ScriptedAircraft:
    if not isinstance(item, dict):
        raise ValueError(f"борт {index}: нужен объект")
    ident = item.get("id")
    if not isinstance(ident, str) or _ID.fullmatch(ident) is None:
        raise ValueError(f"борт {index}: id — до 32 знаков, латиница, цифры, _ и -")
    icao = item.get("icao_type")
    if not isinstance(icao, str) or _ICAO.fullmatch(icao) is None:
        raise ValueError(f"{ident}: icao_type — 2–4 заглавных символа")
    callsign = item.get("callsign")
    if not isinstance(callsign, str) or _CALLSIGN.fullmatch(callsign) is None:
        raise ValueError(f"{ident}: callsign — до 8 заглавных букв и цифр")
    airline = item.get("airline")
    if airline is not None and (not isinstance(airline, str) or _AIRLINE.fullmatch(airline) is None):
        raise ValueError(f"{ident}: airline — 3 символа")
    mode_s = item.get("mode_s")
    if mode_s is not None:
        if isinstance(mode_s, bool) or not isinstance(mode_s, int):
            raise ValueError(f"{ident}: mode_s — целое")
        if not constants["mode_s_min"] <= mode_s <= constants["mode_s_max"]:
            raise ValueError(f"{ident}: mode_s вне диапазона протокола")
    role = item.get("role")
    if role is not None and not isinstance(role, str):
        raise ValueError(f"{ident}: role — строка")
    note = item.get("note")
    if note is not None and not isinstance(note, str):
        raise ValueError(f"{ident}: note — строка")
    points_raw = item.get("points")
    if not isinstance(points_raw, list) or not points_raw:
        raise ValueError(f"{ident}: нужна хотя бы одна точка")
    points = tuple(_point(raw, ident, i) for i, raw in enumerate(points_raw))
    for prev, nxt in zip(points, points[1:]):
        if nxt.t_s <= prev.t_s:
            raise ValueError(f"{ident}: время точек должно расти")
    return ScriptedAircraft(
        ident, icao, callsign, points,
        airline=airline, mode_s=mode_s,
        role=None if role is None else role.strip(),
        note=None if note is None else note.strip(),
    )


def _point(raw, ident: str, index: int) -> Waypoint:
    if not isinstance(raw, dict):
        raise ValueError(f"{ident}: точка {index} — объект")
    where = f"{ident}, точка {index}"
    t_s = _number(raw.get("t_s"), f"{where}: t_s", 0, 86400)
    lat = _number(raw.get("lat"), f"{where}: lat", -90, 90)
    lon = _number(raw.get("lon"), f"{where}: lon", -180, 180)
    alt = _number(raw.get("alt_ft"), f"{where}: alt_ft", -2000, 200000)
    gs = _number(raw.get("gs_kt"), f"{where}: gs_kt", 0, 2500)
    heading = _number(raw.get("heading"), f"{where}: heading", 0, 360) % 360.0
    if "on_ground" not in raw or not isinstance(raw.get("on_ground"), bool):
        raise ValueError(f"{where}: on_ground — да или нет")
    on_ground = raw["on_ground"]
    if "gear" in raw:
        gear = _ratio(raw.get("gear"), f"{where}: gear")
    else:
        gear = 1.0 if on_ground else 0.0
    flaps = _ratio(raw.get("flaps", 0), f"{where}: flaps")
    pitch = _number(raw.get("pitch", 0), f"{where}: pitch", -90, 90)
    return Waypoint(
        t_s=t_s, lat=lat, lon=lon, alt_ft=alt, gs_kt=gs, heading=heading,
        on_ground=on_ground, gear=gear, flaps=flaps, pitch=pitch,
        lights=_lights(raw.get("lights"), where),
    )


def _lights(raw, where: str) -> Lights:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: lights — объект")
    unknown = set(raw) - set(_LIGHTS)
    if unknown:
        raise ValueError(f"{where}: неизвестный огонь {sorted(unknown)[0]}")
    values = dict(_LIGHT_DEFAULTS)
    for key, value in raw.items():
        if not isinstance(value, bool):
            raise ValueError(f"{where}: lights.{key} — да или нет")
        values[key] = value
    return Lights(**values)


def _number(value, name: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: нужно число")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"{name}: нужно конечное число")
    if not lo <= number <= hi:
        raise ValueError(f"{name}: вне {lo:g}..{hi:g}")
    return number


def _ratio(value, name: str) -> float:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    return _number(value, name, 0, 1)


def _meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return haversine_km(lat1, lon1, lat2, lon2) * 1000.0


def _lerp_circle(a: float, b: float, u: float, center: float) -> float:
    """Короткая дуга. ``center`` 0 — курс 0..360, 180 — долгота −180..180."""
    delta = (b - a + 180.0) % 360.0 - 180.0
    value = a + delta * u
    if center == 0.0:
        return value % 360.0
    return (value + 180.0) % 360.0 - 180.0


def _segment_heading(left: Waypoint, right: Waypoint, u: float) -> float:
    if _meters(left.lat, left.lon, right.lat, right.lon) >= _STILL_M:
        return bearing_deg(left.lat, left.lon, right.lat, right.lon) % 360.0
    return _lerp_circle(left.heading, right.heading, u, 0.0) % 360.0


def _heading_at(points: tuple[Waypoint, ...], index: int, t_s: float, u: float) -> float:
    """Азимут отрезка. На узле с новым курсом — короткая дуга, не скачок."""
    heading = _segment_heading(points[index], points[index + 1], u)
    for node in (index, index + 1):
        blended = _corner_heading(points, node, t_s)
        if blended is not None:
            return blended % 360.0
    return heading % 360.0


def _corner_heading(points: tuple[Waypoint, ...], node: int, t_s: float) -> float | None:
    if not 0 < node < len(points) - 1:
        return None
    prev, here, nxt = points[node - 1], points[node], points[node + 1]
    arrive = _segment_heading(prev, here, 1.0)
    leave = _segment_heading(here, nxt, 0.0)
    delta = (leave - arrive + 180.0) % 360.0 - 180.0
    if abs(delta) < _HEADING_BLEND_DEG:
        return None
    before = here.t_s - prev.t_s
    after = nxt.t_s - here.t_s
    window = min(_TURN_WINDOW_S, before / 2.0, after / 2.0)
    if window <= 1e-9:
        return None
    dt = t_s - here.t_s
    if abs(dt) > window:
        return None
    return _lerp_circle(arrive, leave, (dt + window) / (2.0 * window), 0.0)
