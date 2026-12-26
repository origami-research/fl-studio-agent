"""The wire link and the session factory: hello/ping liveness, hot-plug
self-heal, settle, reload reconnect, and create_session."""

from __future__ import annotations

import ast
import shutil
from itertools import product
from pathlib import Path
from typing import Any

import pytest
from session_fakes import (
    FIVE_CHANNEL_PROJECT,
    HELLO,
    NOTES,
    TARGET,
    FakeControl,
    FakePlatform,
    FakeSpool,
    isolate_spool,
    live_untargeted_bridge,
    make_session,
)

from fl_mcp import errors, flp
from fl_mcp.controller_version import CONTROLLER_PROTOCOL_VERSION
from fl_mcp.schemas import ControlResponse, SpoolResponse
from fl_mcp.session import FLSession, create_session
from fl_mcp.session import detect as detect_mod
from fl_mcp.session import facade as facade_mod
from fl_mcp.session import lifecycle as lifecycle_mod
from fl_mcp.session import link as link_mod
from fl_mcp.session.link import ControlLink

pytestmark = pytest.mark.usefixtures("known_install")


@pytest.fixture(autouse=True)
def isolated_spool(monkeypatch):
    isolate_spool(monkeypatch)


class FakeClock:
    """Injectable monotonic time: starts just after host boot (monotonic counts
    from boot) and only moves when the code under test sleeps."""

    def __init__(self, now: float = 5.0) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


# --- create_session ----------------------------------------------------------


def test_create_session_is_the_factory(monkeypatch):
    """Never real ports in the fast suite: a REAL MidiControl here made FL
    (when open) hot-plug onto test ports and segfault rtmidi's C layer at
    teardown - the live-found cause of the FL-open suite crashes."""
    fake = FakeControl(hello=HELLO)
    session = create_session(platform=FakePlatform(fake))
    assert isinstance(session, FLSession)
    assert session.control is fake
    assert "/" not in session.store.project_key


class _TwoControlPlatform(FakePlatform):
    """Hands out a silent wire first, then a live one: what a recycle reopens."""

    def __init__(self, first: FakeControl, then: FakeControl) -> None:
        super().__init__(first)
        self._queue = [first, then]

    def control_factory(self):
        return lambda: self._queue.pop(0)


@pytest.mark.parametrize("initial", [None, HELLO], ids=["silent", "lost-after-ping"])
def test_doctor_probes_once_without_spending_the_cold_boot_budget(monkeypatch, initial):
    # A running Bridge with silent MIDI used to recycle once in prewarm and
    # again in doctor, outlasting Desktop's 190 second process timeout.
    monkeypatch.setattr(FLSession, "prewarm", lambda self: pytest.fail("second probe"))
    first, second = FakeControl(hello=initial), FakeControl()

    def lose_wire(_args):
        first.hello = None
        raise errors.control_plane_unavailable("ctl.hello", link_mod.LIVE_ANSWER_SECONDS)

    first.handlers["ctl.hello"] = lose_wire
    session = create_session(platform=_TwoControlPlatform(first, second), prewarm=False)
    clock = FakeClock(now=0.0)
    session.link._clock, session.link._sleep = clock, clock.sleep
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)
    # With several hosts a successful ping cannot rule out a later hot-plug.
    monkeypatch.setattr(link_mod, "fl_pids", lambda: [413, 414])
    report = session.doctor()
    if initial is not None:
        assert first.frames == ["ping", "ctl.hello"]
    assert first.closed and session.control is second
    assert 0 < clock() <= 6.0
    assert report.status == "not_ready" and not report.control_plane.connected
    assert not report.project_session
    session.close()


def test_write_host_confirmation_still_allows_a_cold_boot(monkeypatch):
    first, second = FakeControl(), FakeControl()
    session = create_session(platform=_TwoControlPlatform(first, second), prewarm=False)
    clock = FakeClock(now=0.0)
    session.link._clock, session.link._sleep = clock, clock.sleep
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)
    with pytest.raises(errors.ToolError) as exc:
        session._require_write_host("set_tempo")
    assert exc.value.category == "control_plane_unavailable"
    assert clock() == link_mod.RECYCLE_HELLO_WAIT_SECONDS
    assert first.frames == ["ctl.hello"] and not second.frames
    session.close()


def test_create_session_recycles_through_the_platform_wire(monkeypatch):
    """Every reopen comes from the platform: on Windows, virtual ports (MidiControl's
    default) raise in WinMM."""
    silent, live = FakeControl(hello=None), FakeControl(hello=HELLO)
    silent.close = lambda: None
    session = create_session(platform=_TwoControlPlatform(silent, live))
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)

    assert session._ensure_hello() is HELLO
    assert session.control is live


