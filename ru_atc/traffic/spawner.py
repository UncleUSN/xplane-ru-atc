"""Появление и уход AI-бортов: предзаселение, STAR, лимит.

Сессия аэропорта берёт рейсы из ``schedule.py``, стоянки — из
``StandAllocator`` и apt.dat, воздушный путь — из CIFP (#38). Внешних
расписаний и секторов нет.

При старте на свободных стоянках уже стоят борта: часть готовится к
вылету, часть стоит после прилёта. Стоянка игрока и радиус вокруг неё
не занимаются. Плотность ``0`` не создаёт ни одного борта.

Прилёт появляется на входной точке STAR или, если схемы нет, на прямой
захода далеко от поля. Точка должна быть дальше порога видимости от
игрока и не совпадать с другим бортом. Новый вылет садится на стоянку
вне ближней зоны игрока. Вылетевший снимается после ухода за зону
аэродрома и от игрока. Прилетевший после стоянки освобождает место,
когда игрок не рядом.

Жёсткий потолок — ``traffic.max_aircraft``. При упоре снимаются только
борта строго за зоной видимости игрока (не ближе 12 км) и дальше нового
борта. Вылет на земле не вытесняет прилёт в снижении или заходе: если
свободного слота нет, спавн откладывается. Борт на ВПП, на прямой, в
заходе и рядом с игроком не снимается.
"""
from __future__ import annotations

import logging
import random
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..airspace import bearing_deg, destination, haversine_km
from ..navdata.parse_apt import AptAirport, AptRunway, AptStand, TaxiNetwork, parse_apt_file
from ..navdata.taxi_route import TaxiRouter
from ..navdata.trajectory import (
    assemble_flight,
    gradient_from_performance,
    load_bundled_airport,
    load_xplane_airport,
    regional_variation,
)
from .kinematics import approach_altitude_ft, load_performance
from .pilot import Clearance, Pilot, PilotPhase, PilotPlan, Runway, Stand, with_taxi_routes
from .plugin_link import load_constants
from .route import GroundRoute, RoutePoint, meters
from .schedule import (
    ScheduleGenerator,
    ScheduledFlight,
    density_from_config,
    local_seconds,
)
from .stands import StandAllocator, aircraft_fit, as_pilot_stand

log = logging.getLogger(__name__)

DEFAULT_MAX_AIRCRAFT = 12
MIN_MAX_AIRCRAFT = 1
# Потолок протокола TCAS/XPMP2. Рабочий лимит сессии не выше него.
PROTOCOL_MAX_AIRCRAFT = 63

# Ближе этого к игроку борт не появляется и не снимается.
PLAYER_CLEAR_KM = 8.0
# Ближняя зона стоянки: новый вылет сюда не садится, если есть другая.
STAND_NEAR_PLAYER_KM = 1.5
# Запас между точками появления двух бортов.
AI_CLEAR_KM = 3.0
# Вылет снимается, когда ушёл и от поля, и от игрока.
DESPAWN_AIRPORT_KM = 28.0
DESPAWN_PLAYER_KM = 12.0
# Вытеснение не ближе порога ухода: иначе CLIMB на 8 км снимался бы на глазах.
EVICT_PLAYER_KM = DESPAWN_PLAYER_KM
# Просроченный рейс больше не держим в очереди длинной сессии.
PENDING_STALE_S = 1800.0
SEEN_KEEP_S = 3.0 * 3600.0
DAY_SEC = 86400.0
# Запасной подход без STAR: первая точка далеко от порога.
FALLBACK_SPAWN_KM = 36.0
FALLBACK_STEP_KM = 4.0
# Сколько секунд прилёт стоит на стоянке до оборота или снятия.
STAND_DWELL_S = 180.0
# Насколько заранее смотрим расписание текущего часа.
SPAWN_LEAD_S = 90.0
PUSHBACK_M = 45.0
LINEUP_M = 350.0
FINAL_M = 12000.0

_PROTECTED_PHASES = frozenset({
    PilotPhase.LINEUP,
    PilotPhase.TAKEOFF,
    PilotPhase.LANDING,
    PilotPhase.APPROACH,
    PilotPhase.DESCENT,
    PilotPhase.TAXI_IN,
})
# Руление дальше этого от ближайшего ребра такси-графа — ошибка маршрута.
# Радиус от КТА на большом аэродроме снимал борта, которые ещё на РД.
TAXI_RADIUS_M = 1000.0
# Без такси-графа в apt.dat остаётся прежний радиус от КТА.
TAXI_ARP_RADIUS_M = 5000.0
# Разворот на месте шире рулёжки: дальше этого от графа сдавать назад нельзя.
BACK_TAXI_CORRIDOR_M = 50.0


def taxi_network_ready(network) -> bool:
    """Есть ли узлы, по которым можно мерить сход с рулёжной сети."""
    nodes = getattr(network, "nodes", None) or {}
    return bool(nodes)


def taxi_error_limit_m(network) -> float:
    """Порог снятия: от графа, а без графа — от КТА."""
    return TAXI_RADIUS_M if taxi_network_ready(network) else TAXI_ARP_RADIUS_M


def taxi_error_distance_m(
    network, lat: float, lon: float, *, airport_lat: float, airport_lon: float,
) -> float:
    """Сход с маршрута руления. Нет графа — расстояние до КТА, не бесконечность."""
    if taxi_network_ready(network):
        return distance_to_taxi_graph_m(network, lat, lon)
    return haversine_km(float(airport_lat), float(airport_lon), float(lat), float(lon)) * 1000.0


def back_taxi_has_room(
    network,
    lat: float,
    lon: float,
    heading_deg: float,
    *,
    airport_lat: float | None = None,
    airport_lon: float | None = None,
) -> bool:
    """Хватит ли места на разворот назад. В тупике у стоянки дуга уходит с сети."""
    heading = float(heading_deg) % 360.0
    samples = (
        (0.030, (heading + 180.0) % 360.0),
        (0.030, (heading + 120.0) % 360.0),
        (0.030, (heading + 240.0) % 360.0),
        (0.045, (heading + 90.0) % 360.0),
        (0.045, (heading + 270.0) % 360.0),
    )
    if taxi_network_ready(network):
        now = distance_to_taxi_graph_m(network, lat, lon)
        limit = max(BACK_TAXI_CORRIDOR_M, now + 18.0)
        for dist_km, sample_hdg in samples:
            slat, slon = destination(lat, lon, sample_hdg, dist_km)
            if distance_to_taxi_graph_m(network, slat, slon) > limit:
                return False
        return True
    if airport_lat is None or airport_lon is None:
        return True
    for dist_km, sample_hdg in samples:
        slat, slon = destination(lat, lon, sample_hdg, dist_km)
        if haversine_km(float(airport_lat), float(airport_lon), slat, slon) * 1000.0 > TAXI_ARP_RADIUS_M:
            return False
    return True


def distance_to_taxi_graph_m(network, lat: float, lon: float) -> float:
    """Метры до ближайшего узла или ребра такси-графа. Нет графа — бесконечность."""
    if network is None:
        return float("inf")
    nodes = getattr(network, "nodes", None) or {}
    if not nodes:
        return float("inf")
    best = float("inf")
    for node in nodes.values():
        best = min(best, meters(lat, lon, float(node.lat), float(node.lon)))
        if best <= 1.0:
            return best
    for edge in getattr(network, "edges", ()) or ():
        start = nodes.get(getattr(edge, "start_id", None))
        end = nodes.get(getattr(edge, "end_id", None))
        if start is None or end is None:
            continue
        best = min(best, _distance_to_segment_m(lat, lon, start, end))
        if best <= 1.0:
            return best
    return best


