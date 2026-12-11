"""tools/plugin_smoke.py не должен падать трассировкой, если порт плагина закрыт."""
import errno
import importlib.util
import math
import socket
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("plugin_smoke", ROOT / "tools" / "plugin_smoke.py")
smoke = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(smoke)


def test_udp_port_closed_matches_windows_reset_and_refused():
    reset = ConnectionResetError(10054, "forcibly closed")
    reset.winerror = 10054
    refused = ConnectionRefusedError(111, "connection refused")
    bare = OSError("icmp")
    bare.winerror = 10061
    # Конструктор OSError(111) сам становится ConnectionRefusedError.
    # Голый OSError с тем же errno остаётся, если номер записан после создания.
    linux_refused = OSError.__new__(OSError)
    linux_refused.errno = errno.ECONNREFUSED
    linux_reset = OSError.__new__(OSError)
    linux_reset.errno = errno.ECONNRESET
    assert not isinstance(linux_refused, ConnectionRefusedError)
    assert not isinstance(linux_reset, ConnectionResetError)
    assert smoke.udp_port_closed(reset)
    assert smoke.udp_port_closed(refused)
    assert smoke.udp_port_closed(bare)
    assert smoke.udp_port_closed(linux_refused)
    assert smoke.udp_port_closed(linux_reset)
    assert not smoke.udp_port_closed(TimeoutError())
    assert not smoke.udp_port_closed(OSError(errno.EBADF, "bad fd"))


def test_disable_connreset_uses_wsaioctl_and_ignores_failure(monkeypatch):
    import ctypes

    calls = []

    class Ioctl:
        def __call__(self, handle, code, inbuf, inlen, outbuf, outlen, returned, overlapped, completion):
            calls.append((handle, int(code), int(inlen)))
            return 0

    class WinDLL:
        def __init__(self, name, use_last_error=False):
            assert name == "ws2_32"
            assert use_last_error is True
            self.WSAIoctl = Ioctl()

    monkeypatch.setattr(smoke.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", WinDLL, raising=False)

    class Sock:
        def fileno(self):
            return 7

        def ioctl(self, _code, _value):
            raise AssertionError("socket.ioctl не принимает SIO_UDP_CONNRESET")

    smoke.disable_udp_connreset(Sock())
    assert calls == [(7, smoke.SIO_UDP_CONNRESET, ctypes.sizeof(ctypes.wintypes.DWORD))]

    class Broken:
        def __call__(self, *_args):
            raise ValueError("invalid ioctl command")

    class BrokenDLL:
        def __init__(self, _name, use_last_error=False):
            self.WSAIoctl = Broken()

    monkeypatch.setattr(ctypes, "WinDLL", BrokenDLL, raising=False)
    smoke.disable_udp_connreset(Sock())
    smoke.disable_udp_connreset(object())


def test_disable_connreset_is_noop_off_windows(monkeypatch):
    import ctypes

    monkeypatch.setattr(smoke.sys, "platform", "linux")

    def no_windll(*_args, **_kwargs):
        raise AssertionError("WSAIoctl на Linux не нужен")

    monkeypatch.setattr(ctypes, "WinDLL", no_windll, raising=False)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        smoke.disable_udp_connreset(sock)
    finally:
        sock.close()


def test_recv_swallows_connreset(monkeypatch):
    now = {"t": 1000.0}

    def monotonic():
        return now["t"]

    def sleep(seconds):
        assert seconds > 0
        now["t"] += seconds

    monkeypatch.setattr(smoke.time, "monotonic", monotonic)
    monkeypatch.setattr(smoke.time, "sleep", sleep)
    holder = smoke.Smoke.__new__(smoke.Smoke)

    class Sock:
        def recvfrom(self, _size):
            err = ConnectionResetError(10054, "forcibly closed")
            err.winerror = 10054
            raise err

    holder.sock = Sock()
    monkeypatch.setattr(smoke.select, "select", lambda *_args, **_kwargs: ([holder.sock], [], []))
    assert holder.recv(0.2) is None
    assert now["t"] >= 1000.2


def test_recv_swallows_linux_refused(monkeypatch):
    holder = smoke.Smoke.__new__(smoke.Smoke)

    class Sock:
        def recvfrom(self, _size):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "connection refused")

    holder.sock = Sock()
    monkeypatch.setattr(smoke.select, "select", lambda *_args, **_kwargs: ([holder.sock], [], []))
    monkeypatch.setattr(smoke.time, "sleep", lambda _seconds: None)
    assert holder.recv(0.0) is None