def test_create_session_ignores_a_missing_project_override(monkeypatch, tmp_path):
    missing = tmp_path / "not-created.flp"
    monkeypatch.setenv("FLMCP_AGENT_PROJECT", str(missing))

    session = create_session(platform=FakePlatform(FakeControl(hello=HELLO)))

    assert session.project is None


def test_project_key_is_a_single_safe_component():
    """The raw project path as a key was a live bug: pathlib's join replaces
    the base on an absolute right-hand side, pointing the store at the .flp."""
    from fl_mcp.session.facade import _project_key

    key = _project_key(Path("/Users/someone/Documents/FLMCP Agent.flp"))
    assert "/" not in key and "\\" not in key
    assert key.startswith("FLMCP Agent-")
    assert _project_key(None) == "default"
    # stable across calls, distinct across paths
    assert key == _project_key(Path("/Users/someone/Documents/FLMCP Agent.flp"))
    assert key != _project_key(Path("/elsewhere/FLMCP Agent.flp"))


def test_project_dir_rejects_path_separators():
    from fl_mcp.fl import paths

    with pytest.raises(ValueError):
        paths.project_dir("/absolute/path.flp")


# --- the hello probe and its self-heal ---------------------------------------


def test_matching_controller_hello_does_not_warn(caplog):
    session, _ = make_session(control=FakeControl(hello=HELLO))

    assert session._ensure_hello() is HELLO
    assert HELLO.script_ver == CONTROLLER_PROTOCOL_VERSION
    assert "controller protocol version mismatch" not in caplog.text


def test_stale_controller_hello_warns_once(caplog):
    stale_hello = HELLO.model_copy(update={"script_ver": "0.0.0"})
    session, _ = make_session(control=FakeControl(hello=stale_hello))

    assert session._ensure_hello() is stale_hello
    assert session._ensure_hello() is stale_hello
    assert caplog.text.count("controller protocol version mismatch") == 1
    assert CONTROLLER_PROTOCOL_VERSION in caplog.text


def test_a_stale_controller_is_sent_nothing_until_a_matching_one_says_hello():
    """Issue #320: a controller before 0.2.9 answered on FL's MIDI thread and froze FL (#328),
    and an engine upgraded without rerunning fl-mcp-install kept driving it. A controller this
    server does not match is sent nothing past the liveness ping, so the error names the fix;
    once a matching controller says hello, requests go through again."""
    stale_hello = HELLO.model_copy(update={"script_ver": "0.2.5"})
    control = FakeControl(
        hello=stale_hello,
        handlers={"state.snapshot": lambda args: {}, "channels.selectedChannel": lambda args: 0},
    )
    session, _ = make_session(control=control)

    assert session._ensure_hello() is stale_hello
    with pytest.raises(errors.ToolError) as excinfo:
        session.link.call("state.snapshot")
    assert "version 0.2.5" in excinfo.value.message and CONTROLLER_PROTOCOL_VERSION in excinfo.value.message
    assert "fl-mcp-install" in excinfo.value.fix
    assert detect_mod._selected_channel(session.link) is None  # the note lane's probe too
    assert [op for op, _ in control.calls] == ["ping", "ping"]

    control.hello = HELLO
    assert session._ensure_hello() is HELLO
    assert session.link.call("state.snapshot") == {}


def test_silent_wire_recycles_ports_when_fl_is_running(monkeypatch):
    """Live-found (2026-08-29): FL binds ports that APPEAR while it runs (~2s)
    but can miss ports that existed at launch. A silent wire with FL up must
    recycle the ports and pick up the hot-plug hello."""
    silent = FakeControl(hello=None)
    silent.closed = False
    silent.close = lambda: setattr(silent, "closed", True)
    healed = FakeControl(hello=HELLO)
    session, _ = make_session(control=silent)
    session.link._control_factory = lambda: healed
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)

    assert session._ensure_hello() is HELLO
    assert silent.closed
    assert session.control is healed


def test_an_fl_that_answered_and_stopped_is_reported_not_recycled(monkeypatch):
    """Issue #290 (box, 2026-11-02): FL froze mid-playback after answering this session, and
    every later call spent two minutes recycling ports that cannot revive it. A recycle binds
    ports an FL missed at launch; the same FL silent for a moment is busy (retryable), silent
    for STOPPED_AFTER_SECONDS it is reported stopped, and a different FL process is recycled."""
    control = FakeControl(hello=HELLO)
    session, _ = make_session(control=control)
    now = [100.0]
    session.link._clock = lambda: now[0]
    factory_calls: list[bool] = []
    session.link._control_factory = lambda: factory_calls.append(True)
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(link_mod, "fl_pids", lambda: [4242])
    assert session._ensure_hello() is HELLO

    control.handlers["ping"] = lambda args: ControlResponse(id=1, ok=False, err="no answer")
    now[0] += 5.0
    assert session._ensure_hello() is None
    assert factory_calls == [] and not session.link.stopped_answering  # busy, not frozen yet

    now[0] += link_mod.STOPPED_AFTER_SECONDS
    assert session._ensure_hello() is None
    assert factory_calls == [] and session.link.stopped_answering
    assert "stopped answering" in session.not_answering("ctl.save", 8.0, "nothing was saved").message

    healed = FakeControl(hello=HELLO)
    session.link._control_factory = lambda: healed
    monkeypatch.setattr(link_mod, "fl_pids", lambda: [5151])  # FL was restarted
    assert session._ensure_hello() is HELLO
    assert session.control is healed and not session.link.stopped_answering


