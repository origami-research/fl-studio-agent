"""The MIDI carrier: correlation honesty, dropped-frame accounting, hello
tracking, and event dispatch - against a fake ``rtmidi`` module, no hardware,
no FL. The codec itself is flmcp_codec's frozen surface, covered by
tests/test_controller_framing.py.
"""

from __future__ import annotations

import contextlib
import os
import queue
import sys
import threading
import time
import types
from functools import partial
from itertools import product
from typing import Any

import pytest
from session_fakes import BRIDGE_EPOCH, NOW, bridge_identity, mailbox, make_session, report_song, rewrites

from fl_mcp import errors
from fl_mcp.core.carriers import spool as spool_mod
from fl_mcp.core.carriers import wire
from fl_mcp.core.carriers.broker_client import BrokerControl
from fl_mcp.core.carriers.control_broker import ControlBroker
from fl_mcp.core.heartbeat import read_heartbeat
from fl_mcp.fl import process
from fl_mcp.fl_scripts import device_FLMCP as script
from fl_mcp.fl_scripts.flmcp_codec import (
    MAGIC,
    TYPE_EVENT,
    TYPE_RESPONSE,
    decode_frame,
    encode_frame,
    encode_message,
)
from fl_mcp.schemas import BRIDGE_PROTO, ControlRequest, ControlResponse


@pytest.mark.parametrize(("pids", "expected"), [([], None), ([71], 71), ([71, 99], None)])
def test_direct_binding_needs_one_unambiguous_fl(monkeypatch, rig, pids, expected):
    monkeypatch.setattr(wire, "fl_pids", lambda: pids)
    assert rig[0].target_pid() == expected


class _FakeMidiOut:
    def __init__(self):
        self.sent: list[bytes] = []
        self.port_name = None

    def open_virtual_port(self, name):
        self.port_name = name

    def get_ports(self):
        return [wire.REQ_PORT_NAME]

    def open_port(self, number, name=None):
        self.port_name = self.get_ports()[number]

    def send_message(self, message):
        self.sent.append(bytes(message))

    def close_port(self):
        pass


class _FakeMidiIn:
    def __init__(self):
        self.queue = queue.Queue()
        self.taken = []
        self.port_name = None

    def ignore_types(self, **kwargs):
        pass

    def get_message(self):
        if self.taken:
            self.taken.pop().set()
        with contextlib.suppress(queue.Empty):
            frame, taken = self.queue.get_nowait()
            self.taken.append(taken)
            return list(frame), 0.0

    def open_virtual_port(self, name):
        self.port_name = name

    def get_ports(self):
        return [wire.RES_PORT_NAME]

    def open_port(self, number, name=None):
        self.port_name = self.get_ports()[number]

    def close_port(self):
        pass

    def deliver(self, frame: bytes) -> None:
        """Queue one raw frame as real rtmidi does, and return once the wire has dealt with it."""
        taken = threading.Event()
        self.queue.put((frame, taken))
        assert taken.wait(30), "the wire never read this frame"


class _FakeRtmidiError(Exception):
    pass


SAVED = ["probe", "probe", "save", "probe", "probe", "probe"]  # fl looks around every write, and before and after a save


def _fake_rtmidi_module() -> types.ModuleType:
    mod = types.ModuleType("rtmidi")
    created: dict[str, Any] = {}

    def midi_out():
        created["out"] = _FakeMidiOut()
        return created["out"]

    def midi_in(queue_size_limit):
        created["in"] = _FakeMidiIn()
        return created["in"]

    mod.MidiOut = midi_out
    mod.MidiIn = midi_in
    mod.RtMidiError = _FakeRtmidiError
    mod.created = created
    return mod


@pytest.fixture
def rig(monkeypatch):
    """A MidiControl wired to fake ports, plus the fake ports themselves."""
    mod = _fake_rtmidi_module()
    monkeypatch.setitem(sys.modules, "rtmidi", mod)
    monkeypatch.setattr(wire, "fl_pids", lambda: [])  # never this computer's processes; a test with an FL names it
    monkeypatch.setattr(wire, "IDLE_SECONDS", 0.001)
    control = wire.MidiControl()
    yield control, mod.created["in"], mod.created["out"]
    control.close()


