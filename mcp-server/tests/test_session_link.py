"""The wire link and the session factory: hello/ping liveness, hot-plug
self-heal, and create_session."""

from __future__ import annotations

import ast
from itertools import product
from pathlib import Path
from typing import Any

import pytest
from session_fakes import (
    HELLO,
    NOW,
    FakeControl,
    FakePlatform,
    FakeSpool,
    linked,
    live_untargeted_bridge,
    make_session,
    unproved,
)

from fl_mcp import __version__, errors
from fl_mcp.controller_version import CONTROLLER_BUILD, CONTROLLER_PROTOCOL_VERSION
from fl_mcp.core.carriers.wire import ControlUnavailable
from fl_mcp.schemas import ControlResponse, SpoolResponse
from fl_mcp.session import FLSession, create_session
from fl_mcp.session import facade as facade_mod
from fl_mcp.session import link as link_mod
from fl_mcp.session.link import ControlLink

pytestmark = pytest.mark.usefixtures("known_install")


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
    assert session.control is None, "the wire opens when something first needs it"
    assert session.link.wire() is fake
    assert "/" not in session.store.project_key


class _TwoControlPlatform(FakePlatform):
    """Hands out a silent wire first, then a live one: what a recycle reopens."""

    def __init__(self, first: FakeControl, then: FakeControl) -> None:
        super().__init__(first)
        self._queue = [first, then]

    def control_factory(self, root=None):
        return lambda: self._queue.pop(0)


@pytest.mark.parametrize("initial", [None, HELLO], ids=["silent", "lost-after-hello"])
def test_doctor_probes_once_without_spending_the_cold_boot_budget(monkeypatch, initial):
    # A running Bridge with silent MIDI used to recycle once in prewarm and
    # again in doctor, outlasting Desktop's 190 second process timeout.
    monkeypatch.setattr(FLSession, "prewarm", lambda self: pytest.fail("second probe"))
    first, second = FakeControl(hello=initial), FakeControl()

    def lose_wire(_args):
        if first.hello is not None and first.frames == ["ctl.hello"]:
            return HELLO.model_dump(mode="json")
        first.hello = None
        raise errors.control_plane_unavailable("ctl.hello", link_mod.LIVE_ANSWER_SECONDS)

    first.handlers["ctl.hello"] = lose_wire
    session = create_session(platform=_TwoControlPlatform(first, second), prewarm=False)
    clock = FakeClock(now=0.0)
    session.link._clock, session.link._sleep = clock, clock.sleep
    # With several hosts one answer cannot rule out a later hot-plug.
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413, 414])
    report = session.doctor()
    if initial is not None:
        assert first.frames == ["ctl.hello", "ctl.hello"]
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
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413, 414])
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
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413, 414])

    assert session._ensure_hello() == HELLO
    assert session.control is live


def test_create_session_ignores_a_missing_project_override(monkeypatch, tmp_path):
    missing = tmp_path / "not-created.flp"
    monkeypatch.setenv("FLMCP_AGENT_PROJECT", str(missing))

    session = create_session(platform=FakePlatform(FakeControl(hello=HELLO)))

    assert session.project is None



def test_project_dir_rejects_path_separators():
    from fl_mcp.fl import paths

    with pytest.raises(ValueError):
        paths.project_dir("/absolute/path.flp")


# --- the hello probe and its self-heal ---------------------------------------


def test_matching_controller_hello_does_not_warn(caplog):
    session, _ = make_session(control=FakeControl(hello=HELLO))

    assert session._ensure_hello() == HELLO
    assert HELLO.script_build == CONTROLLER_BUILD
    assert errors.STALE_CONTROLLER not in caplog.text


def test_stale_controller_hello_warns_once(caplog):
    stale_hello = HELLO.model_copy(update={"script_ver": "0.0.0", "script_build": None})
    session, _ = make_session(control=FakeControl(hello=stale_hello))

    assert session._ensure_hello() == stale_hello
    assert session._ensure_hello() == stale_hello
    assert caplog.text.count(errors.STALE_CONTROLLER) == 1
    assert CONTROLLER_PROTOCOL_VERSION in caplog.text


