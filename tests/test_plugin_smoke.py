"""tools/plugin_smoke.py не должен падать трассировкой, если порт плагина закрыт."""
import importlib.util
from pathlib import Path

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
    assert smoke.udp_port_closed(reset)
    assert smoke.udp_port_closed(refused)
    assert smoke.udp_port_closed(bare)
    assert not smoke.udp_port_closed(TimeoutError())


def test_disable_connreset_calls_ioctl_and_ignores_failure():
    calls = []

    class Sock:
        def ioctl(self, code, value):
            calls.append((code, value))

    smoke.disable_udp_connreset(Sock())
    assert calls == [(smoke.SIO_UDP_CONNRESET, False)]

    class Broken:
        def ioctl(self, _code, _value):
            raise OSError("нет такого ioctl")

    smoke.disable_udp_connreset(Broken())
    smoke.disable_udp_connreset(object())


def test_recv_swallows_connreset(monkeypatch):
    holder = smoke.Smoke.__new__(smoke.Smoke)

    class Sock:
        def recvfrom(self, _size):
            err = ConnectionResetError(10054, "forcibly closed")
            err.winerror = 10054
            raise err

    holder.sock = Sock()
    monkeypatch.setattr(smoke.select, "select", lambda *_args, **_kwargs: ([holder.sock], [], []))
    assert holder.recv(0.1) is None


def test_send_swallows_connreset():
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