@pytest.fixture(params=["direct", "broker"])
def host_wire(request, rig, monkeypatch, tmp_path):
    direct, incoming, outgoing = rig
    # The broker client's look for this FL is on the suite's clock too, so a slow computer cannot age the Bridge.
    monkeypatch.setattr(process, "read_heartbeat", partial(read_heartbeat, clock=lambda: NOW))
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    (mailbox(tmp_path, os.getpid()) / "bridge_heartbeat.txt").write_text(  # the Bridge in the one FL open
        bridge_identity(os.getpid()) + f"unix_time={int(NOW)}\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\n"
    )
    if request.param == "direct":
        yield direct, incoming, outgoing, None
        return
    endpoint = tmp_path / "broker.json"
    broker = ControlBroker(endpoint, wire_factory=lambda: direct)
    assert broker.bind() and broker._server is not None
    broker._server.settimeout(0.05)
    worker = threading.Thread(target=broker.serve_forever, daemon=True)
    worker.start()
    monkeypatch.setattr(BrokerControl, "_start_broker", lambda _: pytest.fail("spawned another broker"))
    try:
        yield BrokerControl(tmp_path, endpoint=endpoint), incoming, outgoing, tmp_path
    finally:
        broker._shutdown.set()
        worker.join(timeout=2)
        assert not worker.is_alive()


@pytest.mark.parametrize("announced", [False, True])
@pytest.mark.parametrize("switch", [False, True])
def test_first_contact_checks_the_load_announced_before_the_request(host_wire, monkeypatch, tmp_path, switch, announced):
    """Real MIDI framing on direct and broker ports. Nothing has requested a hello yet."""
    control, incoming, outgoing, root = host_wire
    pid = os.getpid()
    monkeypatch.setattr(wire, "fl_pids", lambda: [pid])
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [])  # no Bridge for this run
    fields = (26, 1, 5, 5384, "Producer Edition")
    monkeypatch.setattr(script, "ui", types.SimpleNamespace(getVersion=lambda mode=4: fields[mode]))
    monkeypatch.setattr(script, "general", types.SimpleNamespace(
        getRecPPQ=lambda: 96, getUndoHistoryPos=lambda: 0, getUndoHistoryCount=lambda: 0,
        getUndoHistoryLast=lambda: 0, getChangedFlag=lambda: 0,
    ))
    monkeypatch.setattr(script, "_read_steps", lambda: (1, []))
    monkeypatch.setattr(script, "midi", types.SimpleNamespace(PL_LoadOk=100))
    monkeypatch.setattr(script, "device", types.SimpleNamespace(midiOutSysex=incoming.deliver))
    monkeypatch.setattr(script, "_INSTANCE", "1" * 32)
    monkeypatch.setattr(script, "mixer", types.SimpleNamespace(
        getCurrentTempo=lambda: pytest.fail("an identity check read the tempo")))
    sent = []

    def send(frame):
        sent.append(decode_frame(bytes(frame))[1]["op"])
        script.OnSysEx(types.SimpleNamespace(sysex=bytes(frame)))
        script.OnIdle()

    monkeypatch.setattr(outgoing, "send_message", send)
    assert control.announced_controller(pid) is None
    if announced:
        script.OnInit()
    assert control.announced_controller(pid + 1) is None
    session, _ = make_session(control=control, session_spool_root=root)
    requested = session.song_at_request()
    assert requested.controller_id == (script._INSTANCE if announced else None) and requested.epoch is None
    assert not sent
    if not announced:
        script.OnInit()
    if switch:
        script.OnProjectLoad(100)
    if not announced:
        with pytest.raises(errors.SongIdentified) as stopped:
            session.follow_song(requested)
        assert not stopped.value.retryable and session.link.controller_id == script._INSTANCE
        session.follow_song(session.song_at_request())
    elif switch:
        with pytest.raises(errors.ToolError, match="opened another song"):
            session.follow_song(requested)
    else:
        session.follow_song(requested)
        assert session.link.controller_id == script._INSTANCE
    assert sent and set(sent) == {"ctl.hello"}