@pytest.mark.parametrize("stale", [
    {"script_ver": "0.2.5", "script_build": None}, {"script_build": "0" * 64},
], ids=["an older release", "another build of this version"])
def test_a_stale_controller_is_sent_nothing_until_a_matching_one_says_hello(stale):
    """Issue #320: a controller before 0.2.9 answered on FL's MIDI thread and froze FL (#328),
    and an engine upgraded without rerunning fl-mcp-install kept driving it. A controller this
    server does not match is only asked which script it is, so the error names the fix;
    once a matching controller says hello, requests go through again."""
    stale_hello = HELLO.model_copy(update=stale)
    control = FakeControl(
        hello=stale_hello,
        handlers={"state.snapshot": lambda args: {}},
    )
    session, _ = make_session(control=control)

    assert session._ensure_hello() == stale_hello
    with pytest.raises(errors.ToolError) as excinfo:
        session.link.call("state.snapshot")
    assert excinfo.value.message == f"{errors.STALE_CONTROLLER}, so nothing was sent to it."
    assert f"--from fl-studio-agent=={__version__} fl-mcp-install`" in excinfo.value.fix
    assert set(control.frames) == {"ctl.hello"}

    control.hello = HELLO
    assert session._ensure_hello() == HELLO
    assert session.link.call("state.snapshot") == {}


@pytest.mark.parametrize("first", [
    lambda session: session.link.confirm_host(), lambda session: session.link.call("state.snapshot"),
], ids=["an edit", "a read"])
@pytest.mark.parametrize("loaded", ["in the same FL", "in a new FL", "in a new FL on new ports"])
def test_fl_is_asked_again_after_its_script_was_refused(monkeypatch, first, loaded):
    """Found live on FL 26.1.6 (2026-12-28): FL had loaded the new script, as the refusal told the user to
    make it, and the engine went on refusing. The carrier keeps the first greeting, so only an answer
    asked for now says which script FL runs."""
    old = HELLO.model_copy(update={"script_ver": "0.2.13", "script_build": None})
    snapshot = {"state.snapshot": lambda args: {}}
    control = FakeControl(hello=old, handlers=dict(snapshot))
    control.await_hello = lambda timeout=5.0: old  # what BrokerControl keeps for as long as this FL runs
    control.handlers["ctl.hello"] = lambda args: control.hello.model_dump(mode="json")
    control.announces_hello = True  # as the shipped carrier does
    session, _ = make_session(control=control)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [control.pid])
    session.link._clock = clock = FakeClock(now=100.0)

    for _ in range(2):  # refused for as long as it is so
        with pytest.raises(errors.ToolError, match=errors.STALE_CONTROLLER):
            first(session)
    assert set(control.frames) <= {"ctl.hello"}  # and sent nothing else

    pid = control.pid if loaded == "in the same FL" else control.pid + 1
    new = HELLO.model_copy(update={"controller_id": "2" * 32, "fl_pid": pid})
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [pid])
    if loaded == "in a new FL on new ports":
        control.handlers["ctl.hello"] = _silence  # BrokerControl refuses a process that has ended
        fresh = FakeControl(hello=new, handlers=dict(snapshot))
        fresh.pid = pid
        session.link._control_factory = lambda: fresh
    else:
        control.hello, control.pid = new, pid
    first(session)
    clock.now += 3600  # the kept greeting is read again once the last answer is old
    assert session._ensure_hello().script_build == CONTROLLER_BUILD
    first(session)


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
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413, 414])

    assert session._ensure_hello() == HELLO
    assert silent.closed
    assert session.control is healed


def _silence(args):
    raise errors.control_plane_unavailable("ctl.hello", 0)


def test_an_fl_that_answered_and_stopped_is_reported_not_recycled(monkeypatch):
    """Issue #290 (box, 2026-11-02): FL froze mid-playback after answering this session, and
    every later call spent two minutes waiting for it to start. On the engine's own ports the
    same FL silent for a moment is busy (retryable), silent for STOPPED_AFTER_SECONDS it is
    reported stopped, and a different FL process is recycled."""
    control = FakeControl(hello=HELLO)
    session, _ = make_session(control=control)
    now = [100.0]
    session.link._clock = lambda: now[0]
    factory_calls: list[bool] = []
    session.link._control_factory = lambda: factory_calls.append(True)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [4242])
    assert session._ensure_hello() == HELLO

    control.announces_hello = True
    control.handlers["ctl.hello"] = _silence
    now[0] += 5.0
    assert session._ensure_hello() is None
    assert factory_calls == [] and not session.link.stopped_answering  # busy, not frozen yet

    now[0] += link_mod.STOPPED_AFTER_SECONDS
    assert session._ensure_hello() is None
    assert factory_calls == [] and session.link.stopped_answering
    assert "stopped answering" in session.link.not_answering("ctl.save", 8.0, "nothing was saved").message

    healed = FakeControl(hello=HELLO)
    session.link._control_factory = lambda: healed
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [5151])  # FL was restarted
    assert session._ensure_hello() == HELLO
    assert session.control is healed and not session.link.stopped_answering