def test_with_several_fl_processes_the_link_recycles_as_before(monkeypatch):
    """docs/34: one machine may run several FLs; which one answered is then unknown."""
    control = FakeControl(hello=HELLO)
    session, _ = make_session(control=control)
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(link_mod, "fl_pids", lambda: [4242, 5151])
    monkeypatch.setattr(link_mod, "RECYCLE_HELLO_WAIT_SECONDS", 0.0)
    assert session._ensure_hello() is HELLO
    control.handlers["ping"] = lambda args: ControlResponse(id=1, ok=False, err="no answer")
    reopened: list[bool] = []
    session.link._control_factory = lambda: (reopened.append(True), FakeControl(hello=None))[1]

    session._ensure_hello()
    assert reopened == [True] and not session.link.stopped_answering


def test_silent_wire_does_not_recycle_when_fl_is_closed(monkeypatch):
    silent = FakeControl(hello=None)
    calls: list[bool] = []
    session, _ = make_session(control=silent)
    session.link._control_factory = lambda: calls.append(True)
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: False)

    assert session._ensure_hello() is None
    assert calls == []


def test_recycle_is_rate_limited_but_never_refuses_the_first(monkeypatch):
    """An FL that is running but genuinely unconfigured must cost one recycle
    wait per interval, not one per tool call. The FIRST recycle is never
    refused, even 5s after host boot: a 0.0 "never recycled" sentinel read as
    "recycled at boot" and silently skipped it on freshly booted hosts."""
    clock = FakeClock(now=5.0)
    factory_calls: list[float] = []

    def factory():
        factory_calls.append(clock())
        return FakeControl(hello=None)

    link = ControlLink(FakeControl(hello=None), factory=factory, clock=clock, sleep=clock.sleep)
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(link_mod, "RECYCLE_HELLO_WAIT_SECONDS", 0.0)

    assert link.hello() is None
    assert link.hello() is None  # immediately again - inside the interval
    assert factory_calls == [5.0]
    clock.now += link_mod.RECYCLE_MIN_INTERVAL_SECONDS
    assert link.hello() is None
    assert factory_calls == [5.0, 35.0]


def test_recycle_hello_failure_is_logged(monkeypatch, caplog):
    """A hot-plug rebind that never receives hello degrades, but is never silent."""
    silent = FakeControl(hello=None)
    session, _ = make_session(control=silent)
    session.link._control_factory = lambda: FakeControl(hello=None)
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(link_mod, "RECYCLE_HELLO_WAIT_SECONDS", 0.0)

    with caplog.at_level("ERROR"):
        assert session._ensure_hello() is None

    assert any("FL did not answer hello" in record.message for record in caplog.records)


def test_recycle_retries_hello_until_fl_finishes_booting(monkeypatch, caplog):
    """A cold FL boot must not leave a session disconnected after one hello race."""

    class DelayedHello(FakeControl):
        def __init__(self):
            super().__init__(hello=HELLO)
            self.attempts = 0
            self.timeouts: list[float] = []

        def await_hello(self, timeout=5.0):
            self.attempts += 1
            self.timeouts.append(timeout)
            if self.attempts < 3:
                raise errors.control_plane_unavailable("ctl.hello", timeout)
            return HELLO

    delayed = DelayedHello()
    clock = FakeClock()
    link = ControlLink(FakeControl(hello=None), factory=lambda: delayed, clock=clock, sleep=clock.sleep)
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)

    with caplog.at_level("INFO"):
        assert link.hello() is HELLO

    assert delayed.attempts == 3
    assert delayed.timeouts == [1.0, 2.0, 4.0]
    assert clock.sleeps == [1.0, 2.0]
    assert sum("awaiting FL hello after port recycle" in r.message for r in caplog.records) == 3
    assert not any(r.levelname == "ERROR" for r in caplog.records)