def _distance_to_segment_m(lat: float, lon: float, start, end) -> float:
    """Расстояние до отрезка в локальной плоскости, метры."""
    import math
    lat0 = math.radians(float(lat))
    mx = 111320.0 * math.cos(lat0)
    my = 110540.0
    ax = (float(start.lon) - lon) * mx
    ay = (float(start.lat) - lat) * my
    bx = (float(end.lon) - lon) * mx
    by = (float(end.lat) - lat) * my
    dx, dy = bx - ax, by - ay
    span = dx * dx + dy * dy
    if span <= 1e-6:
        return math.hypot(ax, ay)
    t = max(0.0, min(1.0, -(ax * dx + ay * dy) / span))
    return math.hypot(ax + t * dx, ay + t * dy)


_DEPARTING_AIR = frozenset({
    PilotPhase.CLIMB,
    PilotPhase.CRUISE,
})
_ACTIVE_NEAR = frozenset({
    PilotPhase.PUSHBACK,
    PilotPhase.TAXI_OUT,
    PilotPhase.LINEUP,
    PilotPhase.TAKEOFF,
    PilotPhase.LANDING,
    PilotPhase.TAXI_IN,
    PilotPhase.APPROACH,
})
_INBOUND_PHASES = frozenset({
    PilotPhase.DESCENT,
    PilotPhase.APPROACH,
    PilotPhase.LANDING,
    PilotPhase.TAXI_IN,
})


def clamp_max_aircraft(value) -> int:
    """Лимит одновременных бортов. Кривое значение — снова ``12``."""
    ceiling = _protocol_ceiling()
    if isinstance(value, bool) or value is None:
        return min(DEFAULT_MAX_AIRCRAFT, ceiling)
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return min(DEFAULT_MAX_AIRCRAFT, ceiling)
    if number < MIN_MAX_AIRCRAFT:
        return MIN_MAX_AIRCRAFT
    return min(number, ceiling)


def max_aircraft_from_config(cfg: dict | None) -> int:
    traffic = (cfg or {}).get("traffic") if isinstance(cfg, dict) else None
    if not isinstance(traffic, dict):
        return clamp_max_aircraft(DEFAULT_MAX_AIRCRAFT)
    return clamp_max_aircraft(traffic.get("max_aircraft", DEFAULT_MAX_AIRCRAFT))


def _protocol_ceiling() -> int:
    try:
        return int(load_constants()["max_aircraft"])
    except Exception:
        return PROTOCOL_MAX_AIRCRAFT


@dataclass
class _Track:
    """Служебные поля живого борта сессии."""

    ident: str
    kind: str
    flight: ScheduledFlight | None = None
    parked_s: float = 0.0
    static: bool = False