def test_ports_that_restarted_under_fl_are_reopened_without_the_wait_for_a_start(monkeypatch):
    """Issue #502 (FL 26.1.6 and 26.2.3): loopMIDI restarted under a connected FL. Every call waited two
    minutes for a start that had already happened, because on ports the engine does not own nothing
    recorded that FL had answered. FL shows "Error from MIDI driver" only on its first start after an
    install; otherwise only its "Refresh device list" opens the ports again."""
    first = FakeControl(hello=HELLO)
    session, _ = make_session(control=first)
    clock = FakeClock(now=100.0)
    session.link._clock, session.link._sleep = clock, clock.sleep
    opened = [first]
    session.link._control_factory = lambda: opened.append(FakeControl(hello=None)) or opened[-1]
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [HELLO.fl_pid])
    first.pid = HELLO.fl_pid
    session.link.confirm_host()  # the only way a Windows edit or read reaches FL

    first.handlers["ctl.hello"] = first.handlers["ping"] = _silence
    clock.now += link_mod.STOPPED_AFTER_SECONDS
    for call in range(1, 3):
        began = clock()
        with pytest.raises(errors.ToolError, match="stopped answering") as excinfo:
            session.link.confirm_host()
        assert '"Error from MIDI driver"' in excinfo.value.fix and '"Refresh device list"' in excinfo.value.fix
        assert clock() - began <= link_mod.RECYCLE_HELLO_RETRY_INITIAL_SECONDS, "no wait for FL to start"
        assert opened[-2].closed and len(opened) == call + 1

    opened[-1].hello = HELLO  # FL opened its ports again
    assert session.link.confirm_host().controller_id == HELLO.controller_id
    assert not session.link.stopped_answering


def test_with_several_fl_processes_the_link_recycles_as_before(monkeypatch):
    """docs/34: one machine may run several FLs; which one answered is then unknown."""
    control = FakeControl(hello=HELLO)
    session, _ = make_session(control=control)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [4242, 5151])
    monkeypatch.setattr(link_mod, "RECYCLE_HELLO_WAIT_SECONDS", 0.0)
    assert session._ensure_hello() == HELLO
    control.handlers["ctl.hello"] = _silence
    reopened: list[bool] = []
    session.link._control_factory = lambda: (reopened.append(True), FakeControl(hello=None))[1]

    session._ensure_hello()
    assert reopened == [True] and not session.link.stopped_answering


@pytest.mark.parametrize(("running", "says"), [([4242, 5151], "More than one FL Studio is open"), ([4242], "did not answer in time")])
def test_a_new_session_says_when_several_fls_keep_it_from_choosing(monkeypatch, running, says):
    """Seen with 26.1.6 and 26.2.3 open: the advice was MIDI settings, not to close the extra FL."""
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: running)
    monkeypatch.setattr(link_mod, "RECYCLE_HELLO_WAIT_SECONDS", 0.0)
    silent = FakeControl(hello=None)
    silent.pid = None  # the wire has not chosen an FL either
    session, _ = make_session(control=silent)
    session.link._control_factory = lambda: silent

    with pytest.raises(errors.ToolError, match=says):
        session.pattern(1)


def _silent_fl(monkeypatch, *, open_for: float | None, running=(4242,), set_up: bool | None = True):
    """FL Studio open for ``open_for`` seconds, with a controller that never says a word."""
    now = 1_000_000.0
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: list(running))
    monkeypatch.setattr(link_mod, "process_started", lambda pid: None if open_for is None else now - open_for)
    monkeypatch.setattr(link_mod, "RECYCLE_HELLO_WAIT_SECONDS", 120.0)
    silent = FakeControl(hello=None)
    silent.pid = None if len(running) > 1 else running[0]
    monkeypatch.setattr(link_mod.device_plan, "open_fl_midi_ready", lambda pid: set_up)
    session, store = make_session(control=silent)
    clock = FakeClock()
    session.link._clock, session.link._sleep, session.link._wall = clock, clock.sleep, lambda: now
    session.link._control_factory = lambda: silent
    return session, store, silent, clock


