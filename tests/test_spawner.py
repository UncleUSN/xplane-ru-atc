"""Появление и уход бортов: предзаселение, STAR, лимит и seed."""
from dataclasses import replace
from pathlib import Path

import yaml

from ru_atc.airspace import destination, haversine_km
from ru_atc.config import load_config
from ru_atc.model import SimState
from ru_atc.navdata.parse_apt import equipment_fits, parse_apt_file, width_fits
from ru_atc.navdata.trajectory import load_bundled_airport
from ru_atc.traffic.manager import TrafficManager
from ru_atc.traffic.pilot import PilotPhase
from ru_atc.traffic.schedule import ScheduleGenerator
from ru_atc.traffic.spawner import (
    AI_CLEAR_KM,
    DEFAULT_MAX_AIRCRAFT,
    DESPAWN_PLAYER_KM,
    PLAYER_CLEAR_KM,
    TrafficSpawner,
    clamp_max_aircraft,
    load_cifp_for,
)
from ru_atc.traffic.stands import aircraft_fit

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = ROOT / "tests" / "fixtures" / "gateway"
DAY_0900 = 9 * 3600.0
# Игрок далеко к северо-востоку от Шереметьево, стоянки не занимает.
PLAYER_FAR = (56.20, 37.90)


def _airport(icao: str = "UUEE"):
    path = GATEWAY / f"{icao.lower()}_taxi.dat"
    airports = list(parse_apt_file(path))
    assert airports and airports[0].icao == icao
    return airports[0]


def _session(
    *,
    density=100,
    max_aircraft=12,
    seed=7,
    cifp="bundled",
    airport=None,
    auto_clear=True,
):
    apt = airport if airport is not None else _airport()
    manager = TrafficManager()
    loaded = None
    load_cifp = False
    if cifp == "bundled":
        loaded = load_bundled_airport(apt.icao)
    elif cifp is None:
        loaded = None
    else:
        loaded = cifp
    traffic = {"density_percent": density, "max_aircraft": max_aircraft}
    spawner = TrafficSpawner.for_airport(
        manager, apt, traffic=traffic, seed=seed, cifp=loaded,
        load_cifp=load_cifp, auto_clear=auto_clear,
    )
    manager.attach_spawner(spawner)
    return manager, spawner, apt


def _start(spawner, *, player=PLAYER_FAR, on_ground=True, local_time=DAY_0900):
    lat, lon = player
    return spawner.start_session(
        player_lat=lat, player_lon=lon, player_on_ground=on_ground,
        local_time_sec=local_time,
    )


def _parked(manager):
    return [
        pilot for pilot in manager.pilots()
        if pilot.phase in (PilotPhase.PARKED, PilotPhase.ARRIVED, PilotPhase.PUSHBACK)
    ]


def test_clamp_max_aircraft_and_config_defaults(tmp_path):
    assert clamp_max_aircraft(12) == 12
    assert clamp_max_aircraft(0) == 1
    assert clamp_max_aircraft(80) == 63
    assert clamp_max_aircraft(None) == DEFAULT_MAX_AIRCRAFT
    assert clamp_max_aircraft("nope") == DEFAULT_MAX_AIRCRAFT
    assert clamp_max_aircraft(True) == DEFAULT_MAX_AIRCRAFT
    cfg = load_config("/nonexistent/config.yaml")
    assert cfg["traffic"]["max_aircraft"] == 12
    example = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    assert example["traffic"]["max_aircraft"] == 12
    path = tmp_path / "config.yaml"
    path.write_text("traffic:\n  max_aircraft: 8\n", encoding="utf-8")
    assert load_config(str(path))["traffic"]["max_aircraft"] == 8
    path.write_text("traffic:\n  max_aircraft: 0\n", encoding="utf-8")
    assert load_config(str(path))["traffic"]["max_aircraft"] == 1
    path.write_text("traffic:\n  max_aircraft: 90\n", encoding="utf-8")
    assert load_config(str(path))["traffic"]["max_aircraft"] == 63
    wiki = (ROOT / "docs" / "wiki" / "Настройка.md").read_text(encoding="utf-8")
    assert "max_aircraft" in wiki
    data = (ROOT / "docs" / "wiki" / "Данные.md").read_text(encoding="utf-8")
    assert "max_aircraft" in data
    example_text = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    assert "seed:" in example_text
    files = sorted((ROOT / "installer" / "generated").glob("config-*.yaml"))
    assert files
    for item in files:
        text = item.read_text(encoding="utf-8")
        loaded = yaml.safe_load(text)
        assert loaded["traffic"]["max_aircraft"] == 12, item.name
        assert "max_aircraft: 12" in text
        assert "seed:" in text


