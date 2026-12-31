"""The control wire, owned: liveness probe, hot-plug self-heal, and
the one call-to-policy conversion every live op shares."""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Literal, Protocol, TypeVar

from pydantic import ValidationError

from fl_mcp import errors
from fl_mcp.controller_version import CONTROLLER_BUILD, CONTROLLER_PROTOCOL_VERSION
from fl_mcp.core.carriers.wire import ControlUnavailable
from fl_mcp.fl import device_plan
from fl_mcp.fl.process import ExitWatch, known_fl_pids, process_started
from fl_mcp.platform.runtime import BrokerFactory
from fl_mcp.schemas import ControlResponse, HelloEvent

_Reply = TypeVar("_Reply", HelloEvent, ControlResponse)
_Phase = Literal["attach", "settle", "verify", "request", "reopen", "identity"]


class ControlCarrier(Protocol):
    """The surface the link needs; satisfied by MidiControl (wire) and
    BrokerControl (session mode, pid-addressed via the machine-wide broker, #158)."""

    announces_hello: bool

    def is_live(self) -> bool: ...
    def target_pid(self) -> int | None: ...
    def announced_controller(self, pid: int) -> str | None: ...
    def hold(self, pid: int) -> None: ...
    def await_hello(self, timeout: float = ...) -> HelloEvent: ...
    def send_request(self, op: str, args: list[Any] | None = ..., kwargs: dict[str, Any] | None = ..., timeout: float = ...) -> ControlResponse: ...
    @property
    def dropped_frames(self) -> int: ...
    def close(self) -> None: ...

log = logging.getLogger(__name__)

# A fast "is the controller there right now" probe - not a startup wait.
HELLO_PROBE_SECONDS = 0.2
NOT_THE_EDITOR = "this engine is not the one that edits FL Studio now"  # the controller script's words

# Hot-plug self-heal (live-measured 2026-08-29: FL binds appearing ports in
# ~2s): how long to wait for hello after recycling, and how often a silent,
# unconfigured FL is allowed to cost that wait. A cold FL boot can take well
# beyond the first controller request, so this is a startup deadline rather
# than one request timeout.
RECYCLE_HELLO_WAIT_SECONDS = 120.0
RECYCLE_HELLO_RETRY_INITIAL_SECONDS = 1.0
RECYCLE_HELLO_RETRY_MAX_SECONDS = 8.0
RECYCLE_MIN_INTERVAL_SECONDS = 30.0
# An FL that answered and then stays silent this long is reported as stopped (issue #290).
STOPPED_AFTER_SECONDS = 30.0
# How often a live link re-reads which FL process is answering it (a process listing).
PID_RECHECK_SECONDS = 30.0

# How the controller refuses a composite op it does not have (device_FLMCP._dispatch):
# an older install than this server.
UNKNOWN_COMPOSITE = "unknown composite op"
# How long any live request (a read, a write, the ping that confirms a sticky hello) waits
# for FL. The controller answers on FL's main thread (0.2.9, #328), which a loaded 2-vCPU
# machine stalls for seconds: on fl-mcp-03 (2 vCPUs, an automation take playing, the
# screen recorded) 25 of 614 pings took over 1 s and the slowest 3.7 s, so the 1 s ping and
# 2 s reads failed takes. FL can also stay "unsafe at current time" for a few seconds after
# a load, and the controller's OnIdle deferral needs time to land a write (v1-measured).
LIVE_ANSWER_SECONDS = 8.0
# How long one question whether FL loaded a song waits. FL drops what it was asked while it loads,
# so the question is asked again.
SONG_ASK_SECONDS = LIVE_ANSWER_SECONDS / 2
HELLO_FRESH_SECONDS = 2.0
# Started with a new or updated controller script, FL often loads it, answers, then loads it again 3.2 to 3.4 s later.
# An edit it was sent just before that is dropped, and nothing can tell whether it was made.
SETTLED_SECONDS = 5.0

# Backoff between attempts when FL plainly did not take a call (see
# ControlLink.request), inside one overall window from the first attempt: the
# order of the window FL stays "unsafe" right after a load (the controller's own
# OnIdle deferral covers ~4 s of it for module calls; composite ops get none).
# The window, not the attempt count, bounds the wait: a busy wire already spent
# the call's whole timeout waiting, so it is retried only while time remains.
TRANSIENT_RETRY_DELAYS = (0.25, 0.5, 1.0, 2.0, 2.0)
TRANSIENT_RETRY_WINDOW_SECONDS = 6.0