@pytest.mark.parametrize("set_up", [True, False, None], ids=["set up", "not set up", "unreadable"])
@pytest.mark.parametrize("cold", [False, True], ids=["loopMIDI's ports", "the engine's own ports"])
@pytest.mark.parametrize("ask", [
    lambda link: link.confirm_host(), lambda link: link.request("mixer.setCurrentTempo", [90], timeout=8.0),
], ids=["identity", "request"])
def test_an_fl_open_for_minutes_that_never_answered_gets_one_way_back(monkeypatch, caplog, ask, cold, set_up):
    """Issue #508: 5 of 867 starts never answered and only another start of FL helped. The advice to wait and
    retry had no end."""
    session, store, silent, clock = _silent_fl(monkeypatch, open_for=180, set_up=set_up)
    silent.announces_hello = cold
    with pytest.raises(errors.ToolError) as excinfo:
        ask(session.link)

    failed = excinfo.value
    assert failed.category == "control_plane_unavailable" and not failed.retryable
    assert "open for 3 min and has not answered once" in failed.message
    assert "still starting" not in failed.fix and "Do that once" in failed.fix
    assert failed.fix.index("Refresh device list") < failed.fix.index("saves the song, closes FL Studio, ")
    assert ("runs fl-mcp-install" in failed.fix) == (set_up is False)  # a restart alone repairs no settings
    assert "trial cannot open a song it saved" in failed.fix
    assert "controller_silent" in caplog.text
    assert {op for op, _ in silent.calls} <= {"ctl.hello", "ping"}, "an edit was sent to an FL that never answered"
    assert store.writes == [] and clock() <= 5 + 120 + 8 + 8


@pytest.mark.parametrize("cold", [False, True], ids=["loopMIDI's ports", "the engine's own ports"])
@pytest.mark.parametrize("ask", [
    lambda link: link.confirm_host(), lambda link: link.request("mixer.setCurrentTempo", [90], timeout=8.0),
], ids=["identity", "request"])
@pytest.mark.parametrize("silent_first", [0, 3], ids=["held at once", "held after a silence"])
def test_an_fl_another_session_keeps_busy_is_not_called_silent_from_its_start(monkeypatch, ask, cold, silent_first):
    """A real FL opened a song for 15 s on 2026-12-30 while one session waited for it. A second session got to ask it
    nothing, and told the user to close an FL that was working."""
    session, store, control, _ = _silent_fl(monkeypatch, open_for=780)
    control.announces_hello = cold
    looks = iter(range(100))

    def await_hello(timeout=5.0):
        raise (errors.control_plane_unavailable if next(looks) < silent_first else errors.control_plane_busy)("ctl.hello", timeout)
    control.await_hello = await_hello
    with pytest.raises(errors.ToolError, match="stayed busy") as busy:
        ask(session.link)
    assert busy.value.retryable and store.writes == []

    del control.await_hello  # the fake's own: silence
    session.link._waited_at = float("-inf")
    with pytest.raises(errors.ToolError, match="has not answered once"):  # it had its two minutes to answer, and did not
        ask(session.link)


def test_a_wire_taken_between_a_new_sessions_two_questions_is_called_busy(monkeypatch):
    """A real FL that had just opened a song, 2026-12-30: a new session's greeting was answered, another session took
    the wire before its second question, and the user was told that FL did not answer and to start it again."""
    session, _, control, _ = _silent_fl(monkeypatch, open_for=780)
    control.announces_hello = True
    control.await_hello = lambda timeout=5.0: HELLO.model_copy(update={"fl_pid": 4242})

    def held(args):
        raise errors.control_plane_busy("ctl.hello", 0.2)
    control.handlers["ctl.hello"] = held
    with pytest.raises(errors.ToolError, match="stayed busy") as busy:
        session.link.request("mixer.getCurrentTempo", [], timeout=8.0)
    assert busy.value.retryable and set(control.frames) <= {"ctl.hello"}

    control.handlers["ctl.hello"] = _silence  # asked, and FL said nothing: that is not a busy wire
    with pytest.raises(errors.ToolError, match="did not answer in time"):
        session.link.request("mixer.getCurrentTempo", [], timeout=8.0)