@pytest.mark.usefixtures("known_install")
@pytest.mark.parametrize("change", [
    "stable", "unknown-build", "wrong-build", "same-build-restart", "trial", "loading", "loaded", "failed",
])
def test_save_through_real_codec_and_controller(monkeypatch, tmp_path, host_wire, change):
    """Only FL and the physical ports are fake. Warm the carrier's stale hello first."""
    control, incoming, outgoing, root = host_wire
    monkeypatch.setattr(wire, "fl_pids", lambda: [os.getpid()])
    fields = [26, 1, 5, 5384, "Producer Edition"]
    events, heard = [], []  # heard: the saves FL told the Bridge of
    monkeypatch.setattr(script, "ui", types.SimpleNamespace(getVersion=lambda mode=4: fields[mode]))
    monkeypatch.setattr(script, "mixer", types.SimpleNamespace(
        getCurrentTempo=lambda: 120000, trackCount=lambda: 1, getTrackName=lambda _: "Master",
        getTrackVolume=lambda _: 0.8, getTrackPan=lambda _: 0.0, isTrackMuted=lambda _: False,
        isTrackSolo=lambda _: False, isTrackPluginValid=lambda _, slot: slot == 0, getRouteSendActive=lambda *_: False,
    ))
    monkeypatch.setattr(script, "channels", types.SimpleNamespace(channelCount=lambda _: 0))
    monkeypatch.setattr(script, "plugins", types.SimpleNamespace(
        getPluginName=lambda *_: "FL MCP Bridge", getName=lambda *_: f"1 {len(heard)}"))
    monkeypatch.setattr(script, "device", types.SimpleNamespace(midiOutSysex=incoming.deliver))
    monkeypatch.setattr(script, "midi", types.SimpleNamespace(FPT_Save=1, PME_System=2, GT_All=3, PL_LoadOk=100))
    monkeypatch.setattr(script, "_INSTANCE", "1" * 32)
    song = tmp_path / "song.flp"

    def save(*_):
        events.append("save")
        heard.append(1)
        rewrites(song)([])
        report_song("song", (1, len(heard)), song)

    monkeypatch.setattr(script, "transport", types.SimpleNamespace(globalTransport=save))
    monkeypatch.setattr(script, "general", types.SimpleNamespace(
        getRecPPQ=lambda: 96, getUndoHistoryPos=lambda: 0,
        getUndoHistoryCount=lambda: 0, getUndoHistoryLast=lambda: 0, getUndoLevelHint=lambda: events.append("probe") or "",
        getChangedFlag=lambda: int(not heard),
    ))
    monkeypatch.setattr(script, "_read_steps", lambda: (1, []))

    def send(frame):
        script.OnSysEx(types.SimpleNamespace(sysex=bytes(frame)))
        script.OnIdle()

    monkeypatch.setattr(outgoing, "send_message", send)
    if change == "unknown-build":
        fields[:4] = [99, 0, 0, 1]
    script.OnInit()
    script.OnProjectLoad(100)
    song.write_bytes(b"FLhd")
    report_song("song", file=song)  # the Bridge was in it when FL opened it
    session, _ = make_session(control=control, session_spool_root=root, project=song)
    assert session._ensure_hello().fl_version == tuple(fields[:4])
    if change == "wrong-build":
        fields[:4] = [26, 9, 9, 9999]
    elif change == "same-build-restart":
        monkeypatch.setattr(script, "_INSTANCE", "2" * 32)
    elif change == "trial":
        fields[4] = "Trial v26.1.5 [build 5384]"
    elif change in {"loading", "loaded", "failed"}:
        session.save_project()
        assert events == SAVED
        events.clear()
        heard.clear()  # the next song has a Bridge of its own
        report_song("song", file=song)
        script.OnProjectLoad(0)
        if change == "loaded":
            beat = mailbox(tmp_path, os.getpid()) / "bridge_heartbeat.txt"
            beat.write_text(beat.read_text().replace(BRIDGE_EPOCH, "b" * 32))
        if change != "loading":
            script.OnProjectLoad(100 if change == "loaded" else 101)
        with pytest.raises(errors.ToolError) as refused:
            session.set_tempo(142)
        # The same FL with a new controller has loaded another song.
        assert refused.value.category == ("operation_unsafe" if change == "loaded" else "unsupported_fl_build")
    if change in {"stable", "unknown-build"}:
        session.save_project()
        assert events == SAVED
    else:
        with pytest.raises(errors.ToolError) as refused:
            session.save_project()
        if change == "trial":
            assert refused.value.category == "fl_trial_unsupported"
            assert "save" not in events
        else:
            another_song = change in {"same-build-restart", "loaded"}
            assert refused.value.category == ("operation_unsafe" if another_song else "unsupported_fl_build")
            assert events == []
        if change == "loaded":
            session.editor.release()  # that engine has ended
            fresh, _ = make_session(control=control, session_spool_root=root, project=song)
            fresh.save_project()
            assert events == SAVED


