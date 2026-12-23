"""Кинематика AI-борта без аэродинамики.

Состояние — позиция, истинный курс, высота, IAS, путевая и вертикальная
скорость. ``step`` двигает его к цели: точка или курс, скорость, высота.
Автомат фаз (#29) ставит цель на каждом тике. Шасси, закрылки, спойлеры,
реверс и огни здесь не считаются: их добавляет фаза, когда собирает кадр
протокола v1.

``KinematicState.flying`` собирает борт сразу в воздухе: высота, IAS,
курс и вертикальная скорость. На создании ``AircraftKinematics`` ветер
экземпляра переписывает путевую и путевой угол, чтобы первый кадр не врал.

Разворот в воздухе — стандартный, 3°/с, пока крен от этой угловой
скорости не упирается в предел (25° у земли и на посадочной скорости,
30° выше — тот же порядок, что номинальный крен BADA 3 для гражданских).
Крен догоняет формулу не быстрее 25°/с. На земле крен нулевой, радиус
не меньше ``min_turn_radius_m``.

Ветер один вектор на все борты, как у самолёта пользователя в Web API
(``sim/weather/aircraft/wind_now_*`` уже лежит в ``SimState``). На земле
он только меняет IAS относительно путевой, борт не сдувает. В воздухе —
треугольник скоростей. Порывы, сдвиг и высота ветра не моделируются.
Курс истинный, как у сценария UUEE: склонение не вычитается.

Разбег берёт постоянное ускорение из V2 и дистанции справочника (штиль,
уровень моря). Набор у земли — колонка ROC той же базы и спадает к потолку.
Это не энергия и не масса: скорость и вертикаль ограничены по отдельности.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum

from ..airspace import bearing_deg, destination, haversine_km
from ..model import M_TO_FT, MS_TO_KT, SimState
from ..weather import Weather
from .performance import AircraftPerformance, load_performance

# 1 уз = 1 м. миля/ч. 6076.12 фут / 60 с.
FTPM_PER_KT = 6076.12 / 60.0
G_MPS2 = 9.80665
KT_TO_MPS = 1.0 / MS_TO_KT

# Стандартный разворот. Выше этой скорости крен упёрся бы в предел, и темп падает.
STANDARD_RATE_DPS = 3.0
MAX_BANK_DEG = 30.0
MAX_BANK_LOW_DEG = 25.0
LOW_BANK_AGL_FT = 1500.0
ROLL_RATE_DPS = 25.0

# Ниже FL100 — 250 узлов, как в atc.speed_limit_kt и в расписании BADA.
SPEED_LIMIT_ALT_FT = 10000.0
SPEED_LIMIT_KT = 250.0
# До этой высоты справочник Eurocontrol даёт отдельную скорость начального набора.
INITIAL_CLIMB_FT = 5000.0
# Показатель спада ROC к потолку: середина набора близка к колонкам той же базы.
CLIMB_TAPER = 0.55

PITCH_RATE_DPS = 3.0
VS_JERK_FPM_S = 450.0
ALT_CAPTURE_S = 10.0
FLARE_AGL_FT = 80.0
FLARE_VS_FPM = -180.0
TAXI_BRAKE_KT_S = 1.5
MAX_GROUND_TURN_DPS = 20.0
GLIDESLOPE_DEG = 3.0
# Ближе этого точку не догоняем курсом: шум азимута, не разворот.
POINT_DEADBAND_M = 15.0
_MAX_STEP_S = 0.1
_H_TROP_FT = 36089.24
_SIGMA_TROP = 0.2233609

__all__ = [
    "ALT_CAPTURE_S",
    "FLARE_AGL_FT",
    "GLIDESLOPE_DEG",
    "INITIAL_CLIMB_FT",
    "MAX_BANK_DEG",
    "SPEED_LIMIT_ALT_FT",
    "SPEED_LIMIT_KT",
    "STANDARD_RATE_DPS",
    "AircraftKinematics",
    "KinematicCommand",
    "KinematicState",
    "SpeedKind",
    "SpeedSegment",
    "SpeedTarget",
    "Wind",
    "air_turn_rate_dps",
    "approach_altitude_ft",
    "bank_from_rate_deg",
    "climb_fpm_available",
    "command_with_speed",
    "constrained_ias",
    "glideslope_vs_fpm",
    "ground_from_air",
    "heading_for_track",
    "headwind_kt",
    "ias_from_tas",
    "load_performance",
    "min_air_ias_kt",
    "scheduled_speed",
    "tas_from_ias",
]


class SpeedKind(str, Enum):
    IAS = "ias"
    GS = "gs"


class SpeedSegment(str, Enum):
    """Какую скорость просить у справочника. Фаза (#29) выбирает сегмент сама."""

    PUSHBACK = "pushback"
    TAXI = "taxi"
    TAXI_SLOW = "taxi_slow"
    TAKEOFF = "takeoff"
    INITIAL_CLIMB = "initial_climb"
    CLIMB = "climb"
    CRUISE = "cruise"
    DESCENT = "descent"
    TERMINAL = "terminal"
    APPROACH = "approach"
    LANDING_ROLL = "landing_roll"


@dataclass(frozen=True, slots=True)
class SpeedTarget:
    knots: float
    kind: SpeedKind


@dataclass(frozen=True, slots=True)
class Wind:
    """Ветер FROM, истинный, как в METAR и в dataref Web API. Скорость в узлах.

    ``from_sim`` берёт уже переведённые узлы ``SimState``. ``from_weather``
    переводит м/с тем же ``MS_TO_KT``. Нет направления (VRB) — штиль:
    вектор без курса в треугольник не поставить. Порыв не используется.
    """

    direction_deg: float = 0.0
    speed_kt: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "direction_deg", float(self.direction_deg) % 360.0)
        object.__setattr__(self, "speed_kt", max(0.0, float(self.speed_kt)))

    @classmethod
    def calm(cls) -> "Wind":
        return cls(0.0, 0.0)

    @classmethod
    def from_sim(cls, state: SimState) -> "Wind":
        return cls(state.wind_dir, state.wind_kt)

    @classmethod
    def from_weather(cls, weather: Weather) -> "Wind":
        if weather.wind_dir is None or weather.wind_ms is None:
            return cls.calm()
        return cls(weather.wind_dir, float(weather.wind_ms) * MS_TO_KT)


