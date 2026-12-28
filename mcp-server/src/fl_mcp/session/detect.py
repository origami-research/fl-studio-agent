"""Whether the Bridge can take a command now: its heartbeat and the circuit breaker."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from fl_mcp.core.carriers.spool import mailbox_roots
from fl_mcp.core.heartbeat import (
    BRIDGE_HEARTBEAT_FILE,
    BRIDGE_HEARTBEAT_FRESH_SECONDS,
    NO_HEARTBEAT,
    Heartbeat,
    read_heartbeat,
)

# The breaker's ping gate: the bridge's spool poll answers within a tick or
# two when its pumps run; a wedged GUI thread (heartbeat alive, pumps dead)
# fails this fast instead of burning the full command timeout per write.
BRIDGE_PING_TIMEOUT_SECONDS = 2.0
# A wedged bridge keeps ticking heartbeats, so an open breaker re-probes at
# most this often - one ping wait per interval, not per call (the recycle
# rate-limit precedent, link.RECYCLE_MIN_INTERVAL_SECONDS).
REOPEN_PROBE_MIN_INTERVAL_SECONDS = 30.0


def newest_report(pid: int | None, *, clock: Callable[[], float] = time.time) -> tuple[Heartbeat, Path | None]:
    """What the Bridge in FL process ``pid`` last said and the mailbox it said it in, never
    another FL's; no report reads as infinitely old."""
    best, where = NO_HEARTBEAT, None
    for root in mailbox_roots(pid):
        candidate = read_heartbeat(root / BRIDGE_HEARTBEAT_FILE, clock=clock)
        if candidate.pid == pid and candidate.age < best.age:
            best, where = candidate, root
    return best, where


def bridge_report(pid: int | None, *, clock: Callable[[], float] = time.time) -> Heartbeat:
    return newest_report(pid, clock=clock)[0]


def heartbeat_live(heartbeat: Heartbeat) -> bool:
    """A loaded, compatible Bridge that is ticking now: the one definition of "the Bridge is live"."""
    return (
        heartbeat.age <= BRIDGE_HEARTBEAT_FRESH_SECONDS
        and heartbeat.handshake_ok
        and heartbeat.instances == 1
        and bool(heartbeat.pid)
        and heartbeat.project_epoch is not None
    )


class BridgeBreaker:
    """closed -> open -> half_open -> closed (docs/27 §3).

    Live writes are gated on a spool ping round-trip once per session
    (half_open is the starting state), then the heartbeat is trusted between
    failures (R4 B2-7). The failed call raises, the breaker records, and the
    NEXT call is checked first or refused: half_open after a soft failure
    (re-ping before reuse), open after FAILURES_TO_OPEN in a row or one hard
    failure (FL death near an unacked command). An open breaker re-arms to
    half_open only when a heartbeat NEWER than the failure appears,
    rate-limited so a wedged-but-ticking bridge costs one ping wait per
    interval."""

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
        """False => the next call needs a ping, or is refused."""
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