def _last_sent_request(out: _FakeMidiOut) -> dict:
    decoded = decode_frame(out.sent[-1])
    assert decoded is not None
    _frame_type, payload = decoded
    return payload


def _deliver_response(midi_in: _FakeMidiIn, req_id: int, **fields) -> None:
    payload = {"id": req_id, "ok": True, **fields}
    for frame in encode_message(TYPE_RESPONSE, payload, msg_id=req_id):
        midi_in.deliver(frame)


def _deliver_event(midi_in: _FakeMidiIn, **fields) -> None:
    for frame in encode_message(TYPE_EVENT, fields, msg_id=0):
        midi_in.deliver(frame)


def _in_thread(fn) -> tuple[threading.Thread, dict]:
    """Run fn on a worker; the box collects its result or exception."""
    box: dict[str, Any] = {}

    def worker():
        try:
            box["result"] = fn()
        except Exception as exc:
            box["error"] = exc

    t = threading.Thread(target=worker)
    t.start()
    return t, box


def test_ports_open_with_the_documented_names(rig):
    _control, midi_in, midi_out = rig
    assert midi_out.port_name == wire.REQ_PORT_NAME
    assert midi_in.port_name == wire.RES_PORT_NAME


def test_missing_rtmidi_is_control_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "rtmidi", None)  # import raises ImportError
    with pytest.raises(wire.ControlUnavailable):
        wire.MidiControl()


def test_port_open_failure_is_control_unavailable(monkeypatch):
    mod = _fake_rtmidi_module()

    def broken_out():
        raise _FakeRtmidiError("no CoreMIDI")

    mod.MidiOut = broken_out
    monkeypatch.setitem(sys.modules, "rtmidi", mod)
    with pytest.raises(wire.ControlUnavailable):
        wire.MidiControl()


def test_is_live_tracks_the_hello(rig):
    control, midi_in, _midi_out = rig
    assert control.is_live() is False  # plugged in, nobody listening
    _deliver_event(midi_in, op="hello", script_ver="0.1.0", fl_ver="2026.0", ppq=96)
    assert control.is_live() is True


def test_carrier_shape_send_then_await(rig):
    """The staged halves send_request composes: dispatch, then correlate."""
    control, midi_in, midi_out = rig
    control.send(ControlRequest(id=1, op="state.snapshot"))
    assert _last_sent_request(midi_out)["op"] == "state.snapshot"
    _deliver_response(midi_in, 1, ret={"ppq": 96})
    assert control.await_response(1, timeout=1.0).ret == {"ppq": 96}


def test_plugin_parameter_request_preserves_fl_generic_argument_order(rig):
    control, _midi_in, midi_out = rig
    control.send(ControlRequest(id=7, op="plugins.setParamValue", args=[0.5, 41, 3, -1]))

    assert _last_sent_request(midi_out) == {
        "id": 7,
        "op": "plugins.setParamValue",
        "args": [0.5, 41, 3, -1],
        "kwargs": {},
        "pid": None,  # untagged = broadcast; a session-scoped carrier sets this
        "wait": None,
    }