@dataclass
class TrafficSpawner:
    """Сессия одного аэропорта: предзаселение, спавн, уход и лимит."""

    manager: object
    airport: AptAirport
    stands: StandAllocator
    schedule: ScheduleGenerator
    max_aircraft: int = DEFAULT_MAX_AIRCRAFT
    seed: int | None = None
    cifp: tuple | None = None
    taxi_router: TaxiRouter | None = None
    auto_clear: bool = True
    player_clear_km: float = PLAYER_CLEAR_KM
    stand_dwell_s: float = STAND_DWELL_S
    _rng: random.Random = field(init=False)
    _tracks: dict[str, _Track] = field(default_factory=dict)
    _pending: list[ScheduledFlight] = field(default_factory=list)
    _seen: set[str] = field(default_factory=set)
    _started: bool = False
    _local_time_sec: float = 8.0 * 3600.0
    _player_lat: float | None = None
    _player_lon: float | None = None
    _player_on_ground: bool = True
    _hour_loaded: int | None = None
    _modes: set[int] = field(default_factory=set)
    _due_arrival_wait: int = 0

    def __post_init__(self) -> None:
        self.max_aircraft = clamp_max_aircraft(self.max_aircraft)
        self._rng = random.Random(self.seed)
        if self.taxi_router is None and self.airport.taxi_nodes:
            self.taxi_router = TaxiRouter.from_airport(self.airport)
        self._taxi_network = (
            TaxiNetwork.from_airport(self.airport) if self.airport.taxi_nodes else None
        )
        if self.manager.stands is None:
            self.manager.stands = self.stands
        self.manager.separation.set_taxi_network(
            TaxiNetwork.from_airport(self.airport) if self.airport.taxi_nodes else None,
        )

    @classmethod
    def for_airport(
        cls,
        manager,
        airport: AptAirport,
        *,
        traffic: dict | None = None,
        seed: int | None = None,
        cifp=None,
        load_cifp: bool = True,
        cfg: dict | None = None,
        auto_clear: bool = True,
    ) -> "TrafficSpawner":
        """Собрать сессию по apt.dat аэропорта и конфигу трафика."""
        icao = str(airport.icao or "").strip().upper()
        density = density_from_config({"traffic": traffic} if traffic is not None else cfg)
        stands = StandAllocator.from_airport(airport)
        schedule = ScheduleGenerator(icao, seed=seed, density_percent=density)
        loaded = cifp
        if loaded is None and load_cifp:
            loaded = load_cifp_for(icao, cfg)
        limit = max_aircraft_from_config({"traffic": traffic} if traffic is not None else cfg)
        return cls(
            manager=manager,
            airport=airport,
            stands=stands,
            schedule=schedule,
            max_aircraft=limit,
            seed=seed,
            cifp=loaded,
            auto_clear=auto_clear,
        )

    def set_player(self, lat: float | None, lon: float | None, *, on_ground: bool = True) -> None:
        """Позиция игрока. Стоянки на земле занимает ``StandAllocator``."""
        if lat is None or lon is None:
            self._player_lat = None
            self._player_lon = None
            self.stands.set_player(None, None, on_ground=False)
            return
        self._player_lat = float(lat)
        self._player_lon = float(lon)
        self._player_on_ground = bool(on_ground)
        self.stands.set_player(self._player_lat, self._player_lon, on_ground=self._player_on_ground)

    def set_local_time(self, local_time_sec: float | None = None, *, zulu_time_sec: float | None = None) -> None:
        if local_time_sec is None and zulu_time_sec is None:
            return
        self._local_time_sec = local_seconds(
            local_time_sec=local_time_sec,
            zulu_time_sec=zulu_time_sec,
            utc_offset_hours=self.schedule.profile.utc_offset_hours,
        )

    def start_session(
        self,
        *,
        player_lat: float | None = None,
        player_lon: float | None = None,
        player_on_ground: bool = True,
        local_time_sec: float | None = None,
        zulu_time_sec: float | None = None,
    ) -> tuple[Pilot, ...]:
        """Предзаселение стоянок и уже подходящих к STAR прилётов."""
        self.set_player(player_lat, player_lon, on_ground=player_on_ground)
        self.set_local_time(local_time_sec, zulu_time_sec=zulu_time_sec)
        self._started = True
        if self.schedule.density_percent <= 0:
            return ()
        self._ensure_schedule()
        self._prefill_stands()
        self._spawn_due(include_inbound=True)
        self._prune_schedule()
        return tuple(self.manager.pilots())

    def after_tick(self, dt: float) -> None:
        """После шага менеджера: стоянка, уход, новые рейсы, лимит."""
        if not self._started:
            return
        step = max(0.0, float(dt))
        self._age_parked(step)
        self._release_arrived()
        self._despawn_departed()
        self._despawn_second_go_around()
        self._despawn_stuck()
        self._despawn_off_airport()
        if self.schedule.density_percent <= 0:
            return
        self._ensure_schedule()
        self._spawn_due(include_inbound=False)
        self._enforce_limit()
        self._prune_schedule()

    def snapshot_idents(self) -> tuple[str, ...]:
        return tuple(sorted(pilot.plan.ident for pilot in self.manager.pilots()))

    def _ensure_schedule(self) -> None:
        hour = int(self._local_time_sec // 3600) % 24
        if self._hour_loaded == hour:
            return
        window = self.schedule.generate_window(hour, hours=2)
        for flight in window:
            key = self._flight_key(flight)
            if key in self._seen:
                continue
            self._seen.add(key)
            self._pending.append(flight)
        self._pending.sort(key=lambda item: (item.scheduled_sec, item.callsign))
        self._hour_loaded = hour
        self._prune_schedule()

    def _inbound_reserve(self) -> int:
        """Слоты под прилёты на STAR, чтобы пик не забивался одними вылетами."""
        if self.max_aircraft < 4:
            return 0
        return max(1, self.max_aircraft // 4)

    def _live_inbound_count(self) -> int:
        count = 0
        for pilot in self.manager.pilots():
            track = self._tracks.get(pilot.plan.ident)
            if track is not None and track.kind == "arrival":
                count += 1
        return count

    def _waiting_arrivals(self) -> int:
        extra = int(getattr(self, "_due_arrival_wait", 0) or 0)
        return extra + sum(1 for item in self._pending if item.kind == "arrival")

    def _hold_slot_for_arrival(self) -> bool:
        """Вылет не занимает последние слоты, пока ждут прилёты на подходе."""
        reserve = self._inbound_reserve()
        if reserve <= 0:
            return False
        waiting = self._waiting_arrivals()
        if waiting <= 0:
            return False
        live = self._live_inbound_count()
        if live >= reserve:
            return False
        free = self.max_aircraft - self._count()
        need = min(reserve - live, waiting)
        return free <= need

    def _visibility_km(self) -> float:
        return max(float(self.player_clear_km), EVICT_PLAYER_KM)

    def _day_delta(self, scheduled_sec: float) -> float:
        delta = float(scheduled_sec) - float(self._local_time_sec)
        half = DAY_SEC / 2.0
        while delta > half:
            delta -= DAY_SEC
        while delta < -half:
            delta += DAY_SEC
        return delta

    def _prune_schedule(self) -> None:
        """Убрать просроченные рейсы и старые ключи, чтобы очередь не росла."""
        kept: list[ScheduledFlight] = []
        pending_keys: set[str] = set()
        for flight in self._pending:
            if self._day_delta(flight.scheduled_sec) < -PENDING_STALE_S:
                continue
            kept.append(flight)
            pending_keys.add(self._flight_key(flight))
        self._pending = kept
        live_keys = set()
        for track in self._tracks.values():
            if track.flight is not None:
                live_keys.add(self._flight_key(track.flight))
        kept_seen: set[str] = set()
        for key in self._seen:
            if key in pending_keys or key in live_keys:
                kept_seen.add(key)
                continue
            stamp = self._key_time(key)
            if stamp is None:
                continue
            if self._day_delta(stamp) >= -SEEN_KEEP_S:
                kept_seen.add(key)
        self._seen = kept_seen

    @staticmethod
    def _flight_key(flight: ScheduledFlight) -> str:
        return f"{flight.kind}:{flight.callsign}:{int(flight.scheduled_sec)}"

    @staticmethod
    def _key_time(key: str) -> float | None:
        try:
            return float(str(key).rsplit(":", 1)[-1])
        except (TypeError, ValueError):
            return None

    def _prefill_stands(self) -> None:
        intensity = self.schedule.intensity(local_time_sec=self._local_time_sec)
        if intensity.movements_per_hour <= 0.0:
            target = 0
        else:
            target = int(round(intensity.movements_per_hour * 0.30))
            target = max(1, target)
        # Часть слотов оставляем прилётам на STAR и новым вылетам.
        inbound_reserve = self._inbound_reserve()
        stand_cap = max(1, self.max_aircraft - inbound_reserve)
        target = min(target, stand_cap, max(0, len(self.airport.stands)))
        departures = [item for item in self._pending if item.kind == "departure"]
        arrivals = [item for item in self._pending if item.kind == "arrival"]
        if target >= 2:
            static_need = max(1, target // 3)
        else:
            static_need = 0
        departure_need = max(0, target - static_need)
        placed = 0
        placed_dep = 0
        # Сначала готовящиеся к вылету, затем статичные после прилёта.
        for flight in departures:
            if placed_dep >= departure_need or placed >= target:
                break
            if self._spawn_departure(flight, prefer_far=False, parked=True):
                placed += 1
                placed_dep += 1
                self._drop_pending(flight)
        hour = int(self._local_time_sec // 3600) % 24
        static_pool = arrivals or list(self.schedule.generate_hour(hour))
        index = 0
        placed_static = 0
        while (
            placed < target
            and placed_static < static_need
            and index < max(8, static_need * 3)
        ):
            flight = static_pool[index % len(static_pool)] if static_pool else None
            index += 1
            if flight is None:
                break
            fake = replace(flight, kind="arrival", ident=f"{flight.ident}s{index}",
                           callsign=_static_callsign(flight, index, self._rng))
            if self._spawn_static(fake):
                placed += 1
                placed_static += 1
        # Если статичных не хватило — добрать вылетами, не залезая в резерв STAR.
        if placed < target:
            leftover = [item for item in self._pending if item.kind == "departure"]
            for flight in leftover:
                if placed >= target:
                    break
                if self._spawn_departure(flight, prefer_far=False, parked=True):
                    placed += 1
                    self._drop_pending(flight)

    def _spawn_due(self, *, include_inbound: bool) -> None:
        now = self._local_time_sec
        due: list[ScheduledFlight] = []
        kept: list[ScheduledFlight] = []
        for flight in self._pending:
            lead = SPAWN_LEAD_S if flight.kind == "arrival" else 0.0
            ready = flight.scheduled_sec <= now + lead
            inbound = include_inbound and flight.kind == "arrival" and flight.scheduled_sec <= now + 600.0
            if ready or inbound:
                due.append(flight)
            else:
                kept.append(flight)
        self._pending = kept
        due.sort(key=lambda item: (
            0 if item.kind == "arrival" else 1, item.scheduled_sec, item.callsign,
        ))
        self._due_arrival_wait = sum(1 for item in due if item.kind == "arrival")
        try:
            for flight in due:
                spawned = False
                if flight.kind == "arrival":
                    self._due_arrival_wait = max(0, self._due_arrival_wait - 1)
                    spawned = self._spawn_arrival(flight)
                else:
                    spawned = self._spawn_departure(flight, prefer_far=True, parked=True)
                if not spawned:
                    self._pending.append(flight)
        finally:
            self._due_arrival_wait = 0
        self._pending.sort(key=lambda item: (item.scheduled_sec, item.callsign))

    def _spawn_arrival(self, flight: ScheduledFlight) -> bool:
        ident = _ident_of(flight)
        if ident in {pilot.plan.ident for pilot in self.manager.pilots()}:
            return False
        plan_bits = self._arrival_geometry(flight)
        if plan_bits is None:
            return False
        start = plan_bits["spawn"]
        if not self._air_spawn_clear(start[0], start[1]):
            return False
        stand = self.stands.assign_arrival(
            ident, airline=flight.airline, icao_type=flight.icao_type, reserve=True,
        )
        if stand is None:
            return False
        if not self._stand_is_parking(stand):
            log.warning("стоянка %s похожа на рулёжку или ВПП — прилёт %s не бронируем", stand.name, ident)
            self.stands.release(ident)
            return False
        plan = self._build_plan(flight, dep_stand=stand, arr_stand=stand, **plan_bits)
        if plan is None:
            self.stands.release(ident)
            return False
        if not self._admit(flight, airborne=True, spawn=start):
            self.stands.release(ident)
            return False
        return self._add_pilot(plan, PilotPhase.DESCENT, flight, kind="arrival")

    def _spawn_departure(self, flight: ScheduledFlight, *, prefer_far: bool, parked: bool) -> bool:
        ident = _ident_of(flight)
        if ident in {pilot.plan.ident for pilot in self.manager.pilots()}:
            return False
        if self._count() < self.max_aircraft and self._hold_slot_for_arrival():
            return False
        stand = self._pick_departure_stand(flight, prefer_far=prefer_far)
        if stand is None:
            return False
        if not self._stand_clear_of_player(stand):
            self.stands.release(ident)
            return False
        if not self._stand_is_parking(stand):
            log.warning("стоянка %s похожа на рулёжку или ВПП — борт %s не ставим", stand.name, ident)
            self.stands.release(ident)
            return False
        arrival = stand
        plan = self._build_plan(
            flight, dep_stand=stand, arr_stand=arrival,
            **self._departure_geometry(flight),
        )
        if plan is None:
            self.stands.release(ident)
            return False
        if not self._admit(
            flight, airborne=False, spawn=(stand.lat, stand.lon, 0.0),
        ):
            self.stands.release(ident)
            return False
        phase = PilotPhase.PARKED
        return self._add_pilot(plan, phase, flight, kind="departure")

    def _spawn_static(self, flight: ScheduledFlight) -> bool:
        if self._count() >= self.max_aircraft:
            return False
        ident = _ident_of(flight)
        if ident in {pilot.plan.ident for pilot in self.manager.pilots()}:
            return False
        stand = self.stands.assign_arrival(
            ident, airline=flight.airline, icao_type=flight.icao_type, reserve=False,
        )
        if stand is None:
            return False
        if not self._stand_clear_of_player(stand):
            self.stands.release(ident)
            return False
        if not self._stand_is_parking(stand):
            log.warning("стоянка %s похожа на рулёжку или ВПП — борт %s не ставим", stand.name, ident)
            self.stands.release(ident)
            return False
        plan = self._build_plan(
            replace(flight, ident=ident, callsign=flight.callsign),
            dep_stand=stand, arr_stand=stand,
            **self._departure_geometry(flight),
        )
        if plan is None:
            self.stands.release(ident)
            return False
        return self._add_pilot(plan, PilotPhase.ARRIVED, flight, kind="static", static=True)

    def _add_pilot(
        self,
        plan: PilotPlan,
        phase: PilotPhase,
        flight: ScheduledFlight,
        *,
        kind: str,
        static: bool = False,
    ) -> bool:
        try:
            performance = load_performance().get(plan.icao_type)
            pilot = Pilot(plan, performance, phase=phase, auto_clear=self.auto_clear and not static)
            self.manager.add(pilot)
        except (ValueError, RuntimeError, KeyError):
            log.info("борт %s не встал в сессию", plan.ident)
            self.stands.release(plan.ident)
            return False
        self._tracks[plan.ident] = _Track(plan.ident, kind, flight, static=static)
        return True

    def _admit(
        self,
        flight: ScheduledFlight,
        *,
        airborne: bool,
        spawn: tuple[float, float, float] | tuple[float, float] | None = None,
    ) -> bool:
        ident = _ident_of(flight)
        live = {pilot.plan.ident for pilot in self.manager.pilots()}
        if ident in live:
            return False
        if self._count() < self.max_aircraft:
            if not airborne and self._hold_slot_for_arrival():
                return False
            return True
        incoming_kind = "arrival" if airborne else "departure"
        spawn_lat = spawn_lon = None
        if spawn is not None:
            spawn_lat, spawn_lon = float(spawn[0]), float(spawn[1])
        elif airborne:
            guess = self._guess_arrival_point(flight)
            if guess is not None:
                spawn_lat, spawn_lon = guess
        victim = self._farthest_disposable(
            incoming_kind=incoming_kind,
            incoming_lat=spawn_lat,
            incoming_lon=spawn_lon,
        )
        if victim is None:
            return False
        if airborne and spawn_lat is not None and self._player_lat is not None:
            # Новый дальний прилёт не вытесняет более близкий борт.
            new_d = haversine_km(self._player_lat, self._player_lon, spawn_lat, spawn_lon)
            old = self._pilot(victim)
            if old is not None:
                old_d = haversine_km(
                    self._player_lat, self._player_lon, old.state.lat, old.state.lon,
                )
                if new_d >= old_d:
                    return False
        self.manager.remove(victim)
        self._tracks.pop(victim, None)
        return self._count() < self.max_aircraft

    def _enforce_limit(self) -> None:
        while self._count() > self.max_aircraft:
            victim = self._farthest_disposable()
            if victim is None:
                break
            self.manager.remove(victim)
            self._tracks.pop(victim, None)

    def _age_parked(self, dt: float) -> None:
        for pilot in self.manager.pilots():
            track = self._tracks.get(pilot.plan.ident)
            if track is None:
                continue
            if pilot.phase is PilotPhase.ARRIVED:
                track.parked_s += dt

    def _release_arrived(self) -> None:
        for pilot in list(self.manager.pilots()):
            if pilot.phase is not PilotPhase.ARRIVED:
                continue
            track = self._tracks.get(pilot.plan.ident)
            dwell = track.parked_s if track is not None else self.stand_dwell_s
            if dwell < self.stand_dwell_s:
                continue
            if self._near_player(pilot.state.lat, pilot.state.lon, self.stand_near_player_km()):
                continue
            self.manager.remove(pilot.plan.ident)
            self._tracks.pop(pilot.plan.ident, None)

    def stand_near_player_km(self) -> float:
        return STAND_NEAR_PLAYER_KM

    def _stand_is_parking(self, stand: AptStand) -> bool:
        """Стоянка, а не точка на рулёжке или полосе."""
        from .separation import RUNWAY_HALF_WIDTH_M, _along_cross

        lat, lon = float(stand.lat), float(stand.lon)
        for runway in self.airport.runways:
            other_lat = getattr(runway, "opposite_lat", None)
            other_lon = getattr(runway, "opposite_lon", None)
            if other_lat is None or other_lon is None:
                continue
            along, cross = _along_cross(
                lat, lon, float(runway.lat), float(runway.lon),
                float(other_lat), float(other_lon),
            )
            length = haversine_km(runway.lat, runway.lon, other_lat, other_lon) * 1000.0
            if -40.0 <= along <= length + 40.0 and abs(cross) <= RUNWAY_HALF_WIDTH_M:
                return False
        # Осевая рулёжки: стоянка обычно в стороне. Если точка лежит на ребре
        # ближе 12 м, это уже рулёжная дорожка, а не место стоянки.
        nodes = {node.node_id: node for node in self.airport.taxi_nodes}
        for edge in self.airport.taxi_edges:
            if getattr(edge, "kind", "") == "runway":
                continue
            start = nodes.get(edge.start_id)
            end = nodes.get(edge.end_id)
            if start is None or end is None:
                continue
            along, cross = _along_cross(
                lat, lon, float(start.lat), float(start.lon), float(end.lat), float(end.lon),
            )
            length = haversine_km(start.lat, start.lon, end.lat, end.lon) * 1000.0
            if 0.0 <= along <= length and abs(cross) <= 12.0:
                return False
        return True

    def _despawn_stuck(self) -> None:
        """Крайний рубеж: борт, который держит руление дольше срока, снимаем."""
        from .separation import STUCK_DESPAWN_S

        separation = getattr(self.manager, "separation", None)
        if separation is None or not hasattr(separation, "stuck_idents"):
            return
        for ident in separation.stuck_idents(STUCK_DESPAWN_S):
            pilot = self._pilot(ident)
            if pilot is None:
                continue
            if pilot.phase in _PROTECTED_PHASES:
                continue
            if not pilot.state.on_ground or pilot.state.gs_kt > 1.2:
                continue
            if not pilot.separation_hold:
                continue
            if pilot.waiting_for is not None or pilot.ground_hold or pilot.give_way_hold:
                continue
            if pilot.waiting_for is Clearance.LINEUP or pilot.phase is PilotPhase.TAXI_OUT and (
                getattr(pilot._chase, "holding", False)
            ):
                continue
            blocker, reason = ("", "")
            if hasattr(separation, "hold_info"):
                blocker, reason = separation.hold_info(ident)
            if reason == "runway" or self._legit_ground_wait(pilot, blocker, separation):
                continue
            # Очередь к ВПП не снимаем даже по крайнему сроку.
            if pilot.phase is PilotPhase.TAXI_OUT and pilot.waiting_for is not None:
                continue
            other = self._pilot(blocker) if blocker else None
            if other is not None and other.state.gs_kt > 1.2:
                # Блокер ещё едет: это очередь, а не взаимная остановка.
                continue
            callsign = pilot.plan.callsign
            log.warning(
                "AI снят: %s стоял на рулении дольше %.0f с, ждёт %s, причина %s",
                callsign, STUCK_DESPAWN_S, blocker or "-", reason or "separation_hold",
            )
            self.manager.remove(ident)
            self._tracks.pop(ident, None)
            self.stands.release(ident)

    def _legit_ground_wait(self, pilot: Pilot, blocker: str, separation) -> bool:
        """Очередь на ВПП, ожидание игрока и стоянка до выруливания — не зависание."""
        if pilot.phase in (PilotPhase.PARKED, PilotPhase.ARRIVED, PilotPhase.LINEUP, PilotPhase.TAKEOFF):
            return True
        seen = set()
        current = blocker
        while current and current not in seen:
            seen.add(current)
            if current == "player":
                return True
            other = self._pilot(current)
            if other is None:
                break
            if other.phase in (
                PilotPhase.LINEUP, PilotPhase.TAKEOFF, PilotPhase.LANDING,
                PilotPhase.PARKED, PilotPhase.ARRIVED,
            ):
                return True
            if other.waiting_for is not None:
                return True
            if hasattr(separation, "hold_info"):
                _blk, other_reason = separation.hold_info(current)
                if other_reason == "runway":
                    return True
            if other.ground_hold:
                return True
            nxt = ""
            if hasattr(separation, "hold_info"):
                nxt, _reason = separation.hold_info(current)
            current = nxt
        return False

    def _despawn_second_go_around(self) -> None:
        for pilot in list(self.manager.pilots()):
            if not getattr(pilot, "_remove_after_ga", False):
                continue
            ga_count = int(getattr(pilot, "_ga_count", 0) or 0)
            reason = str(getattr(pilot, "_ga_reason", "") or "")
            if ga_count >= 3:
                log.warning(
                    "AI снят: %s уход после перевода на другую ВПП, причина %s",
                    pilot.plan.callsign, reason or "третий уход",
                )
            else:
                log.warning(
                    "AI снят: %s второй уход, свободной параллельной ВПП нет, причина %s",
                    pilot.plan.callsign, reason or "второй уход",
                )
            self.manager.remove(pilot.plan.ident)
            self._tracks.pop(pilot.plan.ident, None)

    def _despawn_departed(self) -> None:
        airport_lat, airport_lon = self._airport_point()
        for pilot in list(self.manager.pilots()):
            if pilot.phase not in _DEPARTING_AIR:
                continue
            if self._inbound_aircraft(pilot) or getattr(pilot, "_going_around", False):
                continue
            if self._protected(pilot):
                continue
            dist_airport = haversine_km(airport_lat, airport_lon, pilot.state.lat, pilot.state.lon)
            if dist_airport < DESPAWN_AIRPORT_KM:
                continue
            if self._player_lat is not None:
                dist_player = haversine_km(
                    self._player_lat, self._player_lon, pilot.state.lat, pilot.state.lon,
                )
                if dist_player < DESPAWN_PLAYER_KM:
                    continue
            log.info(
                "AI снят: %s вылет ушёл из зоны, фаза %s",
                pilot.plan.callsign, pilot.phase.value,
            )
            self.manager.remove(pilot.plan.ident)
            self._tracks.pop(pilot.plan.ident, None)

    def _despawn_off_airport(self) -> None:
        """Заруливание или выруливание дальше допуска сети — ошибка, борт снимаем."""
        airport_lat, airport_lon = self._airport_point()
        limit_m = taxi_error_limit_m(self._taxi_network)
        for pilot in list(self.manager.pilots()):
            if pilot.phase not in (PilotPhase.TAXI_IN, PilotPhase.TAXI_OUT):
                continue
            dist_m = taxi_error_distance_m(
                self._taxi_network, pilot.state.lat, pilot.state.lon,
                airport_lat=airport_lat, airport_lon=airport_lon,
            )
            if dist_m <= limit_m:
                continue
            where = "рулёжной сети" if taxi_network_ready(self._taxi_network) else "аэродрома"
            log.error(
                "AI снят: %s в фазе %s ушёл на %.1f км от %s",
                pilot.plan.callsign, pilot.phase.value, dist_m / 1000.0, where,
            )
            self.manager.remove(pilot.plan.ident)
            self._tracks.pop(pilot.plan.ident, None)
            self.stands.release(pilot.plan.ident)

    def _protected(self, pilot: Pilot) -> bool:
        if pilot.phase in _PROTECTED_PHASES:
            return True
        if pilot.phase in (PilotPhase.LINEUP, PilotPhase.TAKEOFF, PilotPhase.LANDING):
            return True
        if self._on_runway_or_final(pilot):
            return True
        if self._player_lat is None:
            return False
        dist = haversine_km(self._player_lat, self._player_lon, pilot.state.lat, pilot.state.lon)
        if dist <= self._visibility_km():
            return True
        if pilot.phase in _ACTIVE_NEAR and dist <= self._visibility_km():
            return True
        if pilot.phase in (PilotPhase.TAXI_OUT, PilotPhase.TAXI_IN, PilotPhase.PUSHBACK):
            if dist <= self._visibility_km():
                return True
        return False

    def _on_runway_or_final(self, pilot: Pilot) -> bool:
        if pilot.phase in (PilotPhase.LINEUP, PilotPhase.TAKEOFF, PilotPhase.LANDING):
            return True
        if pilot.phase is PilotPhase.APPROACH:
            return True
        runway = pilot.plan.arrival_runway
        dist_m = haversine_km(pilot.state.lat, pilot.state.lon, runway.lat, runway.lon) * 1000.0
        if dist_m <= 4000.0 and not pilot.state.on_ground:
            inbound = bearing_deg(pilot.state.lat, pilot.state.lon, runway.lat, runway.lon)
            if abs(((inbound - runway.heading_deg + 540.0) % 360.0) - 180.0) < 35.0:
                return True
        return False

    def _inbound_aircraft(self, pilot: Pilot) -> bool:
        track = self._tracks.get(pilot.plan.ident)
        if track is not None and track.kind == "arrival":
            return True
        return pilot.phase in _INBOUND_PHASES

    def _farthest_disposable(
        self,
        *,
        incoming_kind: str | None = None,
        incoming_lat: float | None = None,
        incoming_lon: float | None = None,
    ) -> str | None:
        ranked: list[tuple[int, float, int, str]] = []
        vis = self._visibility_km()
        new_d = None
        if (
            self._player_lat is not None
            and incoming_lat is not None
            and incoming_lon is not None
        ):
            new_d = haversine_km(
                self._player_lat, self._player_lon, incoming_lat, incoming_lon,
            )
        airport_lat, airport_lon = self._airport_point()
        for pilot in self.manager.pilots():
            if self._protected(pilot):
                continue
            if self._player_lat is None:
                dist = haversine_km(airport_lat, airport_lon, pilot.state.lat, pilot.state.lon)
            else:
                dist = haversine_km(
                    self._player_lat, self._player_lon, pilot.state.lat, pilot.state.lon,
                )
            # Строго за порогом видимости: иначе снимали бы CLIMB на 8 км.
            if dist <= vis:
                continue
            if new_d is not None and dist <= new_d:
                continue
            inbound = self._inbound_aircraft(pilot)
            if incoming_kind == "departure" and inbound:
                continue
            track = self._tracks.get(pilot.plan.ident)
            kind = track.kind if track is not None else ""
            if incoming_kind == "arrival" and kind == "departure":
                dist_airport = haversine_km(
                    airport_lat, airport_lon, pilot.state.lat, pilot.state.lon,
                )
                if dist_airport < DESPAWN_AIRPORT_KM:
                    continue
            # Сначала дальние не-прилёты, затем при необходимости дальний прилёт.
            inbound_rank = 1 if inbound else 0
            busy = 1 if pilot.phase in _ACTIVE_NEAR else 0
            ranked.append((inbound_rank, dist, busy, pilot.plan.ident))
        if not ranked:
            return None
        ranked.sort(key=lambda item: (item[0], -item[1], item[2], item[3]))
        return ranked[0][3]

    def _pick_departure_stand(self, flight: ScheduledFlight, *, prefer_far: bool) -> AptStand | None:
        ident = _ident_of(flight)
        stand = self.stands.assign_departure(
            ident, airline=flight.airline, icao_type=flight.icao_type, occupy=True,
        )
        if stand is None:
            return None
        if not self._stand_is_parking(stand):
            log.warning("стоянка %s похожа на рулёжку или ВПП — вылет %s не ставим", stand.name, ident)
            self.stands.release(ident)
            return None
        if not prefer_far or self._player_lat is None or not self._player_on_ground:
            if self._stand_clear_of_player(stand):
                return stand
            self.stands.release(ident)
            return None
        if self._stand_far_enough(stand):
            return stand
        # Ближняя стоянка занята игроком по смыслу зоны — ищем дальше.
        self.stands.release(ident)
        stand = self.stands.assign_departure(
            ident, airline=flight.airline, icao_type=flight.icao_type, occupy=True,
            accept=self._stand_far_enough,
        )
        if stand is not None:
            return stand
        # Нет дальней — обычный выбор, лишь бы не стоянка игрока.
        stand = self.stands.assign_departure(
            ident, airline=flight.airline, icao_type=flight.icao_type, occupy=True,
        )
        if stand is None or not self._stand_clear_of_player(stand):
            if stand is not None:
                self.stands.release(ident)
            return None
        return stand

    def _stand_clear_of_player(self, stand: AptStand) -> bool:
        if self.stands.player_blocks(stand):
            return False
        if self._player_lat is None or not self._player_on_ground:
            return True
        return haversine_km(self._player_lat, self._player_lon, stand.lat, stand.lon) * 1000.0 > (
            self.stands.player_radius_m
        )

    def _stand_far_enough(self, stand: AptStand) -> bool:
        if not self._stand_clear_of_player(stand):
            return False
        if self._player_lat is None:
            return True
        return haversine_km(self._player_lat, self._player_lon, stand.lat, stand.lon) >= STAND_NEAR_PLAYER_KM

    def _air_spawn_clear(self, lat: float, lon: float) -> bool:
        if self._player_lat is not None:
            if haversine_km(self._player_lat, self._player_lon, lat, lon) < self.player_clear_km:
                return False
        for pilot in self.manager.pilots():
            if haversine_km(pilot.state.lat, pilot.state.lon, lat, lon) < AI_CLEAR_KM:
                return False
        return True

    def _near_player(self, lat: float, lon: float, radius_km: float) -> bool:
        if self._player_lat is None:
            return False
        return haversine_km(self._player_lat, self._player_lon, lat, lon) < radius_km

    def _count(self) -> int:
        return len(self.manager.pilots())

    def _pilot(self, ident: str) -> Pilot | None:
        for pilot in self.manager.pilots():
            if pilot.plan.ident == ident:
                return pilot
        return None

    def _drop_pending(self, flight: ScheduledFlight) -> None:
        self._pending = [item for item in self._pending if item is not flight and item.ident != flight.ident]

    def _airport_point(self) -> tuple[float, float]:
        if self.airport.lat is not None and self.airport.lon is not None:
            return float(self.airport.lat), float(self.airport.lon)
        if self.airport.runways:
            return self.airport.runways[0].lat, self.airport.runways[0].lon
        if self.airport.stands:
            return self.airport.stands[0].lat, self.airport.stands[0].lon
        return 0.0, 0.0

    def _arrival_geometry(self, flight: ScheduledFlight) -> dict | None:
        runway = self._pick_runway(arrival=True)
        if runway is None:
            return None
        descent, approach, missed, star_name, approach_name, tch = self._cifp_arrival(
            runway, flight.approach_bearing_deg,
        )
        spawn = self._choose_spawn_point(descent, runway, flight.approach_bearing_deg)
        if spawn is None:
            return None
        descent = _trim_descent(descent, spawn)
        if len(descent) < 1:
            return None
        return {
            "runway_arr": runway,
            "runway_dep": self._pick_runway(arrival=False) or runway,
            "descent": descent,
            "approach": approach,
            "missed": missed,
            "star_name": star_name,
            "approach_name": approach_name,
            "tch_ft": tch,
            "spawn": spawn,
            "climb": (),
            "cruise": (),
            "sid_name": "",
        }

    def _departure_geometry(self, flight: ScheduledFlight) -> dict:
        dep = self._pick_runway(arrival=False)
        arr = self._pick_runway(arrival=True) or dep
        climb, cruise, sid_name = self._cifp_departure(dep, flight.approach_bearing_deg)
        if not climb:
            climb = _fallback_climb(dep, flight.approach_bearing_deg, self.airport.elev_ft)
        if not cruise:
            cruise = _fallback_cruise(dep, flight.approach_bearing_deg, self.airport.elev_ft)
        descent, approach, missed, star_name, approach_name, tch = ((), (), (), "", "", 50.0)
        if arr is not None:
            descent, approach, missed, star_name, approach_name, tch = self._cifp_arrival(
                arr, flight.approach_bearing_deg,
            )
            if not descent:
                descent = _fallback_descent(arr, flight.approach_bearing_deg, self.airport.elev_ft)
            if not approach:
                approach = _fallback_approach(arr)
        return {
            "runway_arr": arr or dep,
            "runway_dep": dep,
            "descent": descent,
            "approach": approach,
            "missed": missed,
            "star_name": star_name,
            "approach_name": approach_name,
            "tch_ft": tch,
            "spawn": None,
            "climb": climb,
            "cruise": cruise,
            "sid_name": sid_name,
        }

    def _choose_spawn_point(
        self,
        descent: tuple[RoutePoint, ...],
        runway: Runway,
        inbound_bearing: float,
    ) -> tuple[float, float, float] | None:
        origin = self._airport_point()
        if descent:
            # Идём по схеме от входа: первая дальняя и свободная точка.
            for point in descent:
                alt = float(point.alt_ft) if point.alt_ft is not None else runway.elevation_ft + 8000.0
                if haversine_km(origin[0], origin[1], point.lat, point.lon) < 12.0:
                    continue
                if self._air_spawn_clear(point.lat, point.lon):
                    return point.lat, point.lon, alt
        # Нет STAR или вход закрыт игроком — запасная прямая дальше от поля.
        for extra in (0.0, 12.0, 20.0):
            for lat, lon, alt in self._fallback_spawn_points(runway, inbound_bearing, extra_km=extra):
                if self._air_spawn_clear(lat, lon):
                    return lat, lon, alt
        return None

    def _fallback_spawn_points(
        self, runway: Runway, inbound_bearing: float, extra_km: float = 0.0,
    ) -> list[tuple[float, float, float]]:
        found = []
        dist = FALLBACK_SPAWN_KM + extra_km
        while dist >= 14.0:
            lat, lon = destination(runway.lat, runway.lon, inbound_bearing % 360.0, dist)
            alt = runway.elevation_ft + 7000.0 + dist * 80.0
            found.append((lat, lon, alt))
            dist -= FALLBACK_STEP_KM
        return found

    def _guess_arrival_point(self, flight: ScheduledFlight) -> tuple[float, float] | None:
        runway = self._pick_runway(arrival=True)
        if runway is None:
            return None
        descent, *_rest = self._cifp_arrival(runway, flight.approach_bearing_deg)
        spawn = self._choose_spawn_point(descent, runway, flight.approach_bearing_deg)
        if spawn is None:
            return None
        return spawn[0], spawn[1]

    def _cifp_arrival(self, runway: Runway, inbound_bearing: float):
        empty = ((), (), (), "", "", 50.0)
        if not self.cifp:
            return empty
        legs, fixes, runways = self.cifp
        try:
            trajectory = assemble_flight(
                departure_airport=self.airport.icao,
                arrival_airport=self.airport.icao,
                departure_runway=runway.name,
                arrival_runway=runway.name,
                departure_legs=legs,
                arrival_legs=legs,
                fixes=fixes,
                runways=runways,
                inbound_deg=inbound_bearing,
                mag_var_deg=regional_variation(
                    self.airport.lat, self.airport.lon, self.airport.icao,
                ),
            )
        except Exception:
            log.info("%s: STAR для %s не собрался", self.airport.icao, runway.name)
            return empty
        descent = tuple(trajectory.descent)
        approach = tuple(trajectory.approach)
        if not descent and not trajectory.star_name:
            return empty
        if not descent:
            descent = _fallback_descent(runway, inbound_bearing, self.airport.elev_ft)
        if not approach:
            approach = _fallback_approach(runway)
        return (
            descent, approach, tuple(trajectory.missed),
            trajectory.star_name, trajectory.approach_name, trajectory.tch_ft,
        )

    def _cifp_departure(self, runway: Runway | None, outbound_bearing: float):
        if runway is None or not self.cifp:
            return (), (), ""
        legs, fixes, runways = self.cifp
        gradient = None
        try:
            gradient = gradient_from_performance(load_performance().get("A320"))
        except (OSError, ValueError, KeyError):
            gradient = None
        try:
            trajectory = assemble_flight(
                departure_airport=self.airport.icao,
                arrival_airport=self.airport.icao,
                departure_runway=runway.name,
                arrival_runway=runway.name,
                departure_legs=legs,
                arrival_legs=legs,
                fixes=fixes,
                runways=runways,
                outbound_deg=outbound_bearing,
                mag_var_deg=regional_variation(
                    self.airport.lat, self.airport.lon, self.airport.icao,
                ),
                climb_gradient=gradient,
            )
        except Exception:
            return (), (), ""
        return tuple(trajectory.climb), tuple(trajectory.cruise), trajectory.sid_name

    def _pick_runway(self, *, arrival: bool) -> Runway | None:
        ends = list(self.airport.runways)
        cifp_idents = set()
        if self.cifp:
            cifp_idents = {ident for (_icao, ident) in self.cifp[2]}
        chosen = None
        if cifp_idents:
            for item in ends:
                if item.ident in cifp_idents:
                    chosen = item
                    break
            if chosen is None:
                ident = sorted(cifp_idents)[0]
                end = self.cifp[2].get((self.airport.icao, ident))
                if end is not None:
                    return Runway(end.ident, end.lat, end.lon, end.heading_deg, end.elevation_ft, end.tch_ft)
        if chosen is None and ends:
            chosen = ends[0]
        if chosen is None:
            return None
        tch = 50.0
        if self.cifp:
            end = self.cifp[2].get((self.airport.icao, chosen.ident))
            if end is not None:
                tch = end.tch_ft
        return Runway(
            chosen.ident, chosen.lat, chosen.lon, chosen.heading_true,
            float(self.airport.elev_ft or 0.0), tch,
        )

    def _build_plan(
        self,
        flight: ScheduledFlight,
        *,
        dep_stand: AptStand,
        arr_stand: AptStand,
        runway_arr: Runway | None,
        runway_dep: Runway | None,
        descent,
        approach,
        missed,
        star_name: str,
        approach_name: str,
        tch_ft: float,
        spawn,
        climb,
        cruise,
        sid_name: str,
    ) -> PilotPlan | None:
        if runway_dep is None or runway_arr is None:
            return None
        ident = _ident_of(flight)
        callsign = _callsign_of(flight)
        dep_pilot = as_pilot_stand(dep_stand)
        arr_pilot = as_pilot_stand(arr_stand)
        taxi_out, pushback, lineup = self._taxi_out(dep_stand, runway_dep)
        taxi_in = self._taxi_in(arr_stand, runway_arr)
        if not climb:
            climb = _fallback_climb(runway_dep, flight.approach_bearing_deg, self.airport.elev_ft)
        if not cruise:
            cruise = _fallback_cruise(runway_dep, flight.approach_bearing_deg, self.airport.elev_ft)
        if not descent:
            descent = _fallback_descent(runway_arr, flight.approach_bearing_deg, self.airport.elev_ft)
        if spawn is not None:
            descent = _trim_descent(tuple(descent), spawn)
        if not approach:
            approach = _fallback_approach(runway_arr)
        cruise_alt = max(
            float(self.airport.elev_ft or 0.0) + 3000.0,
            max((point.alt_ft or 0.0) for point in cruise) if cruise else 0.0,
            7000.0,
        )
        try:
            plan = PilotPlan(
                ident=ident,
                icao_type=flight.icao_type,
                callsign=callsign,
                airline=flight.airline if len(flight.airline) == 3 else None,
                mode_s=self._mode_s(ident),
                elevation_ft=float(self.airport.elev_ft or runway_dep.elevation_ft),
                stand=dep_pilot,
                arrival_stand=arr_pilot,
                departure_runway=runway_dep,
                arrival_runway=replace(runway_arr, tch_ft=tch_ft),
                pushback=pushback,
                taxi_out=taxi_out,
                lineup=lineup,
                climb=tuple(climb),
                cruise_alt_ft=cruise_alt,
                cruise=tuple(cruise),
                descent=tuple(descent),
                approach=tuple(approach),
                taxi_in=taxi_in,
                missed=tuple(missed),
                sid_name=sid_name,
                star_name=star_name,
                approach_name=approach_name,
                departure_airport=flight.origin or self.airport.icao,
                arrival_airport=flight.destination or self.airport.icao,
                ready_s=1.0 + self._rng.uniform(0.0, 8.0),
            )
        except ValueError:
            log.info("план борта %s не собрался", ident)
            return None
        return self._with_taxi(plan, dep_stand, arr_stand, runway_dep, runway_arr)

    def _with_taxi(
        self,
        plan: PilotPlan,
        dep_stand: AptStand,
        arr_stand: AptStand,
        runway_dep: Runway,
        runway_arr: Runway,
    ) -> PilotPlan:
        router = self.taxi_router
        if router is None:
            return plan
        width, _equipment = aircraft_fit(plan.icao_type)
        departure = None
        arrival = None
        try:
            departure = router.to_runway(dep_stand, runway_dep.name, width=width)
        except Exception:
            departure = None
        start = _nearest_node(self.airport, runway_arr.lat, runway_arr.lon, limit_m=400.0)
        if start is not None:
            try:
                arrival = router.to_stand(
                    start, arr_stand, width=width, arrival_runway=runway_arr.name,
                )
            except Exception:
                arrival = None
        try:
            return with_taxi_routes(plan, departure=departure, arrival=arrival)
        except ValueError:
            return plan

    def _taxi_out(self, stand: AptStand, runway: Runway):
        push_lat, push_lon = destination(
            stand.lat, stand.lon, (stand.heading + 180.0) % 360.0, PUSHBACK_M / 1000.0,
        )
        hold_lat, hold_lon = destination(
            runway.lat, runway.lon, (runway.heading_deg + 180.0) % 360.0, 0.08,
        )
        lineup_lat, lineup_lon = destination(
            runway.lat, runway.lon, runway.heading_deg, LINEUP_M / 1000.0,
        )
        pushback = GroundRoute((RoutePoint(push_lat, push_lon, "pushback"),))
        taxi = GroundRoute(
            (RoutePoint(hold_lat, hold_lon, runway.name),),
            (RoutePoint(hold_lat, hold_lon, runway.name),),
        )
        lineup = RoutePoint(lineup_lat, lineup_lon, "lineup")
        return taxi, pushback, lineup

    def _taxi_in(self, stand: AptStand, runway: Runway) -> GroundRoute:
        exit_lat, exit_lon = destination(
            runway.lat, runway.lon, runway.heading_deg, 1.6,
        )
        return GroundRoute((
            RoutePoint(exit_lat, exit_lon, "exit"),
            RoutePoint(stand.lat, stand.lon, stand.name),
        ))

    def _mode_s(self, ident: str) -> int:
        mix = 17 if self.seed is None else int(self.seed) & 0xFFFFFFFF
        for index, char in enumerate(ident):
            mix = (mix * 33 + ord(char) + index) & 0xFFFFFFFF
        value = (mix % 16777214) + 1
        while value in self._modes:
            value = 1 if value >= 16777215 else value + 1
        self._modes.add(value)
        return value


def load_cifp_for(icao: str, cfg: dict | None = None):
    """CIFP установки X-Plane, иначе учебный комплект репозитория."""
    code = str(icao or "").strip().upper()
    if cfg:
        try:
            from ..xplane_install import resolve_xplane_root
            root, _notes = resolve_xplane_root(
                str((cfg.get("navdata") or {}).get("xplane_path") or ""),
                str((cfg.get("flight_plan_import") or {}).get("xplane_path") or ""),
            )
            if root is not None:
                loaded = load_xplane_airport(Path(root), code)
                if loaded is not None:
                    return loaded
        except Exception:
            log.info("%s: живой CIFP не прочитан", code)
    try:
        return load_bundled_airport(code)
    except Exception:
        return None


def airport_from_nav(nav, icao: str) -> AptAirport | None:
    """Аэродром из кэша навданных: полосы, сеть руления и стоянки apt.dat."""
    if nav is None:
        return None
    code = str(icao or "").strip().upper()
    row = nav.airport(code) if hasattr(nav, "airport") else None
    network = nav.taxi_network(code) if hasattr(nav, "taxi_network") else None
    rows = list(nav.runways(code) if hasattr(nav, "runways") else ())
    if row is None and network is None and not rows:
        return None
    runways = _runways_from_cache(rows)
    stands = list(network.stands) if network is not None else []
    nodes = list(network.nodes.values()) if network is not None else []
    edges = list(network.edges) if network is not None else []
    lat = float(row["lat"]) if row is not None and row["lat"] is not None else None
    lon = float(row["lon"]) if row is not None and row["lon"] is not None else None
    elev = float(row["elev_ft"] or 0.0) if row is not None else 0.0
    name = str(row["name"] or code) if row is not None else code
    return AptAirport(
        icao=code, name=name, elev_ft=elev, lat=lat, lon=lon,
        runways=runways, stands=stands, taxi_nodes=nodes, taxi_edges=edges,
    )


def airport_from_apt_file(path, icao: str) -> AptAirport | None:
    code = str(icao or "").strip().upper()
    try:
        for airport in parse_apt_file(path):
            if airport.icao == code:
                return airport
    except OSError:
        return None
    return None


def _runways_from_cache(rows) -> list[AptRunway]:
    by_ident = {}
    for row in rows:
        ident = str(row["ident"] if not hasattr(row, "ident") else row.ident).strip().upper()
        if ident:
            by_ident[ident] = row
    found = []
    for ident, row in by_ident.items():
        opposite = str(
            (row["opposite"] if not hasattr(row, "opposite") else row.opposite) or ""
        ).strip().upper()
        other = by_ident.get(opposite)
        lat = float(row["lat"] if not hasattr(row, "lat") else row.lat)
        lon = float(row["lon"] if not hasattr(row, "lon") else row.lon)
        heading = float(
            (row["heading_true"] if not hasattr(row, "heading_true") else row.heading_true) or 0.0
        )
        length = float(
            (row["length_m"] if not hasattr(row, "length_m") else row.length_m) or 3000.0
        )
        if other is not None:
            olat = float(other["lat"] if not hasattr(other, "lat") else other.lat)
            olon = float(other["lon"] if not hasattr(other, "lon") else other.lon)
        else:
            olat, olon = destination(lat, lon, (heading + 180.0) % 360.0, length / 1000.0)
        found.append(AptRunway(ident, lat, lon, opposite, olat, olon, heading, length))
    return found


def _ident_of(flight: ScheduledFlight) -> str:
    raw = str(flight.ident or flight.callsign or "").strip().lower()
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in "_-")
    return (cleaned or "ai")[:32]


def _callsign_of(flight: ScheduledFlight) -> str:
    raw = str(flight.callsign or "").strip().upper()
    cleaned = "".join(ch for ch in raw if ch.isalnum())
    return (cleaned or "AFL1")[:8]


def _static_callsign(flight: ScheduledFlight, index: int, rng: random.Random) -> str:
    airline = (flight.airline or "AFL")[:3]
    number = 1000 + (rng.randint(0, 7999) + index) % 8000
    return f"{airline}{number}"[:8]


def _trim_descent(points: tuple[RoutePoint, ...], spawn: tuple[float, float, float]) -> tuple[RoutePoint, ...]:
    lat, lon, alt = spawn
    start = RoutePoint(lat, lon, "spawn", alt)
    kept = [start]
    passed = not points
    for point in points:
        if not passed:
            if haversine_km(lat, lon, point.lat, point.lon) <= 0.6:
                passed = True
            continue
        if haversine_km(lat, lon, point.lat, point.lon) < 0.4:
            continue
        kept.append(point)
    if not passed:
        # Запасная точка не лежит на схеме: дальше ведём оставшийся путь.
        for point in points:
            if haversine_km(lat, lon, point.lat, point.lon) < 0.4:
                continue
            kept.append(point)
    if len(kept) == 1 and points:
        kept.append(points[-1])
    return tuple(kept)


def _fallback_descent(runway: Runway, inbound_bearing: float, elev_ft: float) -> tuple[RoutePoint, ...]:
    far = destination(runway.lat, runway.lon, inbound_bearing % 360.0, FALLBACK_SPAWN_KM)
    mid = destination(runway.lat, runway.lon, (runway.heading_deg + 180.0) % 360.0, 18.0)
    final = destination(runway.lat, runway.lon, (runway.heading_deg + 180.0) % 360.0, FINAL_M / 1000.0)
    return (
        RoutePoint(far[0], far[1], "inbound", elev_ft + 9000.0),
        RoutePoint(mid[0], mid[1], "base", elev_ft + 4000.0),
        RoutePoint(final[0], final[1], "faf", approach_altitude_ft(FINAL_M, elev_ft + runway.tch_ft)),
    )


def _fallback_approach(runway: Runway) -> tuple[RoutePoint, ...]:
    roll = destination(runway.lat, runway.lon, runway.heading_deg, 1.5)
    return (
        RoutePoint(runway.lat, runway.lon, "threshold"),
        RoutePoint(roll[0], roll[1], "rollout"),
    )


def _fallback_climb(runway: Runway | None, outbound: float, elev_ft: float) -> tuple[RoutePoint, ...]:
    if runway is None:
        return ()
    first = destination(runway.lat, runway.lon, runway.heading_deg, 8.0)
    second = destination(runway.lat, runway.lon, outbound % 360.0, 22.0)
    far = destination(runway.lat, runway.lon, outbound % 360.0, 40.0)
    return (
        RoutePoint(first[0], first[1], "climb", elev_ft + 2500.0),
        RoutePoint(second[0], second[1], "toc", elev_ft + 7000.0),
        RoutePoint(far[0], far[1], "leave", elev_ft + 9000.0),
    )


def _fallback_cruise(runway: Runway | None, outbound: float, elev_ft: float) -> tuple[RoutePoint, ...]:
    if runway is None:
        return ()
    far = destination(runway.lat, runway.lon, outbound % 360.0, 45.0)
    return (RoutePoint(far[0], far[1], "cruise", elev_ft + 9000.0),)


def _nearest_node(airport: AptAirport, lat: float, lon: float, limit_m: float = 400.0) -> int | None:
    best = None
    best_m = float(limit_m)
    for node in airport.taxi_nodes:
        dist = haversine_km(lat, lon, node.lat, node.lon) * 1000.0
        if dist <= best_m:
            best_m = dist
            best = node.node_id
    return best