@dataclass(frozen=True, slots=True)
class KinematicCommand:
    """Цель на один шаг. Пустое поле — держать текущее.

    В воздухе скорость — IAS (``ias_kt``). ``gs_kt`` на земле: руление и пробег.
    Если на разбеге заданы оба, а высота цели выше полосы, берётся IAS.
    Точка (``lat``/``lon``) важнее курса: в воздухе курс подбирается так,
    чтобы путевая смотрела на точку. ``airborne=False`` запрещает отрыв.
    """

    ias_kt: float | None = None
    gs_kt: float | None = None
    alt_ft: float | None = None
    vs_fpm: float | None = None
    heading_deg: float | None = None
    lat: float | None = None
    lon: float | None = None
    airborne: bool | None = None


@dataclass(slots=True)
class KinematicState:
    lat: float
    lon: float
    alt_ft: float
    heading_deg: float
    ias_kt: float
    gs_kt: float
    vs_fpm: float
    pitch_deg: float = 0.0
    roll_deg: float = 0.0
    on_ground: bool = True
    ground_ft: float = 0.0
    track_deg: float = 0.0
    nose_wheel_deg: float = 0.0

    @classmethod
    def parked(cls, lat: float, lon: float, heading_deg: float, ground_ft: float) -> "KinematicState":
        heading = float(heading_deg) % 360.0
        return cls(
            lat=lat, lon=lon, alt_ft=ground_ft, heading_deg=heading,
            ias_kt=0.0, gs_kt=0.0, vs_fpm=0.0, on_ground=True,
            ground_ft=ground_ft, track_deg=heading,
        )

    @classmethod
    def flying(
        cls, lat: float, lon: float, *, heading_deg: float, alt_ft: float,
        ias_kt: float, vs_fpm: float = 0.0, ground_ft: float = 0.0,
        wind: Wind | None = None,
    ) -> "KinematicState":
        """Борт уже в воздухе. Высота, IAS, курс и вертикальная скорость произвольные.

        Высота строго выше земли: на самой полосе это ``parked``, и шаг
        с нулевой вертикалью сразу поставил бы ``on_ground``. Путевая
        считается из треугольника ``wind`` (штиль, если ветра нет).
        ``AircraftKinematics`` при создании переписывает её своим ветром.
        """
        lat_v = _require_real(lat, "широта")
        lon_v = _require_real(lon, "долгота")
        alt_v = _require_real(alt_ft, "высота")
        ground_v = _require_real(ground_ft, "высота земли")
        ias_v = _require_real(ias_kt, "IAS")
        vs_v = _require_real(vs_fpm, "вертикальная скорость")
        if not -90.0 <= lat_v <= 90.0:
            raise ValueError("широта вне -90..90")
        if not -180.0 <= lon_v <= 180.0:
            raise ValueError("долгота вне -180..180")
        if not -2000.0 <= alt_v <= 200000.0:
            raise ValueError("высота вне -2000..200000 футов")
        if not alt_v > ground_v:
            raise ValueError("в воздухе высота должна быть выше земли")
        if ias_v < 0.0:
            raise ValueError("IAS в воздухе не бывает отрицательной")
        if ias_v > 2500.0:
            raise ValueError("IAS вне 0..2500")
        heading = _require_real(heading_deg, "курс") % 360.0
        if heading >= 360.0:
            heading = 0.0
        tas = tas_from_ias(ias_v, alt_v)
        gs, track = ground_from_air(heading, tas, wind if wind is not None else Wind.calm())
        return cls(
            lat=lat_v, lon=lon_v, alt_ft=alt_v, heading_deg=heading,
            ias_kt=ias_v, gs_kt=gs, vs_fpm=vs_v, on_ground=False,
            ground_ft=ground_v, track_deg=track,
        )

    def pose_fields(self) -> dict:
        """Поля позы протокола v1 без ``id``. Шасси и огни добавляет фаза.

        Крен вправо — положительный, как у X-Plane: правый разворот поднимает
        его. Курс 0…360, тангаж носом вверх положительный. Путевая и
        вертикальная зажаты в диапазон схемы, чтобы один кадр не отвергся.
        """
        heading = self.heading_deg % 360.0
        if heading >= 360.0:
            heading = 0.0
        return {
            "lat": self.lat,
            "lon": self.lon,
            "alt_ft": self.alt_ft,
            "heading": heading,
            "pitch": _clamp(self.pitch_deg, -90.0, 90.0),
            "roll": _clamp(self.roll_deg, -180.0, 180.0),
            "gs_kt": _clamp(max(0.0, self.gs_kt), 0.0, 2500.0),
            "vs_fpm": 0.0 if self.on_ground else _clamp(self.vs_fpm, -30000.0, 30000.0),
            "on_ground": self.on_ground,
            "nose_wheel_deg": _clamp(self.nose_wheel_deg, -90.0, 90.0),
        }