# Every channel index on the wire is FL's global index, the one the song file and the
# session use. Without the flag FL counts only the channels in the channel rack's active
# filter group, so channel 0 can be any channel and a write lands on the wrong one. The
# FL API functions that take a channel, by the position of their global-index flag (FL
# API stubs, API v33+): a caller passes every argument before it, and request appends it.
GLOBAL_INDEX_FLAG_AT = {
    "channels.channelCount": 0,
    "channels.selectedChannel": 2,
    "channels.getChannelName": 1,
    "channels.setChannelName": 2,
    "channels.getChannelColor": 1,
    "channels.setChannelColor": 2,
    "channels.isChannelMuted": 1,
    "channels.muteChannel": 2,
    "channels.isChannelSolo": 1,
    "channels.soloChannel": 1,
    "channels.getChannelVolume": 2,
    "channels.setChannelVolume": 3,
    "channels.getChannelPan": 1,
    "channels.setChannelPan": 3,
    "channels.getChannelPitch": 2,
    "channels.setChannelPitch": 4,
    "channels.getChannelType": 1,
    "channels.isChannelSelected": 1,
    "channels.selectOneChannel": 1,
    "channels.selectChannel": 2,
    "channels.getChannelMidiInPort": 1,
    "channels.getTargetFxTrack": 1,
    "channels.setTargetFxTrack": 2,
    "channels.getRecEventId": 1,
    "channels.getGridBit": 2,
    "channels.setGridBit": 3,
    "channels.quickQuantize": 2,
    "plugins.isValid": 2,
    "plugins.getPluginName": 3,
    "plugins.getParamCount": 2,
    "plugins.getParamName": 3,
    "plugins.getParamValue": 3,
    "plugins.setParamValue": 5,
    "plugins.getParamValueString": 3,
    "plugins.getName": 4,
    "plugins.getPresetCount": 2,
    "plugins.nextPreset": 2,
    "plugins.prevPreset": 2,
}


def global_index_args(op: str, args: list[Any] | None) -> list[Any] | None:
    """``args`` with FL's global-index flag appended when ``op`` takes a channel."""
    flag_at = GLOBAL_INDEX_FLAG_AT.get(op)
    if flag_at is None:
        return args
    given = list(args or [])
    if len(given) != flag_at:
        raise ValueError(f"{op} takes {flag_at} arguments before its global-index flag, got {given!r}")
    return [*given, 1]


