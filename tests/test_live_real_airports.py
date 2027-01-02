"""Живая сессия на вырезках Gateway и, если заданы пути, на данных X-Plane.

Вырезки apt.dat в tests/fixtures/gateway — GPL-2, как уже лежащая UUEE.
Полный apt.dat и CIFP симулятора в репозиторий не кладём. Их прогон
включается переменными XPLANE_APT_DAT и XPLANE_CIFP_DIR.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from ru_atc.navdata.parse_apt import TaxiNetwork, parse_apt_file
from ru_atc.traffic.pilot import PilotEvent, PilotPhase
from ru_atc.traffic.spawner import TAXI_RADIUS_M, distance_to_taxi_graph_m
from tests.test_live_traffic import GATEWAY, _airport, _app, _start, _step

CASES = (
    ("UUEE", 3),
    ("UUEE", 7),
    ("UUEE", 11),
    ("UUDD", 7),
    ("UUWW", 7),
    ("ULLI", 7),
)


def _run_session(monkeypatch, apt, icao: str, seed: int, seconds: int = 2400):
    clock = {"t": 1000.0}
    app = _app(monkeypatch, apt, clock)
    app.cfg["traffic"]["seed"] = seed
    app.cfg["flight_plan"]["departure"] = icao
    ground = app.airspace.airports[icao].unit("ground")
    state = _start(app, apt, clock, com_mhz=ground.freq)
    network = TaxiNetwork.from_airport(apt)
    landed = set()
    took_off = set()
    seen = {}
    removed_taxi = []
    ga = {}
    for step in range(seconds):
        _step(app, state, clock)
        live_ids = {pilot.plan.ident for pilot in app.live.pilots()}
        for ident, info in list(seen.items()):
            if ident not in live_ids and info[1] in ("taxi_in", "taxi_out", "pushback"):
                if info[0] not in removed_taxi:
                    removed_taxi.append(info[0])
                seen.pop(ident, None)
        for pilot in app.live.pilots():
            seen[pilot.plan.ident] = (pilot.plan.callsign, pilot.phase.value)
            if pilot.phase in (PilotPhase.TAXI_IN, PilotPhase.TAXI_OUT):
                off = distance_to_taxi_graph_m(network, pilot.state.lat, pilot.state.lon)
                assert off <= 1500.0, (
                    f"{pilot.plan.callsign} ушёл на {off:.0f} м от рулёжной сети"
                )
            inbound = (
                str(pilot.plan.arrival_airport or "").upper() == icao
                and str(pilot.plan.departure_airport or "").upper() != icao
            )
            outbound = (
                str(pilot.plan.departure_airport or "").upper() == icao
                and str(pilot.plan.arrival_airport or "").upper() != icao
            )
            if inbound and pilot.phase in (PilotPhase.LANDING, PilotPhase.TAXI_IN, PilotPhase.ARRIVED):
                landed.add(pilot.plan.ident)
            if outbound and (
                PilotPhase.TAKEOFF in pilot.phases
                or pilot.phase in (PilotPhase.TAKEOFF, PilotPhase.CLIMB, PilotPhase.CRUISE)
            ):
                took_off.add(pilot.plan.ident)
            count = pilot.events.count(PilotEvent.GO_AROUND)
            if count:
                ga[pilot.plan.callsign] = count
    app._stop_live_traffic()
    return took_off, landed, removed_taxi, ga


@pytest.mark.parametrize("icao,seed", CASES)
def test_gateway_live_session_takeoff_and_landing(monkeypatch, icao, seed):
    apt = _airport(icao)
    took_off, landed, removed, ga = _run_session(monkeypatch, apt, icao, seed)
    assert took_off, f"{icao} seed {seed}: ни один вылет не взлетел"
    assert landed, f"{icao} seed {seed}: ни один прилёт не сел"
    assert not removed, f"{icao} seed {seed}: сняты на рулении {removed}"
    too_many = {callsign: count for callsign, count in ga.items() if count > 2}
    assert not too_many, f"{icao} seed {seed}: больше двух уходов {too_many}"


def test_taxi_graph_distance_catches_runaway_and_keeps_far_taxiway():
    apt = _airport("UUEE")
    network = TaxiNetwork.from_airport(apt)
    node = next(iter(network.nodes.values()))
    assert distance_to_taxi_graph_m(network, node.lat, node.lon) < 5.0
    assert distance_to_taxi_graph_m(network, node.lat + 0.4, node.lon) > 1000.0


def _external_airport(icao: str):
    apt_path = os.environ.get("XPLANE_APT_DAT", "").strip()
    cifp_dir = os.environ.get("XPLANE_CIFP_DIR", "").strip()
    if not apt_path or not cifp_dir:
        pytest.skip("нет XPLANE_APT_DAT и XPLANE_CIFP_DIR")
    airports = [item for item in parse_apt_file(apt_path) if item.icao == icao]
    if not airports:
        pytest.skip(f"{icao} нет в {apt_path}")
    cifp = Path(cifp_dir) / f"{icao}.dat"
    if not cifp.is_file():
        pytest.skip(f"нет CIFP {cifp}")
    return airports[0]


def _load_external_cifp(icao: str):
    from ru_atc.navdata.trajectory import load_airport

    folder = Path(os.environ["XPLANE_CIFP_DIR"])
    path = folder / f"{icao.upper()}.dat"
    fixes = folder / "earth_fix.dat"
    if not fixes.is_file():
        fixes = folder / "fixes.dat"
    nav = folder / "earth_nav.dat"
    return load_airport(
        icao,
        path,
        fix_paths=[fixes] if fixes.is_file() else [],
        nav_paths=[nav] if nav.is_file() else [],
        apt_paths=[Path(os.environ["XPLANE_APT_DAT"])],
    )


@pytest.mark.parametrize("icao,seed", CASES)
def test_xplane_data_live_session(monkeypatch, icao, seed):
    apt = _external_airport(icao)
    monkeypatch.setattr(
        "ru_atc.traffic.spawner.load_cifp_for",
        lambda code, cfg=None: _load_external_cifp(code),
    )
    took_off, landed, removed, ga = _run_session(monkeypatch, apt, icao, seed)
    assert took_off, f"{icao} seed {seed}: ни один вылет не взлетел"
    assert landed, f"{icao} seed {seed}: ни один прилёт не сел"
    assert not removed, f"{icao} seed {seed}: сняты на рулении {removed}"
    too_many = {callsign: count for callsign, count in ga.items() if count > 2}
    assert not too_many, f"{icao} seed {seed}: больше двух уходов {too_many}"