def command_with_speed(target: SpeedTarget, **kwargs) -> KinematicCommand:
    """Команда с IAS или GS, как сказано в цели. Остальные поля — как передали."""
    if target.kind is SpeedKind.GS:
        return KinematicCommand(gs_kt=target.knots, **kwargs)
    return KinematicCommand(ias_kt=target.knots, **kwargs)


def constrained_ias(
    knots: float,
    point,
    alt_ft: float,
    perf: AircraftPerformance,
) -> float:
    """Скорость участка с ограничением точки, если оно есть.

    Пустая точка не меняет число: расписание уже порезано. «Не ниже» не
    пробивает 250 узлов под FL100 и потолок типа. «Не выше» не опускает
    цель ниже запаса к Vref/V2: иначе борт просят лететь медленнее срыва.
    """
    cap = None if point is None else getattr(point, "ias_kt", None)
    floor = None if point is None else getattr(point, "ias_min_kt", None)
    if cap is None and floor is None:
        return knots
    if floor is not None:
        knots = max(knots, float(floor))
    if cap is not None:
        knots = min(knots, float(cap))
    if alt_ft < SPEED_LIMIT_ALT_FT:
        knots = min(knots, SPEED_LIMIT_KT)
    knots = min(knots, perf.max_ias_kt)
    return max(knots, min_air_ias_kt(perf))