def test_density_zero_creates_no_aircraft():
    manager, spawner, _apt = _session(density=0, seed=3)
    started = _start(spawner)
    assert started == ()
    assert manager.pilots() == []
    manager.tick(1.0)
    assert manager.pilots() == []
    manager.close()


def test_prefill_puts_aircraft_on_stands_by_density_and_time():
    low_manager, low, _apt = _session(density=40, seed=11, max_aircraft=12)
    high_manager, high, _apt = _session(density=160, seed=11, max_aircraft=12)
    _start(low)
    _start(high)
    low_parked = _parked(low_manager)
    high_parked = _parked(high_manager)
    assert low_parked, "при старте на стоянках должны быть борта"
    assert high_parked
    assert len(high_manager.pilots()) >= len(low_manager.pilots())
    night_manager, night, _apt = _session(density=100, seed=11, max_aircraft=12)
    _start(night, local_time=3 * 3600.0)
    assert night_manager.pilots(), "даже ночью при плотности 100 стоянки не пустые"
    assert len(night_manager.pilots()) <= len(high_manager.pilots())
    low_manager.close()
    high_manager.close()
    night_manager.close()


def test_prefill_never_uses_player_stand_or_safety_radius():
    apt = _airport()
    stand = apt.stands[0]
    manager, spawner, _apt = _session(density=100, seed=5, airport=apt, max_aircraft=10)
    _start(spawner, player=(stand.lat, stand.lon), on_ground=True)
    for pilot in manager.pilots():
        if not pilot.state.on_ground:
            continue
        dist_m = haversine_km(stand.lat, stand.lon, pilot.state.lat, pilot.state.lon) * 1000.0
        assert dist_m > spawner.stands.player_radius_m
        assert haversine_km(stand.lat, stand.lon, pilot.plan.stand.lat, pilot.plan.stand.lon) > 0.01
    holder = spawner.stands.holder(stand)
    assert holder in (None, "player")
    manager.close()


def test_arrival_spawns_on_star_beyond_visibility():
    manager, spawner, apt = _session(density=100, seed=21, max_aircraft=12)
    _start(spawner)
    arrivals = [
        pilot for pilot in manager.pilots()
        if pilot.phase in (PilotPhase.DESCENT, PilotPhase.APPROACH)
    ]
    if not arrivals:
        # Предзаселение могло не взять прилёт — двигаем время и тикаем.
        spawner.set_local_time(DAY_0900 + 1800.0)
        manager.tick(1.0)
        arrivals = [
            pilot for pilot in manager.pilots()
            if pilot.phase in (PilotPhase.DESCENT, PilotPhase.APPROACH)
        ]
    assert arrivals, "прилёт должен появиться на STAR"
    origin = (apt.lat, apt.lon)
    cifp = load_bundled_airport("UUEE")
    assert cifp is not None
    for pilot in arrivals:
        dist_airport = haversine_km(origin[0], origin[1], pilot.state.lat, pilot.state.lon)
        dist_player = haversine_km(PLAYER_FAR[0], PLAYER_FAR[1], pilot.state.lat, pilot.state.lon)
        assert dist_airport >= 12.0
        assert dist_player >= PLAYER_CLEAR_KM
        assert not pilot.state.on_ground
        if pilot.plan.star_name:
            assert pilot.plan.descent
    manager.close()


def test_arrival_fallback_without_star_still_far_from_player():
    manager, spawner, apt = _session(density=100, seed=8, cifp=None, max_aircraft=10)
    _start(spawner)
    spawner.set_local_time(DAY_0900 + 2400.0)
    for _ in range(3):
        manager.tick(1.0)
    arrivals = [
        pilot for pilot in manager.pilots()
        if pilot.phase in (PilotPhase.DESCENT, PilotPhase.APPROACH)
    ]
    assert arrivals, "без STAR прилёт всё равно появляется на запасной прямой"
    for pilot in arrivals:
        assert pilot.plan.star_name == ""
        dist_airport = haversine_km(apt.lat, apt.lon, pilot.state.lat, pilot.state.lon)
        dist_player = haversine_km(PLAYER_FAR[0], PLAYER_FAR[1], pilot.state.lat, pilot.state.lon)
        assert dist_airport >= 12.0
        assert dist_player >= PLAYER_CLEAR_KM
    manager.close()