def test_sticky_hello_is_not_trusted_without_a_live_ping(monkeypatch):
    """After FL dies, the wire still holds its last hello - trusting it routed
    live ops into a void (dogfood A12). A dead ping must read as disconnected."""

    class DeadWire(FakeControl):
        def send_request(self, op, args=None, kwargs=None, timeout=2.0):
            return ControlResponse(id=1, ok=False, err="no response")

    session, _ = make_session(control=DeadWire(hello=HELLO))
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: False)

    assert session._ensure_hello() is None


def test_reload_reconnects_the_wire_fresh(monkeypatch, tmp_path):
    """Our own reload kills FL and the old ports; a fresh wire after the
    relaunch hits FL's reliable hot-plug bind and must replace the dead one."""
    live_untargeted_bridge(monkeypatch, tmp_path)  # notes need a Bridge; the file lane serves this one
    monkeypatch.setattr(flp, "write_notes", lambda path, notes, *, pattern, channel, mode: list(notes))
    monkeypatch.setattr(lifecycle_mod, "fl_process_running", lambda: False)  # skip the pkill branch
    monkeypatch.setattr(lifecycle_mod, "launch_fl", lambda project: None)
    monkeypatch.setattr(link_mod, "FL_BOOT_TIMEOUT_SECONDS", 0.0)  # no FL to settle on
    old = FakeControl(hello=HELLO)
    fresh = FakeControl(hello=HELLO)
    project = tmp_path / "agent.flp"
    shutil.copyfile(FIVE_CHANNEL_PROJECT, project)
    session, _ = make_session(control=old, transport=FakeSpool(), project=project)
    session.link._control_factory = lambda: fresh
    session.link._last_recycle = 12345.0

    session.write_notes(TARGET, NOTES, "merge")

    assert old.closed and session.control is fresh
    assert session.link._last_recycle == float("-inf")


# --- settle after reload (issue #47 / experiment E7) --------------------------


def test_session_wire_has_one_owner():
    for path in Path(link_mod.__file__).parent.rglob("*.py"):
        if path == Path(link_mod.__file__):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr == "send_request":
                pytest.fail(f"{path.name}:{node.lineno} bypasses ControlLink")


def test_channel_probe_cannot_follow_a_controller_switch():
    class Switched(FakeControl):
        def send_request(self, op, args=None, kwargs=None, timeout=2.0):
            if op != "ping":
                self.hello = HELLO.model_copy(update={"controller_id": "2" * 32})
            return super().send_request(op, args, kwargs, timeout)

    control = Switched(hello=HELLO, handlers={"channels.selectedChannel": lambda _: 0})
    assert detect_mod._selected_channel(ControlLink(control, lambda: control)) is None
    assert control.frames == ["ping", "ctl.bound"]


@pytest.mark.parametrize("invalid", [True, False, 1.5, "2", -1, None])
def test_channel_probe_rejects_invalid_channel(invalid):
    control = FakeControl(hello=HELLO, handlers={"channels.selectedChannel": lambda _: invalid})
    assert detect_mod._selected_channel(ControlLink(control, lambda: control)) is None


def test_channel_probe_does_not_retry_even_on_explicit_refusal():
    control = FakeControl(hello=HELLO, handlers={"channels.selectedChannel": lambda _: UNSAFE})
    assert detect_mod._selected_channel(ControlLink(control, lambda: control)) is None
    assert control.frames == ["ping", "ctl.bound"]


def test_settle_returns_once_snapshot_answers(monkeypatch):
    busy = ControlResponse(id=1, ok=False, err="loading")
    answers = iter([busy, busy, ControlResponse(id=1, ok=True)])
    control = FakeControl(hello=HELLO, handlers={"state.snapshot": lambda args: next(answers)})
    session, _ = make_session(control=control)
    monkeypatch.setattr(link_mod, "SETTLE_POLL_SECONDS", 0.0)
    session.link.settle()
    snapshot_calls = [c for c in control.calls if c[0] == "state.snapshot"]
    assert len(snapshot_calls) == 3
    # A refused snapshot invalidates cached liveness before the next poll.
    assert control.frames == ["ping", "ctl.bound"] * 3


def test_settle_times_out_quietly_when_fl_never_answers(monkeypatch, caplog):
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: False)
    control = FakeControl(handlers={})  # no controller even answers hello
    session, _ = make_session(control=control)
    monkeypatch.setattr(link_mod, "SETTLE_POLL_SECONDS", 0.0)
    monkeypatch.setattr(link_mod, "FL_BOOT_TIMEOUT_SECONDS", 0.05)
    session.link.settle()  # must not raise: the reload itself succeeded
    assert any("settle" in r.message for r in caplog.records)


# --- transient FL refusals are absorbed by the link ---------------------------

UNSAFE = ControlResponse(id=1, ok=False, err="RuntimeError: Operation unsafe at current time")