def scheduled_speed(perf: AircraftPerformance, segment: SpeedSegment | str, alt_ft: float) -> SpeedTarget:
    """Скорость сегмента на этой высоте.

    Ниже 10 000 футов набор и снижение не быстрее 250 узлов. Выше число
    Маха срезает IAS, когда приборная от постоянного Маха становится меньше
    табличной. На глиссаде фаза берёт ``APPROACH`` (Vref) и ``glideslope_vs_fpm``.
    """
    try:
        seg = segment if isinstance(segment, SpeedSegment) else SpeedSegment(segment)
    except ValueError:
        raise ValueError(f"неизвестный сегмент скорости {segment}") from None
    if seg is SpeedSegment.PUSHBACK:
        return SpeedTarget(perf.pushback_kt, SpeedKind.GS)
    if seg is SpeedSegment.TAXI:
        return SpeedTarget(perf.taxi_kt, SpeedKind.GS)
    if seg is SpeedSegment.TAXI_SLOW:
        return SpeedTarget(perf.taxi_slow_kt, SpeedKind.GS)
    if seg is SpeedSegment.LANDING_ROLL:
        return SpeedTarget(0.0, SpeedKind.GS)
    if seg is SpeedSegment.TAKEOFF:
        return SpeedTarget(perf.v2_kt, SpeedKind.IAS)
    if seg is SpeedSegment.APPROACH:
        return SpeedTarget(perf.vref_kt, SpeedKind.IAS)
    if seg is SpeedSegment.INITIAL_CLIMB:
        return SpeedTarget(min(perf.initial_climb_ias_kt, perf.max_ias_kt), SpeedKind.IAS)
    if seg is SpeedSegment.CLIMB:
        return SpeedTarget(_climb_ias(perf, alt_ft), SpeedKind.IAS)
    if seg is SpeedSegment.CRUISE:
        return SpeedTarget(_cruise_ias(perf, alt_ft), SpeedKind.IAS)
    if seg is SpeedSegment.DESCENT:
        return SpeedTarget(_descent_ias(perf, alt_ft), SpeedKind.IAS)
    if seg is SpeedSegment.TERMINAL:
        ias = perf.terminal_ias_kt
        if alt_ft < SPEED_LIMIT_ALT_FT:
            ias = min(ias, SPEED_LIMIT_KT)
        return SpeedTarget(min(ias, perf.max_ias_kt), SpeedKind.IAS)
    raise ValueError(f"неизвестный сегмент скорости {segment}")


def density_ratio(alt_ft: float) -> float:
    """σ = ρ/ρ0 по МСА. Сжимаемость не учитывается: для AI хватает."""
    height = _clamp(alt_ft, -1000.0, 65000.0)
    if height <= _H_TROP_FT:
        theta = 1.0 - 6.87535e-6 * height
        return max(theta, 0.2) ** 4.2561
    return _SIGMA_TROP * math.exp(-(height - _H_TROP_FT) / 20806.7)


def speed_of_sound_kt(alt_ft: float) -> float:
    if alt_ft <= _H_TROP_FT:
        theta = 1.0 - 6.87535e-6 * max(alt_ft, -1000.0)
    else:
        theta = 1.0 - 6.87535e-6 * _H_TROP_FT
    return 661.47 * math.sqrt(max(theta, 0.2))


def tas_from_ias(ias_kt: float, alt_ft: float) -> float:
    return ias_kt / math.sqrt(max(density_ratio(alt_ft), 1e-6))


def ias_from_tas(tas_kt: float, alt_ft: float) -> float:
    return tas_kt * math.sqrt(max(density_ratio(alt_ft), 1e-6))


def headwind_kt(wind: Wind, heading_deg: float) -> float:
    """Встречная составляющая вдоль носа. Попутный ветер — отрицательное число."""
    return wind.speed_kt * math.cos(math.radians(wind.direction_deg - heading_deg))


def ground_from_air(heading_deg: float, tas_kt: float, wind: Wind) -> tuple[float, float]:
    """Путевая скорость и путевой угол при курсе и TAS. Ветер FROM."""
    if tas_kt <= 0.0 and wind.speed_kt <= 0.0:
        return 0.0, heading_deg % 360.0
    heading = math.radians(heading_deg)
    north, east = _wind_velocity(wind)
    vn = tas_kt * math.cos(heading) + north
    ve = tas_kt * math.sin(heading) + east
    gs = math.hypot(vn, ve)
    if gs < 0.05:
        return 0.0, heading_deg % 360.0
    track = math.degrees(math.atan2(ve, vn)) % 360.0
    return gs, track


def heading_for_track(track_deg: float, tas_kt: float, wind: Wind) -> float:
    """Курс, при котором путевая смотрит на ``track``. Боковой ветер сильнее TAS — зажим."""
    if tas_kt < 1.0 or wind.speed_kt <= 0.0:
        return track_deg % 360.0
    cross = (wind.speed_kt / tas_kt) * math.sin(math.radians(wind.direction_deg - track_deg))
    wca = math.degrees(math.asin(_clamp(cross, -1.0, 1.0)))
    return (track_deg + wca) % 360.0