def test_no_spawn_next_to_player_in_the_air():
    apt = _airport()
    cifp = load_bundled_airport("UUEE")
    manager, spawner, _apt = _session(density=100, seed=4, cifp=cifp, max_aircraft=8)
    # Игрок в воздухе у поля: прилёт не должен материализоваться рядом.
    player = (apt.lat, apt.lon)
    _start(spawner, player=player, on_ground=False)
    for pilot in manager.pilots():
        dist = haversine_km(player[0], player[1], pilot.state.lat, pilot.state.lon)
        if not pilot.state.on_ground:
            assert dist >= PLAYER_CLEAR_KM
        else:
            # На земле борт может быть на дальней стоянке, но не в точке игрока.
            assert dist > 0.02
    # Два прилёта не появляются друг в друге.
    airborne = [pilot for pilot in manager.pilots() if not pilot.state.on_ground]
    for index, left in enumerate(airborne):
        for right in airborne[index + 1:]:
            gap = haversine_km(left.state.lat, left.state.lon, right.state.lat, right.state.lon)
            assert gap >= AI_CLEAR_KM
    manager.close()


def test_new_departure_avoids_player_and_occupied_stand():
    apt = _airport()
    manager, spawner, _apt = _session(density=100, seed=9, max_aircraft=10)
    stand = apt.stands[3]
    _start(spawner, player=(stand.lat, stand.lon), on_ground=True)
    before = {pilot.plan.ident for pilot in manager.pilots()}
    spawner.set_local_time(DAY_0900 + 3500.0)
    manager.tick(1.0)
    for pilot in manager.pilots():
        if pilot.plan.ident in before:
            continue
        if pilot.state.on_ground:
            dist_m = haversine_km(stand.lat, stand.lon, pilot.state.lat, pilot.state.lon) * 1000.0
            assert dist_m > spawner.stands.player_radius_m
    manager.close()


def test_departed_aircraft_removed_beyond_zone():
    manager, spawner, apt = _session(density=100, seed=2, max_aircraft=6)
    _start(spawner)
    parked = next(pilot for pilot in manager.pilots() if pilot.phase is PilotPhase.PARKED)
    far_lat, far_lon = destination(apt.lat, apt.lon, 90.0, 40.0)
    parked.phase = PilotPhase.CLIMB
    parked.state.lat = far_lat
    parked.state.lon = far_lon
    parked.state.on_ground = False
    parked.state.alt_ft = 8000.0
    ident = parked.plan.ident
    manager.tick(1.0)
    assert ident not in {pilot.plan.ident for pilot in manager.pilots()}
    manager.close()


def test_arrived_releases_stand_when_player_is_away():
    manager, spawner, apt = _session(density=100, seed=6, max_aircraft=8)
    _start(spawner)
    arrived = next(
        (pilot for pilot in manager.pilots() if pilot.phase is PilotPhase.ARRIVED),
        None,
    )
    if arrived is None:
        arrived = next(pilot for pilot in manager.pilots() if pilot.state.on_ground)
        arrived.phase = PilotPhase.ARRIVED
        arrived.state.lat = arrived.plan.arrival_stand.lat
        arrived.state.lon = arrived.plan.arrival_stand.lon
        arrived.state.on_ground = True
    ident = arrived.plan.ident
    stand = spawner.stands.find(
        arrived.plan.arrival_stand.name,
        arrived.plan.arrival_stand.lat,
        arrived.plan.arrival_stand.lon,
    )
    spawner.stand_dwell_s = 2.0
    track = spawner._tracks[ident]
    track.parked_s = 5.0
    manager.tick(1.0)
    assert ident not in {pilot.plan.ident for pilot in manager.pilots()}
    if stand is not None:
        assert spawner.stands.holder(stand) in (None, "player")
    manager.close()


