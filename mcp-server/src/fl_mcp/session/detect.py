"""Capability detection + the bridge circuit breaker: the EVIDENCE half.

This replaces the FL_MCP_BRIDGE flag (docs/27 §2, doctrine #54): the best lane
is chosen per call from evidence, and the evidence is the probe verdict
encoded as an eligibility predicate, not a hope. There is no env var, no
global, nothing a human flips. The routing RULE itself is
``fl_mcp.core.router.route`` - this module only produces what it consumes:
``Capabilities`` (detect) and the ``BridgeBreaker``.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from fl_mcp.core.carriers.spool import spool_roots
from fl_mcp.profile import load_profile as load_profile  # re-export: facade's one profile seam
from fl_mcp.schemas import valid_project_epoch

if TYPE_CHECKING:
    from fl_mcp.core.transport import Transport

    from .link import ControlLink

BRIDGE_HEARTBEAT_FILE = "bridge_heartbeat.txt"
# The bridge rewrites its heartbeat every throttled tick (sub-second while FL
# is responsive). Ten seconds admits ordinary filesystem jitter while still
# refusing a bridge whose GUI-thread tick has stopped.
BRIDGE_HEARTBEAT_FRESH_SECONDS = 10.0
# The heartbeat protocol this server speaks; a heartbeat without a matching
# proto= line is refused, exactly analogous to the wire's dropped-frames
# codec check in doctor(). "Plugin loaded AND compatible" - the heartbeat IS
# the recurring hello.
BRIDGE_PROTO = 2
# The breaker's ping gate: the bridge's spool poll answers within a tick or
# two when its pumps run; a wedged GUI thread (heartbeat alive, pumps dead)
# fails this fast instead of burning the full command timeout per write.
BRIDGE_PING_TIMEOUT_SECONDS = 2.0
# A wedged bridge keeps ticking heartbeats, so an open breaker re-probes at
# most this often - one ping wait per interval, not per call (the recycle
# rate-limit precedent, link.RECYCLE_MIN_INTERVAL_SECONDS).
REOPEN_PROBE_MIN_INTERVAL_SECONDS = 30.0


class ProfileCapabilitiesLike(Protocol):
    """The capability bits the router reads."""

    channel_targeting_live: bool


class CapabilityProfileLike(Protocol):
    """Only the profile fields L1 reads (docs/27 §4); L2 owns the full
    CapabilityProfile and this package never hard-imports it."""

    capabilities: ProfileCapabilitiesLike




@dataclass(frozen=True)
class Heartbeat:
    """The bridge's recurring hello: ``unix_time=`` freshness plus the
    ``proto=``/``pat=``/``chan=`` context lines (docs/27 §6). Every field
    fails CLOSED - missing or unreadable parses as inf/None, never open."""

    age: float  # seconds since the bridge last ticked; inf when unknown
    at: float | None  # the unix_time stamp itself (breaker recovery compares it)
    proto: int | None
    pattern: int | None
    channel: int | None
    abi: str | None
    render_rate: int | None
    streaming: int | None = None
    stream_chunks_sent: int | None = None
    stream_chunks_dropped: int | None = None
    stream_sample_rate: int | None = None
    pid: int | None = None
    instances: int | None = None
    project_epoch: str | None = None


_NO_HEARTBEAT = Heartbeat(age=math.inf, at=None, proto=None, pattern=None, channel=None, abi=None, render_rate=None)


def read_heartbeat(path: Path, *, clock: Callable[[], float] = time.time) -> Heartbeat:
    """Parse one heartbeat file, failing closed on any missing/garbled field."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return _NO_HEARTBEAT
    fields: dict[str, int] = {}
    abi: str | None = None
    project_epoch = None
    seen: set[str] = set()
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key in seen:
            return _NO_HEARTBEAT
        seen.add(key)
        if key == "project_epoch":
            project_epoch = value if valid_project_epoch(value) else None
            continue
        if key == "abi":
            abi = value if value in {"ok", "probing", "mismatch"} else None
            continue
        try:
            fields[key] = int(value)
        except ValueError:
            if key == "unix_time":
                return _NO_HEARTBEAT
            continue
    at = fields.get("unix_time")
    if at is None:
        try:
            at = int(path.stat().st_mtime)
        except OSError:
            return _NO_HEARTBEAT

    # A corrupt clock must not keep a dead Bridge fresh indefinitely. Use
    # the same freshness window in either direction to tolerate small skew.
    now = clock()
    if at < 0 or at > now + BRIDGE_HEARTBEAT_FRESH_SECONDS:
        return _NO_HEARTBEAT

    def context(key: str) -> int | None:
        # The bridge stamps -1 for "unknown": chan= ALWAYS (no FL getter for
        # the selected channel exists - CI_ ids are mixer-track only, VERDICT
        # Q2), pat= until its first live write observes SetCurrentPattern.
        value = fields.get(key)
        return value if value is not None and value >= 0 else None

    return Heartbeat(
        age=max(0.0, now - at),
        at=float(at) if at is not None else None,
        proto=fields.get("proto"),
        pattern=context("pat"),
        channel=context("chan"),
        abi=abi,
        render_rate=fields.get("render_rate"),
        streaming=fields.get("streaming"),
        stream_chunks_sent=fields.get("stream_chunks_sent"),
        stream_chunks_dropped=fields.get("stream_chunks_dropped"),
        stream_sample_rate=fields.get("stream_sample_rate"),
        pid=context("pid"),
        instances=context("instances"),
        project_epoch=project_epoch,
    )