def bank_from_rate_deg(rate_dps: float, tas_kt: float) -> float:
    """Крен из угловой скорости: tan φ = ω V / g. Вправо — положительный."""
    if tas_kt < 1.0 or rate_dps == 0.0:
        return 0.0
    omega = math.radians(rate_dps)
    speed = tas_kt * KT_TO_MPS
    return math.degrees(math.atan2(omega * speed, G_MPS2))


def air_turn_rate_dps(tas_kt: float, *, low: bool) -> float:
    """Стандартные 3°/с либо медленнее, если крен упёрся в предел."""
    cap = MAX_BANK_LOW_DEG if low else MAX_BANK_DEG
    speed = max(tas_kt, 30.0) * KT_TO_MPS
    omega = G_MPS2 * math.tan(math.radians(cap)) / speed
    return min(STANDARD_RATE_DPS, math.degrees(omega))


def ground_turn_rate_dps(gs_kt: float, radius_m: float) -> float:
    """На земле радиус не меньше справочного. Стоящий борт курс не крутит."""
    if gs_kt < 0.5:
        return 0.0
    speed = gs_kt * KT_TO_MPS
    omega = speed / max(radius_m, 5.0)
    return min(MAX_GROUND_TURN_DPS, math.degrees(omega))


def climb_fpm_available(perf: AircraftPerformance, alt_ft: float) -> float:
    """Доступный набор. У потолка ноль, ниже спадает степенью ``CLIMB_TAPER``."""
    if alt_ft >= perf.ceiling_ft:
        return 0.0
    frac = max(0.0, 1.0 - alt_ft / perf.ceiling_ft)
    return perf.climb_fpm * frac ** CLIMB_TAPER


def min_air_ias_kt(perf: AircraftPerformance) -> float:
    """Ниже этого в воздухе цель не ставим: запас к меньшей из Vref и V2."""
    return min(perf.vref_kt, perf.v2_kt) * 0.85


def glideslope_vs_fpm(gs_kt: float, angle_deg: float = GLIDESLOPE_DEG) -> float:
    """Вертикальная на глиссаде ``angle_deg`` при этой путевой. Снижение отрицательное."""
    return -abs(gs_kt) * FTPM_PER_KT * math.tan(math.radians(angle_deg))


def approach_altitude_ft(distance_m: float, threshold_ft: float, angle_deg: float = GLIDESLOPE_DEG) -> float:
    """Высота на удалении ``distance_m`` от порога, если луч уже пойман."""
    rise_m = max(0.0, distance_m) * math.tan(math.radians(angle_deg))
    return threshold_ft + rise_m * M_TO_FT