def test_arrived_stays_while_player_is_nearby():
    manager, spawner, _apt = _session(density=100, seed=6, max_aircraft=8)
    _start(spawner)
    arrived = next(pilot for pilot in manager.pilots() if pilot.state.on_ground)
    arrived.phase = PilotPhase.ARRIVED
    ident = arrived.plan.ident
    spawner.set_player(arrived.state.lat, arrived.state.lon, on_ground=True)
    spawner.stand_dwell_s = 1.0
    spawner._tracks[ident].parked_s = 10.0
    manager.tick(1.0)
    assert ident in {pilot.plan.ident for pilot in manager.pilots()}
    manager.close()


def test_max_aircraft_limit_and_nearest_priority():
    manager, spawner, apt = _session(density=200, seed=13, max_aircraft=3)
    _start(spawner)
    assert len(manager.pilots()) <= 3
    # Дальний вылет за зоной можно снять, ближний к игроку — нет.
    pilots = list(manager.pilots())
    assert pilots
    near = pilots[0]
    spawner.set_player(near.state.lat, near.state.lon, on_ground=near.state.on_ground)
    if len(pilots) >= 2:
        far = pilots[1]
        far_lat, far_lon = destination(apt.lat, apt.lon, 45.0, 50.0)
        far.state.lat = far_lat
        far.state.lon = far_lon
        far.state.on_ground = False
        far.phase = PilotPhase.CRUISE
    # Добавим ещё рейсы через время: лимит не должен вырасти.
    spawner.set_local_time(DAY_0900 + 4000.0)
    for _ in range(4):
        manager.tick(1.0)
        assert len(manager.pilots()) <= 3
    near_id = near.plan.ident
    # Ближний к игроку остаётся, если он ещё в списке или был защищён дистанцией.
    live = {pilot.plan.ident: pilot for pilot in manager.pilots()}
    if near_id in live:
        dist = haversine_km(near.state.lat, near.state.lon, live[near_id].state.lat, live[near_id].state.lon)
        assert dist < 1.0 or live[near_id].phase in (
            PilotPhase.PARKED, PilotPhase.ARRIVED, PilotPhase.TAXI_OUT, PilotPhase.PUSHBACK,
        )
    manager.close()


def test_never_removes_aircraft_on_runway_or_final():
    manager, spawner, apt = _session(density=100, seed=1, max_aircraft=2)
    _start(spawner)
    runway = apt.runways[0]
    victim = manager.pilots()[0]
    victim.phase = PilotPhase.LANDING
    victim.state.lat = runway.lat
    victim.state.lon = runway.lon
    victim.state.on_ground = True
    ident = victim.plan.ident
    # Даже при упоре лимита борт на ВПП остаётся.
    spawner.max_aircraft = 1
    spawner._enforce_limit()
    assert ident in {pilot.plan.ident for pilot in manager.pilots()}
    victim.phase = PilotPhase.APPROACH
    victim.state.on_ground = False
    victim.state.alt_ft = 1800.0
    final_lat, final_lon = destination(runway.lat, runway.lon, (runway.heading_true + 180.0) % 360.0, 6.0)
    victim.state.lat = final_lat
    victim.state.lon = final_lon
    spawner._enforce_limit()
    assert ident in {pilot.plan.ident for pilot in manager.pilots()}
    manager.close()


def test_seed_is_deterministic():
    first_m, first, _apt = _session(density=100, seed=42, max_aircraft=8)
    second_m, second, _apt = _session(density=100, seed=42, max_aircraft=8)
    other_m, other, _apt = _session(density=100, seed=43, max_aircraft=8)
    _start(first)
    _start(second)
    _start(other)
    assert first.snapshot_idents() == second.snapshot_idents()
    assert first.snapshot_idents()
    assert first.snapshot_idents() != other.snapshot_idents()
    poses = [
        (pilot.plan.ident, round(pilot.state.lat, 5), round(pilot.state.lon, 5), pilot.phase)
        for pilot in first_m.pilots()
    ]
    again = [
        (pilot.plan.ident, round(pilot.state.lat, 5), round(pilot.state.lon, 5), pilot.phase)
        for pilot in second_m.pilots()
    ]
    assert sorted(poses) == sorted(again)
    first_m.close()
    second_m.close()
    other_m.close()


