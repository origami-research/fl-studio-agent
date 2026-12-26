"""The control broker + BrokerControl client, end to end over a real loopback
socket with only the MIDI wire faked.

This exercises everything the live path does except the hardware round trip:
pid addressing, socket framing, response correlation, error passthrough, and
concurrent clients sharing one wire.
"""

from __future__ import annotations

import json
import runpy
import socket
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from fl_mcp.core.carriers import control_broker
from fl_mcp.core.carriers.broker_client import BrokerControl
from fl_mcp.core.carriers.control_broker import (
    IDLE_TIMEOUT_SECONDS,
    MAX_CLIENT_TIMEOUT_SECONDS,
    ControlBroker,
    broker_version,
)
from fl_mcp.errors import ToolError
from fl_mcp.platform import BrokerEndpoint
from fl_mcp.schemas import ControlResponse


class FakeWire:
    """Records every request and echoes the pid it was addressed with, so a
    test can prove the tag survived the socket hop to the wire."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self._id = 0

    def send_request(self, op, args=None, kwargs=None, timeout=2.0, pid=None):
        self.calls.append({"op": op, "args": args, "kwargs": kwargs, "timeout": timeout, "pid": pid})
        self._id += 1
        if op == "boom":
            raise RuntimeError("wire exploded")
        if op == "busy":
            from fl_mcp.errors import control_plane_busy

            raise control_plane_busy(op, timeout)
        ret = (
            {"script_ver": "13", "fl_ver": "26.1.5", "ppq": 96}
            if op == "ctl.hello"
            else {"pid": pid, "op": op}
        )
        return ControlResponse(id=self._id, ok=True, ret=ret)


@pytest.fixture
def broker(monkeypatch, tmp_path):
    wire = FakeWire()
    sock = tmp_path / "broker.json"
    # Exercise the production factory selection, substituting only the platform's MIDI driver.
    platform = Mock()
    platform.control_factory.return_value = lambda: wire
    monkeypatch.setattr("fl_mcp.core.carriers.control_broker.platform_for", lambda _: platform)
    b = ControlBroker(sock)
    assert b.bind() is True
    assert b._server is not None
    b._server.settimeout(0.05)  # Let the listener see shutdown before the next test.
    thread = threading.Thread(target=b.serve_forever, daemon=True)
    thread.start()
    try:
        yield sock, wire
    finally:
        b._shutdown.set()
        thread.join(timeout=2)


def session_with_pid(tmp_path, pid: int):
    root = tmp_path / f"session-{pid}"
    (root).mkdir()
    (root / "bridge_udp.json").write_text(json.dumps({"proto": 2, "port": 1, "token": "t", "pid": pid}))
    return root


def test_request_carries_the_session_pid_all_the_way_to_the_wire(broker, tmp_path):
    sock, wire = broker
    control = BrokerControl(session_with_pid(tmp_path, 4242), endpoint=sock)

    resp = control.send_request("mixer.setCurrentTempo", args=[140000], timeout=3.0)

    assert resp.ok is True
    assert wire.calls[0]["op"] == "mixer.setCurrentTempo"
    assert wire.calls[0]["pid"] == 4242, "the wire must receive this session's pid"
    assert wire.calls[0]["args"] == [140000]


def test_hello_round_trips_and_marks_live(broker, tmp_path):
    sock, _ = broker
    control = BrokerControl(session_with_pid(tmp_path, 7), endpoint=sock)
    assert control.is_live() is False
    hello = control.await_hello(timeout=3.0)
    assert hello.ppq == 96
    assert control.is_live() is True


def test_two_sessions_share_one_broker_without_crosstalk(broker, tmp_path):
    sock, wire = broker
    a = BrokerControl(session_with_pid(tmp_path, 100), endpoint=sock)
    b = BrokerControl(session_with_pid(tmp_path, 200), endpoint=sock)

    a.send_request("transport.start")
    b.send_request("transport.stop")

    by_pid = {c["pid"]: c["op"] for c in wire.calls}
    assert by_pid == {100: "transport.start", 200: "transport.stop"}


def test_wire_transport_error_re_raises_as_a_typed_error_not_a_dropped_connection(broker, tmp_path):
    # A raised wire/transport error is relayed as a typed ToolError (mirroring
    # MidiControl), so the client sees the same failure it would on the raw wire
    # - and the broker connection is not dropped for other sessions.
    sock, _ = broker
    control = BrokerControl(session_with_pid(tmp_path, 9), endpoint=sock)
    with pytest.raises(ToolError) as exc:
        control.send_request("boom", timeout=3.0)
    assert "wire exploded" in exc.value.message


def test_missing_bridge_port_file_is_an_actionable_error(broker, tmp_path):
    sock, _ = broker
    empty = tmp_path / "no-bridge"
    empty.mkdir()
    control = BrokerControl(empty, endpoint=sock)
    with pytest.raises(ToolError) as exc:
        control.send_request("ping", timeout=1.0)
    assert "not finished starting" in exc.value.message


def test_second_broker_bind_yields_to_the_first(broker, tmp_path):
    sock, _ = broker
    second = ControlBroker(sock, wire_factory=FakeWire)
    before = sock.read_bytes()
    assert second.bind() is False, "a live broker already owns the socket"
    second.close()
    assert sock.read_bytes() == before


def test_startup_owns_the_endpoint_before_opening_the_wire(tmp_path):
    path = tmp_path / "broker.json"
    next_owner = ControlBroker(path, wire_factory=FakeWire)

    def open_wire():
        assert not path.exists()
        assert not next_owner.bind()
        return FakeWire()

    factory = Mock(side_effect=open_wire)
    first = ControlBroker(path, wire_factory=factory)
    assert first.bind()
    first.close()
    assert not path.exists()
    assert first._handle({"op": "ping"})["kind"] == "error"
    factory.assert_called_once_with()
    assert next_owner.bind()
    next_owner.close()


def test_failed_publication_releases_the_wire_and_lock(tmp_path, monkeypatch):
    path = tmp_path / "broker.json"
    active = Mock()
    broker = ControlBroker(path, wire_factory=lambda: active)
    with monkeypatch.context() as patch:
        patch.setattr(control_broker, "_write_endpoint", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            broker.bind()
    active.close.assert_called_once_with()
    assert broker.bind()
    replacement = BrokerEndpoint("127.0.0.1", 1, "replacement", path)
    control_broker._write_endpoint(replacement)
    broker.close()
    assert control_broker._read_endpoint(path) == replacement


def test_older_broker_without_a_lock_is_still_respected(tmp_path, monkeypatch):
    path = tmp_path / "broker.json"
    legacy = BrokerEndpoint("127.0.0.1", 1, "existing", path)
    control_broker._write_endpoint(legacy)
    monkeypatch.setattr(control_broker, "_endpoint_answers", lambda endpoint: endpoint == legacy)
    assert not ControlBroker(path, wire_factory=FakeWire).bind()
    assert control_broker._read_endpoint(path) == legacy


def test_busy_wire_relays_as_busy_not_dead(broker, tmp_path):
    # The category must survive the broker hop so liveness checks treat a
    # contended wire as live (a retry), not a dead FL (a recycle).
    sock, _ = broker
    control = BrokerControl(session_with_pid(tmp_path, 5), endpoint=sock)
    with pytest.raises(ToolError) as exc:
        control.send_request("busy", timeout=1.0)
    assert exc.value.category == "control_plane_busy"


def test_broker_rejects_client_timeouts_over_its_shared_wire_limit(broker, tmp_path):
    sock, wire = broker
    control = BrokerControl(session_with_pid(tmp_path, 5), endpoint=sock)

    with pytest.raises(ToolError) as exc:
        control.send_request("slow", timeout=MAX_CLIENT_TIMEOUT_SECONDS + 1)

    assert exc.value.category == "control_plane_busy"
    assert wire.calls == []


def test_broker_client_starts_the_broker_only_once(monkeypatch, tmp_path):
    control = BrokerControl(session_with_pid(tmp_path, 5), endpoint=tmp_path / "missing.sock")
    spawn = Mock()
    monkeypatch.setattr("fl_mcp.core.carriers.broker_client.subprocess.Popen", spawn)

    control._start_broker()
    control._start_broker()

    assert spawn.call_count == 1


class FakeReader:
    def __init__(self, lines: list[str]) -> None:
        self._lines = iter(lines)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def __iter__(self):
        return self

    def __next__(self) -> str:
        return next(self._lines)

    def readline(self, size=-1) -> str:
        return next(self._lines, "")

    def close(self):
        self._lines = iter(())


class FakeSocket:
    """Small socket seam: prove broker lifecycle without a kernel socket."""

    def __init__(self, lines: list[str] | None = None) -> None:
        self.sent: list[dict] = []
        self.reader = FakeReader(lines or [])
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.closed = True
        return False

    def makefile(self, _mode: str, *, encoding: str):
        return self.reader

    def sendall(self, data: bytes) -> None:
        self.sent.append(json.loads(data))

    def settimeout(self, _seconds: float) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def test_version_handshake_with_fake_socket_retires_a_stale_broker(tmp_path):
    # A client upgrade can replace or remove the tool before the first hello.
    source = Path(control_broker.__file__).read_bytes()
    path = tmp_path / "control_broker.py"
    path.write_bytes(source)
    owner = runpy.run_path(str(path))
    broker = owner["ControlBroker"](tmp_path / "broker.sock", wire_factory=FakeWire)
    path.write_bytes(source + b"\n# next install\n")
    client = runpy.run_path(str(path))
    next_version = client["broker_version"]()
    assert next_version != broker_version()
    assert owner["broker_version"]() == broker_version()
    path.unlink()
    assert client["broker_version"]() == next_version
    broker._endpoint = BrokerEndpoint("127.0.0.1", 1, "test-token", tmp_path / "broker.json")
    broker._client_count = 1  # serve_forever increments before handing a socket to its thread.
    conn = FakeSocket(
        [
            json.dumps({"kind": "broker_auth", "token": "test-token"}) + "\n",
            json.dumps({"kind": "broker_hello", "version": broker_version()}) + "\n",
            json.dumps({"kind": "broker_hello", "version": next_version}) + "\n",
        ]
    )

    broker._serve_client(conn)  # the client tells the stale owner to retire

    assert conn.sent == [
        {"kind": "broker_auth", "ok": True},
        {"kind": "broker_hello", "version": broker_version()},
        {"kind": "broker_version_mismatch", "version": broker_version()},
    ]
    assert broker._shutdown.is_set()


def test_wire_only_change_retires_the_resident_broker(monkeypatch, tmp_path):
    changed = tmp_path / "wire.py"
    changed.write_bytes(Path(control_broker.wire.__file__).read_bytes() + b"\n# new transport\n")
    monkeypatch.setattr(control_broker.wire, "__file__", str(changed))
    version = runpy.run_path(control_broker.__file__)["broker_version"]()
    assert version != broker_version()


def test_client_version_handshake_rejects_a_stale_fake_socket(tmp_path):
    conn = FakeSocket([json.dumps({"kind": "broker_version_mismatch", "version": "stale"}) + "\n"])

    assert BrokerControl(session_with_pid(tmp_path, 1))._matches_broker_version(conn, conn.reader) is False
    assert conn.sent == [{"kind": "broker_hello", "version": broker_version()}]


def test_idle_broker_exits_with_fake_listening_socket(monkeypatch, tmp_path):
    class IdleServer:
        def accept(self):
            raise socket.timeout

        def close(self):
            self.closed = True

    server = IdleServer()
    broker = ControlBroker(tmp_path / "broker.sock", wire_factory=FakeWire)
    broker._server = server
    broker._last_client_at = 0.0
    monkeypatch.setattr("fl_mcp.core.carriers.control_broker.time.monotonic", lambda: IDLE_TIMEOUT_SECONDS)

    broker.serve_forever()

    assert server.closed is True


@pytest.mark.parametrize("payload", [
    "", "{", "null", '[]', '{"kind":"response","response":{"id":1,"ok":"true"}}',
    '{"kind":"response","response":{"id":1,"ok":true,"err":"refused"}}',
    '{"kind":"response","response":{"id":1,"ok":false,"err":"refused","ret":1}}',
    '{"kind":"error","category":"control_plane_busy","message":"busy"}', TimeoutError(),
])
def test_lost_or_invalid_broker_reply_never_authorizes_a_retry(monkeypatch, tmp_path, payload):
    control = BrokerControl(session_with_pid(tmp_path, 5), endpoint=tmp_path / "socket")
    sock = FakeSocket([payload] if isinstance(payload, str) else [])
    if isinstance(payload, Exception):
        monkeypatch.setattr(sock.reader, "readline", Mock(side_effect=payload))
    monkeypatch.setattr(control, "_connect", lambda: (sock, sock.reader))
    with pytest.raises(ToolError) as refused:
        control.send_request("ctl.bound", ["a" * 32, "general.undoUp", []])
    assert sock.closed and len(sock.sent) == 1
    assert refused.value.category == "control_plane_unavailable"
    assert not refused.value.retryable and "Check the song" in refused.value.fix


@pytest.mark.parametrize("invalid", [None, [], {"pid": True}, {"pid": "42"}])
def test_broker_does_not_address_an_invalid_bridge_pid(tmp_path, invalid):
    (tmp_path / "bridge_udp.json").write_text(json.dumps(invalid))
    client = BrokerControl(tmp_path)
    assert client.target_pid() is None
    (tmp_path / "bridge_heartbeat.txt").write_text("pid=4242\n")
    assert client.target_pid() == 4242


def test_client_waits_for_old_broker_to_retire_before_spawning(tmp_path, monkeypatch):
    client = BrokerControl(tmp_path, tmp_path / "broker.json")
    auth = '{"kind":"broker_auth","ok":true}'
    old = FakeSocket([auth, '{"kind":"broker_version_mismatch"}'])
    new = FakeSocket([auth, json.dumps({"kind": "broker_hello", "version": broker_version()})])
    endpoint = BrokerEndpoint("127.0.0.1", 123, "token", tmp_path / "broker.json")
    module = "fl_mcp.core.carriers.broker_client"
    monkeypatch.setattr(module + "._read_endpoint", Mock(side_effect=[endpoint, None, endpoint]))
    monkeypatch.setattr(module + ".socket.create_connection", Mock(side_effect=[old, new]))
    monkeypatch.setattr(module + ".sleep", lambda _: None)
    spawn = Mock()
    monkeypatch.setattr(module + ".subprocess.Popen", spawn)
    assert client._connect()[0] is new
    assert old.closed and spawn.call_count == 1
    client._start_broker()
    assert spawn.call_count == 2  # a subsequent outage can start its own broker