class ControlLink:
    """Owns the control wire, its factory, and the recycle clock. Everything
    else asks the link, never the raw wire."""

    control: ControlCarrier | None  # the open wire; None until the next use opens it
    port_error: errors.ToolError | None  # why the last open failed

    def __init__(
        self,
        factory: Callable[[], ControlCarrier],
        prove_song: Callable[[HelloEvent], None],
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall: Callable[[], float] = time.time,
    ) -> None:
        """``prove_song`` raises unless the new controller that said a hello is in the song the link is bound to."""
        self.control = None
        self._prove_song = prove_song
        self.port_error = None
        self._held: errors.ToolError | None = None  # the last look for FL never asked it: another session held the wire
        self._control_factory = factory
        self._clock = clock
        self._history: deque[dict[str, str | int]] = deque(maxlen=24)
        self._sleep = sleep
        self._wall = wall
        # -inf, not 0.0: the monotonic clock counts from boot, so 0.0 would
        # refuse the first recycle on a host booted under the interval ago.
        self._waited_at = float("-inf")
        self._warned_controllers: set[str | None] = set()
        # The version of the last controller that announced itself, when this server does not
        # match it: it is sent nothing but the question which script it is (issue #320). A controller before 0.2.9
        # answered on FL's MIDI thread and froze FL (#328), and an engine upgraded without
        # rerunning fl-mcp-install keeps driving one. Each answer to that question re-decides it.
        self.stale_controller = False
        # The FL process whose controller answered this link, and when it last did. An FL that
        # answered has no start left to wait for, so one that goes silent is reported as
        # stopped (#290, #502) instead of costing every call the wait for a starting FL.
        # Known only while exactly one FL runs; with several, that wait stands.
        self._answered_pid: int | None = None
        self._answered_at = float("-inf")
        self._heard_pid: int | None = None  # the last FL a hello came from, whether or not it answered after that
        self._pid_checked_at = float("-inf")
        self._hello: HelloEvent | None = None
        self._controller_id: str | None = None
        # FL's version and process as the first readable hello gave them.
        self._host: tuple[tuple[int, int, int, int], int] | None = None
        self._target_pid: int | None = None
        self._exit: ExitWatch | None = None  # of the bound FL
        self.trial_observed = False
        self._last_ok_at: float = float("-inf")
        self.hold: str | None = None  # the number this engine's edits carry (session/editor.py)
        self._hold_in: str | None = None  # the load of the controller script that was given it
        self.stopped_answering = False

    def wire(self) -> ControlCarrier:
        """The open wire. THE one place it is opened: a port that was busy or missing
        last time is simply tried again."""
        if self.control is None:
            try:
                self.control = self._control_factory()
            except ControlUnavailable as exc:
                log.warning("control wire could not be opened: %s", exc)
                self.port_error = errors.ToolError(
                    "control_plane_unavailable",
                    f"The MIDI ports to FL Studio could not be opened: {exc}",
                    "Fix the port named above, then try again.",
                    retryable=True,
                )
                raise self.port_error from exc
            self.port_error = None
            if self._target_pid is not None:
                self.control.hold(self._target_pid)  # fresh ports, the same FL
        return self.control

    def not_answering(self, op: str, timeout: float, unchanged: str) -> errors.ToolError:
        """THE error for a live op FL did not take: no MIDI ports, an FL that answered and
        stopped, several open and none chosen, or one not answering yet."""
        if self.port_error is not None:
            return self.port_error
        if self._held is not None:
            return self._held
        if self.stopped_answering:
            return errors.fl_stopped_answering(unchanged)
        if self.controlled_pid() is None and len(known_fl_pids() or ()) > 1:
            return errors.several_fl_studios()
        open_for = self.unanswered_for()
        if open_for is not None and open_for >= RECYCLE_HELLO_WAIT_SECONDS:
            log.warning("controller_silent: FL has been open for %.0f s and never answered this session; "
                        "replies on these ports: %s", open_for, self._reply_counts())
            running = known_fl_pids() or []
            set_up = device_plan.open_fl_midi_ready(running[0]) if len(running) == 1 else None
            return errors.fl_never_answered(open_for, unchanged, set_up=set_up)
        return errors.control_plane_unavailable(op, timeout)

    def unanswered_for(self) -> float | None:
        """How long the one FL open has run without this session hearing anything from it. None when it was heard,
        when none or several are open, or when the time cannot be told."""
        pids = known_fl_pids() or []
        if len(pids) != 1 or pids[0] in (self._heard_pid, self._answered_pid):
            return None
        if self._answered_pid is None and self._answered_at > float("-inf"):
            return None  # an FL answered, and nothing showed which
        started = process_started(pids[0])
        return None if started is None else max(0.0, self._wall() - started)

    def diagnostics(self) -> list[dict[str, str | int]]:
        """Local, bounded evidence. Never retain operations, arguments, IDs or error text."""
        return [step.copy() for step in self._history.copy()]

    def _measure(self, phase: _Phase, timeout: float, call: Callable[[], _Reply]) -> _Reply:
        start = time.monotonic()
        result = "error"
        try:
            reply = call()
        except errors.ToolError as exc:
            result = {"control_plane_busy": "busy", "control_plane_unavailable": "unavailable"}.get(
                exc.category, "error"
            )
            raise
        else:
            result = "refused" if isinstance(reply, ControlResponse) and not reply.ok else "reply"
            return reply
        finally:
            self._history.append({
                "phase": phase, "result": result,
                "elapsed_ms": round((time.monotonic() - start) * 1000), "budget_ms": round(timeout * 1000),
                **self._reply_counts(),
            })

    def _reply_counts(self) -> dict[str, str | int]:
        """What arrived on the open ports and answered nothing. ``unmatched`` is a reply that came too late, or one
        to another engine on the same ports; all zero on a silent FL means nothing came back (issue #508)."""
        return {
            "dropped": getattr(self.control, "dropped_frames", 0),
            "unmatched": getattr(self.control, "orphan_replies", 0),
            "duplicates": getattr(self.control, "duplicate_replies", 0),
        }

    def _exchange(self, op: str, *, timeout: float, args: list[Any] | None = None) -> ControlResponse:
        control = self.wire()
        phase: _Phase = "request"
        if op == "ctl.hello":
            phase = "settle" if self._cold_ports() else "verify"
        reply = self._measure(phase, timeout, lambda: control.send_request(op, args=args, timeout=timeout))
        self._answered(self._clock())
        return reply

    def _await_hello(self, timeout: float) -> HelloEvent:
        """A Trial banner vetoes saving for the rest of this session, even across a reconnect."""
        control = self.wire()
        hello = self._measure("attach", timeout, lambda: control.await_hello(timeout=timeout))
        return self._observe(hello)

    def _observe(self, hello: HelloEvent) -> HelloEvent:
        if hello.fl_pid is not None and hello.fl_pid != self._heard_pid:
            self._heard_pid = hello.fl_pid
            started = process_started(hello.fl_pid)
            # After a slow start this tells a script FL loaded late from one that was loaded and not heard (issue #508).
            log.info("first hello from FL %d: open for %s s, its controller script loaded for %s s", hello.fl_pid,
                     "?" if started is None else round(self._wall() - started),
                     "?" if hello.loaded_for is None else round(hello.loaded_for))
        if re.fullmatch(r"trial(?:\s+v[0-9]+(?:\.[0-9]+)*(?:\s+\[build [0-9]+\])?)?",
                        hello.fl_ver.strip(), re.IGNORECASE | re.ASCII):
            self.trial_observed = True
        return hello

    def _read_hello(self, response: ControlResponse) -> HelloEvent:
        if not response.ok:
            raise errors.control_plane_unavailable("ctl.hello", LIVE_ANSWER_SECONDS)
        try:
            return self._observe(HelloEvent.model_validate(response.ret))
        except ValidationError as exc:
            raise self._unverified_host() from exc

    def _parse_hello(self, response: ControlResponse) -> HelloEvent:
        hello = self._check_controller_protocol(self._read_hello(response))
        if self.stale_controller:
            raise errors.controller_mismatch()
        return hello

    def _unverified_host(self) -> errors.ToolError:
        self._history.append({"phase": "identity", "result": "mismatch"})
        self._record_error()
        return errors.ToolError(
            "unsupported_fl_build",
            "The running FL Studio version or controller session could not be verified.",
            "Check which FL Studio is open, then reconnect to start a fresh session.",
        )

    def controlled_pid(self, *, require_unambiguous: bool = False) -> int | None:
        """The FL Studio process this session controls: the one it bound, else the only one open.
        When none is bound and several are open, refuse at run start and report None to other callers."""
        # A remembered target can have exited. For a run, take the wire's current view
        # or a fresh listing. song_changed still has to approve a restart.
        if self._target_pid is not None and not require_unambiguous:
            return self._target_pid
        named = self.control.target_pid() if self.control is not None else None
        if named is not None:
            return named
        pids = known_fl_pids()  # asked before the first use of the wire: reading must not open the ports
        if require_unambiguous:
            if pids is None:
                raise errors.lost_song()
            if self._target_pid in pids:
                return self._target_pid
            if len(pids) > 1:
                raise errors.several_fl_studios()
        return pids[0] if pids is not None and len(pids) == 1 else None

    def announced_controller(self, pid: int) -> str | None:
        """The last load heard from this FL, without asking FL or opening ports."""
        control = self.control
        if control is None and isinstance(self._control_factory, BrokerFactory):
            control = self._control_factory()
        if control is not None and (load := control.announced_controller(pid)):
            return load
        return self._controller_id if self._host and self._host[1] == pid else None

    def ask(self) -> HelloEvent | None:
        """Which controller answers now, or None: none is bound yet, or FL did not say."""
        if not self._controller_id or self._host is None:
            return None
        try:
            reply = self._exchange("ctl.hello", timeout=SONG_ASK_SECONDS)
            return HelloEvent.model_validate(reply.ret) if reply.ok else None
        except (errors.ToolError, ValidationError):
            return None

    def is_bound(self, hello: HelloEvent) -> bool:
        return self._host is not None and (hello.fl_pid, hello.controller_id) == (self._host[1], self.controller_id)

    def song_changed(self, hello: HelloEvent | None) -> bool | None:
        """Whether FL loaded a song, or was restarted, since this link bound its controller, by ``hello``, its
        answer to ``ask``. None when the bound FL runs and did not say: it is loading a song, or silent. The
        controller takes a new ID with every load. A second FL beside the bound one is no change.
        Refuses when the bound FL closed and one that was open beside it remains, whether or not this link ever saw
        both: that one was never chosen, so the session does not move to it. Only an FL that started after the bound
        one had exited is that FL restarted."""
        if not self._controller_id or self._host is None:
            return False
        pid = self._host[1]
        running = known_fl_pids()
        if hello is not None and hello.fl_pid == pid:
            return hello.controller_id != self._controller_id if hello.controller_id else None
        if running is None:
            return False
        if pid in running:
            return None if hello is None else False
        assert self._exit is not None
        exited = self._exit.by()
        if any((started := process_started(other)) is None or started <= exited for other in running):
            raise errors.session_fl_closed()
        return bool(running)

    def holds(self, number: str | None) -> bool:
        """Whether FL runs the edits with this number: this load of its script was given it."""
        return number is not None and (self.hold, self._hold_in) == (number, self._controller_id)

    def set_hold(self, before: str | None, after: str | None) -> None:
        """From FL's answer on, it runs only edits with the number ``after``. Raises when FL does not say so, or no
        longer has ``before``: another engine has taken over."""
        if self.call("ctl.hold", [before, after]) is not True:
            raise errors.fl_api_error("ctl.hold", "did not confirm it")
        self.hold, self._hold_in = after, self._controller_id

    @property
    def controller_id(self) -> str | None:
        """The one load of the controller script every request is addressed to."""
        return self._controller_id

    def _cold_ports(self) -> bool:
        return self._hello is None and self.control is not None and self.control.announces_hello

    def _settle_ports(self, hello: HelloEvent, deadline: float) -> HelloEvent:
        """New virtual ports can answer once, then drop the next request as FL
        rebinds. Require two consecutive solicited replies from the same host.
        Only ctl.hello is safe to repeat here. A late edit must never be replayed."""
        assert self.control is not None
        self._check_controller_protocol(hello)
        if self.stale_controller:
            return hello  # report the stale script without sending it anything
        if not hello.controller_id or hello.controller_id != self._controller_id or not hello.fl_pid or not hello.fl_version:
            raise self._unverified_host()
        # Cover the ~2s hot-plug window with short probes. A packet sent
        # during a rebind may never arrive. Then allow two slow replies.
        replies = 0
        for wait in (HELLO_PROBE_SECONDS,) * 10 + (LIVE_ANSWER_SECONDS,) * 2:
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            timeout = min(wait, remaining)
            try:
                response = self._exchange("ctl.hello", timeout=timeout)
            except errors.ToolError as exc:
                if exc.category != "control_plane_unavailable":
                    raise
                replies = 0
                continue
            fresh = self._parse_hello(response)
            if (fresh.controller_id != hello.controller_id or fresh.fl_pid != hello.fl_pid
                    or fresh.fl_version != hello.fl_version or fresh.script_build != hello.script_build):
                raise self._unverified_host()
            replies += 1
            if replies == 2:
                self._record_ok()
                return fresh
        raise errors.control_plane_unavailable("ctl.hello", LIVE_ANSWER_SECONDS)

    @property
    def fl_version(self) -> tuple[int, int, int, int] | None:
        """The version the FL Studio of this session reported, or None before it did."""
        return None if self._host is None else self._host[0]

    def confirm_request(self, pid: int) -> HelloEvent:
        """A failed first handshake must not leave another FL bound for the next request."""
        first = self._host is None
        if first and self.controlled_pid(require_unambiguous=True) != pid:
            raise errors.another_song()
        try:
            hello = self.confirm_host()
            if hello.fl_pid != pid:
                raise errors.another_song()
        except errors.ToolError:
            # The ports may have bound a controller before the last identity check failed.
            if first and self._controller_id is not None:
                self._target_pid = None
                self.reconnect()
            raise
        return hello

    def confirm_host(self, *, recycle_limit: float | None = None) -> HelloEvent:
        """Read FL's identity from the recipient, bypassing both carrier caches. Any version is accepted; the
        version and process must stay the ones first seen. So must the controller, unless it is proved that FL
        loaded its script again in the same song: FL also does that by itself, seconds after starting with a new script."""
        self.wire()
        if self._cold_ports():
            # Observe the initial announcement (including Trial) and require
            # the same two fresh identity replies as the first live read.
            hello = self._connect(force=True, recycle_limit=recycle_limit)
            if hello is None:
                raise self.not_answering("ctl.hello", LIVE_ANSWER_SECONDS, "nothing was changed")
            if self.stale_controller:
                raise errors.controller_mismatch()
        else:
            hello = self._fresh_identity(recycle_limit)
        # Bind once. A broker already addresses its selected PID. On a direct
        # carrier this avoids running a process-list command for every edit.
        target = self.controlled_pid()
        if target is None and len(known_fl_pids() or ()) > 1:
            raise errors.several_fl_studios()
        if (
            self._host == (hello.fl_version, hello.fl_pid) and hello.fl_pid == target
            and self._controller_id and hello.controller_id and hello.controller_id != self._controller_id
        ):
            try:
                self._prove_song(hello)
            except errors.ToolError:
                self._history.append({"phase": "identity", "result": "another song"})
                self._record_error()
                raise
            log.info("FL loaded its controller script again in the same song; going on with it")
            self._controller_id = hello.controller_id
        if (
            not hello.controller_id or hello.controller_id != self._controller_id
            or target is None or hello.fl_pid != target
            or self._host != (hello.fl_version, hello.fl_pid)
        ):
            raise self._unverified_host()
        self._target_pid = target
        self._hello = hello
        self._record_ok()
        return hello

    def settled_host(self) -> HelloEvent:
        """``confirm_host`` for an edit: once FL has had its controller script loaded for SETTLED_SECONDS."""
        hello = self.confirm_host()
        while hello.loaded_for is not None and hello.loaded_for < SETTLED_SECONDS:
            self._sleep(SETTLED_SECONDS - hello.loaded_for)
            hello = self.confirm_host()
        return hello

    def _fresh_identity(self, recycle_limit: float | None) -> HelloEvent:
        try:
            response = self._exchange("ctl.hello", timeout=LIVE_ANSWER_SECONDS)
        except errors.ToolError as exc:
            if exc.category != "control_plane_unavailable":
                raise
            # Preserve hot-plug recovery, but never grant a write from a cached
            # hello or a ping. Only retry the read, never the mutation.
            if self.stopped_answering:  # silent again: a ping would only wait as long once more
                hello = self._recycle(RECYCLE_HELLO_WAIT_SECONDS if recycle_limit is None else recycle_limit)
            else:
                hello = self.hello(force=True, recycle_limit=recycle_limit)
            if hello is None:
                raise self.not_answering("ctl.hello", LIVE_ANSWER_SECONDS, "nothing was changed") from exc
            if self.stale_controller:
                raise errors.controller_mismatch() from exc
            response = self._exchange("ctl.hello", timeout=LIVE_ANSWER_SECONDS)
        return self._parse_hello(response)

    def project_session(self, bridge_pid: int | None, epoch: str | None) -> str | None:
        """After confirm_host, match one Bridge and the controller's still-unambiguous FL."""
        if (
            not epoch or not bridge_pid or bridge_pid != self._target_pid or not self._controller_id
            or self.control is None or self.control.target_pid() != bridge_pid
        ):
            return None
        return hashlib.sha256(f"{bridge_pid}:{self._controller_id}:{epoch}".encode("ascii")).hexdigest()

    def _check_controller_protocol(self, hello: HelloEvent) -> HelloEvent:
        """Record whether the controller that announced itself is the one this server installs;
        warn once for each one that is not."""
        stale = hello.script_build != CONTROLLER_BUILD
        if not stale and self._controller_id is None:
            self._controller_id = hello.controller_id
        # FL reports four numbers; a zero major or build is no version at all.
        version = hello.fl_version
        if (not stale and self._host is None and hello.fl_pid
                and version and min(version) >= 0 and version[0] and version[3]):
            self._host = (version, hello.fl_pid)
            if self._exit is None or self._exit.pid != hello.fl_pid or self._exit.exited:
                self._exit = ExitWatch(hello.fl_pid)
        self.stale_controller = stale
        if stale:
            self._history.append({"phase": "identity", "result": "stale"})
        if stale and hello.script_build not in self._warned_controllers:
            self._warned_controllers.add(hello.script_build)
            log.warning(
                "%s: it runs %s (%s), this server installs %s (%s)", errors.STALE_CONTROLLER,
                hello.script_ver, hello.script_build, CONTROLLER_PROTOCOL_VERSION, CONTROLLER_BUILD,
            )
        return hello

    def hello(self, *, force: bool = False, recycle_limit: float | None = None) -> HelloEvent | None:
        """The ONE connectivity probe: the controller's hello, or None. Every
        backend choice keys off this so "connected" cannot drift between
        methods (one canonical function per rule).

        Self-healing: FL 2026 reliably binds our virtual ports when they APPEAR
        while it is running (hot-plug, ~2s live-measured) but can miss ports
        that already existed at launch. So when FL is up and the wire is silent,
        the ports are recycled to force a hot-plug bind - making the launch
        order of server and FL irrelevant to the user. Rate-limited so an FL
        that is genuinely unconfigured costs one wait per interval, not per call.
        """
        try:
            return self._connect(force=force, recycle_limit=recycle_limit)
        except errors.ToolError:
            # Liveness is optional. Write authorization needs the precise refusal.
            return None

    def _connect(self, *, force: bool, recycle_limit: float | None) -> HelloEvent | None:
        self.wire()
        now = self._clock()
        if (
            not force
            and not self.stale_controller
            and self._hello is not None
            and now - self._last_ok_at < HELLO_FRESH_SECONDS
        ):
            return self._hello
        hello: HelloEvent | None = None
        self._held = None
        try:
            # FL may still be attaching newly created ports at 200 ms. Give
            # the original ports the same first wait as a replacement pair.
            limit = LIVE_ANSWER_SECONDS if recycle_limit is None else min(recycle_limit, LIVE_ANSWER_SECONDS)
            wait = RECYCLE_HELLO_RETRY_INITIAL_SECONDS if self._cold_ports() and known_fl_pids() else HELLO_PROBE_SECONDS
            hello = self._await_hello(min(wait, limit))
            # The carrier keeps the first greeting, though FL may have died or loaded another script since: ask.
            if self._cold_ports():
                hello = self._settle_ports(hello, now + limit)
            else:
                hello = self._read_hello(self._exchange("ctl.hello", timeout=limit))
        except errors.ToolError as exc:
            self._record_error()
            # An announcing port in the middle of binding is already present.
            # Recycling would start the race over and its greeting alone is insufficient.
            if hello is not None and self._cold_ports():
                self._held = exc if exc.category == "control_plane_busy" else None
                raise
            if exc.category == "control_plane_busy":
                if hello is not None:
                    checked = self._check_controller_protocol(hello)
                    self._hello = checked
                    return checked
                # The wire was held before this session ever heard a hello
                # (two sessions starting at once, run 7). Live, not dead:
                # report "not connected yet" and let the caller retry; never
                # recycle, and never crash the server on an unbound name.
                log.debug("control wire busy before the first hello: %s", exc.message)
                self._held = exc
                return None
            log.debug("control hello probe failed: %s", exc.message)
        else:
            self._hello = self._check_controller_protocol(hello)
            return self._hello
        wait = RECYCLE_HELLO_WAIT_SECONDS
        if recycle_limit is not None:
            wait = min(wait, recycle_limit - (self._clock() - now))
        return self._recycle(max(0.0, wait))

    def _answered(self, now: float) -> None:
        """FL answered: remember when, and (at most every PID_RECHECK_SECONDS) which FL it is."""
        self._answered_at = now
        self.stopped_answering = False
        if now - self._pid_checked_at >= PID_RECHECK_SECONDS:
            self._pid_checked_at = now
            pids = known_fl_pids()
            if pids is not None:
                self._answered_pid = pids[0] if len(pids) == 1 else None

    def _record_ok(self) -> None:
        self._last_ok_at = self._clock()

    def _record_error(self) -> None:
        self._last_ok_at = float("-inf")

    def _recycle(self, wait: float) -> HelloEvent | None:
        """Reopen a silent wire, and give an FL that has never answered ``wait`` to start and bind it."""
        pids = known_fl_pids()
        if not pids:
            return None  # FL is not running, or nobody can tell: leave the ports alone
        now = self._clock()
        if self._answered_pid is not None and pids == [self._answered_pid]:
            # The same FL that answered. Silence for a moment is a busy FL (a long write, a
            # dialog) and stays retryable; sustained, it is stopped.
            if now - self._answered_at >= STOPPED_AFTER_SECONDS and not self.stopped_answering:
                log.warning("FL Studio answered this session and has been silent for %gs; it may be frozen",
                            now - self._answered_at)
                self.stopped_answering = True
            if self.control is not None and self.control.announces_hello:
                return None  # these ports are the engine's own, and FL is bound to them
            # Another program owns these ports. If it restarted, this end is dead: open it again.
            return self._reopen(min(wait, RECYCLE_HELLO_RETRY_INITIAL_SECONDS))
        if now - self._waited_at < RECYCLE_MIN_INTERVAL_SECONDS:
            return None  # one wait per interval, not per call
        hello = self._reopen(wait)
        if hello is None:
            self._waited_at = self._clock()
        return hello

    def _reopen(self, wait: float) -> HelloEvent | None:
        """Open the ports again and ask for hello until ``wait`` has passed."""
        self._history.append({"phase": "reopen", "result": "started"})
        log.info("FL is running but the wire is silent; reopening the ports")
        self._record_error()
        self._hello = None
        self._close_wire()
        try:
            self.wire()
        except errors.ToolError:
            self._history.append({"phase": "reopen", "result": "error"})
            return None
        deadline = self._clock() + wait
        retry_wait = RECYCLE_HELLO_RETRY_INITIAL_SECONDS
        attempt = 0
        last_error: errors.ToolError | None = None
        while True:
            attempt += 1
            remaining = max(0.0, deadline - self._clock())
            log.info(
                "awaiting FL hello after port recycle (attempt %d, %.1fs remaining)",
                attempt,
                remaining,
            )
            try:
                hello = self._await_hello(min(retry_wait, remaining))
                if self._cold_ports():
                    hello = self._settle_ports(hello, min(deadline, self._clock() + LIVE_ANSWER_SECONDS))
            except errors.ToolError as exc:
                if exc.category != "control_plane_unavailable":
                    self._held = exc if exc.category == "control_plane_busy" else None
                    return None
                last_error = exc
            else:
                self._pid_checked_at = float("-inf")  # a new FL may have bound: record its process
                checked = self._check_controller_protocol(hello)
                self._hello = checked
                self._answered(self._clock())
                return checked
            remaining = deadline - self._clock()
            if remaining <= 0:
                detail = last_error.message if last_error is not None else "no detail"
                log.error(
                    "port recycle completed but FL did not answer hello within %gs after %d attempts: %s",
                    wait,
                    attempt,
                    detail,
                )
                return None
            pause = min(retry_wait, remaining)
            log.info(
                "FL has not answered hello after port recycle (attempt %d); retrying in %.1fs: %s",
                attempt,
                pause,
                last_error.message if last_error is not None else "no detail",
            )
            self._sleep(pause)
            retry_wait = min(retry_wait * 2, RECYCLE_HELLO_RETRY_MAX_SECONDS)

    def reconnect(self) -> None:
        """Forget the bound song, on fresh ports, and the bound FL too if it has exited. After an
        FL relaunch the old wire died with the process (and its sticky hello would lie), while ports
        that APPEAR after FL is up hit its reliable hot-plug bind (docs/21 A12)."""
        self.close()
        self._controller_id = None
        self._host = None
        running = known_fl_pids()
        if running is not None and self._target_pid not in running:
            self._target_pid = None
        self._waited_at = float("-inf")

    def close(self) -> None:
        self._record_error()
        self._hello = None
        self._close_wire()

    def _close_wire(self) -> None:
        if self.control is not None:
            self.control.close()
            self.control = None

    def request(
        self,
        op: str,
        args: list[Any] | None = None,
        *,
        timeout: float,
        retry: bool = True,
    ) -> ControlResponse:
        """THE way a session talks to the controller: one round trip, retried
        while FL plainly did not take it.

        Two answers mean nothing was applied, so they are retried with bounded
        backoff (TRANSIENT_RETRY_DELAYS, within TRANSIENT_RETRY_WINDOW_SECONDS) and
        a caller never sees them unless they persist: FL's "operation unsafe at current time" refusal (its engine was
        mid-cycle) and a wire held by another session's call (control_plane_busy:
        the request was never sent). A timeout is NOT retried: FL may have parked
        the call and apply it late (issue #47), so repeating it could apply twice.
        A wire that cannot open raises control_plane_unavailable. A channel is always FL's global
        index (GLOBAL_INDEX_FLAG_AT). A controller this server does not match is sent
        nothing (controller_mismatch)."""
        # Some readers call the link directly. The first answer too has to come from a load of the script that is known.
        self.wire()
        if (self._controller_id is None or self.stale_controller) and self.hello(recycle_limit=timeout) is None:
            raise self.not_answering(op, timeout, "this was not sent")
        if self.stale_controller:
            raise errors.controller_mismatch()
        args = global_index_args(op, args)
        delays = list(TRANSIENT_RETRY_DELAYS) if retry else []
        deadline = self._clock() + TRANSIENT_RETRY_WINDOW_SECONDS
        while True:
            # The first hello can arrive inside save_project, after its policy check.
            if op == "ctl.save" and self.trial_observed:
                raise errors.fl_trial_unsupported("saving")
            if op == "ctl.save" and self._target_pid is None:
                raise errors.ToolError(
                    "unsupported_fl_build",
                    "Saving needs a verified FL Studio session.",
                    "Reconnect to FL Studio before saving.",
                )
            try:
                # Keep the same recipient through retries, including an FL
                # restart between the read-only check and the actual write.
                if self._controller_id is not None and op != "ping":
                    response = self._exchange(
                        "ctl.bound", args=[self._controller_id, self.hold, op, args or []], timeout=timeout,
                    )
                else:
                    response = self._exchange(op, args=args, timeout=timeout)
            except errors.ToolError as exc:
                self._record_error()
                if exc.category != "control_plane_busy" or not exc.retryable or not self._may_retry(delays, deadline):
                    raise
                why = "the wire is busy"
            else:
                if response.ok:
                    self._record_ok()
                elif response.err == NOT_THE_EDITOR:  # refused before it did anything
                    raise errors.editor_unknown(op)
                else:
                    self._record_error()
                transient = not response.ok and errors.is_operation_unsafe(response.err or "")
                if not transient or not self._may_retry(delays, deadline):
                    return response
                why = "FL refused it as unsafe at the current time"
            delay = delays.pop(0)
            log.info("%s: %s; retrying in %gs", op, why, delay)
            self._sleep(delay)

    def _may_retry(self, delays: list[float], deadline: float) -> bool:
        return bool(delays) and self._clock() + delays[0] <= deadline

    def call(self, op: str, args: list[Any] | None = None, *, timeout: float = LIVE_ANSWER_SECONDS) -> Any:
        """One controller call, converted to policy once (addendum A11): FL's
        answer, or a typed error. A refusal that outlived the retries ->
        operation_unsafe; a composite the installed controller lacks -> controller_outdated;
        any other refusal -> fl_api_error with FL's own detail."""
        resp = self.request(op, args, timeout=timeout)
        if not resp.ok:
            detail = resp.err or "no detail"
            if errors.is_operation_unsafe(detail):
                raise errors.operation_unsafe(op)
            if detail.startswith(UNKNOWN_COMPOSITE):
                raise errors.controller_outdated(op)
            raise errors.fl_api_error(op, detail)
        return resp.ret

    def command(self, op: str, args: list[Any] | None = None) -> None:
        """A mutating call with no answer to read (transport)."""
        self.call(op, args, timeout=LIVE_ANSWER_SECONDS)
