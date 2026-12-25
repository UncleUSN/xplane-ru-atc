"""Менеджер AI-трафика: тик бортов и кадры протокола v1.

Ветер один на всех: его подставляют перед шагом, как у самолёта
пользователя в Web API. Без сокета ``tick`` только двигает борта —
headless-прогон. С ``PluginLink`` первый тик шлёт ``spawn``, дальше
``update``, ``remove`` снимает борт. ``t_s`` в кадр не кладётся.

Перед шагом ``Separation`` смотрит все борта и самолёт игрока: на земле
держит дистанцию и узлы, на финале уводит на второй круг.
Если передан ``StandAllocator``, менеджер закрепляет стоянки плана,
снимает бронь вылета после буксировки и учитывает позицию игрока.
``TrafficSpawner`` после шага снимает ушедшие борта и ставит новые.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from .kinematics import Wind, load_performance
from .pilot import Pilot, PilotPhase, PilotPlan
from .plugin_link import PluginLink, load_constants
from .separation import (
    Separation,
    SeparationConfig,
    TrafficContact,
    _player_present,
    player_from_sim,
    separation_from_traffic,
)

log = logging.getLogger(__name__)


class TrafficManager:
    """Несколько пилотов и, если передан клиент, рассылка их поз.

    ``clock`` — монотонные секунды. ``start`` поднимает поток на частоте
    протокола. Без ``start`` кадр считает вызывающий ``tick``: тест не
    ждёт настоящие секунды. ``close`` останавливает поток и шлёт ``remove``.
    """

    def __init__(
        self,
        link: PluginLink | None = None,
        *,
        wind: Wind | None = None,
        clock: Callable[[], float] | None = None,
        hz: float | None = None,
        traffic: dict | None = None,
        separation: SeparationConfig | None = None,
        taxi_network=None,
        runways=None,
        taxi_router=None,
        stand_allocator=None,
        spawner=None,
    ) -> None:
        self.link = link
        self.wind = wind if wind is not None else Wind.calm()
        self._clock = clock or time.monotonic
        default_hz = float(load_constants()["update_hz_default"])
        self.hz = default_hz if hz is None else float(hz)
        if not 1.0 <= self.hz <= 30.0:
            raise ValueError("частота тика вне 1..30 Гц")
        config = separation if separation is not None else separation_from_traffic(traffic)
        self.separation = Separation(
            config, taxi_network=taxi_network, runways=runways or (), taxi_router=taxi_router,
        )
        self.stands = stand_allocator
        self.spawner = spawner
        self._player: TrafficContact | None = None
        self._pilots: dict[str, Pilot] = {}
        self._spawned: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._closed = False

    def set_wind(self, wind: Wind) -> None:
        """Один вектор на все борта. Направление FROM, скорость в узлах."""
        with self._lock:
            self.wind = wind

    def set_player(self, state) -> None:
        """Снимок самолёта игрока. ``None`` снимает участника."""
        with self._lock:
            self._player = None if state is None else player_from_sim(state)
            self._sync_player_stands()
            self._sync_spawner_sim(state)

    def set_player_contact(self, contact: TrafficContact | None) -> None:
        """Готовый снимок игрока для headless-теста."""
        with self._lock:
            if contact is not None and not _player_present(contact):
                contact = None
            self._player = contact
            self._sync_player_stands()
            self._sync_spawner_contact(contact)

    def set_taxi_network(self, taxi_network) -> None:
        with self._lock:
            self.separation.set_taxi_network(taxi_network)

    def add(self, pilot: Pilot) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("менеджер уже закрыт")
            if pilot.plan.ident in self._pilots:
                raise ValueError(f"борт {pilot.plan.ident} уже есть")
            pilot.kinematics.wind = self.wind
            self._pilots[pilot.plan.ident] = pilot
            if self.stands is not None:
                self.stands.bind_pilot(pilot)

    def pilots(self) -> list[Pilot]:
        with self._lock:
            return list(self._pilots.values())

    def tick(self, dt: float) -> None:
        """Шаг всех бортов. ``dt`` больше секунды режется: пауза потока не швыряет борт."""
        if dt < 0.0:
            raise ValueError("dt: отрицательный шаг не двигает борт")
        step = min(float(dt), 1.0)
        with self._lock:
            if self._closed:
                return
            wind = self.wind
            pilots = list(self._pilots.values())
            # Эшелонирование чаще шага менеджера: за секунду на 20 узлах
            # два борта съедают больше пузыря, чем оставляют тесты на касание.
            left = step
            while left > 1e-12:
                part = min(0.25, left)
                self.separation.apply(pilots, self._player, part)
                for pilot in pilots:
                    pilot.kinematics.wind = wind
                    if part > 0.0:
                        pilot.step(part)
                    if self.stands is not None:
                        self.stands.sync_pilot(pilot)
                    self._publish(pilot)
                left -= part
            if step == 0.0:
                self.separation.apply(pilots, self._player, 0.0)
                for pilot in pilots:
                    if self.stands is not None:
                        self.stands.sync_pilot(pilot)
                    self._publish(pilot)
        if self.spawner is not None:
            self.spawner.after_tick(step)

    def remove(self, ident: str) -> None:
        with self._lock:
            self._drop(ident)

    def start(self) -> None:
        if self._closed or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="ru-atc-traffic", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            self._closed = True
            for ident in list(self._pilots):
                self._drop(ident)

    def _publish(self, pilot: Pilot) -> None:
        link = self.link
        if link is None:
            return
        ident = pilot.plan.ident
        first = ident not in self._spawned
        fields = pilot.protocol_fields(spawn=first)
        if first:
            link.spawn(fields)
            self._spawned.add(ident)
        else:
            link.update(fields)

    def attach_spawner(self, spawner) -> None:
        """Подсистема появления и ухода. ``None`` снимает её с тика."""
        with self._lock:
            self.spawner = spawner

    def _sync_spawner_sim(self, state) -> None:
        spawner = self.spawner
        if spawner is None:
            return
        player = self._player
        if player is None:
            spawner.set_player(None, None, on_ground=False)
        else:
            spawner.set_player(player.lat, player.lon, on_ground=player.on_ground)
        local_time = getattr(state, "local_time_sec", None) if state is not None else None
        if local_time is not None:
            spawner.set_local_time(local_time)

    def _sync_spawner_contact(self, contact: TrafficContact | None) -> None:
        spawner = self.spawner
        if spawner is None:
            return
        if contact is None:
            spawner.set_player(None, None, on_ground=False)
            return
        spawner.set_player(contact.lat, contact.lon, on_ground=contact.on_ground)

    def _sync_player_stands(self) -> None:
        if self.stands is None:
            return
        player = self._player
        if player is None:
            self.stands.set_player(None, None, on_ground=False)
            return
        self.stands.set_player(player.lat, player.lon, on_ground=player.on_ground)

    def _drop(self, ident: str) -> None:
        if self.stands is not None:
            self.stands.release(ident)
        self._pilots.pop(ident, None)
        if ident not in self._spawned:
            return
        self._spawned.discard(ident)
        if self.link is not None:
            self.link.remove(ident)

    def _loop(self) -> None:
        period = 1.0 / self.hz
        last = self._clock()
        next_at = last
        while not self._stop.is_set():
            now = self._clock()
            dt = now - last
            last = now
            try:
                self.tick(dt)
                if self.link is not None:
                    self.link.poll()
            except Exception:
                log.exception("тик трафика")
            next_at += period
            delay = next_at - self._clock()
            if delay < 0.0:
                next_at = self._clock()
                delay = 0.0
            if self._stop.wait(delay):
                break


def run_headless(
    plan: PilotPlan,
    *,
    phase: PilotPhase = PilotPhase.PARKED,
    dt: float = 1.0,
    max_s: float = 2400.0,
    wind: Wind | None = None,
    auto_clear: bool = True,
) -> Pilot:
    """Прогон без сокета и без X-Plane, пока борт не встанет на стоянку прилёта."""
    performance = load_performance().get(plan.icao_type)
    pilot = Pilot(plan, performance, phase=phase, wind=wind, auto_clear=auto_clear)
    elapsed = 0.0
    while pilot.phase is not PilotPhase.ARRIVED and elapsed < max_s:
        pilot.step(dt)
        elapsed += dt
    return pilot
