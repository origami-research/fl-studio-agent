"""The control wire, owned: liveness probe, hot-plug self-heal, settle, and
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
from fl_mcp.controller_version import CONTROLLER_PROTOCOL_VERSION, controller_protocol_matches
from fl_mcp.core.carriers.wire import ControlUnavailable
from fl_mcp.fl.process import FL_BOOT_TIMEOUT_SECONDS, fl_pids, fl_process_running
from fl_mcp.schemas import ControlResponse, HelloEvent

_Reply = TypeVar("_Reply", HelloEvent, ControlResponse)
_Phase = Literal["attach", "settle", "ping", "verify", "request", "reopen", "identity"]


class ControlCarrier(Protocol):
    """The surface the link needs; satisfied by MidiControl (wire) and
    BrokerControl (session mode, pid-addressed via the machine-wide broker, #158)."""

    announces_hello: bool

    def is_live(self) -> bool: ...
    def target_pid(self) -> int | None: ...
    def await_hello(self, timeout: float = ...) -> HelloEvent: ...
    def send_request(self, op: str, args: list[Any] | None = ..., kwargs: dict[str, Any] | None = ..., timeout: float = ...) -> ControlResponse: ...
    @property
    def dropped_frames(self) -> int: ...
    def close(self) -> None: ...

log = logging.getLogger(__name__)

# A fast "is the controller there right now" probe - not a startup wait.
HELLO_PROBE_SECONDS = 0.2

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
HELLO_FRESH_SECONDS = 2.0

# E7 (2026-08-29, 3/3 PASS): FL parks "unsafe at current time" ops for OnIdle
# retry during boot, and a parked op can land LATE, undoing a newer one
# (issue #47). Waiting until a composite read answers makes transport ops
# reliable; measured settle was ~12s, so the bound leaves headroom.
SETTLE_POLL_SECONDS = 1.0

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

    control: ControlCarrier | None

    def __init__(
        self,
        control: ControlCarrier | None,
        factory: Callable[[], ControlCarrier],
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.control = control
        self._control_factory = factory
        self._clock = clock
        self._history: deque[dict[str, str | int]] = deque(maxlen=24)
        self._sleep = sleep
        # -inf, not 0.0: the monotonic clock counts from boot, so 0.0 would
        # refuse the first recycle on a host booted under the interval ago.
        self._last_recycle = float("-inf")
        self._warned_controller_versions: set[str] = set()
        # The version of the last controller that announced itself, when this server does not
        # match it: request() then sends it nothing (issue #320). A controller before 0.2.9
        # answered on FL's MIDI thread and froze FL (#328), and an engine upgraded without
        # rerunning fl-mcp-install keeps driving one; a hello re-decides it.
        self.stale_controller: str | None = None
        # The FL process whose controller answered this link, and when it last did. A
        # recycle binds ports an FL missed at launch; it cannot revive an FL that answered
        # and then stopped (issue #290: FL froze mid-playback, and every later call spent
        # two minutes recycling), so such an FL is reported as stopped, not recycled.
        # Known only while exactly one FL runs; with several, the old behavior stands.
        self._answered_pid: int | None = None
        self._answered_at = float("-inf")
        self._pid_checked_at = float("-inf")
        self._hello: HelloEvent | None = None
        self._controller_id: str | None = None
        # FL's version and process as the first readable hello gave them.
        self._host: tuple[tuple[int, int, int, int], int] | None = None
        self._target_pid: int | None = None
        self.trial_observed = False
        self._last_ok_at: float = float("-inf")
        self.stopped_answering = False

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
                "dropped": getattr(self.control, "dropped_frames", 0),
                "unmatched": getattr(self.control, "orphan_replies", 0),
                "duplicates": getattr(self.control, "duplicate_replies", 0),
            })

    def _exchange(self, op: str, *, timeout: float, args: list[Any] | None = None) -> ControlResponse:
        control = self.control
        if control is None:
            raise errors.control_plane_unavailable(op, 0)
        phase: _Phase = "ping" if op == "ping" else "request"
        if op == "ctl.hello":
            phase = "settle" if self._cold_ports() else "verify"
        return self._measure(phase, timeout, lambda: control.send_request(op, args=args, timeout=timeout))

    def _await_hello(self, timeout: float) -> HelloEvent:
        """A Trial banner vetoes saving for the rest of this session, even across a reconnect."""
        assert self.control is not None
        control = self.control
        hello = self._measure("attach", timeout, lambda: control.await_hello(timeout=timeout))
        return self._observe(hello)

    def _observe(self, hello: HelloEvent) -> HelloEvent:
        if re.fullmatch(r"trial(?:\s+v[0-9]+(?:\.[0-9]+)*(?:\s+\[build [0-9]+\])?)?",
                        hello.fl_ver.strip(), re.IGNORECASE | re.ASCII):
            self.trial_observed = True
        return hello

    def _parse_hello(self, response: ControlResponse) -> HelloEvent:
        if not response.ok:
            raise errors.control_plane_unavailable("ctl.hello", LIVE_ANSWER_SECONDS)
        try:
            hello = self._observe(HelloEvent.model_validate(response.ret))
        except ValidationError as exc:
            raise self._unverified_host() from exc
        self._check_controller_protocol(hello)
        if self.stale_controller is not None:
            raise errors.controller_mismatch(self.stale_controller, CONTROLLER_PROTOCOL_VERSION)
        return hello

    def _unverified_host(self) -> errors.ToolError:
        self._history.append({"phase": "identity", "result": "mismatch"})
        self._record_error()
        return errors.ToolError(
            "unsupported_fl_build",
            "The running FL Studio version or controller session could not be verified.",
            "Check which FL Studio is open, then reconnect to start a fresh session.",
        )

    def _cold_ports(self) -> bool:
        return self._hello is None and self.control is not None and self.control.announces_hello

    def _settle_ports(self, hello: HelloEvent, deadline: float) -> HelloEvent:
        """New virtual ports can answer once, then drop the next request as FL
        rebinds. Require two consecutive solicited replies from the same host.
        Only ctl.hello is safe to repeat here. A late edit must never be replayed."""
        assert self.control is not None
        self._check_controller_protocol(hello)
        if self.stale_controller is not None:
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
                    or fresh.fl_version != hello.fl_version or fresh.script_ver != hello.script_ver):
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

    def confirm_host(self, *, recycle_limit: float | None = None) -> HelloEvent:
        """Read FL's identity from the recipient, bypassing both carrier caches. Any version
        is accepted; the version, process and controller must stay the ones first seen."""
        if self.control is None:
            raise errors.control_plane_unavailable("ctl.hello", 0)
        if self.stale_controller is not None:
            raise errors.controller_mismatch(self.stale_controller, CONTROLLER_PROTOCOL_VERSION)
        if self._cold_ports():
            # Observe the initial announcement (including Trial) and require
            # the same two fresh identity replies as the first live read.
            hello = self._connect(force=True, recycle_limit=recycle_limit)
            if hello is None or self.control is None:
                raise errors.control_plane_unavailable("ctl.hello", LIVE_ANSWER_SECONDS)
            if self.stale_controller is not None:
                raise errors.controller_mismatch(self.stale_controller, CONTROLLER_PROTOCOL_VERSION)
        else:
            hello = self._fresh_identity(recycle_limit)
        # Bind once. A broker already addresses its selected PID. On a direct
        # carrier this avoids running a process-list command for every edit.
        target = self._target_pid or self.control.target_pid()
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

    def _fresh_identity(self, recycle_limit: float | None) -> HelloEvent:
        assert self.control is not None
        try:
            response = self._exchange("ctl.hello", timeout=LIVE_ANSWER_SECONDS)
        except errors.ToolError as exc:
            if exc.category != "control_plane_unavailable":
                raise
            # Preserve hot-plug recovery, but never grant a write from a cached
            # hello or a ping. Only retry the read, never the mutation.
            if self.stopped_answering:
                raise errors.fl_stopped_answering("nothing was changed") from exc
            if self.hello(force=True, recycle_limit=recycle_limit) is None or self.control is None:
                raise
            if self.stale_controller is not None:
                raise errors.controller_mismatch(self.stale_controller, CONTROLLER_PROTOCOL_VERSION) from exc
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
        stale = not controller_protocol_matches(hello.script_ver)
        if not stale and self._controller_id is None:
            self._controller_id = hello.controller_id
        # FL reports four numbers; a zero major or build is no version at all.
        version = hello.fl_version
        if (not stale and self._host is None and hello.fl_pid
                and version and min(version) >= 0 and version[0] and version[3]):
            self._host = (version, hello.fl_pid)
        self.stale_controller = hello.script_ver if stale else None
        if stale:
            self._history.append({"phase": "identity", "result": "stale"})
        if stale and hello.script_ver not in self._warned_controller_versions:
            self._warned_controller_versions.add(hello.script_ver)
            log.warning(
                "controller protocol version mismatch: controller reports %s, server expects %s; "
                "installed controller is stale vs this server - run fl-mcp-install and restart FL",
                hello.script_ver,
                CONTROLLER_PROTOCOL_VERSION,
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
        if self.control is None:
            return None
        now = self._clock()
        if (
            not force
            and self.stale_controller is None
            and self._hello is not None
            and now - self._last_ok_at < HELLO_FRESH_SECONDS
        ):
            return self._hello
        hello: HelloEvent | None = None
        try:
            # FL may still be attaching newly created ports at 200 ms. Give
            # the original ports the same first wait as a replacement pair.
            limit = LIVE_ANSWER_SECONDS if recycle_limit is None else min(recycle_limit, LIVE_ANSWER_SECONDS)
            wait = RECYCLE_HELLO_RETRY_INITIAL_SECONDS if self._cold_ports() and fl_process_running() else HELLO_PROBE_SECONDS
            hello = self._await_hello(min(wait, limit))
            # A stored hello is sticky across FL death. Confirm it on the wire.
            if self._cold_ports():
                hello = self._settle_ports(hello, now + limit)
            elif not self._exchange("ping", timeout=limit).ok:
                raise errors.control_plane_unavailable("ping", LIVE_ANSWER_SECONDS)
        except errors.ToolError as exc:
            self._record_error()
            # An announcing port in the middle of binding is already present.
            # Recycling would start the race over and its greeting alone is insufficient.
            if hello is not None and self._cold_ports():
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
                return None
            log.debug("control hello probe failed: %s", exc.message)
        else:
            self._hello = self._check_controller_protocol(hello)
            self._answered(self._clock())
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
            pids = fl_pids()
            self._answered_pid = pids[0] if len(pids) == 1 else None

    def _record_ok(self) -> None:
        self._last_ok_at = self._clock()

    def _record_error(self) -> None:
        self._last_ok_at = float("-inf")

    def _recycle(self, wait: float) -> HelloEvent | None:
        """Recycle a silent wire for a hot-plug bind; ``self.control`` is
        non-None (the caller's guard in :meth:`hello`)."""
        if not fl_process_running():
            return None  # nothing to bind to - FL is not even running
        now = self._clock()
        if self._answered_pid is not None and fl_pids() == [self._answered_pid]:
            # The same FL that answered: a recycle cannot help. Silence for a moment is a
            # busy FL (a long write, a dialog) and stays retryable; sustained, it is stopped.
            if now - self._answered_at >= STOPPED_AFTER_SECONDS and not self.stopped_answering:
                log.warning("FL Studio answered this session and has been silent for %gs; it may be frozen",
                            now - self._answered_at)
                self.stopped_answering = True
            return None
        if now - self._last_recycle < RECYCLE_MIN_INTERVAL_SECONDS:
            return None  # recycled too recently - one wait per interval, not per call
        self._last_recycle = now
        self._history.append({"phase": "reopen", "result": "started"})
        log.info("FL is running but the wire is silent; recycling ports for a hot-plug bind")
        self._record_error()
        self._hello = None
        self.control.close()
        try:
            self.control = self._control_factory()
        except ControlUnavailable:
            self._history.append({"phase": "reopen", "result": "error"})
            log.exception("port recycle failed; control plane stays down")
            self.control = None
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
        """Fresh ports after an FL relaunch we caused: the old wire died with
        the killed process (and its sticky hello would lie), while ports that
        APPEAR after FL is up hit its reliable hot-plug bind (docs/21 A12)."""
        if self.control is None:
            return
        self._record_error()
        self._hello = None
        self._controller_id = None
        self._host = None
        self._target_pid = None
        self.control.close()
        try:
            self.control = self._control_factory()
        except ControlUnavailable:
            log.exception("wire re-open after reload failed; live ops degrade")
            self.control = None
        self._last_recycle = float("-inf")

    def close(self) -> None:
        self._record_error()
        self._hello = None
        if self.control is not None:
            self.control.close()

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
        No wire raises control_plane_unavailable. A channel is always FL's global
        index (GLOBAL_INDEX_FLAG_AT). A controller this server does not match is sent
        nothing (controller_mismatch)."""
        # Some readers call the link directly, without probing liveness first.
        if self._cold_ports() and self.hello(recycle_limit=timeout) is None:
            raise errors.control_plane_unavailable(op, timeout)
        if self.stale_controller is not None:
            raise errors.controller_mismatch(self.stale_controller, CONTROLLER_PROTOCOL_VERSION)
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
            if self.control is None:
                raise errors.control_plane_unavailable(op, 0.0)
            try:
                # Keep the same recipient through retries, including an FL
                # restart between the read-only check and the actual write.
                if self._controller_id is not None and op != "ping":
                    response = self._exchange(
                        "ctl.bound", args=[self._controller_id, op, args or []], timeout=timeout,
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
        """A mutating call with no answer to read (transport, undo)."""
        self.call(op, args, timeout=LIVE_ANSWER_SECONDS)

    def probe(
        self,
        op: Literal["channels.selectedChannel", "state.snapshot"],
        args: list[Any] | None = None,
        *,
        timeout: float = LIVE_ANSWER_SECONDS,
    ) -> ControlResponse | None:
        """Optional routing evidence. Spend one budget on attachment and one
        bound read. An absent, changed or busy controller supplies no evidence."""
        deadline = self._clock() + timeout
        hello = self.hello(recycle_limit=timeout)
        if hello is None or not hello.controller_id or hello.controller_id != self._controller_id:
            return None
        remaining = deadline - self._clock()
        if remaining <= 0:
            return None
        try:
            reply = self.request(op, args, timeout=remaining, retry=False)
        except errors.ToolError:
            return None
        return reply if reply.ok else None

    def settle(self) -> None:
        """Block until FL answers a composite read, so no live op lands in the
        boot window where FL parks it for a LATE OnIdle retry (issue #47,
        settled by experiment E7). A timeout is logged, not raised: the reload
        itself succeeded, and the next live op will surface its own error."""
        if self.control is None:
            return
        deadline = self._clock() + FL_BOOT_TIMEOUT_SECONDS
        while (remaining := deadline - self._clock()) > 0:
            if self.probe("state.snapshot", timeout=min(5.0, remaining)) is not None:
                return
            self._sleep(min(SETTLE_POLL_SECONDS, max(0.0, deadline - self._clock())))
        log.warning("FL did not settle within %ss of relaunch", FL_BOOT_TIMEOUT_SECONDS)