def _flaky(failures: list[ControlResponse | Exception], answer: object) -> Any:
    """A controller handler that fails with each scripted failure in turn, then answers."""
    pending = list(failures)

    def handler(args: list[Any]) -> object:
        if pending:
            failure = pending.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        return answer

    return handler


def _link(handlers: dict[str, Any]) -> tuple[ControlLink, FakeControl, FakeClock]:
    clock = FakeClock()
    control = FakeControl(hello=HELLO, handlers=handlers)
    return ControlLink(control, factory=lambda: control, clock=clock, sleep=clock.sleep), control, clock


def test_an_unsafe_refusal_is_retried_with_backoff_until_fl_takes_it():
    """FL's 'unsafe at current time' applied nothing, so the engine retries it
    and the caller never sees the hiccup (owner, 2026-10-18)."""
    link, control, clock = _link({"state.snapshot": _flaky([UNSAFE, UNSAFE], "snap")})
    assert link.call("state.snapshot") == "snap"
    assert [op for op, _ in control.calls] == ["state.snapshot"] * 3
    assert clock.sleeps == list(link_mod.TRANSIENT_RETRY_DELAYS[:2])


def test_a_busy_wire_is_retried_because_the_request_was_never_sent():
    busy = errors.control_plane_busy("mixer.getCurrentTempo", 2.0)
    link, control, clock = _link({"mixer.getCurrentTempo": _flaky([busy], 120_000)})
    assert link.call("mixer.getCurrentTempo") == 120_000
    assert len(control.calls) == 2 and clock.sleeps == [link_mod.TRANSIENT_RETRY_DELAYS[0]]


def test_retries_are_bounded_and_then_one_plain_error_surfaces():
    link, control, clock = _link({"general.undo": lambda args: UNSAFE})
    with pytest.raises(errors.ToolError) as excinfo:
        link.command("general.undo")
    assert excinfo.value.category == "operation_unsafe"
    assert excinfo.value.fix == "Retry it in a few seconds."
    assert len(control.calls) == len(link_mod.TRANSIENT_RETRY_DELAYS) + 1
    assert clock.sleeps == list(link_mod.TRANSIENT_RETRY_DELAYS)
    assert sum(clock.sleeps) < 10, "bounded: a model waits seconds, not minutes"


def test_a_timeout_is_never_retried_because_fl_may_still_apply_it():
    """Issue #47: a parked call can land late, so repeating it could apply twice."""
    timeout = errors.control_plane_unavailable("mixer.setCurrentTempo", 8.0)
    link, control, clock = _link({"mixer.setCurrentTempo": _flaky([timeout], None)})
    with pytest.raises(errors.ToolError) as excinfo:
        link.call("mixer.setCurrentTempo", [100, 1])
    assert excinfo.value.category == "control_plane_unavailable"
    assert len(control.calls) == 1 and clock.sleeps == []


def test_a_real_refusal_is_not_retried():
    boom = ControlResponse(id=1, ok=False, err="TypeError: bad argument")
    link, control, clock = _link({"channels.getChannelName": lambda args: boom})
    with pytest.raises(errors.ToolError) as excinfo:
        link.call("channels.getChannelName", [99])
    assert excinfo.value.category == "fl_api_error"
    assert len(control.calls) == 1 and clock.sleeps == []


def test_a_composite_an_older_controller_lacks_says_to_rerun_the_installer():
    """A server update adds composites (state.peaks, #317) that a controller installed by
    an older release refuses as unknown; the error says how to fix it, not "check the arguments"."""
    old = ControlResponse(id=1, ok=False, err="unknown composite op 'state.peaks'")
    link, control, _ = _link({"state.peaks": lambda args: old})
    with pytest.raises(errors.ToolError) as excinfo:
        link.call("state.peaks", [[0, 1]])
    assert excinfo.value.category == "fl_api_error"
    assert "older than this server" in excinfo.value.message and "fl-mcp-install" in excinfo.value.fix
    assert len(control.calls) == 1


def test_a_channel_is_always_fls_global_index_never_the_filter_groups():
    """With a channel rack filter group active, FL counts an unflagged index within the
    group (Lane A, 2026-11-04); every channel op gets FL's global-index flag."""
    link, control, _ = _link({"channels.getChannelName": lambda args: "Bass", "plugins.getParamValue": lambda args: 0.5,
                              "mixer.getTrackName": lambda args: "Drums"})

    link.call("channels.getChannelName", [3])
    link.call("plugins.getParamValue", [0, 3, -1])
    link.call("mixer.getTrackName", [3])

    assert control.calls == [
        ("channels.getChannelName", [3, 1]), ("plugins.getParamValue", [0, 3, -1, 1]), ("mixer.getTrackName", [3])
    ]
    with pytest.raises(ValueError, match="2 arguments before its global-index flag"):
        link.call("channels.getChannelVolume", [3])  # a short call would put the flag in mode's place
    assert len(control.calls) == 3