@pytest.mark.parametrize("late", [0, 3], ids=["nothing came back", "replies came too late"])
def test_the_log_tells_an_fl_that_never_replied_from_one_whose_replies_came_late(monkeypatch, caplog, late):
    """A traced start on 2026-12-30 replied ten times and none arrived in time; the log could not say which it was."""
    session, _, silent, _ = _silent_fl(monkeypatch, open_for=180)
    silent.orphan_replies = late
    with pytest.raises(errors.ToolError, match="has not answered once"):
        session.link.confirm_host()

    line, = {r.getMessage() for r in caplog.records if "controller_silent" in r.getMessage()}
    assert f"'unmatched': {late}" in line


@pytest.mark.parametrize(("open_for", "running", "says"), [
    (119, (4242,), "did not answer in time"),  # it can still be starting
    (None, (4242,), "did not answer in time"),  # nothing shows how long it has been open
    (180, (4242, 5151), "More than one FL Studio is open"),
])
def test_an_fl_is_not_called_silent_from_its_start_without_proof(monkeypatch, open_for, running, says):
    session, *_ = _silent_fl(monkeypatch, open_for=open_for, running=running)
    assert session._ensure_hello() is None
    assert says in session.link.not_answering("ctl.save", 8.0, "nothing was saved").message


def test_an_fl_that_was_heard_is_not_called_silent_from_its_start(monkeypatch):
    session, _, control, _ = _silent_fl(monkeypatch, open_for=180)
    link = session.link
    control.hello = HELLO.model_copy(update={"fl_pid": 4242})
    control.handlers["ctl.hello"] = control.handlers["ping"] = _silence
    assert link._await_hello(1.0).fl_pid == 4242  # a greeting, and then nothing
    assert link.unanswered_for() is None
    assert "did not answer in time" in link.not_answering("ctl.save", 8.0, "nothing was saved").message
    link.stopped_answering = True
    assert "stopped answering" in link.not_answering("ctl.save", 8.0, "nothing was saved").message

    link.stopped_answering = False
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [5151])  # started again, and this one is silent
    assert link.unanswered_for() == 180
    assert "has not answered once" in link.not_answering("ctl.save", 8.0, "nothing was saved").message


def test_an_answer_from_an_fl_nobody_named_proves_no_silence(monkeypatch):
    session, *_ = _silent_fl(monkeypatch, open_for=180)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [4242, 5151])
    session.link._answered(1.0)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [4242])
    assert session.link.unanswered_for() is None


def test_the_log_tells_a_late_script_from_one_that_was_not_heard(monkeypatch, caplog):
    session, _, control, _ = _silent_fl(monkeypatch, open_for=72)
    caplog.set_level("INFO", logger=link_mod.__name__)
    for loaded in (58.4, 60.0):
        control.hello = HELLO.model_copy(update={"fl_pid": 4242, "loaded_for": loaded})
        session.link._await_hello(1.0)
    said = [r.getMessage() for r in caplog.records if "first hello" in r.getMessage()]
    assert said == ["first hello from FL 4242: open for 72 s, its controller script loaded for 58 s"]


def test_silent_wire_does_not_recycle_when_fl_is_closed(monkeypatch):
    silent = FakeControl(hello=None)
    calls: list[bool] = []
    session, _ = make_session(control=silent)
    session.link._control_factory = lambda: calls.append(True)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [])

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

    link = linked(FakeControl(hello=None), factory=factory, clock=clock, sleep=clock.sleep)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413, 414])

    assert link.hello() is None
    waited = clock()
    assert waited >= 5.0 + link_mod.RECYCLE_HELLO_WAIT_SECONDS
    assert link.hello() is None  # immediately again: the interval starts when the wait ends (issue #502)
    assert factory_calls == [5.0] and clock() == waited
    clock.now += link_mod.RECYCLE_MIN_INTERVAL_SECONDS
    assert link.hello() is None
    assert factory_calls == [5.0, waited + link_mod.RECYCLE_MIN_INTERVAL_SECONDS]