def test_send_request_round_trips_and_validates(rig):
    control, midi_in, midi_out = rig
    t, box = _in_thread(lambda: control.send_request("state.snapshot", timeout=2.0))
    t.join(timeout=0.3)
    assert t.is_alive()  # blocked waiting on the response we haven't sent yet

    sent = _last_sent_request(midi_out)
    assert sent["op"] == "state.snapshot"
    assert 0 < sent["wait"] <= 2.0  # the controller drops a request still queued after this (#328)
    _deliver_response(midi_in, sent["id"], ret={"ppq": 96})
    t.join(timeout=1.0)
    resp = box["result"]
    assert isinstance(resp, ControlResponse)
    assert resp.ok is True
    assert resp.ret == {"ppq": 96}


def test_send_request_timeout_is_control_plane_unavailable(rig):
    control, _midi_in, _midi_out = rig
    with pytest.raises(errors.ToolError) as exc_info:
        control.send_request("ping", timeout=0.05)
    assert exc_info.value.category == "control_plane_unavailable"
    # No hello ever arrived: the language must say "not attached", not "busy".
    assert "attached" not in exc_info.value.message


def test_timeout_after_hello_does_not_guess_the_cause(rig):
    """docs/21 A6: FL parks the first engine call after a load as 'unsafe at
    current time' and the controller gives up first. With a hello on record,
    a timeout must not claim the controller is missing."""
    control, midi_in, _midi_out = rig
    _deliver_event(midi_in, op="hello", script_ver="0.1.0", fl_ver="2026.0", ppq=96)
    with pytest.raises(errors.ToolError) as exc_info:
        control.send_request("mixer.getCurrentTempo", timeout=0.05)
    err = exc_info.value
    assert err.category == "control_plane_unavailable"
    assert err.retryable is False
    assert err.message == "FL Studio answered earlier but this request timed out."


@pytest.mark.parametrize("fault", ["clean", "malformed", "orphan", "duplicate", "lost"])
def test_bound_deadline_under_combined_faults(rig, monkeypatch, fault):
    """Decide by arrival, including lock and send time. Never replay a possible edit."""
    control, incoming, outgoing = rig
    really_wait = threading.Event.wait

    class Reply(threading.Event):
        """What the caller waits on. The reader's own waits are real."""

    # Binary fractions keep exact deadline equality deterministic.
    units, limit, pending = 1024, 256, wire._Pending

    def acquire(timeout):
        nonlocal now
        now += lock
        return True

    def send(message):
        nonlocal now
        outgoing.sent.append(bytes(message))
        now += transmit

    def wait(event, remaining):
        nonlocal now
        if not isinstance(event, Reply):
            return really_wait(event, remaining)
        assert remaining * units == max(0, limit - now)
        request = _last_sent_request(outgoing)
        assert request["wait"] * units == limit - lock
        now += delay
        if fault == "malformed":
            _deliver_response(incoming, [], ret="invalid")
        if fault == "orphan":
            _deliver_response(incoming, request["id"] - 1, ret="previous")
        if fault != "lost":
            _deliver_response(incoming, request["id"], ret="first")
        if fault == "duplicate":
            _deliver_response(incoming, request["id"], ret="second")
        now += wake  # the OS may resume the waiting caller well after the deadline

    monkeypatch.setattr(control, "_call_lock", types.SimpleNamespace(acquire=acquire, release=lambda: None))
    monkeypatch.setattr(wire, "time", types.SimpleNamespace(monotonic=lambda: now / units, sleep=lambda _: time.sleep(0)))
    monkeypatch.setattr(wire, "_Pending", lambda op, deadline: pending(op, deadline, Reply()))
    monkeypatch.setattr(outgoing, "send_message", send)
    monkeypatch.setattr(threading.Event, "wait", wait)
    for lock, transmit, delay, wake in product(
        [0, 1, 128, 254, 255, 256], [0, 1, 2, 127, 255],
        [0, 1, 2, 126, 127, 128, 129, 254, 255, 256, 257], [0, 1, 5, 30, 300],
    ):
        now = 0
        outgoing.sent.clear()
        orphan = control.orphan_replies
        sent = lock < limit
        late = lock + transmit + delay > limit
        try:
            result = control.send_request("ctl.bound", timeout=limit / units).ret
        except errors.ToolError as exc:
            result = exc.category
            assert exc.retryable == (not sent)
        expected = "control_plane_unavailable" if late or fault == "lost" else "first"
        assert result == (expected if sent else "control_plane_busy"), (lock, transmit, delay, wake)
        assert len(outgoing.sent) == int(sent) and not control._pending
        if late and sent and fault == "clean":
            assert control.orphan_replies == orphan + 1