def test_a_value_string_takes_its_flag_after_the_slot():
    """FL's getParamValueString is (paramIndex, index, slotIndex, useGlobalIndex): live on FL
    2026, a fifth argument raised "function takes at most 4 arguments (5 given)"."""
    link, control, _ = _link({"plugins.getParamValueString": lambda args: "-35.4dB"})

    assert link.call("plugins.getParamValueString", [8, 17, 0]) == "-35.4dB"
    assert control.calls == [("plugins.getParamValueString", [8, 17, 0, 1])]


def test_set_tempo_lands_through_a_transient_refusal():
    """The whole session path: the model's set_tempo returns FL's tempo, not an error."""
    tempo = {"value": 130_000}
    attempts: list[list[Any]] = []

    def set_tempo(args: list[Any]) -> ControlResponse | None:
        attempts.append(args)
        if len(attempts) == 1:
            return UNSAFE
        tempo["value"] = round(args[0] * 1000)
        return None

    control = FakeControl(
        hello=HELLO,
        handlers={"mixer.setCurrentTempo": set_tempo, "mixer.getCurrentTempo": lambda args: tempo["value"]},
    )
    session, _ = make_session(control=control)
    assert session.set_tempo(100.0) == 100.0
    assert len(attempts) == 2


def test_a_busy_wire_that_waits_out_each_timeout_is_bounded_by_the_window():
    """A busy answer comes only after the call waited its whole timeout for the
    wire, so retries are bounded by elapsed time, not attempts: a model waits
    seconds, never a minute (review of this change, 2026-10-18)."""
    clock = FakeClock()

    def held(args: list[Any]) -> object:
        clock.now += 2.0  # the lock wait a busy wire costs a 2 s read
        raise errors.control_plane_busy("mixer.getCurrentTempo", 2.0)

    control = FakeControl(hello=HELLO, handlers={"mixer.getCurrentTempo": held})
    link = ControlLink(control, factory=lambda: control, clock=clock, sleep=clock.sleep)
    started = clock.now
    with pytest.raises(errors.ToolError) as excinfo:
        link.call("mixer.getCurrentTempo")
    assert excinfo.value.category == "control_plane_busy"
    assert len(control.calls) == 3
    assert clock.now - started <= link_mod.TRANSIENT_RETRY_WINDOW_SECONDS + 2.0


class VirtualPorts(FakeControl):
    """FL can announce, answer once and go silent as the MIDI ports rebind."""

    announces_hello = True

    def __init__(self, clock, *answers):
        super().__init__(hello=HELLO)
        self.clock = clock
        self.answers = iter(answers)

    def send_request(self, op, args=None, kwargs=None, timeout=2.0):
        if op == "ctl.hello":
            answer = next(self.answers, None)
            self.frames.append(op)
            if answer is None:
                self.clock.sleep(timeout)
                raise errors.control_plane_unavailable(op, timeout)
            return ControlResponse(id=1, ok=True, ret=answer.model_dump(mode="json"))
        return super().send_request(op, args, kwargs, timeout)


@pytest.mark.parametrize("prewarm", [False, True])
@pytest.mark.parametrize("fault", ["rebind", "changed_host", "silent", "lost_tempo"])
def test_first_tempo_through_session_factory(tmp_path, monkeypatch, prewarm, fault):
    live_untargeted_bridge(monkeypatch, tmp_path)
    spool = FakeSpool({"ping": SpoolResponse(id=0, ok=True, op="ping")})
    monkeypatch.setattr(facade_mod, "Transport", lambda _: spool)
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(link_mod, "fl_pids", lambda: [413])
    clock = FakeClock()
    last = HELLO.model_copy(update={"controller_id": "2" * 32}) if fault == "changed_host" else HELLO
    wire = VirtualPorts(clock, HELLO, None, HELLO, None if fault == "silent" else last)

    def tempo(_):
        if fault == "lost_tempo":
            raise errors.control_plane_unavailable("mixer.getCurrentTempo", 1)
        return 120000

    wire.handlers["mixer.getCurrentTempo"] = tempo
    session = create_session(platform=FakePlatform(wire), prewarm=prewarm)
    session.link._clock, session.link._sleep = clock, clock.sleep
    try:
        assert [op for op, _ in spool.sent] == (["ping"] if prewarm else [])
        assert wire.frames == []
        if fault == "rebind":
            assert session.tempo() == 120
        else:
            with pytest.raises(errors.ToolError):
                session.tempo()
        # No early channel query, no delivery on ambiguous identity, no
        # replay after a lost reply, no help from a preceding doctor call.
        expected = ["mixer.getCurrentTempo"] if fault in ("rebind", "lost_tempo") else []
        assert [op for op, _ in wire.calls] == expected
        assert wire.frames.count("ctl.bound") == len(expected)
    finally:
        session.close()