class AircraftKinematics:
    """Один борт. ``wind`` можно подменить перед шагом: фаза берёт его из Web API.

    На создании в воздухе путевая и путевой угол уже от этого ветра.
    ``step`` делит большой ``dt`` на куски по 0.1 с, но не больше 180 с
    за вызов. Отрицательный ``dt`` состояние не двигает. Неконечные
    ``dt``, команда или состояние — ``ValueError``.
    """

    def __init__(
        self,
        performance: AircraftPerformance,
        state: KinematicState,
        wind: Wind | None = None,
    ) -> None:
        self.performance = performance
        self.state = state
        self.wind = wind if wind is not None else Wind.calm()
        if not state.on_ground:
            _sync_airborne(state, self.wind)

    def step(self, dt: float, command: KinematicCommand | None = None) -> KinematicState:
        if not isinstance(dt, (int, float)) or isinstance(dt, bool):
            raise ValueError("dt: нужно число")
        if dt != dt or dt in (float("inf"), float("-inf")):
            raise ValueError("dt: нужно конечное число")
        if dt <= 0.0:
            return self.state
        if dt > 180.0:
            raise ValueError("dt: не больше 180 с за один шаг")
        cmd = command if command is not None else KinematicCommand()
        _require_command(cmd)
        _require_state(self.state)
        left = float(dt)
        while left > 1e-12:
            chunk = min(_MAX_STEP_S, left)
            self._once(chunk, cmd)
            left -= chunk
        return self.state

    def _once(self, dt: float, cmd: KinematicCommand) -> None:
        st = self.state
        perf = self.performance
        wind = self.wind
        liftoff = _liftoff_requested(cmd, st.ground_ft)
        head = headwind_kt(wind, st.heading_deg)

        gs_before = st.gs_kt
        if st.on_ground:
            st.gs_kt = _ground_speed(st, cmd, perf, head, liftoff, dt)
            # IAS на земле — путевая плюс встречная. Отрыв смотрит уже эту скорость.
            st.ias_kt = max(0.0, st.gs_kt + head)
        else:
            _fly_speed(st, cmd, perf, dt)

        tas = st.ias_kt if st.on_ground else tas_from_ias(st.ias_kt, st.alt_ft)
        desired = _desired_heading(st, cmd, wind, tas)
        error = _wrap180(desired - st.heading_deg)
        low_bank = (st.alt_ft - st.ground_ft) < LOW_BANK_AGL_FT or st.ias_kt <= perf.vref_kt + 30.0
        if st.on_ground:
            max_rate = ground_turn_rate_dps(st.gs_kt, perf.min_turn_radius_m)
        else:
            max_rate = air_turn_rate_dps(tas, low=low_bank)
        turn = _clamp(error, -max_rate * dt, max_rate * dt)
        st.heading_deg = (st.heading_deg + turn) % 360.0
        rate = turn / dt if dt > 0.0 else 0.0

        if st.on_ground:
            bank_target = 0.0
            if max_rate > 0.5:
                st.nose_wheel_deg = _clamp(rate / max_rate * 50.0, -60.0, 60.0)
            else:
                st.nose_wheel_deg = 0.0
        else:
            cap = MAX_BANK_LOW_DEG if low_bank else MAX_BANK_DEG
            bank_target = _clamp(bank_from_rate_deg(rate, tas), -cap, cap)
            st.nose_wheel_deg = 0.0
        st.roll_deg = _approach(st.roll_deg, bank_target, ROLL_RATE_DPS * dt)

        if st.on_ground and liftoff and st.ias_kt >= perf.v2_kt - 0.05 and st.gs_kt >= max(40.0, perf.v2_kt * 0.45):
            st.on_ground = False
            st.nose_wheel_deg = 0.0
            st.alt_ft = st.ground_ft + 1.0
            if st.vs_fpm < 100.0:
                st.vs_fpm = 100.0

        if st.on_ground:
            st.vs_fpm = 0.0
            st.alt_ft = st.ground_ft
            pitch_target = perf.rotate_deg if liftoff and st.ias_kt >= perf.vr_kt else 0.0
        else:
            st.vs_fpm = _vertical(st, cmd, perf, dt)
            pitch_target = _pitch_target(st, perf)
        st.pitch_deg = _approach(st.pitch_deg, pitch_target, PITCH_RATE_DPS * dt)

        if st.on_ground:
            _move(st, 0.5 * (gs_before + st.gs_kt), st.heading_deg, dt)
            st.track_deg = st.heading_deg
            st.ias_kt = max(0.0, st.gs_kt + headwind_kt(wind, st.heading_deg))
            st.alt_ft = st.ground_ft
            st.vs_fpm = 0.0
            return

        gs, track = ground_from_air(st.heading_deg, tas_from_ias(st.ias_kt, st.alt_ft), wind)
        st.gs_kt = gs
        st.track_deg = track
        _move(st, gs, track, dt)
        st.alt_ft += st.vs_fpm / 60.0 * dt
        if st.alt_ft <= st.ground_ft and st.vs_fpm <= 50.0:
            st.on_ground = True
            st.alt_ft = st.ground_ft
            st.vs_fpm = 0.0
            st.gs_kt = max(0.0, gs)
            st.track_deg = st.heading_deg
            st.ias_kt = max(0.0, st.gs_kt + headwind_kt(wind, st.heading_deg))


def _ground_speed(st: KinematicState, cmd: KinematicCommand, perf: AircraftPerformance,
                  headwind: float, liftoff: bool, dt: float) -> float:
    if cmd.ias_kt is not None and (liftoff or cmd.gs_kt is None):
        target = max(0.0, cmd.ias_kt - headwind)
    elif cmd.gs_kt is not None:
        target = max(0.0, cmd.gs_kt)
    else:
        target = st.gs_kt
    if target >= st.gs_kt:
        rate = perf.ground_accel_kt_s()
    elif target <= perf.taxi_slow_kt and st.gs_kt > perf.taxi_kt:
        rate = perf.brake_kt_s()
    else:
        rate = min(perf.brake_kt_s(), TAXI_BRAKE_KT_S)
    return max(0.0, _approach(st.gs_kt, target, rate * dt))