def test_send_reraises_unrelated_oserror():
    holder = smoke.Smoke.__new__(smoke.Smoke)
    holder.session = "a1b2c3d4e5f60718"
    holder.seq = 0
    holder.plugin = ("127.0.0.1", 16420)

    class Sock:
        def sendto(self, _payload, _addr):
            raise OSError(errno.EBADF, "bad fd")

    holder.sock = Sock()
    with pytest.raises(OSError):
        holder.send("hello", app="ru-atc")


def test_connected_udp_icmp_is_port_closed():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(1.0)
        sock.connect(("127.0.0.1", 1))
        sock.send(b"x")
        try:
            sock.recv(64)
        except OSError as exc:
            assert smoke.udp_port_closed(exc)
        else:
            raise AssertionError("закрытый UDP-порт не сообщил об ошибке")
    finally:
        sock.close()


def test_send_swallows_connreset_and_refused():
    holder = smoke.Smoke.__new__(smoke.Smoke)
    holder.session = "a1b2c3d4e5f60718"
    holder.seq = 0
    holder.plugin = ("127.0.0.1", 16420)

    class Sock:
        def sendto(self, _payload, _addr):
            err = ConnectionResetError(10054, "forcibly closed")
            err.winerror = 10054
            raise err

    holder.sock = Sock()
    assert holder.send("hello", app="ru-atc") == 1

    class Refused:
        def sendto(self, _payload, _addr):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "connection refused")

    holder.sock = Refused()
    assert holder.send("hello", app="ru-atc") == 2


def test_silent_plugin_exits_2_without_traceback(capsys):
    code = smoke.main(
        ["--listen-port", "0", "--plugin-port", "9", "--hello-timeout", "0.35", "--seconds", "0"]
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert err.strip() == smoke.plugin_silent_message("127.0.0.1", 9)
    assert "Plugin Admin" in err
    assert "Log.txt" in err


def test_readme_folder_name_is_not_required():
    text = (ROOT / "plugin" / "README.md").read_text(encoding="utf-8")
    assert "грузит только такую раскладку" not in text
    assert "win_x64/<имя>.xpl" in text
    assert "не обязано быть `ru-atc-traffic`" in text


def _haversine_m(lat1, lon1, lat2, lon2):
    radius = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def _bearing(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360


# Концы ВПП и ширина — apt.dat рекомендованного пакета шлюза X-Plane 89298.
# Кромка твёрдого покрытия по истинному курсу 263 от стоянки 1 — 211 м
# по тому же файлу. 20 м оставлены на спрямлённые кривые Безье.
_RUNWAYS = (
    ("06C/24C", 55.96980833, 37.38690556, 55.97802222, 37.44188611, 60.0),
    ("06R/24L", 55.96715000, 37.38654167, 55.97570278, 37.44380278, 60.0),
    ("06L/24R", 55.98096944, 37.32893611, 55.98839167, 37.37846389, 60.0),
)
_PAVED_EDGE_M = 211.0
_PAVED_MARGIN_M = 20.0
_OLD_MIDFIELD = (55.972642, 37.414589)


def _to_xy(lat, lon, lat0, lon0):
    return (
        (lon - lon0) * 111_320.0 * math.cos(math.radians(lat0)),
        (lat - lat0) * 111_320.0,
    )


def _cross_track_m(lat, lon, lat1, lon1, lat2, lon2):
    lat0 = (lat1 + lat2) / 2
    lon0 = (lon1 + lon2) / 2
    px, py = _to_xy(lat, lon, lat0, lon0)
    ax, ay = _to_xy(lat1, lon1, lat0, lon0)
    bx, by = _to_xy(lat2, lon2, lat0, lon0)
    vx, vy = bx - ax, by - ay
    length2 = vx * vx + vy * vy
    if length2 == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / length2))
    return math.hypot(px - (ax + t * vx), py - (ay + t * vy))