@pytest.mark.parametrize("op", ["ctl.save", "state.snapshot"])
def test_cold_dispatch_under_combined_faults(monkeypatch, op):
    """Each of two announcements precedes four replies with eight possible outcomes each.
    Only the prefix through the first matching pair can affect this operation."""
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(link_mod, "fl_pids", lambda: [413])
    events = {
        "match": HELLO,
        "trial": HELLO.model_copy(update={"fl_ver": "Trial"}),
        "loss": None,
        "process": HELLO.model_copy(update={"fl_pid": 414}),
        "controller": HELLO.model_copy(update={"controller_id": "2" * 32}),
        "build": HELLO.model_copy(update={"fl_version": (26, 2, 2, 5735)}),
        "protocol": HELLO.model_copy(update={"script_ver": "0.2.11"}),
        "missing": HELLO.model_copy(update={"controller_id": None}),
    }
    valid = {"match", "trial"}
    for replies in product(events, repeat=4):
        end = next((i for i in range(2, 5) if set(replies[i - 2:i]) <= valid), None)
        for initial in valid:
            seen = {initial, *replies[:end]}
            allowed = end is not None and seen <= valid | {"loss"} and (op != "ctl.save" or "trial" not in seen)

            clock = FakeClock(0)
            wire = VirtualPorts(clock, *(events[r] for r in replies))
            wire.hello = events[initial]
            wire.handlers["state.snapshot"] = lambda _: {}
            link = ControlLink(wire, lambda: pytest.fail("unexpected recycle"), clock=clock, sleep=clock.sleep)
            try:
                if op == "ctl.save":
                    link.confirm_host()
                    ok = link.request(op, timeout=1).ok
                else:
                    ok = link.probe(op) is not None
            except errors.ToolError:
                ok = False
            assert ok == allowed, (initial, replies)
            assert [name for name, _ in wire.calls] == ([op] if allowed else []), (initial, replies)
            assert wire.frames.count("ctl.bound") == int(allowed)
            assert clock() <= link_mod.LIVE_ANSWER_SECONDS


@pytest.mark.parametrize("entry", ["read", "write", "recycle", "reconnect"])
def test_virtual_ports_settle_before_first_operation(monkeypatch, entry):
    clock = FakeClock()
    wire = VirtualPorts(clock, HELLO, None, None, None, HELLO, HELLO, HELLO)
    first = FakeControl() if entry in ("recycle", "reconnect") else wire
    link = ControlLink(first, lambda: wire, clock=clock, sleep=clock.sleep)
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)
    if entry == "reconnect":
        link.reconnect()
    if entry == "write":
        assert link.confirm_host() == HELLO
    else:
        assert link.hello() == HELLO
    assert wire.frames == ["ctl.hello"] * 6
    assert clock() - 5 < link_mod.LIVE_ANSWER_SECONDS
    assert link.confirm_host() == HELLO
    assert wire.frames == ["ctl.hello"] * 7  # only one fresh identity check once settled


@pytest.mark.parametrize("delta", [
    {"controller_id": "2" * 32}, {"fl_version": (26, 2, 2, 5735)}, {"fl_pid": 414},
    {"script_ver": "0.2.11"}, {"controller_id": None},
])
def test_cold_virtual_port_cannot_switch_identity(delta):
    clock = FakeClock()
    wire = VirtualPorts(clock, HELLO, HELLO.model_copy(update=delta))
    link = ControlLink(wire, lambda: pytest.fail("changed identity recycled"), clock=clock, sleep=clock.sleep)
    with pytest.raises(errors.ToolError) as refused:
        link.confirm_host()
    assert refused.value.category == ("fl_api_error" if "script_ver" in delta else "unsupported_fl_build")
    assert wire.frames == ["ctl.hello", "ctl.hello"]
    assert link.project_session(413, "epoch") is None


def test_cold_virtual_port_never_trusts_a_lone_reply_or_extends_deadline(monkeypatch):
    clock = FakeClock(0)
    wire = VirtualPorts(clock, HELLO)
    link = ControlLink(wire, lambda: wire, clock=clock, sleep=clock.sleep)
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: False)
    assert link.hello(recycle_limit=1) is None
    assert 0 < clock() <= 1
    assert set(wire.frames) == {"ctl.hello"}


