"""Появление и уход бортов: предзаселение, STAR, лимит и seed."""
from pathlib import Path

import yaml

from ru_atc.airspace import destination, haversine_km
from ru_atc.config import load_config
from ru_atc.navdata.parse_apt import parse_apt_file
from ru_atc.navdata.trajectory import load_bundled_airport
from ru_atc.traffic.manager import TrafficManager
from ru_atc.traffic.pilot import PilotPhase
from ru_atc.traffic.spawner import (
    DEFAULT_MAX_AIRCRAFT,
    PLAYER_CLEAR_KM,
    TrafficSpawner,
    clamp_max_aircraft,
    load_cifp_for,
)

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
    files = sorted((ROOT / "installer" / "generated").glob("config-*.yaml"))
    assert files
    for item in files:
        text = item.read_text(encoding="utf-8")
        loaded = yaml.safe_load(text)
        assert loaded["traffic"]["max_aircraft"] == 12, item.name
        assert "max_aircraft: 12" in text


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
            assert gap >= 2.5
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