def test_an_expired_probe_cannot_turn_silence_into_a_busy_wire(monkeypatch):
    session, _, silent, clock = _silent_fl(monkeypatch, open_for=180)

    def unanswered(timeout):
        # A direct wire refuses to dispatch with no time left, even when nobody holds it.
        if timeout <= 0:
            raise errors.control_plane_busy("ctl.hello", timeout)
        clock.sleep(timeout)
        raise errors.control_plane_unavailable("ctl.hello", timeout)

    silent.await_hello = unanswered
    began = clock()
    assert session.link.hello(recycle_limit=6) is None
    failure = session.link.not_answering("ctl.hello", 6, "nothing changed")
    assert "has not answered once" in failure.message
    assert clock() - began == pytest.approx(6)


def test_an_edit_cannot_wait_forever_on_the_same_stale_load_age():
    clock = FakeClock()
    control = FakeControl(hello=HELLO.model_copy(update={"loaded_for": 1.0}))

    def wait(seconds):
        assert not clock.sleeps, "the same load did not age during the wait"
        clock.sleep(seconds)

    link = linked(control, lambda: pytest.fail("reopened"), clock=clock, sleep=wait)
    with pytest.raises(errors.ToolError, match="could not be verified"):
        link.settled_host()
    assert control.frames == ["ctl.hello", "ctl.hello"]


def test_recycle_hello_failure_is_logged(monkeypatch, caplog):
    """A hot-plug rebind that never receives hello degrades, but is never silent."""
    silent = FakeControl(hello=None)
    session, _ = make_session(control=silent)
    session.link._control_factory = lambda: FakeControl(hello=None)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413, 414])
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
    link = linked(FakeControl(hello=None), factory=lambda: delayed, clock=clock, sleep=clock.sleep)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413, 414])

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
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [])

    assert session._ensure_hello() is None


def test_session_wire_has_one_owner():
    for path in Path(link_mod.__file__).parent.rglob("*.py"):
        if path == Path(link_mod.__file__):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr == "send_request":
                pytest.fail(f"{path.name}:{node.lineno} bypasses ControlLink")


def test_a_call_cannot_follow_a_controller_switch():
    class Switched(FakeControl):
        def send_request(self, op, args=None, kwargs=None, timeout=2.0):
            if op == "ctl.bound":
                self.hello = HELLO.model_copy(update={"controller_id": "2" * 32})
            return super().send_request(op, args, kwargs, timeout)

    control = Switched(hello=HELLO, handlers={"channels.selectedChannel": lambda _: 0})
    link = linked(control, lambda: control)
    link.hello()
    with pytest.raises(errors.ToolError):
        link.call("channels.selectedChannel", [0, 0])
    assert control.frames == ["ctl.hello", "ctl.bound"]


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


def _is_the_editor(link: ControlLink, control: FakeControl) -> None:
    control.editing[HELLO.controller_id] = link.hold = "this engine"


def _link(handlers: dict[str, Any]) -> tuple[ControlLink, FakeControl, FakeClock]:
    clock = FakeClock()
    control = FakeControl(hello=HELLO, handlers=handlers)
    link = linked(control, factory=lambda: control, clock=clock, sleep=clock.sleep)
    _is_the_editor(link, control)
    return link, control, clock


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
    """A server update adds composites (state.plugin_params) that a controller installed by
    an older release refuses as unknown; the error says how to fix it, not "check the arguments"."""
    old = ControlResponse(id=1, ok=False, err="unknown composite op 'state.plugin_params'")
    link, control, _ = _link({"state.plugin_params": lambda args: old})
    with pytest.raises(errors.ToolError) as excinfo:
        link.call("state.plugin_params", [0, -1, None, 10])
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
    link = linked(control, factory=lambda: control, clock=clock, sleep=clock.sleep)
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
    monkeypatch.setattr(facade_mod, "Transport", lambda *_: spool)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413])
    clock = FakeClock()
    last = HELLO.model_copy(update={"controller_id": "2" * 32}) if fault == "changed_host" else HELLO
    wire = VirtualPorts(clock, HELLO, None, HELLO, None if fault == "silent" else last)

    def tempo(_):
        if fault == "lost_tempo":
            raise errors.control_plane_unavailable("mixer.getCurrentTempo", 1)
        return 120000

    wire.handlers["mixer.getCurrentTempo"] = tempo
    # The factory leaves the session on the real clock, and the stand-in Bridge is on the suite's.
    monkeypatch.setitem(facade_mod.FLSession.__init__.__kwdefaults__, "clock", lambda: NOW)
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
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413])
    events = {
        "match": HELLO,
        "trial": HELLO.model_copy(update={"fl_ver": "Trial"}),
        "loss": None,
        "process": HELLO.model_copy(update={"fl_pid": 414}),
        "controller": HELLO.model_copy(update={"controller_id": "2" * 32}),
        "build": HELLO.model_copy(update={"fl_version": (26, 2, 2, 5735)}),
        "protocol": HELLO.model_copy(update={"script_ver": "0.2.11", "script_build": None}),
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
            link = linked(wire, lambda: pytest.fail("unexpected recycle"), clock=clock, sleep=clock.sleep)
            _is_the_editor(link, wire)
            try:
                if op == "ctl.save":
                    link.confirm_host()
                    ok = link.request(op, timeout=1).ok
                else:
                    ok = link.request(op, timeout=link_mod.LIVE_ANSWER_SECONDS).ok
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
    link = linked(first, lambda: wire, clock=clock, sleep=clock.sleep)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413, 414])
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
    {"script_ver": "0.2.11", "script_build": None}, {"controller_id": None},
])
def test_cold_virtual_port_cannot_switch_identity(delta):
    clock = FakeClock()
    wire = VirtualPorts(clock, HELLO, HELLO.model_copy(update=delta))
    link = linked(wire, lambda: pytest.fail("changed identity recycled"), clock=clock, sleep=clock.sleep)
    with pytest.raises(errors.ToolError) as refused:
        link.confirm_host()
    assert refused.value.category == ("fl_api_error" if "script_build" in delta else "unsupported_fl_build")
    assert wire.frames == ["ctl.hello", "ctl.hello"]
    assert link.project_session(413, "epoch") is None