@pytest.mark.parametrize("version", [(26, 1, 5, 5384), (99, 0, 0, 1)])
def test_the_first_hello_fixes_the_version_until_a_reconnect(version):
    """A read's hello binds it: an edit never adopts whatever answers later."""
    first = HELLO.model_copy(update={"fl_version": version})
    wire, fresh = FakeControl(hello=first), FakeControl()
    link = ControlLink(wire, lambda: fresh)
    assert link.hello() == first and link.fl_version == version
    assert link.confirm_host() == first
    wire.hello = fresh.hello = first.model_copy(update={"fl_version": (*version[:3], version[3] + 1)})
    with pytest.raises(errors.ToolError) as refused:
        link.confirm_host()
    assert refused.value.category == "unsupported_fl_build"
    link.reconnect()
    assert link.fl_version is None
    assert link.confirm_host() == fresh.hello


@pytest.mark.parametrize("when", ["announcement", "first", "second"])
def test_transient_trial_hello_vetoes_a_cold_save(when):
    clock = FakeClock()
    trial = HELLO.model_copy(update={"fl_ver": "Trial"})
    wire = VirtualPorts(clock, trial if when == "first" else HELLO, trial if when == "second" else HELLO)
    if when == "announcement":
        wire.hello = trial
    link = ControlLink(wire, lambda: wire, clock=clock, sleep=clock.sleep)
    link.confirm_host()
    with pytest.raises(errors.ToolError) as refused:
        link.request("ctl.save", timeout=1)
    assert refused.value.category == "fl_trial_unsupported"
    assert wire.frames == ["ctl.hello", "ctl.hello"]


def test_direct_cold_read_checks_ports_and_does_not_replay_a_missing_reply():
    clock = FakeClock()
    wire = VirtualPorts(clock, HELLO, None, HELLO, HELLO)

    def dropped(_):
        raise errors.control_plane_unavailable("state.mixer", 1)

    wire.handlers["state.mixer"] = dropped
    link = ControlLink(wire, lambda: wire, clock=clock, sleep=clock.sleep)
    with pytest.raises(errors.ToolError, match="did not answer"):
        link.call("state.mixer", timeout=1)
    assert wire.frames == ["ctl.hello"] * 4 + ["ctl.bound"]


def test_initial_virtual_port_waits_for_fl_before_forcing_a_rebind(monkeypatch):
    clock = FakeClock(0)

    class Binding(VirtualPorts):
        def await_hello(self, timeout=5.0):
            # Measured prewarm sequence: FL announces after the 200 ms probe.
            clock.sleep(min(0.35, timeout))
            if clock() < 0.35:
                raise errors.control_plane_unavailable("hello", timeout)
            return HELLO

    wire = Binding(clock, HELLO, HELLO)
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)
    link = ControlLink(wire, lambda: pytest.fail("destroyed binding ports"), clock=clock, sleep=clock.sleep)
    assert link.hello() == HELLO
    assert not wire.closed
    assert link.hello() == HELLO
    assert wire.frames == ["ctl.hello", "ctl.hello"]


def test_cold_ports_do_not_spend_remaining_budget_on_a_packet_sent_during_rebind():
    clock = FakeClock(0)
    wire = VirtualPorts(clock, HELLO, *([None] * 6), HELLO, HELLO)
    link = ControlLink(wire, lambda: wire, clock=clock, sleep=clock.sleep)
    assert link.hello() == HELLO
    assert clock() < 2


def test_trace_retains_bounded_steps_and_cannot_modify_the_session(monkeypatch):
    clock = FakeClock()
    wire = VirtualPorts(clock, None, HELLO, HELLO)
    wire.handlers["private"] = lambda _: "secret"
    link = ControlLink(wire, lambda: wire, clock=clock, sleep=clock.sleep)
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)
    assert link.hello() == HELLO
    assert [(s["phase"], s["result"]) for s in link.diagnostics()] == [
        ("attach", "reply"), ("settle", "unavailable"), ("settle", "reply"), ("settle", "reply")
    ]
    for _ in range(40):
        assert link.call("private", ["private"]) == "secret"
    steps = link.diagnostics()
    assert len(steps) == 24
    assert "private" not in str(steps) and "secret" not in str(steps)
    steps[-1]["phase"] = "changed"
    assert link.diagnostics()[-1]["phase"] == "request"


def test_quoted_refusal_does_not_authorize_a_second_edit():
    failure = ControlResponse(id=1, ok=False, err="Applied. Readback raised Operation unsafe at current time")
    link, control, clock = _link({"general.undo": _flaky([failure], None)})
    with pytest.raises(errors.ToolError) as refused:
        link.command("general.undo")
    assert refused.value.category == "fl_api_error"
    assert len(control.calls) == 1 and not clock.sleeps


def test_nonretryable_broker_refusal_is_final():
    error = errors.ToolError("control_plane_busy", "busy", "check the song", retryable=False)
    link, control, clock = _link({"general.undo": _flaky([error], None)})
    with pytest.raises(errors.ToolError) as refused:
        link.command("general.undo")
    assert refused.value is error and len(control.calls) == 1 and not clock.sleeps