def _fly_speed(st: KinematicState, cmd: KinematicCommand, perf: AircraftPerformance, dt: float) -> None:
    # Выше Vmo или ниже нуля один тик уносит борт на тысячи километров.
    if st.ias_kt < 0.0:
        st.ias_kt = 0.0
    elif st.ias_kt > perf.max_ias_kt:
        st.ias_kt = perf.max_ias_kt
    floor = min_air_ias_kt(perf)
    target = st.ias_kt if cmd.ias_kt is None else cmd.ias_kt
    target = _clamp(target, floor, perf.max_ias_kt)
    rate = perf.air_accel_kt_s if target >= st.ias_kt else perf.air_decel_kt_s
    st.ias_kt = _approach(st.ias_kt, target, rate * dt)


def _desired_heading(st: KinematicState, cmd: KinematicCommand, wind: Wind, tas_kt: float) -> float:
    if cmd.lat is not None and cmd.lon is not None:
        dist_m = haversine_km(st.lat, st.lon, cmd.lat, cmd.lon) * 1000.0
        if dist_m >= POINT_DEADBAND_M:
            track = bearing_deg(st.lat, st.lon, cmd.lat, cmd.lon)
            if st.on_ground or tas_kt < 40.0:
                return track
            return heading_for_track(track, tas_kt, wind)
    if cmd.heading_deg is not None:
        return float(cmd.heading_deg) % 360.0
    return st.heading_deg


def _liftoff_requested(cmd: KinematicCommand, ground_ft: float) -> bool:
    if cmd.airborne is False:
        return False
    if cmd.alt_ft is not None and cmd.alt_ft > ground_ft + 50.0:
        return True
    return cmd.vs_fpm is not None and cmd.vs_fpm > 100.0 and cmd.alt_ft is None


def _vertical(st: KinematicState, cmd: KinematicCommand, perf: AircraftPerformance, dt: float) -> float:
    # Диапазон кадра v1. Иначе вертикаль со спавна в десятки тысяч футов за тик.
    current = _clamp(st.vs_fpm, -30000.0, 30000.0)
    upper = climb_fpm_available(perf, st.alt_ft)
    if st.ias_kt < perf.v2_kt:
        upper *= max(0.25, st.ias_kt / perf.v2_kt)
    if st.alt_ft > perf.ceiling_ft + 10.0:
        upper = min(upper, -300.0)
    if cmd.vs_fpm is not None:
        target = cmd.vs_fpm
    elif cmd.alt_ft is not None:
        wanted = min(cmd.alt_ft, perf.ceiling_ft)
        target = (wanted - st.alt_ft) / ALT_CAPTURE_S * 60.0
    else:
        target = 0.0
    target = _clamp(target, -perf.max_descent_fpm, upper)
    if cmd.vs_fpm is None and target < 0.0:
        target = max(target, -perf.descent_fpm)
    agl = st.alt_ft - st.ground_ft
    if _landing(cmd, st.ground_ft) and 0.0 < agl < FLARE_AGL_FT and target < 0.0:
        mix = _clamp((FLARE_AGL_FT - agl) / FLARE_AGL_FT, 0.0, 1.0)
        target = target * (1.0 - mix) + FLARE_VS_FPM * mix
    return _approach(current, target, VS_JERK_FPM_S * dt)


def _landing(cmd: KinematicCommand, ground_ft: float) -> bool:
    if _liftoff_requested(cmd, ground_ft):
        return False
    if cmd.vs_fpm is not None and cmd.vs_fpm < 0.0:
        return True
    return cmd.alt_ft is not None and cmd.alt_ft <= ground_ft + 40.0


def _pitch_target(st: KinematicState, perf: AircraftPerformance) -> float:
    gs = max(st.gs_kt, 50.0)
    fpa = math.degrees(math.atan2(st.vs_fpm, gs * FTPM_PER_KT))
    span = max(perf.climb_ias_kt - perf.vref_kt, 1.0)
    slow = _clamp((perf.climb_ias_kt - st.ias_kt) / span, 0.0, 1.0)
    aoa = 2.0 + 2.5 * slow
    return _clamp(fpa + aoa, -8.0, 18.0)