@pytest.mark.parametrize("bad_id", [True, 1.0, "1", [], {}])
def test_wire_malformed_reply_never_completes_request(rig, bad_id):
    control, incoming, _ = rig
    control.send(ControlRequest(id=1, op="ping"))
    _deliver_response(incoming, bad_id, ret="wrong")
    _deliver_response(incoming, 1, ok="true", ret="coerced")
    _deliver_response(incoming, 1, ret="first")
    _deliver_response(incoming, 1, ret="duplicate")
    assert control.await_response(1, timeout=0.1).ret == "first"
    assert control.dropped_frames == 2
    assert control.duplicate_replies == 1


def test_contradictory_replies_cannot_mask_a_controller_error(rig):
    control, incoming, _ = rig
    control.send(ControlRequest(id=1, op="ctl.bound"))
    _deliver_response(incoming, 1, ok=True, err="refused")
    _deliver_response(incoming, 1, ok=False, err="refused", ret=0)
    _deliver_response(incoming, 1, ok=False)
    _deliver_response(incoming, 1, ok=False, err="TypeError: bad arg", trace="...")
    assert control.await_response(1, timeout=0.1) == ControlResponse(id=1, ok=False, err="TypeError: bad arg")
    assert control.dropped_frames == 3
    assert control.duplicate_replies == 0


def test_wire_transmission_failure_releases_slot_and_does_not_replay(rig, monkeypatch):
    control, _, outgoing = rig
    attempts = []

    def broken(message):
        attempts.append(message)
        raise _FakeRtmidiError("private device name")

    monkeypatch.setattr(outgoing, "send_message", broken)
    with pytest.raises(errors.ToolError) as error:
        control.send_request("ctl.bound", timeout=0.2)
    assert "private" not in error.value.message
    assert not error.value.retryable
    assert len(attempts) == 1
    assert not control._pending and not control._call_lock.locked()


def test_wire_close_releases_waiter_and_rejects_new_work(rig):
    control, _, outgoing = rig
    control.send(ControlRequest(id=1, op="ping"))
    thread, box = _in_thread(lambda: control.await_response(1, timeout=2))
    control.close()
    thread.join(timeout=0.5)
    assert not thread.is_alive() and not control._pending
    assert isinstance(box["error"], errors.ToolError)
    with pytest.raises(errors.ToolError):
        control.send_request("ping", timeout=0.1)
    assert len(outgoing.sent) == 1


def test_response_with_wrong_id_never_satisfies_the_call(rig):
    control, midi_in, _midi_out = rig
    _deliver_response(midi_in, 999, ret="for nobody")
    with pytest.raises(errors.ToolError):
        control.send_request("ping", timeout=0.05)


def test_late_response_to_an_abandoned_call_is_discarded(rig):
    control, midi_in, midi_out = rig
    with pytest.raises(errors.ToolError):
        control.send_request("ping", timeout=0.05)
    abandoned = _last_sent_request(midi_out)

    # The response lands after the caller gave up: it must not leak anywhere.
    _deliver_response(midi_in, abandoned["id"], ret="too late")

    t, box = _in_thread(lambda: control.send_request("ping", timeout=1.0))
    t.join(timeout=0.2)
    assert t.is_alive()  # the orphan did not satisfy the new call
    fresh = _last_sent_request(midi_out)
    assert fresh["id"] != abandoned["id"]
    _deliver_response(midi_in, fresh["id"], ret="pong")
    t.join(timeout=1.0)
    assert box["result"].ret == "pong"


