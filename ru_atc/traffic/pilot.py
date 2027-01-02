"""Конечный автомат фаз AI-пилота.

Фаза каждый тик ставит цель кинематике: точку или курс, скорость, и либо
высоту, либо вертикальную скорость. Вместе их задавать нельзя: в модели
вертикаль побеждает, и высота молча выбрасывается. 250 узлов ниже FL100
уже сидят в ``scheduled_speed``, здесь только выбор сегмента.

Точка — это погоня за координатой. Курсор сменяет её на пороге захвата или
когда точка оказалась за хвостом, иначе борт разворачивается назад.

Выталкивание — медленная положительная путевая вдоль носа. Заднего хода
нет: в начале фазы нос один раз ставится на первое плечо, как тягач.

Шасси, закрылки, спойлеры, реверс и огни в ``pose_fields()`` не входят.
Их даёт фаза и высота, кадр протокола собирает менеджер. Плавный ход
створок делает плагин: мозг шлёт цель 0…1.
``ground_hold``, ``give_way`` и ``go_around`` — крючки диспетчера. Дистанцию, занятый
узел и уход по занятости полосы ставит ``separation`` через
``set_separation`` и ``go_around``. Уступка названному борту держит
``give_way_hold`` и не снимает чужое эшелонирование.
В воздухе диспетчер круга и подхода задаёт высоту, курс, скорость,
ожидание, полёт прямо на точку и захват ILS через ``assign_*`` и
``clear_approach``. Пока висит курс, точка или схема ожидания, фаза
маршрут не ведёт. Без этих указаний рейс идёт как раньше.
Без ``auto_clear`` посадка ждёт ``Clearance.LANDING``: на высоте принятия
решения борт сам уходит на второй круг, если «посадку разрешаю» не было.
«Продолжайте заход» снижение не останавливает и посадку не открывает.
Списки точек набора, крейсера, снижения и захода приходят из траектории
CIFP (#30), если схема нашлась. Ограничение скорости точки режет
расписание, но не поднимает его выше 250 узлов ниже FL100.

Старт возможен с любой фазы, в том числе уже в воздухе. Начальное
состояние тогда согласовано с фазой: высота, скорость, вертикаль, земля.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from enum import Enum

from ..airspace import angle_diff, bearing_deg, destination
from .kinematics import (
    INITIAL_CLIMB_FT,
    SPEED_LIMIT_ALT_FT,
    SPEED_LIMIT_KT,
    AircraftKinematics,
    AircraftPerformance,
    KinematicCommand,
    KinematicState,
    SpeedSegment,
    Wind,
    approach_altitude_ft,
    SpeedTarget,
    command_with_speed,
    constrained_ias,
    glideslope_vs_fpm,
    min_air_ias_kt,
    scheduled_speed,
)
from .route import (
    GroundRoute,
    Lights,
    RoutePoint,
    ground_route_from_taxi,
    meters,
    pushback_route_from_taxi,
)

log = logging.getLogger(__name__)

_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_CALLSIGN = re.compile(r"^[A-Z0-9]{1,8}$")
_ICAO = re.compile(r"^[A-Z0-9]{2,4}$")
_AIRLINE = re.compile(r"^[A-Z0-9]{3}$")

# Закрылки — доля 0..1, не градусы. Плавный ход до этой цели делает плагин.
FLAPS_TAKEOFF = 0.4
FLAPS_APPROACH = 0.5
FLAPS_LANDING = 1.0
FLAPS_UP_AGL_FT = 1000.0
LANDING_LIGHTS_FT = 10000.0
# Отрыв в кинематике ставит вертикаль не ниже 100 фут/мин: это и есть набор.
POSITIVE_CLIMB_FPM = 100.0
# Реверс после касания, пока пробег быстрее руления.
REVERSE_UNTIL_KT = 30.0
# Снижение круче этого — воздушные тормоза, иначе они не нужны.
SPEEDBRAKE_DESCENT_FPM = -1000.0
SPEEDBRAKE_DESCENT = 0.6
# Захват точки. В воздухе шаг 0.25 с на 250 узлах — около 30 м, пузырь больше.
AIR_CAPTURE_M = 550.0
AIR_PASS_M = 1600.0
GROUND_CAPTURE_M = 28.0
GROUND_PASS_M = 50.0
PUSH_CAPTURE_M = 14.0
PUSH_PASS_M = 30.0
# Ниже этой высоты над землёй набор ещё не считается, идём с взлёта.
CLIMB_AGL_FT = 200.0
ALT_TOL_FT = 280.0
VS_LEVEL_FPM = 450.0
LINEUP_ALIGN_DEG = 18.0
# Дольше этого исполнительный не крутится на месте: нос ставится на курс ВПП.
LINEUP_FORCE_S = 120.0
# ВПР: без разрешения на посадку ниже этой высоты над полосой — второй круг.
DH_AGL_FT = 200.0
# Захват точки ожидания и «прямо на»: тот же порядок, что захват в воздухе.
HOLD_CAPTURE_M = 700.0
DIRECT_CAPTURE_M = 700.0
# Плечо схемы ожидания, секунды. Стандарт ICAO — около минуты.
HOLD_LEG_S = 60.0
# Луч курсового: борт уже на прямой, можно вести глиссаду фазы захода.
ILS_CROSS_M = 450.0
# Ось захода: порог считается пройденным только после полёта в этом коридоре.
FINAL_AXIS_M = 250.0
# Ближе этого сход с оси на малой высоте — промах, а не ещё непойманный луч.
FINAL_CLOSE_M = 2500.0
# Касание дальше полуширины полосы — не посадка.
RUNWAY_TOUCH_M = 45.0
ILS_HEADING_DEG = 28.0
ILS_INTERCEPT_DEG = 30.0
ILS_ESTABLISH_MIN_M = 250.0
ILS_FINAL_KM = 10.0
# Повторный заход после ухода: перехват прямой примерно на 9 NM.
REJOIN_FINAL_KM = 16.7
_CHUNK_S = 0.25
_MAX_STEP_S = 30.0


class PilotPhase(str, Enum):
    PARKED = "parked"
    PUSHBACK = "pushback"
    TAXI_OUT = "taxi_out"
    LINEUP = "lineup"
    TAKEOFF = "takeoff"
    CLIMB = "climb"
    CRUISE = "cruise"
    DESCENT = "descent"
    APPROACH = "approach"
    LANDING = "landing"
    TAXI_IN = "taxi_in"
    ARRIVED = "arrived"


# Порядок обычного рейса. Уход на второй круг из него выходит назад в набор.
PHASE_ORDER = (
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
    PilotPhase.ARRIVED,
)

PHASE_RU = {
    PilotPhase.PARKED: "стоянка",
    PilotPhase.PUSHBACK: "буксировка",
    PilotPhase.TAXI_OUT: "руление на вылет",
    PilotPhase.LINEUP: "исполнительный",
    PilotPhase.TAKEOFF: "взлёт",
    PilotPhase.CLIMB: "набор",
    PilotPhase.CRUISE: "крейсер",
    PilotPhase.DESCENT: "снижение",
    PilotPhase.APPROACH: "заход",
    PilotPhase.LANDING: "посадка",
    PilotPhase.TAXI_IN: "заруливание",
    PilotPhase.ARRIVED: "на стоянке",
}

_AIR_START = frozenset({
    PilotPhase.CLIMB, PilotPhase.CRUISE, PilotPhase.DESCENT, PilotPhase.APPROACH,
})
_AIR_ATC = frozenset({
    PilotPhase.TAKEOFF, PilotPhase.CLIMB, PilotPhase.CRUISE,
    PilotPhase.DESCENT, PilotPhase.APPROACH,
})
_GROUND_START = frozenset({
    PilotPhase.PARKED, PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT, PilotPhase.LINEUP,
    PilotPhase.TAXI_IN, PilotPhase.ARRIVED,
})


class Clearance(str, Enum):
    PUSHBACK = "pushback"
    TAXI = "taxi"
    LINEUP = "lineup"
    TAKEOFF = "takeoff"
    LANDING = "landing"
    HOLD = "hold"


class PilotEvent(str, Enum):
    READY_FOR_PUSHBACK = "ready_for_pushback"
    PUSHBACK_COMPLETE = "pushback_complete"
    READY_TO_TAXI = "ready_to_taxi"
    HOLDING_SHORT = "holding_short"
    LINED_UP = "lined_up"
    AIRBORNE = "airborne"
    LEVEL_CRUISE = "level_cruise"
    APPROACHING = "approaching"
    LANDED = "landed"
    ON_STAND = "on_stand"
    GO_AROUND = "go_around"
    HOLDING = "holding"
    ESTABLISHED = "established"


@dataclass(frozen=True, slots=True)
class Stand:
    lat: float
    lon: float
    heading_deg: float
    name: str = ""

    def __post_init__(self) -> None:
        _latlon(self.lat, self.lon)
        object.__setattr__(self, "heading_deg", float(self.heading_deg) % 360.0)


@dataclass(frozen=True, slots=True)
class Runway:
    name: str
    lat: float
    lon: float
    heading_deg: float
    elevation_ft: float
    tch_ft: float = 0.0

    def __post_init__(self) -> None:
        _latlon(self.lat, self.lon)
        object.__setattr__(self, "heading_deg", float(self.heading_deg) % 360.0)
        if not -2000.0 <= float(self.elevation_ft) <= 20000.0:
            raise ValueError("высота порога вне -2000..20000 футов")


@dataclass(frozen=True, slots=True)
class PilotPlan:
    """Геометрия одного рейса. Воздушные списки заполняет траектория CIFP."""

    ident: str
    icao_type: str
    callsign: str
    elevation_ft: float
    stand: Stand
    arrival_stand: Stand
    departure_runway: Runway
    arrival_runway: Runway
    pushback: GroundRoute
    taxi_out: GroundRoute
    lineup: RoutePoint
    climb: tuple[RoutePoint, ...]
    cruise_alt_ft: float
    cruise: tuple[RoutePoint, ...]
    descent: tuple[RoutePoint, ...]
    approach: tuple[RoutePoint, ...]
    taxi_in: GroundRoute
    airline: str | None = None
    mode_s: int | None = None
    departure_airport: str = ""
    arrival_airport: str = ""
    ready_s: float = 1.0
    missed: tuple[RoutePoint, ...] = ()
    sid_name: str = ""
    star_name: str = ""
    approach_name: str = ""

    def __post_init__(self) -> None:
        if _ID.fullmatch(self.ident) is None:
            raise ValueError("id борта — до 32 знаков, латиница, цифры, _ и -")
        if _ICAO.fullmatch(self.icao_type) is None:
            raise ValueError("icao_type — 2–4 заглавных символа")
        if _CALLSIGN.fullmatch(self.callsign) is None:
            raise ValueError("callsign — до 8 заглавных букв и цифр")
        if self.airline is not None and _AIRLINE.fullmatch(self.airline) is None:
            raise ValueError("airline — 3 символа")
        if self.mode_s is not None and not 1 <= int(self.mode_s) <= 16777215:
            raise ValueError("mode_s вне диапазона протокола")
        if not -2000.0 <= float(self.elevation_ft) <= 20000.0:
            raise ValueError("высота поля вне -2000..20000 футов")
        if self.cruise_alt_ft < self.elevation_ft + 200.0:
            raise ValueError("эшелон должен быть выше аэродрома")
        if self.ready_s < 0.0:
            raise ValueError("пауза на стоянке не бывает отрицательной")
        object.__setattr__(self, "climb", tuple(self.climb))
        object.__setattr__(self, "cruise", tuple(self.cruise))
        object.__setattr__(self, "descent", tuple(self.descent))
        object.__setattr__(self, "approach", tuple(self.approach))
        object.__setattr__(self, "missed", tuple(self.missed))


@dataclass(frozen=True, slots=True)
class Surfaces:
    """Механизация и огни кадра. Доли 0…1 — цель, плагин ведёт к ней плавно."""

    gear: float
    flaps: float
    lights: Lights
    spoilers: float = 0.0
    speedbrakes: float = 0.0
    slats: float = 0.0
    reverse: float = 0.0


class Chase:
    """Одна текущая точка ломаной. Сменяется на захвате и когда точка за хвостом."""

    def __init__(
        self,
        points: tuple[RoutePoint, ...],
        holds: tuple[RoutePoint, ...] = (),
        *,
        capture_m: float,
        pass_m: float,
    ) -> None:
        self.points = tuple(points)
        self.holds = tuple(holds)
        self.capture_m = capture_m
        self.pass_m = pass_m
        self.index = 0
        self.done = not self.points
        self.holding = False
        # Ожидания, на которых уже отпустили. Следующая точка в тех же 25 м
        # не должна останавливать борт второй раз: узлы графа часто ближе.
        self._cleared_holds: set[int] = set()

    def current(self) -> RoutePoint | None:
        if self.done or not self.points or self.index >= len(self.points):
            return None
        return self.points[self.index]

    def is_hold(self, point: RoutePoint) -> bool:
        return any(
            index not in self._cleared_holds
            and meters(point.lat, point.lon, hold.lat, hold.lon) <= 25.0
            for index, hold in enumerate(self.holds)
        )

    def arm(self, lat: float, lon: float, track: float | None = None) -> None:
        """Пропустить точку под бортом или уже за хвостом. Последнюю и ожидание не трогать.

        Иначе пробег, который кончился дальше съезда, разворачивается к съезду назад.
        """
        limit = min(40.0, self.capture_m * 0.4)
        while self.index < len(self.points) - 1:
            point = self.points[self.index]
            if self.is_hold(point):
                return
            dist = meters(lat, lon, point.lat, point.lon)
            behind = False
            if track is not None and dist >= 5.0:
                behind = angle_diff(bearing_deg(lat, lon, point.lat, point.lon), track) > 90.0
            if dist > limit and not behind:
                return
            self.index += 1

    def observe(self, lat: float, lon: float, gs: float, track: float) -> None:
        if self.done or self.holding or not self.points:
            return
        for _ in range(8):
            point = self.points[self.index]
            dist = meters(lat, lon, point.lat, point.lon)
            fly_over = bool(getattr(point, "fly_over", False))
            # Пролёт над точкой: не срезать угол за 550 м. Захват — уже у точки.
            capture = 90.0 if fly_over else self.capture_m
            pass_limit = 350.0 if fly_over else self.pass_m
            passed = False
            if gs >= 3.0 and dist <= pass_limit:
                bearing = bearing_deg(lat, lon, point.lat, point.lon)
                passed = angle_diff(bearing, track) > 100.0
            if dist > capture and not passed:
                return
            if self.is_hold(point):
                self.holding = True
                return
            if self.index + 1 >= len(self.points):
                self.done = True
                return
            self.index += 1

    def release(self) -> None:
        """Ожидание отпущено. Последняя точка закрывает участок.

        Все точки ожидания в пузыре текущей точки считаются пройденными.
        Иначе следующий узел в 15 м от того же hold short снова ставит борт.
        """
        current = self.current()
        if current is not None:
            for index, hold in enumerate(self.holds):
                if meters(current.lat, current.lon, hold.lat, hold.lon) <= 25.0:
                    self._cleared_holds.add(index)
        self.holding = False
        if self.index + 1 >= len(self.points):
            self.done = True
            return
        self.index += 1


@dataclass
class AtcGuidance:
    """Указания круга и подхода. Пустое поле — фаза ведёт борт сама."""

    altitude_ft: float | None = None
    heading_deg: float | None = None
    ias_kt: float | None = None
    direct: RoutePoint | None = None
    hold_fix: RoutePoint | None = None
    hold_inbound: float | None = None
    hold_right: bool = True
    hold_leg: str = ""
    hold_leg_t: float = 0.0
    approach_cleared: bool = False
    established: bool = False

    def nav_locked(self) -> bool:
        """Курс, точка, схема или перехват ILS. Одна высота маршрут не снимает."""
        if self.hold_fix is not None or self.direct is not None:
            return True
        if self.heading_deg is not None:
            return True
        return bool(self.approach_cleared and not self.established)


def presentation(phase: PilotPhase, state: KinematicState) -> Surfaces:
    """Шасси, закрылки, спойлеры, реверс и огни этой фазы.

    Высота — футы MSL, как в кадре v1. Стробы с исполнительного и в воздухе.
    Посадочные ниже 10 000 футов на ВПП и в воздухе. Рулёжные — на рулении
    и буксировке, не на полосе. Шасси убираются после отрыва при наборе
    и выпускаются на заходе. Закрылки взлётные до 1000 футов над землёй,
    посадочные на заходе и быстром пробеге. Спойлеры — после касания,
    воздушные тормоза — на крутом снижении. Реверс — после касания,
    пока скорость выше рулёжной.
    """
    agl = state.alt_ft - state.ground_ft
    airborne = not state.on_ground
    gear = 1.0
    if airborne and phase not in (PilotPhase.APPROACH, PilotPhase.LANDING):
        if phase is PilotPhase.TAKEOFF:
            gear = 0.0 if state.vs_fpm >= POSITIVE_CLIMB_FPM else 1.0
        else:
            gear = 0.0

    flaps = 0.0
    if phase in (PilotPhase.LINEUP, PilotPhase.TAKEOFF) or (
        phase is PilotPhase.CLIMB and agl < FLAPS_UP_AGL_FT
    ):
        flaps = FLAPS_TAKEOFF
    elif phase is PilotPhase.APPROACH:
        flaps = FLAPS_LANDING if state.ias_kt < 170.0 else FLAPS_APPROACH
    elif phase is PilotPhase.LANDING and (airborne or state.gs_kt > 40.0):
        flaps = FLAPS_LANDING

    spoilers = 0.0
    speedbrakes = 0.0
    reverse = 0.0
    if phase is PilotPhase.LANDING and state.on_ground:
        spoilers = 1.0
        speedbrakes = 1.0
        if state.gs_kt > REVERSE_UNTIL_KT:
            reverse = 1.0
    elif phase is PilotPhase.DESCENT and state.vs_fpm <= SPEEDBRAKE_DESCENT_FPM:
        speedbrakes = SPEEDBRAKE_DESCENT

    on_runway = phase in (PilotPhase.LINEUP, PilotPhase.TAKEOFF, PilotPhase.LANDING)
    slow_roll = phase is PilotPhase.LANDING and state.on_ground and state.gs_kt < REVERSE_UNTIL_KT
    taxi_light = phase in (PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT, PilotPhase.TAXI_IN) or slow_roll
    landing = False
    strobe = False
    if not slow_roll and (airborne or on_runway):
        strobe = True
        landing = state.alt_ft < LANDING_LIGHTS_FT
    slats = flaps
    return Surfaces(
        gear, flaps, Lights(taxi_light, landing, True, strobe, True),
        spoilers=spoilers, speedbrakes=speedbrakes, slats=slats, reverse=reverse,
    )


def with_taxi_routes(plan: PilotPlan, *, departure=None, arrival=None) -> PilotPlan:
    """Подставить маршруты #27. Воздушные участки и исполнительный не меняются.

    ``departure`` и ``arrival`` — объекты с ``points``, ``hold_shorts`` и,
    для вылета, ``pushback``. Импорт ``taxi_route`` отсюда не нужен.
    """
    changes = {}
    if departure is not None:
        changes["pushback"] = pushback_route_from_taxi(departure)
        changes["taxi_out"] = ground_route_from_taxi(departure)
    if arrival is not None:
        changes["taxi_in"] = ground_route_from_taxi(arrival)
    if not changes:
        return plan
    return replace(plan, **changes)


def initial_state(
    plan: PilotPlan,
    phase: PilotPhase,
    performance: AircraftPerformance,
    wind: Wind | None = None,
) -> KinematicState:
    """Согласованное состояние для старта сразу с этой фазы.

    В воздухе высота выше поля, IAS — из расписания сегмента, вертикаль
    по знаку фазы. На земле скорость нулевая, кроме пробега: там ещё
    есть путевая, и фаза посадки её гасит.
    """
    elev = plan.elevation_ft
    wind = wind if wind is not None else Wind.calm()
    if phase in (PilotPhase.PARKED, PilotPhase.PUSHBACK):
        return _ground(plan.stand.lat, plan.stand.lon, plan.stand.heading_deg, 0.0, elev)
    if phase is PilotPhase.TAXI_OUT:
        return _taxi_start(plan, elev)
    if phase in (PilotPhase.LINEUP, PilotPhase.TAKEOFF):
        return _ground(plan.lineup.lat, plan.lineup.lon, plan.departure_runway.heading_deg, 0.0, elev)
    if phase is PilotPhase.CLIMB:
        origin, heading = _along(plan.climb, plan.departure_runway.heading_deg)
        return _air_at(plan, origin, heading, SpeedSegment.INITIAL_CLIMB,
                       vs_sign=1.0, performance=performance, wind=wind, fallback_alt=elev + 1500.0)
    if phase is PilotPhase.CRUISE:
        return _cruise_start(plan, performance, wind)
    if phase is PilotPhase.DESCENT:
        origin, heading = _along(plan.descent, plan.arrival_runway.heading_deg)
        return _air_at(plan, origin, heading, SpeedSegment.DESCENT,
                       vs_sign=-1.0, performance=performance, wind=wind, fallback_alt=plan.cruise_alt_ft)
    if phase is PilotPhase.APPROACH:
        return _approach_start(plan, performance, wind)
    if phase is PilotPhase.LANDING:
        gs = performance.vref_kt * 0.8
        return _ground(plan.arrival_runway.lat, plan.arrival_runway.lon,
                       plan.arrival_runway.heading_deg, gs, elev)
    if phase is PilotPhase.TAXI_IN:
        if not plan.taxi_in.points:
            raise ValueError("заруливание: нужен маршрут")
        first = plan.taxi_in.points[0]
        heading = plan.arrival_runway.heading_deg
        if len(plan.taxi_in.points) > 1:
            nxt = plan.taxi_in.points[1]
            heading = bearing_deg(first.lat, first.lon, nxt.lat, nxt.lon)
        return _ground(first.lat, first.lon, heading, 0.0, elev)
    if phase is PilotPhase.ARRIVED:
        gate = plan.arrival_stand
        return _ground(gate.lat, gate.lon, gate.heading_deg, 0.0, elev)
    raise ValueError(f"неизвестная фаза {phase}")


class Pilot:
    """Один борт. ``step`` двигает фазу и кинематику. Ветер — снаружи, один на всех.

    ``auto_clear`` сам выдаёт то разрешение, которого фаза ждёт: так
    headless-рейс проходит без диспетчера. Без флага фаза стоит, пока
    не позовут ``grant`` или ``release_hold``. На заходе без
    ``Clearance.LANDING`` на ВПР вызывается ``go_around``.
    """

    def __init__(
        self,
        plan: PilotPlan,
        performance: AircraftPerformance,
        *,
        phase: PilotPhase = PilotPhase.PARKED,
        state: KinematicState | None = None,
        wind: Wind | None = None,
        auto_clear: bool = False,
    ) -> None:
        self.plan = plan
        self.performance = performance
        self.auto_clear = auto_clear
        self.phase = phase
        self.t = 0.0
        self.phase_started = 0.0
        self.phases = [phase]
        self.phase_at = [0.0]
        self.events: list[PilotEvent] = []
        self.waiting_for: Clearance | None = None
        self.last_command = KinematicCommand()
        self.record_commands = False
        self.commands: list[tuple[PilotPhase, KinematicCommand]] = []
        self.ground_hold = False
        self.separation_hold = False
        self.give_way_hold = False
        self.give_way_to = ""
        self.back_taxi = False
        self.back_taxi_escape = False
        self._back_taxi_from = None
        self.taxi_network = None
        self._was_on_final = False
        self._ga_count = 0
        self._ga_reason = ""
        self._ga_reasons: list = []
        self._rejoin_leg = ""
        self._circuit_loops = 0
        self._diverted_after_ga = False
        self._remove_after_ga = False
        self.follow_gs_kt: float | None = None
        self.lineup_forced = False
        self.liftoff_m: float | None = None
        self.approach_heading_error = 0.0
        self.min_agl = 0.0
        self.max_alt = plan.elevation_ft
        self._granted: set[Clearance] = set()
        self._chase = Chase((), capture_m=GROUND_CAPTURE_M, pass_m=GROUND_PASS_M)
        self._hold_open = False
        self._hold_token = 0
        self._released_token = 0
        self._push_aimed = False
        self._push_done = False
        self._lined = False
        self._announced_ready = False
        self._missed: tuple[RoutePoint, ...] | None = None
        self._going_around = False
        self._missed_recovered = False
        self._ils_inbound = False
        self._ils_committed = False
        self._leg_heading = plan.departure_runway.heading_deg
        self.atc = AtcGuidance()
        wind = wind if wind is not None else Wind.calm()
        if state is None:
            state = initial_state(plan, phase, performance, wind)
        else:
            _check_supplied(phase, state, plan)
        self._announced_airborne = not state.on_ground
        self.kinematics = AircraftKinematics(performance, state, wind)
        self._arm_phase(phase)

    @property
    def state(self) -> KinematicState:
        return self.kinematics.state

    @property
    def surfaces(self) -> Surfaces:
        return presentation(self.phase, self.state)

    def grant(self, clearance: Clearance) -> None:
        """Разрешение диспетчера. ``HOLD`` отпускает текущее ожидание на рулении."""
        if clearance is Clearance.HOLD:
            self.release_hold()
            return
        self._granted.add(clearance)
        if self.waiting_for is clearance:
            self.waiting_for = None

    def release_hold(self) -> None:
        self._released_token = self._hold_token
        if self.waiting_for is Clearance.HOLD:
            self.waiting_for = None

    def release_air_hold(self) -> None:
        """Снять схему ожидания в воздухе. Курс остаётся текущий."""
        holding_air = self.atc.hold_fix is not None
        self.atc.hold_fix = None
        self.atc.hold_leg = ""
        if holding_air and self.atc.heading_deg is None and self.atc.direct is None:
            self.atc.heading_deg = self.state.heading_deg

    def set_ground_hold(self, held: bool) -> None:
        """Диспетчер останавливает борт на рулении. Фаза и курсор не двигаются."""
        self.ground_hold = bool(held)

    def set_give_way(self, other: str = "", *, held: bool = True) -> None:
        """Уступить названному борту. Пока ``held``, фаза стоит, курсор не прыгает."""
        self.give_way_hold = bool(held)
        self.give_way_to = " ".join(str(other or "").split()) if held else ""

    def set_separation(self, *, hold: bool, follow_gs_kt: float | None = None) -> None:
        """Эшелонирование: полная остановка или потолок путевой на рулении."""
        self.separation_hold = bool(hold)
        if follow_gs_kt is None:
            self.follow_gs_kt = None
        else:
            self.follow_gs_kt = max(0.0, float(follow_gs_kt))

    def replace_taxi_route(self, route: GroundRoute, *, arrival: bool) -> None:
        """Перестроить оставшийся путь руления в обход занятых узлов."""
        if arrival:
            self.plan = replace(self.plan, taxi_in=route)
        else:
            self.plan = replace(self.plan, taxi_out=route)
        if self.phase in (PilotPhase.TAXI_OUT, PilotPhase.TAXI_IN, PilotPhase.PUSHBACK):
            self._arm_phase(self.phase)

    def taxi_target(self):
        """Текущая точка руления или ``None``, если участок кончился."""
        if self.phase not in (
            PilotPhase.PUSHBACK, PilotPhase.TAXI_OUT, PilotPhase.TAXI_IN, PilotPhase.LINEUP,
        ):
            return None
        return self._chase.current()

    def held_on_ground(self) -> bool:
        return self.ground_hold or self.separation_hold or self.give_way_hold

    def go_around(self, reason: str = "") -> bool:
        """Уход с захода или с ещё не приземлённой посадки.

        Если в плане есть опубликованный уход, борт идёт по его точкам.
        Иначе одна точка впереди по курсу ВПП и набор до её высоты:
        крейсер вылета сюда не подставляется. Разворота назад к порогу нет.
        """
        state = self.state
        if self.phase not in (PilotPhase.APPROACH, PilotPhase.LANDING):
            return False
        if state.on_ground:
            _dist, xtk, _on_side = self._localizer()
            if abs(xtk) <= RUNWAY_TOUCH_M:
                return False
            # Касание вне полосы — не пробег: поднимаем борт на уход.
            state.on_ground = False
            state.alt_ft = float(state.ground_ft) + 1.0
        if self.plan.missed:
            self._missed = tuple(self.plan.missed)
        else:
            runway = self.plan.arrival_runway
            lat, lon = destination(state.lat, state.lon, runway.heading_deg, 8.0)
            alt = max(state.alt_ft + 1500.0, runway.elevation_ft + 2000.0)
            self._missed = (RoutePoint(lat, lon, "missed", alt),)
        self._granted.discard(Clearance.LANDING)
        self.waiting_for = None
        self._going_around = True
        self._ga_count = int(getattr(self, "_ga_count", 0) or 0) + 1
        self._ga_t = self.t
        self._ga_reason = str(reason or "уход")
        self._ga_reasons = list(getattr(self, "_ga_reasons", []) or [])
        self._ga_reasons.append((round(self.t, 1), self._ga_reason))
        self._rejoin_leg = "climb"
        self._circuit_loops = 0
        log.warning(
            "AI уход: %s причина %s",
            self.plan.callsign, self._ga_reason,
        )
        self._missed_recovered = False
        self._ils_inbound = False
        self._ils_committed = False
        self.atc.approach_cleared = False
        self.atc.established = False
        self.atc.direct = None
        self.atc.heading_deg = None
        self.atc.hold_fix = None
        self.atc.hold_leg = ""
        self._enter(PilotPhase.CLIMB)
        self._emit(PilotEvent.GO_AROUND)
        return True

    def assign_altitude(self, alt_ft: float) -> None:
        """Держать высоту. Эшелон сюда уже переведён в футы."""
        self._require_airborne("высота")
        height = float(alt_ft)
        if height != height or height in (float("inf"), float("-inf")):
            raise ValueError("высота: нужно конечное число")
        floor = float(self.plan.elevation_ft) + 200.0
        if height < floor:
            raise ValueError("высота ниже безопасной над аэродромом")
        if height > self.performance.ceiling_ft:
            raise ValueError("высота выше потолка типа")
        self.atc.altitude_ft = height

    def assign_heading(self, heading_deg: float) -> None:
        """Курс. Схема, прямая на точку и захват ILS снимаются."""
        self._require_airborne("курс")
        heading = float(heading_deg) % 360.0
        if heading != heading:
            raise ValueError("курс: нужно конечное число")
        self.atc.heading_deg = heading
        self.atc.direct = None
        self.atc.hold_fix = None
        self.atc.hold_leg = ""
        self.atc.approach_cleared = False
        self.atc.established = False
        self._leg_heading = heading

    def assign_speed(self, ias_kt: float) -> None:
        """Приборная скорость, узлы. Ниже FL100 потолок 250 узлов."""
        self._require_airborne("скорость")
        knots = float(ias_kt)
        if knots != knots or knots in (float("inf"), float("-inf")):
            raise ValueError("скорость: нужно конечное число")
        floor = min_air_ias_kt(self.performance)
        if knots < floor:
            raise ValueError("скорость ниже запаса к скорости сваливания")
        if knots > self.performance.max_ias_kt:
            raise ValueError("скорость выше предельной для типа")
        self.atc.ias_kt = knots

    def assign_direct(self, point: RoutePoint) -> None:
        """Прямо на точку. Курс и схема ожидания снимаются."""
        self._require_airborne("прямо на точку")
        if not isinstance(point, RoutePoint):
            raise ValueError("прямо на точку: нужна точка маршрута")
        self.atc.direct = point
        self.atc.heading_deg = None
        self.atc.hold_fix = None
        self.atc.hold_leg = ""
        self.atc.approach_cleared = False
        self.atc.established = False

    def assign_hold(
        self,
        point: RoutePoint,
        *,
        inbound_deg: float | None = None,
        right_turns: bool = True,
    ) -> None:
        """Ожидание по схеме над точкой. Пока нет другого указания, круг не кончается."""
        self._require_airborne("ожидание")
        if not isinstance(point, RoutePoint):
            raise ValueError("ожидание: нужна точка маршрута")
        inbound = self.state.heading_deg if inbound_deg is None else float(inbound_deg)
        self.atc.hold_fix = point
        self.atc.hold_inbound = inbound % 360.0
        self.atc.hold_right = bool(right_turns)
        self.atc.hold_leg = "to_fix"
        self.atc.hold_leg_t = self.t
        self.atc.direct = None
        self.atc.heading_deg = None
        self.atc.approach_cleared = False
        self.atc.established = False

    def clear_approach(self) -> None:
        """Разрешение захода: перехват курсового, затем фаза захода."""
        self._require_airborne("заход")
        self.atc.approach_cleared = True
        self.atc.established = False
        self.atc.hold_fix = None
        self.atc.hold_leg = ""
        self._ils_inbound = False
        self._ils_committed = False

    def resume_own_navigation(self) -> None:
        """Снять курс, точку, схему и заход. Высота и скорость остаются."""
        self.atc.heading_deg = None
        self.atc.direct = None
        self.atc.hold_fix = None
        self.atc.hold_leg = ""
        self.atc.approach_cleared = False
        self.atc.established = False

    def _require_airborne(self, what: str) -> None:
        if self.state.on_ground or self.phase not in _AIR_ATC:
            raise ValueError(f"{what}: борт не в воздухе")

    def step(self, dt: float) -> KinematicState:
        """Один интервал. Внутри режется по 0.25 с, чтобы точка сменилась до разворота назад."""
        _check_dt(dt)
        if dt == 0.0:
            return self.state
        self._apply_auto_clear()
        left = float(dt)
        while left > 1e-12:
            part = min(_CHUNK_S, left)
            self.t += part
            self._once(part)
            self._note_envelope()
            left -= part
        return self.state

    def protocol_fields(self, *, spawn: bool) -> dict:
        """Кадр ``spawn`` или ``update`` v1. ``t_s`` нет: это не часы сценария.

        Поза — из кинематики. Шасси, закрылки, спойлеры, тормоза, реверс
        и огни добавляет фаза: в ``pose_fields()`` их нет.
        """
        state = self.state
        surf = self.surfaces
        body = state.pose_fields()
        body["id"] = self.plan.ident
        body["gear"] = surf.gear
        body["flaps"] = surf.flaps
        body["spoilers"] = surf.spoilers
        body["speedbrakes"] = surf.speedbrakes
        body["slats"] = surf.slats
        body["reverse"] = surf.reverse
        body["lights"] = surf.lights.as_dict()
        if spawn:
            body["icao_type"] = self.plan.icao_type
            body["callsign"] = self.plan.callsign
            if self.plan.airline:
                body["airline"] = self.plan.airline
            if self.plan.mode_s is not None:
                body["mode_s"] = self.plan.mode_s
        return body

    def status(self) -> str:
        state = self.state
        wait = self.waiting_for.value if self.waiting_for is not None else "-"
        return (
            f"{self.phase.value} t={self.t:.0f} alt={state.alt_ft:.0f} "
            f"gs={state.gs_kt:.0f} ias={state.ias_kt:.0f} vs={state.vs_fpm:.0f} "
            f"hdg={state.heading_deg:.0f} ground={state.on_ground} wait={wait}"
        )

    def _apply_auto_clear(self) -> None:
        if not self.auto_clear or self.waiting_for is None:
            return
        self.grant(self.waiting_for)

    def _once(self, dt: float) -> None:
        # ВПР смотрим и при векторении: иначе курс на заходе пропускает второй круг.
        if self.phase is PilotPhase.APPROACH and self._must_go_around():
            self.go_around("нет разрешения на посадку к высоте решения")
        if self._fly_assigned_nav(dt):
            if self.phase is PilotPhase.APPROACH and self._must_go_around():
                self.go_around("нет разрешения на посадку к высоте решения")
            return
        phase = self.phase
        if phase is PilotPhase.PARKED:
            self._parked(dt)
        elif phase is PilotPhase.PUSHBACK:
            self._pushback(dt)
        elif phase is PilotPhase.TAXI_OUT:
            self._taxi(dt, to_lineup=True)
        elif phase is PilotPhase.LINEUP:
            self._lineup(dt)
        elif phase is PilotPhase.TAKEOFF:
            self._takeoff(dt)
        elif phase is PilotPhase.CLIMB:
            self._climb(dt)
        elif phase is PilotPhase.CRUISE:
            self._cruise(dt)
        elif phase is PilotPhase.DESCENT:
            self._descent(dt)
        elif phase is PilotPhase.APPROACH:
            self._approach(dt)
        elif phase is PilotPhase.LANDING:
            self._landing(dt)
        elif phase is PilotPhase.TAXI_IN:
            self._taxi(dt, to_lineup=False)
        else:
            self._arrived(dt)

    def _parked(self, dt: float) -> None:
        if self._cleared_to_leave_stand():
            self._enter(PilotPhase.PUSHBACK if self.plan.pushback.points else PilotPhase.TAXI_OUT)
            return
        self._stop(dt, self.plan.stand.heading_deg)
        if self._announced_ready or self.t < self.plan.ready_s:
            return
        self._announced_ready = True
        if self.plan.pushback.points:
            self._emit(PilotEvent.READY_FOR_PUSHBACK)
            self.waiting_for = Clearance.PUSHBACK
        else:
            self._emit(PilotEvent.READY_TO_TAXI)
            self.waiting_for = Clearance.TAXI

    def _cleared_to_leave_stand(self) -> bool:
        if self.plan.pushback.points:
            return Clearance.PUSHBACK in self._granted
        return Clearance.TAXI in self._granted

    def _back_taxi_room(self) -> bool:
        """Разворот назад допустим, только если дуга остаётся на рулёжной сети."""
        from .spawner import back_taxi_has_room
        runway = (
            self.plan.arrival_runway
            if self.phase is PilotPhase.TAXI_IN
            else self.plan.departure_runway
        )
        return back_taxi_has_room(
            getattr(self, "taxi_network", None),
            self.state.lat, self.state.lon, self.state.heading_deg,
            airport_lat=float(runway.lat), airport_lon=float(runway.lon),
        )

    def _begin_or_continue_back_taxi(self, dt: float) -> bool:
        """Сдать назад. В тупике места нет — стоим и не сходим с покрытия."""
        if not self.back_taxi:
            return False
        if not self.back_taxi_escape and not self._back_taxi_room():
            self.back_taxi = False
            self._back_taxi_from = None
            # В тупике разворот увёл бы со стоянки: остаёмся и ждём.
            self.set_give_way(held=True)
            self._stop(dt, self.state.heading_deg)
            return True
        if self._back_taxi_from is None:
            self._back_taxi_from = (self.state.lat, self.state.lon)
        moved = meters(
            self._back_taxi_from[0], self._back_taxi_from[1],
            self.state.lat, self.state.lon,
        )
        limit = 18.0 if self.back_taxi_escape else 35.0
        if moved >= limit:
            self.back_taxi = False
            self.back_taxi_escape = False
            self._back_taxi_from = None
            return False
        back = (self.state.heading_deg + 180.0) % 360.0
        self._fly(dt, self._speed(SpeedSegment.TAXI, heading_deg=back, airborne=False))
        return True

    def _pushback(self, dt: float) -> None:
        if self._begin_or_continue_back_taxi(dt):
            return
        if self._push_done and Clearance.TAXI in self._granted:
            self._enter(PilotPhase.TAXI_OUT)
            return
        if self.held_on_ground():
            self._stop(dt, self.state.heading_deg)
            return
        if not self._push_aimed:
            self._aim_along_chase()
            self._push_aimed = True
        if self._push_done:
            self._stop(dt, self.state.heading_deg)
            return
        point = self._chase.current()
        if point is None:
            self._finish_pushback()
            self._stop(dt, self.state.heading_deg)
            return
        self._fly(dt, self._speed(SpeedSegment.PUSHBACK, lat=point.lat, lon=point.lon, airborne=False))
        self._chase.observe(self.state.lat, self.state.lon, self.state.gs_kt, self.state.track_deg)
        if self._chase.done or self._chase.holding:
            self._finish_pushback()

    def _finish_pushback(self) -> None:
        if self._push_done:
            return
        self._push_done = True
        self._emit(PilotEvent.PUSHBACK_COMPLETE)
        self._emit(PilotEvent.READY_TO_TAXI)
        self.waiting_for = Clearance.TAXI

    def _aim_along_chase(self) -> None:
        """Нос на первую точку. Тягач разворачивает борт, модель назад не едет."""
        point = self._chase.current()
        if point is None:
            return
        state = self.state
        bearing = bearing_deg(state.lat, state.lon, point.lat, point.lon)
        state.heading_deg = bearing
        state.track_deg = bearing

    def _face_taxi_out(self) -> None:
        """Нос на первое плечо руления, если оно за хвостом.

        Тягач в конце выталкивания ставит нос на рулёжку. Точка ближе 8 м
        уже под бортом, её пропускаем и смотрим следующую.
        """
        state = self.state
        for point in self.plan.taxi_out.points:
            if meters(state.lat, state.lon, point.lat, point.lon) < 8.0:
                continue
            bearing = bearing_deg(state.lat, state.lon, point.lat, point.lon)
            if angle_diff(bearing, state.heading_deg) > 90.0:
                state.heading_deg = bearing
                state.track_deg = bearing
            return

    def _taxi(self, dt: float, *, to_lineup: bool) -> None:
        if self._begin_or_continue_back_taxi(dt):
            return
        if self.held_on_ground():
            self._stop(dt, self.state.heading_deg)
            return
        if self._chase.holding:
            self._hold(dt, to_lineup=to_lineup)
            return
        if self._chase.done:
            if to_lineup:
                self._enter(PilotPhase.LINEUP)
                return
            # Точка стоянки захвачена на скорости руления. Гасим её здесь,
            # иначе «на стоянке» ещё катится.
            self._stop(dt, self.state.heading_deg)
            if self.state.gs_kt < 1.0:
                self._enter(PilotPhase.ARRIVED)
            return
        point = self._chase.current()
        if point is None:
            self._chase.done = True
            self._stop(dt, self.state.heading_deg)
            return
        segment = self._taxi_segment(point)
        command = self._speed(segment, lat=point.lat, lon=point.lon, airborne=False)
        self._fly(dt, self._capped_taxi(command))
        self._chase.observe(self.state.lat, self.state.lon, self.state.gs_kt, self.state.track_deg)

    def _taxi_segment(self, point: RoutePoint) -> SpeedSegment:
        state = self.state
        dist = meters(state.lat, state.lon, point.lat, point.lon)
        bearing = bearing_deg(state.lat, state.lon, point.lat, point.lon)
        sharp = angle_diff(bearing, state.heading_deg) > 50.0 and dist < 250.0
        near_hold = self._chase.is_hold(point) and dist < 180.0
        last = self._chase.index >= len(self._chase.points) - 1
        close_end = last and dist < 220.0
        if sharp or near_hold or close_end:
            return SpeedSegment.TAXI_SLOW
        return SpeedSegment.TAXI

    def _hold(self, dt: float, *, to_lineup: bool) -> None:
        if not self._hold_open:
            self._hold_open = True
            self._hold_token += 1
            self._emit(PilotEvent.HOLDING_SHORT)
            last = self._chase.index >= len(self._chase.points) - 1
            self.waiting_for = Clearance.LINEUP if to_lineup and last else Clearance.HOLD
        if self._hold_released(to_lineup):
            self._hold_open = False
            self.waiting_for = None
            done_after = self._chase.index >= len(self._chase.points) - 1
            self._chase.release()
            if to_lineup and done_after:
                self._enter(PilotPhase.LINEUP)
            return
        self._stop(dt, self.state.heading_deg)

    def _hold_released(self, to_lineup: bool) -> bool:
        if self.waiting_for is Clearance.LINEUP:
            return Clearance.LINEUP in self._granted
        if self.waiting_for is Clearance.HOLD:
            return self._released_token >= self._hold_token
        return self._released_token >= self._hold_token or (to_lineup and Clearance.LINEUP in self._granted)

    def _lineup(self, dt: float) -> None:
        if self._lined and Clearance.TAKEOFF in self._granted:
            self._enter(PilotPhase.TAKEOFF)
            return
        if self.held_on_ground():
            self._stop(dt, self.state.heading_deg)
            return
        state = self.state
        runway = self.plan.departure_runway
        point = self.plan.lineup
        dist = meters(state.lat, state.lon, point.lat, point.lon)
        error = angle_diff(state.heading_deg, runway.heading_deg)
        # Удержание на исполнительном может длиться дольше LINEUP_FORCE_S.
        # Пока точка далеко, продолжаем руление, а не замираем с выровненным курсом.
        if dist > 70.0:
            self._fly(dt, self._speed(SpeedSegment.TAXI_SLOW, lat=point.lat, lon=point.lon, airborne=False))
        else:
            if self.t - self.phase_started >= LINEUP_FORCE_S and error > LINEUP_ALIGN_DEG:
                state.heading_deg = runway.heading_deg
                state.track_deg = runway.heading_deg
                self.lineup_forced = True
                error = 0.0
            gs = 0.0 if error <= LINEUP_ALIGN_DEG else self.performance.taxi_slow_kt
            self._fly(dt, KinematicCommand(gs_kt=gs, heading_deg=runway.heading_deg, airborne=False))
        state = self.state
        dist = meters(state.lat, state.lon, point.lat, point.lon)
        error = angle_diff(state.heading_deg, runway.heading_deg)
        if not self._lined and dist < 80.0 and error <= LINEUP_ALIGN_DEG and state.gs_kt < 6.0:
            self._lined = True
            self._emit(PilotEvent.LINED_UP)
            self.waiting_for = Clearance.TAKEOFF

    def _takeoff(self, dt: float) -> None:
        runway = self.plan.departure_runway
        # Высота без вертикали: вместе модель оставит только вертикаль.
        # Цель выше полосы разрешает отрыв, набор до неё доделает фаза набора.
        self._fly(dt, self._speed(
            SpeedSegment.TAKEOFF,
            alt_ft=self.plan.cruise_alt_ft,
            heading_deg=runway.heading_deg,
            airborne=True,
        ))
        state = self.state
        if not state.on_ground and not self._announced_airborne:
            self._announced_airborne = True
            self.liftoff_m = meters(state.lat, state.lon, self.plan.lineup.lat, self.plan.lineup.lon)
            self._emit(PilotEvent.AIRBORNE)
        if not state.on_ground and state.alt_ft - state.ground_ft >= CLIMB_AGL_FT:
            self._enter(PilotPhase.CLIMB)

    def _climb(self, dt: float) -> None:
        # Уход держит свою высоту и курс ВПП. Эшелон вылета здесь чужой:
        # после захвата точки борт выравнивается, а не лезет на FL350.
        if self._missed is not None:
            agl = self.state.alt_ft - self.state.ground_ft
            # Круг строим сами после набора, даже если разрешение на заход ещё в эфире.
            ga_t = getattr(self, "_ga_t", None)
            if agl >= 800.0 and self.t - float(self.t if ga_t is None else ga_t) >= 40.0:
                self._fly_missed_rejoin(dt)
                return
            # Точка ухода иногда не захватывается. После набора высоты
            # повторный заход всё равно должен начаться.
            if (
                not self._chase.done
                and self.t - float(self.t if getattr(self, "_ga_t", None) is None else self._ga_t) >= 80.0
                and agl >= 700.0
            ):
                self._chase.done = True
                self._chase.index = len(self._chase.points)
            point = self._chase.current()
            target = self._missed_altitude()
            if point is not None and point.alt_ft is not None:
                target = float(point.alt_ft)
            self._fly_towards(dt, self._climb_segment(), target, point)
            return
        # Ограничение точки, которую уже переросли, вниз не тянет: набор
        # продолжает к эшелону, а не снижается обратно на 2500.
        point = self._chase.current()
        target = self.plan.cruise_alt_ft
        if point is not None and point.alt_ft is not None and self.state.alt_ft < float(point.alt_ft) + 150.0:
            target = min(float(point.alt_ft), self.plan.cruise_alt_ft)
        target = self._assigned_altitude(target)
        self._fly_towards(dt, self._climb_segment(), target, point)
        if self.atc.nav_locked():
            return
        cruise = self._assigned_altitude(self.plan.cruise_alt_ft)
        if self._leveled(cruise) and self._chase.done:
            self._enter(PilotPhase.CRUISE)

    def _missed_altitude(self) -> float:
        if self._missed:
            for point in reversed(self._missed):
                if point.alt_ft is not None:
                    return float(point.alt_ft)
        return self.state.alt_ft

    def _cruise(self, dt: float) -> None:
        cruise = self._assigned_altitude(self.plan.cruise_alt_ft)
        self._fly_towards(dt, SpeedSegment.CRUISE, cruise, self._chase.current())
        if self.atc.nav_locked():
            return
        if self._chase.done and self._leveled(cruise):
            # Вылет на другой аэродром после SID уходит из зоны и снимается.
            # Иначе пилот сам начинает STAR обратно и садится на ту же ВПП.
            if self._leaves_airport():
                return
            self._enter(PilotPhase.DESCENT)

    def _descent(self, dt: float) -> None:
        floor = self._descent_floor()
        target_alt, point = self._vertical_target(floor)
        target_alt = self._assigned_altitude(target_alt)
        self._fly_towards(dt, SpeedSegment.DESCENT, target_alt, point)
        if self.atc.nav_locked():
            return
        # Схема кончилась, а высота выше пола: снижаемся к полу, а не висим на снижении.
        if self._chase.done and self.state.alt_ft > floor + 450.0:
            self._fly(dt, self._speed(
                SpeedSegment.DESCENT, alt_ft=floor, heading_deg=self.state.heading_deg, airborne=True,
            ))
            return
        if self._chase.done and abs(self.state.alt_ft - floor) < 450.0:
            self._enter(PilotPhase.APPROACH)

    def _descent_floor(self) -> float:
        if self.plan.descent and self.plan.descent[-1].alt_ft is not None:
            return float(self.plan.descent[-1].alt_ft)
        return self.plan.arrival_runway.elevation_ft + 1500.0

    def _approach(self, dt: float) -> None:
        if Clearance.LANDING not in self._granted:
            self.waiting_for = Clearance.LANDING
        if self._must_go_around():
            self.go_around("нет разрешения на посадку к высоте решения")
            return
        state = self.state
        runway = self.plan.arrival_runway
        _dist, _xtk, on_side = self._localizer()
        if on_side and abs(_xtk) <= FINAL_AXIS_M:
            self._was_on_final = True
        # Порог уже позади и борт был на оси. Сход с оси сам по себе не пролёт порога.
        if (
            not on_side
            and getattr(self, "_was_on_final", False)
            and not state.on_ground
            and state.alt_ft - self._decision_floor_ft() > self._threshold_pass_limit_ft()
        ):
            self.go_around("порог пройден без посадки")
            return
        # У полосы на высоте решения сход с оси — промах, даже если посадка разрешена.
        if (
            not state.on_ground
            and on_side
            and _dist <= FINAL_CLOSE_M
            and state.alt_ft - self._decision_floor_ft() <= DH_AGL_FT
            and abs(_xtk) > FINAL_AXIS_M
        ):
            self.go_around("заход вне оси полосы")
            return
        dist = meters(state.lat, state.lon, runway.lat, runway.lon)
        vs = self._approach_vs(dist)
        point = self._chase.current()
        if point is not None:
            command = self._speed(SpeedSegment.APPROACH, vs_fpm=vs, lat=point.lat, lon=point.lon, airborne=True)
        else:
            command = self._speed(
                SpeedSegment.APPROACH, vs_fpm=vs, heading_deg=runway.heading_deg, airborne=True,
            )
        self._fly(dt, command)
        state = self.state
        self._chase.observe(state.lat, state.lon, state.gs_kt, state.track_deg)
        dist = meters(state.lat, state.lon, runway.lat, runway.lon)
        if dist < 3000.0:
            error = angle_diff(state.heading_deg, runway.heading_deg)
            if error > self.approach_heading_error:
                self.approach_heading_error = error
        if self._must_go_around():
            self.go_around("нет разрешения на посадку к высоте решения")
            return
        if state.on_ground:
            _land_dist, land_xtk, _land_side = self._localizer()
            if abs(land_xtk) > RUNWAY_TOUCH_M:
                self.go_around("касание вне полосы")
                return
            if Clearance.LANDING not in self._granted and not self.auto_clear:
                self.go_around("касание без разрешения на посадку")
                return
            self.waiting_for = None
            self._enter(PilotPhase.LANDING)

    def _decision_floor_ft(self) -> float:
        """Пол для ВПР: высота земли, а если её нет — превышение полосы."""
        ground = float(self.state.ground_ft)
        elev = float(self.plan.arrival_runway.elevation_ft)
        if ground <= 0.0 or ground + 1.0 < elev:
            return elev
        return ground

    def _threshold_pass_limit_ft(self) -> float:
        """Высота над порогом, выше которой пролёт порога — уход.

        Нормальное выравнивание пересекает порог на высоте пересечения
        порога (TCH) и касается полосы уже за ним. При TCH около 67 ft
        это выше 60 ft, поэтому предел не ниже TCH плюс запас.
        """
        tch = float(getattr(self.plan.arrival_runway, "tch_ft", 50.0) or 50.0)
        return max(60.0, tch + 30.0)

    def _must_go_around(self) -> bool:
        """На ВПР без посадки — уход. ``auto_clear`` сам выдаёт разрешение."""
        if self.auto_clear or Clearance.LANDING in self._granted:
            return False
        if self.state.on_ground:
            return True
        # Вне оси ВПР не считается: борт ещё не на прямой своей полосы.
        dist, xtk, on_side = self._localizer()
        agl = self.state.alt_ft - self._decision_floor_ft()
        if not on_side or abs(xtk) > FINAL_AXIS_M:
            # Далеко от поля сход с оси — ещё перехват. У полосы на ВПР это промах.
            return bool(on_side and agl <= DH_AGL_FT and dist <= FINAL_CLOSE_M)
        return agl <= DH_AGL_FT

    def _approach_vs(self, dist_m: float) -> float:
        """Только вертикаль, без высоты: луч 3° плюс поправка, если борт выше или ниже."""
        state = self.state
        runway = self.plan.arrival_runway
        bearing = bearing_deg(state.lat, state.lon, runway.lat, runway.lon)
        behind = angle_diff(bearing, runway.heading_deg) > 90.0
        gs = max(state.gs_kt, 80.0)
        vs = glideslope_vs_fpm(gs)
        if not behind:
            desired = approach_altitude_ft(dist_m, runway.elevation_ft + runway.tch_ft)
            agl = state.alt_ft - self._decision_floor_ft()
            # Выше глиссады на финале снижаемся быстрее, а не уходим на второй круг.
            floor = -1500.0 if agl > 1000.0 and state.alt_ft > desired + 150.0 else -800.0
            vs += _clamp((desired - state.alt_ft) / 10.0 * 60.0, floor, 1000.0)
        limit = -1500.0 if (state.alt_ft - self._decision_floor_ft()) > 1000.0 else -self.performance.max_descent_fpm
        return _clamp(vs, max(limit, -self.performance.max_descent_fpm), 600.0)

    def _landing(self, dt: float) -> None:
        runway = self.plan.arrival_runway
        self._fly(dt, self._speed(
            SpeedSegment.LANDING_ROLL, heading_deg=runway.heading_deg, airborne=False,
        ))
        if self.state.on_ground and self.state.gs_kt < 25.0:
            self._enter(PilotPhase.TAXI_IN)

    def _arrived(self, dt: float) -> None:
        self._stop(dt, self.state.heading_deg)

    def _assigned_altitude(self, default_alt: float) -> float:
        if self.atc.altitude_ft is None:
            return float(default_alt)
        return float(self.atc.altitude_ft)

    def _air_segment(self) -> SpeedSegment:
        if self.phase is PilotPhase.APPROACH:
            return SpeedSegment.APPROACH
        if self.phase is PilotPhase.CRUISE:
            return SpeedSegment.CRUISE
        if self.phase is PilotPhase.DESCENT:
            return SpeedSegment.DESCENT
        if self.phase is PilotPhase.CLIMB:
            return self._climb_segment()
        return SpeedSegment.TERMINAL

    def _fly_assigned_nav(self, dt: float) -> bool:
        """Курс, точка, схема или перехват. Фаза сама тогда маршрут не ведёт."""
        if self.state.on_ground or self.phase not in _AIR_ATC:
            return False
        # Разбег, отрыв и переход в набор ведёт фаза взлёта, иначе борт
        # зависает у полосы с заданным курсом и текущей высотой.
        if self.phase is PilotPhase.TAKEOFF:
            return False
        if self.atc.approach_cleared and not self.atc.established:
            if self._going_around:
                self._fly_missed_rejoin(dt)
                return not self.atc.established
            # На снижении далеко от поля луч ещё не ведём: иначе борт держит высоту.
            if self.phase is PilotPhase.DESCENT:
                dist, _xtk, _on_side = self._localizer()
                if dist > 22000.0:
                    return False
            self._fly_ils_intercept(dt)
            return not self.atc.established
        if not self.atc.nav_locked():
            return False
        alt = self._assigned_altitude(self.state.alt_ft)
        segment = self._air_segment()
        if self.atc.hold_fix is not None:
            self._fly_hold(dt, segment, alt)
            return True
        if self.atc.direct is not None:
            point = self.atc.direct
            self._fly(dt, self._speed(
                segment, point, alt_ft=alt, lat=point.lat, lon=point.lon, airborne=True,
            ))
            self._observe_direct()
            return True
        heading = self.atc.heading_deg
        if heading is None:
            heading = self._leg_heading
        self._fly(dt, self._speed(
            segment, alt_ft=alt, heading_deg=heading, airborne=True,
        ))
        self._leg_heading = heading
        return True

    def _observe_direct(self) -> None:
        point = self.atc.direct
        if point is None:
            return
        state = self.state
        dist = meters(state.lat, state.lon, point.lat, point.lon)
        passed = False
        if state.gs_kt >= 3.0 and dist <= AIR_PASS_M:
            bearing = bearing_deg(state.lat, state.lon, point.lat, point.lon)
            passed = angle_diff(bearing, state.track_deg) > 100.0
        if dist > DIRECT_CAPTURE_M and not passed:
            return
        self.atc.direct = None
        if self.atc.heading_deg is None:
            self.atc.heading_deg = state.heading_deg
            self._leg_heading = state.heading_deg

    def _fly_hold(self, dt: float, segment: SpeedSegment, alt: float) -> None:
        fix = self.atc.hold_fix
        if fix is None:
            return
        inbound = self.atc.hold_inbound if self.atc.hold_inbound is not None else self.state.heading_deg
        outbound = (inbound + 180.0) % 360.0
        state = self.state
        dist = meters(state.lat, state.lon, fix.lat, fix.lon)
        if self.atc.hold_leg in ("", "to_fix"):
            self._fly(dt, self._speed(
                segment, fix, alt_ft=alt, lat=fix.lat, lon=fix.lon, airborne=True,
            ))
            if dist <= HOLD_CAPTURE_M:
                self.atc.hold_leg = "outbound"
                self.atc.hold_leg_t = self.t
                self._emit(PilotEvent.HOLDING)
            return
        if self.atc.hold_leg == "outbound":
            heading = self._directed_heading(state.heading_deg, outbound, self.atc.hold_right)
            self._fly(dt, self._speed(
                segment, alt_ft=alt, heading_deg=heading, airborne=True,
            ))
            if self.t - self.atc.hold_leg_t >= HOLD_LEG_S:
                self.atc.hold_leg = "inbound"
                self.atc.hold_leg_t = self.t
            return
        # inbound: курс на точку, у самой точки снова уходим на outbound
        heading = bearing_deg(state.lat, state.lon, fix.lat, fix.lon)
        if dist > HOLD_CAPTURE_M * 1.4:
            heading = self._directed_heading(state.heading_deg, inbound, self.atc.hold_right)
            if angle_diff(heading, inbound) < 20.0:
                heading = inbound
        self._fly(dt, self._speed(
            segment, alt_ft=alt, heading_deg=heading, airborne=True,
        ))
        if dist <= HOLD_CAPTURE_M:
            self.atc.hold_leg = "outbound"
            self.atc.hold_leg_t = self.t

    def _directed_heading(self, current: float, target: float, right: bool) -> float:
        """Промежуточный курс, чтобы разворот 180° шёл в заданную сторону."""
        err_right = (target - current) % 360.0
        err_left = (current - target) % 360.0
        if min(err_right, err_left) < 18.0:
            return target % 360.0
        if right:
            if err_right <= 180.0:
                return target % 360.0
            return (current + 90.0) % 360.0
        if err_left <= 180.0:
            return target % 360.0
        return (current - 90.0) % 360.0

    def rejoin_altitude_ft(self) -> float:
        """Высота перехвата прямой после ухода."""
        from .kinematics import approach_altitude_ft
        runway = self.plan.arrival_runway
        threshold = float(runway.elevation_ft) + float(getattr(runway, "tch_ft", 50.0) or 50.0)
        return approach_altitude_ft(8.0 * 1852.0, threshold)

    def _circuit_altitude_ft(self) -> float:
        """Высота круга: глиссада на 8 NM, не ниже 1500 ft над полосой."""
        runway = self.plan.arrival_runway
        return max(self.rejoin_altitude_ft(), float(runway.elevation_ft) + 1500.0)

    def _circuit_points(self) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]]:
        """Вход на боковую, траверз точки 8 NM и сама точка выхода на ось."""
        runway = self.plan.arrival_runway
        heading = runway.heading_deg
        side = (heading + 90.0) % 360.0
        offset_km = 3.5 * 1.852
        far_lat, far_lon = destination(runway.lat, runway.lon, heading, 3.2)
        entry = destination(far_lat, far_lon, side, offset_km)
        final = destination(
            runway.lat, runway.lon, (heading + 180.0) % 360.0, 9.5 * 1.852,
        )
        abeam = destination(final[0], final[1], side, offset_km)
        return entry, abeam, final

    def _fly_missed_rejoin(self, dt: float) -> None:
        """После ухода: круг и выход на ось не ближе 8 NM на высоте глиссады."""
        runway = self.plan.arrival_runway
        circuit_alt = self._circuit_altitude_ft()
        entry, abeam, final = self._circuit_points()
        leg = getattr(self, "_rejoin_leg", "") or "climb"
        agl = self.state.alt_ft - self.state.ground_ft
        if leg == "climb":
            self._fly(dt, self._speed(
                SpeedSegment.TERMINAL, alt_ft=circuit_alt,
                heading_deg=runway.heading_deg, airborne=True,
            ))
            ga_t = getattr(self, "_ga_t", None)
            ga_age = self.t - float(self.t if ga_t is None else ga_t)
            # Низкая высота ухода не должна держать борт на прямой: иначе он
            # так и уходит от поля, не начав круг.
            near_circuit = self.state.alt_ft >= circuit_alt - 150.0
            if (agl >= 1400.0 and (near_circuit or ga_age >= 60.0)) or (
                ga_age >= 90.0 and agl >= 700.0
            ):
                self._rejoin_leg = "entry"
            return
        target = {"entry": entry, "downwind": abeam, "base": final}.get(leg)
        if leg in ("entry", "downwind", "base") and target is not None:
            if getattr(self, "_rejoin_leg_seen", "") != leg:
                self._rejoin_leg_seen = leg
                self._rejoin_leg_t = self.t
            self._fly(dt, self._speed(
                SpeedSegment.TERMINAL, alt_ft=circuit_alt,
                lat=target[0], lon=target[1], airborne=True,
            ))
            gap = meters(self.state.lat, self.state.lon, target[0], target[1])
            if self.t - float(getattr(self, "_rejoin_leg_t", self.t) or self.t) >= 180.0:
                self._rejoin_leg = {"entry": "downwind", "downwind": "base", "base": "final"}[leg]
                return
            behind = angle_diff(
                bearing_deg(self.state.lat, self.state.lon, target[0], target[1]),
                self.state.heading_deg,
            ) > 100.0
            if gap <= 1800.0 or (behind and gap <= 4000.0):
                self._rejoin_leg = {"entry": "downwind", "downwind": "base", "base": "final"}[leg]
            return
        # На оси: если выше глиссады больше чем на 200 ft, ещё одна петля круга.
        dist, xtk, on_side = self._localizer()
        slope = self.rejoin_altitude_ft()
        if self.state.alt_ft > slope + 200.0 and int(getattr(self, "_circuit_loops", 0) or 0) < 2:
            self._circuit_loops = int(getattr(self, "_circuit_loops", 0) or 0) + 1
            self._rejoin_leg = "entry"
            self._fly(dt, self._speed(
                SpeedSegment.TERMINAL, alt_ft=circuit_alt,
                lat=entry[0], lon=entry[1], airborne=True,
            ))
            return
        heading = runway.heading_deg
        if on_side and abs(xtk) > 80.0:
            heading = self._ils_intercept_heading(xtk)
        from .kinematics import approach_altitude_ft
        threshold = float(runway.elevation_ft) + float(getattr(runway, "tch_ft", 50.0) or 50.0)
        fly_alt = min(slope, approach_altitude_ft(max(dist, 8.0 * 1852.0), threshold) + 80.0)
        if dist < 8.0 * 1852.0:
            fly_alt = approach_altitude_ft(dist, threshold)
        self._fly(dt, self._speed(
            SpeedSegment.APPROACH, alt_ft=fly_alt, heading_deg=heading, airborne=True,
        ))
        # Захват только после круга и не ближе 8 NM.
        if (
            self._ils_established()
            and on_side
            # Разворот на прямую может закончиться ближе 8 NM: если борт уже
            # на оси со стороны захода, захват всё равно нужен, иначе он
            # пролетает полосу в наборе и уходит.
            and dist >= 3000.0
            and abs(xtk) <= 150.0
            and abs(self.state.alt_ft - fly_alt) <= 250.0
        ):
            self.atc.established = True
            self.atc.heading_deg = None
            self.atc.direct = None
            self.atc.altitude_ft = None
            if self.phase is not PilotPhase.APPROACH:
                self._enter(PilotPhase.APPROACH)
            self._emit(PilotEvent.ESTABLISHED)
            self._ils_inbound = False
            self._ils_committed = False

    def _fly_ils_intercept(self, dt: float) -> None:
        if self._ils_established():
            self.atc.established = True
            self.atc.heading_deg = None
            self.atc.direct = None
            self.atc.altitude_ft = None
            if self.phase is not PilotPhase.APPROACH:
                self._enter(PilotPhase.APPROACH)
            self._emit(PilotEvent.ESTABLISHED)
            self._ils_inbound = False
            self._ils_committed = False
            return
        alt = self._assigned_altitude(self.state.alt_ft)
        segment = self._air_segment()
        runway = self.plan.arrival_runway
        dist, xtk, on_side = self._localizer()
        # Сначала выходим на фиксированную точку прямой, и только рядом с ней
        # ведём луч. Иначе после ухода борт цепляет «свою» сторону далеко от оси
        # и снова уходит с курса, так и не захватив ILS.
        hdg_err = angle_diff(self.state.heading_deg, runway.heading_deg)
        lined_up = (
            on_side
            and dist >= ILS_ESTABLISH_MIN_M
            and abs(xtk) <= ILS_CROSS_M * 2.0
            and hdg_err <= 50.0
        )
        reverse = (not on_side) or hdg_err > 80.0
        if lined_up or (
            self._ils_inbound and on_side and hdg_err <= 40.0
        ) or (
            self._ils_committed and on_side and not reverse
        ):
            heading = self._ils_intercept_heading(xtk if on_side else 0.0)
            if not on_side:
                heading = runway.heading_deg
            self._fly(dt, self._speed(
                segment, alt_ft=alt, heading_deg=heading, airborne=True,
            ))
            return
        if reverse or self._ils_inbound:
            # С обратной стороны или встречным курсом точка входа дальше:
            # разворот 180° на 3°/с уносит борт на несколько километров,
            # и у ближней точки он пересекает порог, так и не сев на луч.
            outer_km = ILS_FINAL_KM + (2.0 if self._going_around else 8.0)
            outer_lat, outer_lon = destination(
                runway.lat, runway.lon, (runway.heading_deg + 180.0) % 360.0, outer_km,
            )
            outer_dist = meters(self.state.lat, self.state.lon, outer_lat, outer_lon)
            if not self._ils_inbound:
                if outer_dist > (1200.0 if self._going_around else 2200.0):
                    self._fly(dt, self._speed(
                        segment, alt_ft=alt, lat=outer_lat, lon=outer_lon, airborne=True,
                    ))
                    return
                self._ils_inbound = True
            if not on_side and outer_dist > 7000.0:
                self._ils_inbound = False
                self._fly(dt, self._speed(
                    segment, alt_ft=alt, lat=outer_lat, lon=outer_lon, airborne=True,
                ))
                return
            self._fly(dt, self._speed(
                segment, alt_ft=alt, heading_deg=runway.heading_deg, airborne=True,
            ))
            return
        join_km = ILS_FINAL_KM + 2.0
        join_lat, join_lon = destination(
            runway.lat, runway.lon, (runway.heading_deg + 180.0) % 360.0, join_km,
        )
        join_dist = meters(self.state.lat, self.state.lon, join_lat, join_lon)
        if not lined_up and join_dist > 1800.0:
            self._fly(dt, self._speed(
                segment, alt_ft=alt, lat=join_lat, lon=join_lon, airborne=True,
            ))
            return
        # У точки прямой ведём луч и больше не возвращаемся к ней:
        # иначе разворот срывается в круг.
        self._ils_committed = True
        heading = self._ils_intercept_heading(xtk if on_side else 0.0)
        if not on_side:
            heading = runway.heading_deg
        self._fly(dt, self._speed(
            segment, alt_ft=alt, heading_deg=heading, airborne=True,
        ))

    def _ils_intercept_heading(self, xtk: float) -> float:
        """Курс перехвата: к оси, пока поперечное больше допуска захвата."""
        runway = self.plan.arrival_runway.heading_deg
        # До 150 м курс полосы держит ось. Дальше, даже внутри допуска луча,
        # нужно довернуть: иначе 300–400 м сбоку так и не сходятся.
        if abs(xtk) <= 150.0:
            return runway
        lead = ILS_INTERCEPT_DEG if xtk > 0.0 else -ILS_INTERCEPT_DEG
        if abs(xtk) < 1200.0:
            lead = 20.0 if xtk > 0.0 else -20.0
        if abs(xtk) <= 450.0:
            lead = 12.0 if xtk > 0.0 else -12.0
        return (runway + lead) % 360.0

    def _localizer(self) -> tuple[float, float, bool]:
        """Удаление до порога, поперечное смещение (плюс — справа от курса) и сторона захода."""
        import math
        state = self.state
        runway = self.plan.arrival_runway
        dist = meters(state.lat, state.lon, runway.lat, runway.lon)
        back = (runway.heading_deg + 180.0) % 360.0
        bearing = bearing_deg(runway.lat, runway.lon, state.lat, state.lon)
        delta = (bearing - back + 180.0) % 360.0 - 180.0
        on_side = abs(delta) < 85.0
        xtk = dist * math.sin(math.radians(delta))
        return dist, xtk, on_side

    def _ils_established(self) -> bool:
        dist, xtk, on_side = self._localizer()
        if not on_side or dist < ILS_ESTABLISH_MIN_M:
            return False
        if abs(xtk) > ILS_CROSS_M:
            return False
        runway_hdg = self.plan.arrival_runway.heading_deg
        if angle_diff(self.state.heading_deg, runway_hdg) > ILS_HEADING_DEG:
            return False
        # Путевой угол не даёт захватить луч задом наперёд при сносе.
        return angle_diff(self.state.track_deg, runway_hdg) <= ILS_HEADING_DEG + 8.0

    def _fly_towards(self, dt: float, segment: SpeedSegment, alt_ft: float, point: RoutePoint | None) -> None:
        alt_ft = self._assigned_altitude(alt_ft)
        if point is not None:
            self._fly(dt, self._speed(
                segment, point, alt_ft=alt_ft, lat=point.lat, lon=point.lon, airborne=True,
            ))
            self._leg_heading = bearing_deg(self.state.lat, self.state.lon, point.lat, point.lon)
        else:
            # Участок кончился, высота ещё нет. Курсом, не точкой позади.
            self._fly(dt, self._speed(
                segment, alt_ft=alt_ft, heading_deg=self._leg_heading, airborne=True,
            ))
        if point is not None:
            self._chase.observe(self.state.lat, self.state.lon, self.state.gs_kt, self.state.track_deg)

    def _vertical_target(self, default_alt: float) -> tuple[float, RoutePoint | None]:
        point = self._chase.current()
        if point is None:
            return default_alt, None
        if point.alt_ft is None:
            return default_alt, point
        return float(point.alt_ft), point

    def _climb_segment(self) -> SpeedSegment:
        if self.state.alt_ft < INITIAL_CLIMB_FT:
            return SpeedSegment.INITIAL_CLIMB
        return SpeedSegment.CLIMB

    def _leveled(self, alt_ft: float) -> bool:
        state = self.state
        return abs(state.alt_ft - alt_ft) < ALT_TOL_FT and abs(state.vs_fpm) < VS_LEVEL_FPM

    def _leaves_airport(self) -> bool:
        """Вылет на другой аэродром: после круиза не снижаться обратно."""
        dep = str(self.plan.departure_airport or "").strip().upper()
        arr = str(self.plan.arrival_airport or "").strip().upper()
        return bool(dep and arr and dep != arr)

    def _speed(self, segment: SpeedSegment, point: RoutePoint | None = None, **kwargs) -> KinematicCommand:
        if kwargs.get("alt_ft") is not None and kwargs.get("vs_fpm") is not None:
            raise RuntimeError("высота и вертикальная скорость заданы вместе")
        target = scheduled_speed(self.performance, segment, self.state.alt_ft)
        knots = constrained_ias(target.knots, point, self.state.alt_ft, self.performance)
        if kwargs.get("airborne") and self.atc.ias_kt is not None:
            knots = float(self.atc.ias_kt)
            if self.state.alt_ft < SPEED_LIMIT_ALT_FT:
                knots = min(knots, SPEED_LIMIT_KT)
            knots = min(knots, self.performance.max_ias_kt)
            knots = max(knots, min_air_ias_kt(self.performance))
        if knots != target.knots:
            target = SpeedTarget(knots, target.kind)
        return command_with_speed(target, **kwargs)

    def _capped_taxi(self, command: KinematicCommand) -> KinematicCommand:
        cap = self.follow_gs_kt
        if cap is None or command.gs_kt is None or command.gs_kt <= cap:
            return command
        return replace(command, gs_kt=cap)

    def _stop(self, dt: float, heading: float) -> None:
        self._fly(dt, KinematicCommand(gs_kt=0.0, heading_deg=heading, airborne=False))

    def _fly(self, dt: float, command: KinematicCommand) -> None:
        if command.alt_ft is not None and command.vs_fpm is not None:
            raise RuntimeError("высота и вертикальная скорость заданы вместе")
        self.last_command = command
        if self.record_commands:
            self.commands.append((self.phase, command))
        self.kinematics.step(dt, command)

    def _note_envelope(self) -> None:
        state = self.state
        agl = state.alt_ft - state.ground_ft
        if agl < self.min_agl:
            self.min_agl = agl
        if state.alt_ft > self.max_alt:
            self.max_alt = state.alt_ft

    def _enter(self, phase: PilotPhase) -> None:
        if phase is self.phase:
            return
        old = self.phase
        self.phase = phase
        self.phases.append(phase)
        self.phase_at.append(self.t)
        self.phase_started = self.t
        self._arm_phase(phase)
        log.info(
            "AI-фаза: %s %s -> %s",
            self.plan.callsign, PHASE_RU[old], PHASE_RU[phase],
        )
        if phase is PilotPhase.CRUISE:
            self._emit(PilotEvent.LEVEL_CRUISE)
        elif phase is PilotPhase.APPROACH:
            self._emit(PilotEvent.APPROACHING)
        elif phase is PilotPhase.LANDING:
            self._emit(PilotEvent.LANDED)
        elif phase is PilotPhase.ARRIVED:
            self._emit(PilotEvent.ON_STAND)

    def _arm_phase(self, phase: PilotPhase) -> None:
        state = self.state
        self._hold_open = False
        if phase is PilotPhase.PUSHBACK:
            self._chase = Chase(self.plan.pushback.points, capture_m=PUSH_CAPTURE_M, pass_m=PUSH_PASS_M)
            self._push_aimed = False
            self._push_done = False
        elif phase is PilotPhase.TAXI_OUT:
            # Выталкивание оставляет нос против рулёжки. Без разворота arm
            # видит все точки «за хвостом» и выкидывает их, кроме последней.
            self._face_taxi_out()
            state = self.state
            route = self.plan.taxi_out
            self._chase = Chase(route.points, route.hold_shorts, capture_m=GROUND_CAPTURE_M, pass_m=GROUND_PASS_M)
            self._chase.arm(state.lat, state.lon, state.track_deg)
        elif phase is PilotPhase.TAXI_IN:
            route = self.plan.taxi_in
            self._chase = Chase(route.points, route.hold_shorts, capture_m=GROUND_CAPTURE_M, pass_m=GROUND_PASS_M)
            self._chase.arm(state.lat, state.lon, state.track_deg)
        elif phase is PilotPhase.CLIMB:
            points = self._missed if self._missed is not None else self.plan.climb
            self._chase = Chase(points, capture_m=AIR_CAPTURE_M, pass_m=AIR_PASS_M)
            self._chase.arm(state.lat, state.lon, state.track_deg)
            self._leg_heading = state.heading_deg
        elif phase is PilotPhase.CRUISE:
            self._chase = Chase(self.plan.cruise, capture_m=AIR_CAPTURE_M, pass_m=AIR_PASS_M)
            self._chase.arm(state.lat, state.lon, state.track_deg)
            self._leg_heading = state.heading_deg
        elif phase is PilotPhase.DESCENT:
            self._chase = Chase(self.plan.descent, capture_m=AIR_CAPTURE_M, pass_m=AIR_PASS_M)
            self._chase.arm(state.lat, state.lon, state.track_deg)
            self._leg_heading = state.heading_deg
        elif phase is PilotPhase.APPROACH:
            self._chase = Chase(self.plan.approach, capture_m=400.0, pass_m=900.0)
            self._chase.arm(state.lat, state.lon, state.track_deg)
            self._leg_heading = self.plan.arrival_runway.heading_deg
            self._going_around = False
            if Clearance.LANDING not in self._granted:
                self.waiting_for = Clearance.LANDING
        else:
            self._chase = Chase((), capture_m=GROUND_CAPTURE_M, pass_m=GROUND_PASS_M)

    def _emit(self, event: PilotEvent) -> None:
        self.events.append(event)


def _ground(lat: float, lon: float, heading: float, gs: float, elev: float) -> KinematicState:
    heading = float(heading) % 360.0
    speed = max(0.0, gs)
    return KinematicState(
        lat=lat, lon=lon, alt_ft=elev, heading_deg=heading,
        ias_kt=speed, gs_kt=speed, vs_fpm=0.0, on_ground=True,
        ground_ft=elev, track_deg=heading,
    )


def _taxi_start(plan: PilotPlan, elev: float) -> KinematicState:
    if plan.pushback.points:
        origin = plan.pushback.points[-1]
    elif plan.taxi_out.points:
        origin = plan.taxi_out.points[0]
    else:
        origin = RoutePoint(plan.stand.lat, plan.stand.lon, plan.stand.name)
    heading = plan.stand.heading_deg
    if plan.taxi_out.points:
        nxt = plan.taxi_out.points[0]
        if meters(origin.lat, origin.lon, nxt.lat, nxt.lon) > 5.0:
            heading = bearing_deg(origin.lat, origin.lon, nxt.lat, nxt.lon)
    return _ground(origin.lat, origin.lon, heading, 0.0, elev)


def _along(points: tuple[RoutePoint, ...], fallback: float) -> tuple[RoutePoint, float]:
    """Первая точка участка и курс на следующую. Пустой участок — ошибка."""
    if not points:
        raise ValueError("воздушный участок пуст")
    origin = points[0]
    heading = fallback
    if len(points) > 1 and meters(origin.lat, origin.lon, points[1].lat, points[1].lon) > 5.0:
        heading = bearing_deg(origin.lat, origin.lon, points[1].lat, points[1].lon)
    return origin, heading


def _air_at(
    plan: PilotPlan,
    point: RoutePoint,
    heading: float,
    segment: SpeedSegment,
    *,
    vs_sign: float,
    performance: AircraftPerformance,
    wind: Wind,
    fallback_alt: float,
) -> KinematicState:
    alt = float(point.alt_ft) if point.alt_ft is not None else fallback_alt
    if alt <= plan.elevation_ft:
        alt = plan.elevation_ft + 800.0
    ias = scheduled_speed(performance, segment, alt).knots
    vs = 1200.0 * vs_sign
    return KinematicState.flying(
        point.lat, point.lon, heading_deg=heading, alt_ft=alt, ias_kt=ias,
        vs_fpm=vs, ground_ft=plan.elevation_ft, wind=wind,
    )


def _cruise_start(plan: PilotPlan, performance: AircraftPerformance, wind: Wind) -> KinematicState:
    if not plan.cruise:
        raise ValueError("крейсер: нужна хотя бы одна точка")
    first = plan.cruise[0]
    if plan.climb:
        origin = plan.climb[-1]
        if meters(origin.lat, origin.lon, first.lat, first.lon) < 1000.0:
            origin = _short_of(first, plan.departure_runway.heading_deg)
    else:
        origin = _short_of(first, plan.departure_runway.heading_deg)
    heading = bearing_deg(origin.lat, origin.lon, first.lat, first.lon)
    alt = plan.cruise_alt_ft
    ias = scheduled_speed(performance, SpeedSegment.CRUISE, alt).knots
    return KinematicState.flying(
        origin.lat, origin.lon, heading_deg=heading, alt_ft=alt, ias_kt=ias,
        vs_fpm=0.0, ground_ft=plan.elevation_ft, wind=wind,
    )


def _approach_start(plan: PilotPlan, performance: AircraftPerformance, wind: Wind) -> KinematicState:
    runway = plan.arrival_runway
    if plan.descent:
        point = plan.descent[-1]
        lat, lon = point.lat, point.lon
        alt = float(point.alt_ft) if point.alt_ft is not None else runway.elevation_ft + 2000.0
    elif plan.approach:
        lat, lon = destination(runway.lat, runway.lon, (runway.heading_deg + 180.0) % 360.0, 8.0)
        alt = approach_altitude_ft(8000.0, runway.elevation_ft + runway.tch_ft)
    else:
        raise ValueError("заход: нужна точка снижения или порог")
    if alt <= plan.elevation_ft + 100.0:
        alt = plan.elevation_ft + 800.0
    heading = bearing_deg(lat, lon, runway.lat, runway.lon)
    ias = scheduled_speed(performance, SpeedSegment.APPROACH, alt).knots
    vs = glideslope_vs_fpm(max(ias, 80.0))
    return KinematicState.flying(
        lat, lon, heading_deg=heading, alt_ft=alt, ias_kt=ias, vs_fpm=vs,
        ground_ft=plan.elevation_ft, wind=wind,
    )


def _short_of(point: RoutePoint, heading: float) -> RoutePoint:
    lat, lon = destination(point.lat, point.lon, (heading + 180.0) % 360.0, 3.0)
    return replace(point, lat=lat, lon=lon)


def _check_supplied(phase: PilotPhase, state: KinematicState, plan: PilotPlan) -> None:
    if phase in _AIR_START and (state.on_ground or state.alt_ft <= state.ground_ft):
        raise ValueError(f"{PHASE_RU[phase]}: борт должен быть в воздухе выше земли")
    if phase in _GROUND_START and not state.on_ground:
        raise ValueError(f"{PHASE_RU[phase]}: борт должен быть на земле")
    if phase is PilotPhase.TAKEOFF and not state.on_ground and state.alt_ft - state.ground_ft > 3000.0:
        raise ValueError("взлёт: слишком высоко для старта с разбега")
    if phase is PilotPhase.LANDING and not state.on_ground and state.alt_ft - plan.elevation_ft > 1500.0:
        raise ValueError("посадка: в воздухе выше круга это ещё заход")


def _check_dt(dt: float) -> None:
    if isinstance(dt, bool) or not isinstance(dt, (int, float)):
        raise ValueError("dt: нужно число")
    if dt != dt or dt in (float("inf"), float("-inf")):
        raise ValueError("dt: нужно конечное число")
    if dt < 0.0:
        raise ValueError("dt: отрицательный шаг не двигает борт")
    if dt > _MAX_STEP_S:
        raise ValueError("dt: не больше 30 с за один шаг")


def _latlon(lat: float, lon: float) -> None:
    if not -90.0 <= float(lat) <= 90.0 or not -180.0 <= float(lon) <= 180.0:
        raise ValueError("координата вне диапазона")


def _clamp(value: float, lo: float, hi: float) -> float:
    if value < lo:
        return lo
    if value > hi:
        return hi
    return value