def test_spawn_is_terminal_d_stand_on_the_apron():
    # 250 м курсом 263 от стоянки выходят за кромку перрона (211 м).
    pose = smoke.position(0)
    assert pose["lat"] == smoke.UUEE_LAT
    assert pose["lon"] == smoke.UUEE_LON
    assert abs(pose["lat"] - smoke.STAND_D1_LAT) < 1e-12
    assert abs(pose["lon"] - smoke.STAND_D1_LON) < 1e-12
    assert smoke.APRON_OFFSET_M == 0
    assert pose["alt_ft"] == 628
    assert pose["alt_ft"] == smoke.UUEE_ALT
    assert pose["heading"] == smoke.UUEE_HDG
    assert pose["on_ground"] is True
    assert pose["gs_kt"] == smoke.TAXI_KT
    taxi_m = smoke.TAXI_KT * smoke._MPS_PER_KT * smoke.TAXI_S
    assert smoke.APRON_OFFSET_M + taxi_m < _PAVED_EDGE_M - _PAVED_MARGIN_M
    overshoot = smoke._advance(smoke.STAND_D1_LAT, smoke.STAND_D1_LON, smoke.UUEE_HDG, 250)
    assert _haversine_m(smoke.STAND_D1_LAT, smoke.STAND_D1_LON, *overshoot) > _PAVED_EDGE_M


def test_taxi_stays_off_the_runways():
    for elapsed in (0, 5, 10, smoke.TAXI_S):
        pose = smoke.position(elapsed)
        assert pose["on_ground"] is True
        assert pose["alt_ft"] == smoke.UUEE_ALT
        moved = _haversine_m(smoke.STAND_D1_LAT, smoke.STAND_D1_LON, pose["lat"], pose["lon"])
        assert moved < _PAVED_EDGE_M - _PAVED_MARGIN_M
        if elapsed > 0:
            track = _bearing(smoke.STAND_D1_LAT, smoke.STAND_D1_LON, pose["lat"], pose["lon"])
            assert abs((track - smoke.UUEE_HDG + 180) % 360 - 180) < 2
        for name, lat1, lon1, lat2, lon2, width in _RUNWAYS:
            clearance = _cross_track_m(pose["lat"], pose["lon"], lat1, lon1, lat2, lon2)
            assert clearance > width / 2 + 100, name


def test_old_start_sat_between_06c_and_06r():
    distances = {}
    for name, lat1, lon1, lat2, lon2, width in _RUNWAYS:
        distances[name] = _cross_track_m(*_OLD_MIDFIELD, lat1, lon1, lat2, lon2) - width / 2
    assert abs(distances["06C/24C"] - distances["06R/24L"]) < 5
    assert 100 < distances["06C/24C"] < 130
    assert distances["06L/24R"] > 2000


def test_taxi_follows_heading_at_ground_speed():
    start = smoke.position(0)
    later = smoke.position(10)
    assert later["on_ground"] is True
    assert later["alt_ft"] == start["alt_ft"]
    assert later["heading"] == smoke.UUEE_HDG
    moved = _haversine_m(start["lat"], start["lon"], later["lat"], later["lon"])
    expect = smoke.TAXI_KT * (1852.0 / 3600.0) * 10
    assert abs(moved - expect) / expect < 0.02
    track = _bearing(start["lat"], start["lon"], later["lat"], later["lon"])
    assert abs((track - smoke.UUEE_HDG + 180) % 360 - 180) < 2