def test_chunked_response_is_correlated_not_dropped(rig):
    """The controller sends every response through encode_message, so a large
    response arrives as TYPE_CHUNK frames. v1 routed by frame type only and
    silently dropped these; the port classifies the reassembled payload."""
    control, midi_in, midi_out = rig
    t, box = _in_thread(lambda: control.send_request("state.snapshot", timeout=2.0))
    t.join(timeout=0.3)
    assert t.is_alive()

    sent = _last_sent_request(midi_out)
    big = "x" * 2000  # forces chunking (single frame would exceed the 512 cap)
    frames = list(
        encode_message(TYPE_RESPONSE, {"id": sent["id"], "ok": True, "ret": big}, msg_id=sent["id"])
    )
    assert len(frames) > 1  # the premise: this response really is chunked
    for frame in frames:
        midi_in.deliver(frame)
    t.join(timeout=1.0)
    assert box["result"].ret == big
    assert control.dropped_frames == 0


def test_chunked_event_still_routes_as_an_event(rig):
    control, midi_in, _midi_out = rig
    fields = {"op": "refresh", "detail": "y" * 2000}
    frames = list(encode_message(TYPE_EVENT, fields, msg_id=7))
    assert len(frames) > 1
    for frame in frames:
        midi_in.deliver(frame)
    assert control.drain_events() == [fields]
    assert control.dropped_frames == 0  # valid chunk frames are never "dropped"


def test_await_hello_returns_once_the_event_arrives(rig):
    control, midi_in, _midi_out = rig
    _deliver_event(midi_in, op="hello", script_ver="0.1.0", fl_ver="2026.0", ppq=96)
    hello = control.await_hello(timeout=0.5)
    assert hello.fl_ver == "2026.0"
    assert hello.ppq == 96


def test_await_hello_times_out_as_control_plane_unavailable(rig):
    control, _midi_in, _midi_out = rig
    with pytest.raises(errors.ToolError) as exc_info:
        control.await_hello(timeout=0.05)
    assert exc_info.value.category == "control_plane_unavailable"


def test_malformed_hello_counts_as_dropped_and_does_not_unblock(rig):
    control, midi_in, _midi_out = rig
    _deliver_event(midi_in, op="hello", script_ver="0.1.0")  # missing fl_ver/ppq
    assert control.dropped_frames == 1
    with pytest.raises(errors.ToolError):
        control.await_hello(timeout=0.05)


def test_non_hello_events_are_buffered_and_drain_clears(rig):
    control, midi_in, _midi_out = rig
    _deliver_event(midi_in, op="dirty_channel", index=1)
    assert control.drain_events() == [{"op": "dirty_channel", "index": 1}]
    assert control.drain_events() == []


def test_event_buffer_is_bounded_when_no_consumer_drains_it(rig):
    control, midi_in, _midi_out = rig

    for index in range(wire.EVENT_BUFFER_SIZE + 1):
        _deliver_event(midi_in, op="dirty_channel", index=index)

    events = control.drain_events()
    assert len(events) == wire.EVENT_BUFFER_SIZE
    assert events[0]["index"] == 1


def test_dropped_frames_counts_malformed_frames_only(rig):
    control, midi_in, _midi_out = rig
    assert control.dropped_frames == 0

    # Not our traffic (wrong magic): ignored, not counted.
    midi_in.deliver(bytes([0xF0, 0x01, 0x02, 0x03, 0x01, 0x01, 0x41, 0xF7]))
    assert control.dropped_frames == 0

    # Our magic, garbage payload: counted.
    header = bytes([0xF0, MAGIC[0], MAGIC[1], MAGIC[2], 1, TYPE_RESPONSE])
    midi_in.deliver(header + b"%%%not-base64%%%" + bytes([0xF7]))
    assert control.dropped_frames == 1

    # Our magic, unsupported protocol version: counted.
    bad_ver = encode_frame(TYPE_RESPONSE, {"id": 1, "ok": True})
    midi_in.deliver(bad_ver[:4] + bytes([99]) + bad_ver[5:])
    assert control.dropped_frames == 2

    # Well-formed traffic afterwards still lands untouched.
    _deliver_event(midi_in, op="refresh")
    assert control.drain_events() == [{"op": "refresh"}]
    assert control.dropped_frames == 2


def test_close_is_idempotent(rig):
    control, _midi_in, _midi_out = rig
    control.close()
    control.close()