@dataclass(frozen=True)
class Capabilities:
    """What the evidence says right now (docs/27 §2); computed per operation."""

    bridge_live: bool  # fresh heartbeat + proto match (the ping gate is the breaker's)
    bridge_pattern: int | None  # the bridge's last-known current pattern (heartbeat pat=)
    bridge_channel: int | None  # the LIVE selected channel, wire-read (R2 §3.2)
    profile: CapabilityProfileLike
    bridge_heartbeat_at: float | None = None  # freshest unix_time= seen; breaker recovery


def freshest_heartbeat(*, clock: Callable[[], float] = time.time) -> Heartbeat:
    """The newest Bridge heartbeat across the spool roots; none reads as infinitely old."""
    best = _NO_HEARTBEAT
    for root in spool_roots():
        candidate = read_heartbeat(root / BRIDGE_HEARTBEAT_FILE, clock=clock)
        if candidate.age < best.age:
            best = candidate
    return best


def heartbeat_live(heartbeat: Heartbeat) -> bool:
    """A loaded, compatible Bridge that is ticking now: the one definition of "the Bridge is live"."""
    return (
        heartbeat.age <= BRIDGE_HEARTBEAT_FRESH_SECONDS
        and heartbeat.proto == BRIDGE_PROTO
        and heartbeat.abi == "ok"
        and heartbeat.instances == 1
        and bool(heartbeat.pid)
        and heartbeat.project_epoch is not None
    )


def detect(
    link: ControlLink,
    transport: Transport,
    project: Path | None,
    profile: CapabilityProfileLike,
    *,
    clock: Callable[[], float] = time.time,
) -> Capabilities:
    """Pure, per-op capability detection: no env var, no globals, nothing a
    human flips. The heartbeat proves the bridge is ticking; the wire proves
    which channel is selected (the bridge cannot - see _selected_channel).
    ``spool``/``project`` are the detection surface for future capabilities
    (spool health, file-lane state)."""
    best = freshest_heartbeat(clock=clock)
    live = heartbeat_live(best)
    return Capabilities(
        bridge_live=live,
        bridge_pattern=best.pattern if live else None,
        bridge_channel=_selected_channel(link) if live else None,
        profile=profile,
        bridge_heartbeat_at=best.at if live else None,
    )


def _selected_channel(link: ControlLink) -> int | None:
    """The R2 §3.2 selected-channel guard: notes a bridge write applies land
    in the first SELECTED channel, always (VERDICT Q2), and the bridge has no
    getter for it (its heartbeat stamps chan=-1). The controller wire does:
    one ``channels.selectedChannel()`` round trip is the only channel-match
    evidence. Wire down or read refused -> None -> the file lane (correctness
    beats liveness). A controller the link refuses (``stale_controller``) is sent nothing."""
    reply = link.probe("channels.selectedChannel", [0, 0])
    if reply is None or type(reply.ret) is not int or reply.ret < 0:
        return None
    return reply.ret


class BridgeBreaker:
    """closed -> open -> half_open -> closed (docs/27 §3).

    Live writes are gated on a spool ping round-trip once per session
    (half_open is the starting state), then the heartbeat is trusted between
    failures (R4 B2-7). A failure never falls through mid-call - the failed
    call raises, the breaker records, and the NEXT call routes around the
    bridge: half_open after a soft failure (re-ping before reuse), open after
    FAILURES_TO_OPEN in a row or one hard failure (FL death near an unacked
    command). An open breaker re-arms to half_open only when a heartbeat
    NEWER than the failure appears, rate-limited so a wedged-but-ticking
    bridge costs one ping wait per interval."""

    FAILURES_TO_OPEN = 3

    def __init__(
        self,
        ping: Callable[[], bool],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        # Wall clock, not monotonic: recovery compares against the
        # heartbeat's own unix_time stamps.
        self._ping = ping
        self._clock = clock
        self._state: Literal["closed", "open", "half_open"] = "half_open"
        self._soft_failures = 0
        self._opened_at: float | None = None
        self._last_probe: float | None = None
        self.last_hard_fingerprint: str | None = None

    @property
    def closed(self) -> bool:
        """False => route to the file lane."""
        return self._state == "closed"

    def record_success(self) -> None:
        self._state = "closed"
        self._soft_failures = 0
        self._opened_at = None

    def record_soft_failure(self) -> None:
        """A timeout/refusal/stale mid-command: re-ping before the next use,
        and open outright after FAILURES_TO_OPEN in a row."""
        self._soft_failures += 1
        if self._soft_failures >= self.FAILURES_TO_OPEN:
            self._open()
        else:
            self._state = "half_open"

    def record_hard_failure(self, fingerprint: str) -> None:
        """FL death near an unacked command - the command may have been the
        trigger, so the bridge is not retried until fresh evidence appears."""
        self.last_hard_fingerprint = fingerprint
        self._open()

    def _open(self) -> None:
        self._state = "open"
        self._opened_at = self._clock()

    def admit(self, heartbeat_at: float | None) -> bool:
        """Whether the bridge may take the NEXT call. closed: yes. open: a
        heartbeat newer than the failure re-arms to half_open (rate-limited).
        half_open: one ping round-trip decides, and its outcome is recorded."""
        if self._state == "open":
            if (
                heartbeat_at is None
                or self._opened_at is None
                or heartbeat_at <= self._opened_at
                or (
                    self._last_probe is not None
                    and self._clock() - self._last_probe < REOPEN_PROBE_MIN_INTERVAL_SECONDS
                )
            ):
                return False
            self._state = "half_open"
        if self._state == "half_open":
            self._last_probe = self._clock()
            if self._ping():
                self.record_success()
            else:
                self.record_soft_failure()
        return self.closed