def test_manager_tick_runs_spawner_lifecycle():
    manager, spawner, _apt = _session(density=100, seed=15, max_aircraft=6)
    _start(spawner)
    before = len(manager.pilots())
    assert before >= 1
    manager.tick(0.5)
    assert manager.spawner is spawner
    assert len(manager.pilots()) <= 6
    manager.close()


def test_load_cifp_for_uuee_uses_bundled_star():
    loaded = load_cifp_for("UUEE")
    assert loaded is not None
    legs, _fixes, runways = loaded
    assert any(leg.kind == "star" for leg in legs)
    assert ("UUEE", "24C") in runways or ("UUEE", "06L") in runways


def _kind(spawner, pilot):
    track = spawner._tracks.get(pilot.plan.ident)
    return None if track is None else track.kind


def _arrivals(manager, spawner):
    return [
        pilot for pilot in manager.pilots()
        if _kind(spawner, pilot) == "arrival"
        or pilot.phase in (PilotPhase.DESCENT, PilotPhase.APPROACH)
    ]


def test_peak_density_keeps_arrivals_and_static_stands():
    manager, spawner, _apt = _session(density=200, seed=11, max_aircraft=12)
    _start(spawner, local_time=8 * 3600.0)
    kinds = {_kind(spawner, pilot) for pilot in manager.pilots()}
    phases = {pilot.phase for pilot in manager.pilots()}
    assert "arrival" in kinds, "в пик при 200% на STAR должны остаться прилёты"
    assert "departure" in kinds
    assert PilotPhase.ARRIVED in phases or "static" in kinds
    assert len(manager.pilots()) <= 12
    manager.close()

    mid, mid_spawner, _apt = _session(density=100, seed=11, max_aircraft=12)
    _start(mid_spawner, local_time=8 * 3600.0)
    assert any(_kind(mid_spawner, pilot) == "static" for pilot in mid.pilots()), (
        "при 100% на стоянках должны быть борта после прилёта"
    )
    mid.close()


def test_arrival_lands_and_releases_stand_unless_player_near():
    manager, spawner, _apt = _session(density=100, seed=21, max_aircraft=6)
    _start(spawner)
    arrivals = _arrivals(manager, spawner)
    if not arrivals:
        spawner.set_local_time(DAY_0900 + 1800.0)
        for _ in range(5):
            manager.tick(1.0)
        arrivals = _arrivals(manager, spawner)
    assert arrivals, "для полного цикла нужен прилёт"
    ident = arrivals[0].plan.ident
    arrived = None
    for _ in range(2500):
        manager.tick(1.0)
        current = next((pilot for pilot in manager.pilots() if pilot.plan.ident == ident), None)
        if current is None:
            break
        if current.phase is PilotPhase.ARRIVED:
            arrived = current
            break
        if current.phase in (PilotPhase.LANDING, PilotPhase.TAXI_IN, PilotPhase.ARRIVED):
            assert current.state.on_ground or current.phase is PilotPhase.LANDING
    assert arrived is not None, "прилёт должен сесть и встать на стоянку"
    assert arrived.state.on_ground
    stand = spawner.stands.find(
        arrived.plan.arrival_stand.name,
        arrived.plan.arrival_stand.lat,
        arrived.plan.arrival_stand.lon,
    )
    spawner.stand_dwell_s = 2.0
    spawner._tracks[ident].parked_s = 5.0
    manager.tick(1.0)
    assert ident not in {pilot.plan.ident for pilot in manager.pilots()}
    if stand is not None:
        assert spawner.stands.holder(stand) in (None, "player")
    manager.close()

    near_m, near, _apt = _session(density=100, seed=21, max_aircraft=6)
    _start(near)
    arrivals = _arrivals(near_m, near)
    ident = arrivals[0].plan.ident
    arrived = None
    for _ in range(2500):
        near_m.tick(1.0)
        current = next((pilot for pilot in near_m.pilots() if pilot.plan.ident == ident), None)
        if current is not None and current.phase is PilotPhase.ARRIVED:
            arrived = current
            break
    assert arrived is not None
    near.set_player(arrived.state.lat, arrived.state.lon, on_ground=True)
    near.stand_dwell_s = 1.0
    near._tracks[ident].parked_s = 10.0
    near_m.tick(1.0)
    live = {pilot.plan.ident: pilot for pilot in near_m.pilots()}
    assert ident in live, "рядом с игроком прилетевший борт стоянку не освобождает"
    stand = near.stands.find(
        arrived.plan.arrival_stand.name,
        arrived.plan.arrival_stand.lat,
        arrived.plan.arrival_stand.lon,
    )
    if stand is not None:
        holder = near.stands.holder(stand)
        assert holder in (ident, "player")
        others = [
            pilot.plan.ident for pilot in near_m.pilots()
            if pilot.plan.ident != ident
            and haversine_km(
                stand.lat, stand.lon, pilot.state.lat, pilot.state.lon,
            ) < 0.02
        ]
        assert others == []
    near_m.close()