def test_climb_uses_fpm_and_keeps_horizontal_speed():
    liftoff = smoke.position(smoke.TAXI_S)
    later = smoke.position(smoke.TAXI_S + 5)
    assert liftoff["on_ground"] is True
    assert liftoff["alt_ft"] == smoke.UUEE_ALT
    assert later["on_ground"] is False
    assert later["vs_fpm"] == smoke.CLIMB_FPM
    gained = later["alt_ft"] - liftoff["alt_ft"]
    assert abs(gained - smoke.CLIMB_FPM * 5 / 60.0) < 1
    moved = _haversine_m(liftoff["lat"], liftoff["lon"], later["lat"], later["lon"])
    expect = smoke.AIR_KT * (1852.0 / 3600.0) * 5
    assert abs(moved - expect) / expect < 0.03
    climb = math.degrees(math.atan2(gained * 0.3048, moved))
    assert climb < 20


def test_smoke_can_spawn_both_types_or_one():
    both = smoke.planes_for("both")
    assert [item["icao_type"] for item in both] == ["B738", "A320"]
    assert both[0]["side_m"] == -smoke.SIDE_M
    assert both[1]["side_m"] == smoke.SIDE_M
    only = smoke.planes_for("a320")
    assert len(only) == 1 and only[0]["icao_type"] == "A320" and only[0]["side_m"] == 0
    home = smoke.position(0)
    shifted = smoke.position_for(0, smoke.SIDE_M)
    apart = _haversine_m(home["lat"], home["lon"], shifted["lat"], shifted["lon"])
    assert abs(apart - smoke.SIDE_M) < 1
    assert "csl=none" in smoke.format_csl({"csl": "none"})
    assert "BB_Boeing" in smoke.format_csl({"csl": "ok", "csl_packages": 1, "csl_names": ["BB_Boeing"]})


def _pair_distance(elapsed: float) -> tuple[float, dict, dict]:
    planes = smoke.planes_for("both")
    left = smoke.position_for(elapsed, planes[0]["side_m"])
    right = smoke.position_for(elapsed, planes[1]["side_m"])
    return _haversine_m(left["lat"], left["lon"], right["lat"], right["lon"]), left, right


def test_two_aircraft_stay_60m_apart_on_the_ground():
    # Центры в 60 м (по 30 м в стороны от стоянки). Размах B738/A320 около 36 м.
    apart, left, right = _pair_distance(0)
    assert left["on_ground"] is True and right["on_ground"] is True
    assert left["alt_ft"] == smoke.UUEE_ALT and right["alt_ft"] == smoke.UUEE_ALT
    assert left["heading"] == smoke.UUEE_HDG and right["heading"] == smoke.UUEE_HDG
    assert abs(apart - 60.0) < 1.0
    assert apart > 40.0
    track = _bearing(left["lat"], left["lon"], right["lat"], right["lon"])
    side = (smoke.UUEE_HDG + 90.0) % 360.0
    assert abs((track - side + 180) % 360 - 180) < 2
    later, left_later, right_later = _pair_distance(10)
    assert left_later["on_ground"] is True and right_later["on_ground"] is True
    assert abs(later - 60.0) < 1.0
    for pose in (left, right, left_later, right_later):
        for name, lat1, lon1, lat2, lon2, width in _RUNWAYS:
            clearance = _cross_track_m(pose["lat"], pose["lon"], lat1, lon1, lat2, lon2)
            assert clearance > width / 2 + 70, name


def test_unknown_type_exits_before_the_socket():
    code = smoke.main(["--type", "B737", "--listen-port", "0", "--seconds", "0"])
    assert code == 1
    code = smoke.main(
        ["--type", " B738 ", "--listen-port", "0", "--plugin-port", "9", "--hello-timeout", "0", "--seconds", "0"]
    )
    assert code == 2