def test_cold_virtual_port_never_trusts_a_lone_reply_or_extends_deadline(monkeypatch):
    clock = FakeClock(0)
    wire = VirtualPorts(clock, HELLO)
    link = linked(wire, lambda: wire, clock=clock, sleep=clock.sleep)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [])
    assert link.hello(recycle_limit=1) is None
    assert 0 < clock() <= 1
    assert set(wire.frames) == {"ctl.hello"}


@pytest.mark.parametrize("version", [(26, 1, 5, 5384), (99, 0, 0, 1)])
def test_the_first_hello_fixes_the_version_until_a_reconnect(version):
    """A read's hello binds it: an edit never adopts whatever answers later."""
    first = HELLO.model_copy(update={"fl_version": version})
    wire, fresh = FakeControl(hello=first), FakeControl()
    link = linked(wire, lambda: fresh)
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
    link = linked(wire, lambda: wire, clock=clock, sleep=clock.sleep)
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
    link = linked(wire, lambda: wire, clock=clock, sleep=clock.sleep)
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
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413, 414])
    link = linked(wire, lambda: pytest.fail("destroyed binding ports"), clock=clock, sleep=clock.sleep)
    assert link.hello() == HELLO
    assert not wire.closed
    assert link.hello() == HELLO
    assert wire.frames == ["ctl.hello", "ctl.hello"]


def test_cold_ports_do_not_spend_remaining_budget_on_a_packet_sent_during_rebind():
    clock = FakeClock(0)
    wire = VirtualPorts(clock, HELLO, *([None] * 6), HELLO, HELLO)
    link = linked(wire, lambda: wire, clock=clock, sleep=clock.sleep)
    assert link.hello() == HELLO
    assert clock() < 2


def test_trace_retains_bounded_steps_and_cannot_modify_the_session(monkeypatch):
    clock = FakeClock()
    wire = VirtualPorts(clock, None, HELLO, HELLO)
    wire.handlers["private"] = lambda _: "secret"
    link = linked(wire, lambda: wire, clock=clock, sleep=clock.sleep)
    _is_the_editor(link, wire)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413, 414])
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


def test_a_wire_that_could_not_open_is_opened_by_the_next_use():
    """Issue #476: one failed open (loopMIDI not running yet) stored "no control" for good."""
    ports = []

    def factory():
        if not ports:
            raise ControlUnavailable("loopMIDI port 'FLMCP Req' is missing.")
        return ports[0]

    link = ControlLink(factory, unproved)
    with pytest.raises(errors.ToolError, match="could not be opened: loopMIDI port 'FLMCP Req' is missing") as refused:
        link.call("ping")
    assert refused.value.category == "control_plane_unavailable" and link.port_error is not None
    ports.append(FakeControl(hello=HELLO))
    assert link.hello() is not None and link.control is ports[0] and link.port_error is None