def test_climb_within_12km_and_arrivals_survive_departure_pressure():
    manager, spawner, apt = _session(density=100, seed=21, max_aircraft=8)
    _start(spawner, player=(apt.lat, apt.lon), on_ground=True)
    climb = next(pilot for pilot in manager.pilots() if pilot.state.on_ground)
    climb_lat, climb_lon = destination(apt.lat, apt.lon, 80.0, 8.05)
    climb.phase = PilotPhase.CLIMB
    climb.state.lat = climb_lat
    climb.state.lon = climb_lon
    climb.state.on_ground = False
    climb.state.alt_ft = 4000.0
    climb_id = climb.plan.ident
    arrivals = _arrivals(manager, spawner)
    if not arrivals:
        spawner.set_local_time(DAY_0900 + 1200.0)
        manager.tick(1.0)
        arrivals = _arrivals(manager, spawner)
    arrival_ids = {pilot.plan.ident for pilot in arrivals}
    assert arrival_ids, "нужны прилёты, чтобы проверить баланс"
    # Добиваем лимит и давим новыми вылетами.
    spawner.max_aircraft = max(len(manager.pilots()), 4)
    spawner.set_local_time(DAY_0900 + 4000.0)
    for _ in range(8):
        manager.tick(1.0)
        live = {pilot.plan.ident: pilot for pilot in manager.pilots()}
        assert climb_id in live, "CLIMB в 8 км от игрока нельзя снимать"
        dist = haversine_km(apt.lat, apt.lon, live[climb_id].state.lat, live[climb_id].state.lon)
        assert dist < DESPAWN_PLAYER_KM
        for ident in arrival_ids:
            if ident in live:
                assert live[ident].phase in (
                    PilotPhase.DESCENT, PilotPhase.APPROACH, PilotPhase.LANDING,
                    PilotPhase.TAXI_IN, PilotPhase.ARRIVED,
                )
        assert arrival_ids & set(live), "новые вылеты не должны съесть все прилёты"
        assert len(manager.pilots()) <= spawner.max_aircraft
    manager.close()


def test_live_session_waits_for_player_state(monkeypatch):
    from ru_atc.app import App

    apt = _airport()
    cfg = load_config("/nonexistent/config.yaml")
    cfg["traffic"]["enabled"] = True
    cfg["flight_plan"]["departure"] = "UUEE"
    app = App(cfg, demo=True, no_voice=True)

    class _Link:
        def spawn(self, fields):
            return None

        def update(self, fields):
            return None

        def remove(self, ident):
            return None

        def poll(self):
            return None

    class _Nav:
        def taxi_network(self, icao):
            return None

    app.plugin_link = _Link()
    app.ctl.nav = _Nav()
    monkeypatch.setattr(
        "ru_atc.traffic.spawner.airport_from_nav",
        lambda nav, icao: apt,
    )
    app._maybe_start_live_traffic()
    assert app.live is None
    cold = SimState()
    cold.connected = False
    cold.lat, cold.lon = PLAYER_FAR
    app._maybe_start_live_traffic(cold)
    assert app.live is None
    ready = SimState()
    ready.connected = True
    ready.lat, ready.lon = PLAYER_FAR
    ready.on_ground = True
    ready.local_time_sec = DAY_0900
    app._maybe_start_live_traffic(ready)
    assert app.live is not None
    spawner = app.live.spawner
    assert spawner._player_lat == PLAYER_FAR[0]
    assert spawner._player_lon == PLAYER_FAR[1]
    assert abs(spawner._local_time_sec - DAY_0900) < 1.0
    for pilot in app.live.pilots():
        if pilot.state.on_ground:
            dist_m = haversine_km(PLAYER_FAR[0], PLAYER_FAR[1], pilot.state.lat, pilot.state.lon) * 1000.0
            assert dist_m > 1.0
    assert app.live_atc is not None and app.live_atc.ready
    assert app.live.spawner.auto_clear is False
    app._stop_live_traffic()
    assert app.live is None and app.live_atc is None