def test_send_request_fails_fast_when_the_shared_wire_stays_busy(rig):
    control, _midi_in, _midi_out = rig
    # Hold the call lock as another session's slow op would; a second request
    # must fail retryably within its own timeout, not queue without bound.
    control._call_lock.acquire()
    try:
        with pytest.raises(errors.ToolError) as exc_info:
            control.send_request("mixer.getCurrentTempo", timeout=0.2)
    finally:
        control._call_lock.release()
    assert exc_info.value.category == "control_plane_busy"
    assert exc_info.value.retryable is True
    assert "busy" in exc_info.value.message


def test_virtual_ports_wait_for_the_announced_hello(rig):
    """Virtual ports hot-plug into a running FL, whose bind announces hello:
    nothing to ask, so nothing is sent."""
    control, _midi_in, midi_out = rig
    with pytest.raises(errors.ToolError):
        control.await_hello(timeout=0.05)
    assert midi_out.sent == []


def test_wire_port_contention_expires_before_dispatch(rig):
    control, _, outgoing = rig
    with control._lock, pytest.raises(errors.ToolError) as busy:
        control.send_request("ctl.bound", timeout=0.01)
    assert busy.value.category == "control_plane_busy"
    assert not outgoing.sent and not control._pending


def test_wire_reopen_does_not_accept_previous_process_reply(monkeypatch):
    seeds = iter((10, 20))
    monkeypatch.setattr(wire.secrets, "randbits", lambda _: next(seeds))
    old_id = None
    for _ in range(2):
        mod = _fake_rtmidi_module()
        monkeypatch.setitem(sys.modules, "rtmidi", mod)
        control = wire.MidiControl()
        incoming, outgoing = mod.created["in"], mod.created["out"]

        def answer(frame):
            outgoing.sent.append(bytes(frame))
            if old_id is not None:
                _deliver_response(incoming, old_id, ret="previous process")
            _deliver_response(incoming, _last_sent_request(outgoing)["id"], ret="current")

        monkeypatch.setattr(outgoing, "send_message", answer)
        try:
            assert control.send_request("ping").ret == "current"
            assert control.orphan_replies == int(old_id is not None)
            old_id = _last_sent_request(outgoing)["id"]
        finally:
            control.close()


def test_bound_mutation_with_lost_reply_is_never_replayed(monkeypatch, host_wire):
    """Real codec and OnIdle, both direct and through the loopback broker."""
    control, _, outgoing, _ = host_wire
    monkeypatch.setattr(script, "_INSTANCE", "c" * 32)
    monkeypatch.setattr(script, "_hold", "e" * 32)
    monkeypatch.setattr(script, "_inbox", [])
    monkeypatch.setattr(script, "_deferred_ops", [])
    monkeypatch.setattr(script, "_now", lambda: 0.0)  # a busy computer must not expire the request
    calls = []

    def edit():
        calls.append("attempt")
        if len(calls) == 1:
            raise RuntimeError("Operation unsafe at current time")
        calls.append("applied")

    def disconnect(_):
        raise RuntimeError("Lost MIDI output")

    def send(frame):
        script.OnSysEx(types.SimpleNamespace(sysex=bytes(frame)))
        script.OnIdle()

    monkeypatch.setitem(script.ALLOWED, "mixer", types.SimpleNamespace(setCurrentTempo=edit))
    monkeypatch.setattr(script, "device", types.SimpleNamespace(midiOutSysex=disconnect))
    monkeypatch.setattr(script, "general", types.SimpleNamespace(
        getUndoHistoryPos=lambda: 0, getUndoHistoryCount=lambda: 0, getUndoHistoryLast=lambda: 0,
        getChangedFlag=lambda: 0,
    ))
    monkeypatch.setattr(script, "_ask_saves", lambda: None)
    monkeypatch.setattr(script, "_read_steps", lambda: (1, []))
    monkeypatch.setattr(outgoing, "send_message", send)
    with pytest.raises(errors.ToolError) as refusal:
        control.send_request("ctl.bound", ["c" * 32, "e" * 32, "mixer.setCurrentTempo", []], timeout=0.1)
    assert refusal.value.category == "control_plane_unavailable"
    assert not refusal.value.retryable and errors.IF_AN_EDIT in refusal.value.fix
    script.OnIdle()
    assert calls == ["attempt", "attempt", "applied"]