def _climb_ias(perf: AircraftPerformance, alt_ft: float) -> float:
    if alt_ft < INITIAL_CLIMB_FT:
        return min(perf.initial_climb_ias_kt, perf.max_ias_kt)
    ias = perf.climb_ias_kt
    if perf.climb_mach:
        ias = min(ias, _ias_for_mach(perf.climb_mach, alt_ft))
    ias = min(ias, perf.max_ias_kt)
    if alt_ft < SPEED_LIMIT_ALT_FT:
        ias = min(ias, SPEED_LIMIT_KT)
    return ias


def _descent_ias(perf: AircraftPerformance, alt_ft: float) -> float:
    ias = perf.descent_ias_kt
    if perf.descent_mach:
        ias = min(ias, _ias_for_mach(perf.descent_mach, alt_ft))
    ias = min(ias, perf.max_ias_kt)
    if alt_ft < SPEED_LIMIT_ALT_FT:
        ias = min(ias, SPEED_LIMIT_KT, perf.terminal_ias_kt)
    return ias


def _cruise_ias(perf: AircraftPerformance, alt_ft: float) -> float:
    tas = perf.cruise_tas_kt
    if perf.cruise_mach:
        tas = min(tas, perf.cruise_mach * speed_of_sound_kt(alt_ft))
    ias = min(ias_from_tas(tas, alt_ft), perf.max_ias_kt)
    if alt_ft < SPEED_LIMIT_ALT_FT:
        ias = min(ias, SPEED_LIMIT_KT)
    return ias


def _ias_for_mach(mach: float, alt_ft: float) -> float:
    return ias_from_tas(mach * speed_of_sound_kt(alt_ft), alt_ft)


def _sync_airborne(st: KinematicState, wind: Wind) -> None:
    """Путевая и путевой угол от текущего курса, IAS и ветра. Землю не трогает."""
    tas = tas_from_ias(max(st.ias_kt, 0.0), st.alt_ft)
    st.gs_kt, st.track_deg = ground_from_air(st.heading_deg, tas, wind)


def _require_real(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: нужно число")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"{name}: нужно конечное число")
    return number


def _require_command(cmd: KinematicCommand) -> None:
    for name, value in (
        ("IAS", cmd.ias_kt),
        ("путевая", cmd.gs_kt),
        ("высота", cmd.alt_ft),
        ("вертикальная скорость", cmd.vs_fpm),
        ("курс", cmd.heading_deg),
        ("широта", cmd.lat),
        ("долгота", cmd.lon),
    ):
        if value is not None:
            _require_real(value, name)
    if cmd.lat is not None and not -90.0 <= float(cmd.lat) <= 90.0:
        raise ValueError("широта вне -90..90")
    if cmd.lon is not None and not -180.0 <= float(cmd.lon) <= 180.0:
        raise ValueError("долгота вне -180..180")


def _require_state(st: KinematicState) -> None:
    for name, value in (
        ("широта", st.lat),
        ("долгота", st.lon),
        ("высота", st.alt_ft),
        ("курс", st.heading_deg),
        ("IAS", st.ias_kt),
        ("путевая", st.gs_kt),
        ("вертикальная скорость", st.vs_fpm),
        ("тангаж", st.pitch_deg),
        ("крен", st.roll_deg),
        ("высота земли", st.ground_ft),
        ("путевой угол", st.track_deg),
        ("носовое колесо", st.nose_wheel_deg),
    ):
        _require_real(value, name)


def _wind_velocity(wind: Wind) -> tuple[float, float]:
    """Северная и восточная составляющие скорости ветра, узлы. FROM."""
    rad = math.radians(wind.direction_deg)
    return -wind.speed_kt * math.cos(rad), -wind.speed_kt * math.sin(rad)


def _move(st: KinematicState, gs_kt: float, track_deg: float, dt: float) -> None:
    if gs_kt <= 0.0:
        return
    dist_km = gs_kt * KT_TO_MPS * dt / 1000.0
    st.lat, st.lon = destination(st.lat, st.lon, track_deg, dist_km)


def _approach(current: float, target: float, step: float) -> float:
    return current + _clamp(target - current, -step, step)


def _wrap180(delta: float) -> float:
    return (delta + 180.0) % 360.0 - 180.0


def _clamp(value: float, lo: float, hi: float) -> float:
    if value < lo:
        return lo
    if value > hi:
        return hi
    return value