def test_far_departure_stand_matches_size_and_type():
    apt = _airport()
    manager, spawner, _apt = _session(density=100, seed=5, airport=apt, max_aircraft=10)
    first = spawner.stands.pick(airline="AFL", icao_type="A333")
    assert first is not None
    _start(spawner, player=(first.lat, first.lon), on_ground=True)
    sample = next(
        flight for flight in ScheduleGenerator("UUEE", seed=1).generate_hour(9)
        if flight.kind == "departure"
    )
    wide = replace(sample, icao_type="A333", ident="widefar", callsign="AFL9001", airline="AFL")
    stand = spawner._pick_departure_stand(wide, prefer_far=True)
    assert stand is not None
    width, equipment = aircraft_fit("A333")
    assert width_fits(stand.width, width)
    assert equipment_fits(stand.equipment, equipment)
    operations = (stand.operations or "").strip().lower()
    assert operations not in {"cargo", "general_aviation", "military"}
    assert (stand.ramp_type or "").strip().lower() in {"gate", "tie-down", "tie_down", "misc"}
    manager.close()


def test_arrival_does_not_spawn_on_player_at_star_entry():
    apt = _airport()
    cifp = load_bundled_airport("UUEE")
    manager, spawner, _apt = _session(density=100, seed=21, cifp=cifp, max_aircraft=8)
    runway = None
    _start(spawner)
    runway = spawner._pick_runway(arrival=True)
    descent, *_rest = spawner._cifp_arrival(runway, 250.0)
    manager.close()
    assert descent, "у UUEE должна быть входная точка STAR"
    entry = descent[0]
    manager, spawner, _apt = _session(density=100, seed=21, cifp=cifp, max_aircraft=8)
    _start(spawner, player=(entry.lat, entry.lon), on_ground=False)
    airborne = [pilot for pilot in manager.pilots() if not pilot.state.on_ground]
    assert airborne, "прилёт должен выбрать другую точку, а не пропасть совсем"
    for pilot in airborne:
        dist = haversine_km(entry.lat, entry.lon, pilot.state.lat, pilot.state.lon)
        assert dist >= PLAYER_CLEAR_KM
        assert haversine_km(entry.lat, entry.lon, pilot.state.lat, pilot.state.lon) > 0.2
    for index, left in enumerate(airborne):
        for right in airborne[index + 1:]:
            gap = haversine_km(left.state.lat, left.state.lon, right.state.lat, right.state.lon)
            assert gap >= AI_CLEAR_KM
    manager.close()


def test_pending_and_seen_are_pruned_in_long_session():
    manager, spawner, _apt = _session(density=100, seed=4, max_aircraft=6)
    _start(spawner)
    sample = next(iter(spawner._pending), None)
    if sample is None:
        sample = ScheduleGenerator("UUEE", seed=4).generate_hour(9)[0]
    stale = replace(sample, ident="stale1", callsign="AFL0001", scheduled_sec=DAY_0900 - 4.0 * 3600.0)
    spawner._pending.append(stale)
    spawner._seen.add(spawner._flight_key(stale))
    before_pending = len(spawner._pending)
    before_seen = len(spawner._seen)
    spawner._prune_schedule()
    assert stale not in spawner._pending
    assert spawner._flight_key(stale) not in spawner._seen
    assert len(spawner._pending) < before_pending
    assert len(spawner._seen) < before_seen
    manager.close()


def test_example_config_documents_optional_seed():
    text = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    assert "seed:" in text
    example = yaml.safe_load(text)
    assert example["traffic"]["max_aircraft"] == 12
    wiki = (ROOT / "docs" / "wiki" / "Настройка.md").read_text(encoding="utf-8")
    assert "seed" in wiki
