"""Following one job the controller runs on FL's idle loop: a recording, a playback or a listen.

The controller plays and stops FL itself (``ctl.record``, ``ctl.job``), so an engine that
stops waiting, or an answer that is lost, never leaves FL recording or playing on. What a
failure means for the song is the caller's to say.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from fl_mcp import errors

from .controls import _live_read, _live_write

if TYPE_CHECKING:
    from .facade import FLSession

log = logging.getLogger(__name__)

# How long the engine waits for a job past its own length: arming, starting,
# stopping and disarming each take a few ticks (live: 0.6 s for a one-beat placement), and
# the controller allows each of its six steps 3 s and a playhead that stands still 5 s.
JOB_OVERHEAD_SECONDS = 30.0
# After giving up, how long the engine waits for the controller to leave FL stopped.
JOB_CANCEL_SECONDS = 12.0
# Polled twice a second: the status is small, and FL answers it while it plays.
JOB_POLL_SECONDS = 0.5


def run(
    session: FLSession, spec: dict[str, object], seconds: float, what: str, lost: Callable[[str], errors.ToolError]
) -> dict[str, object]:
    """Start one controller job and wait for its end: FL's status, its phase "done" or "failed".
    A job the engine could not follow to its end is cancelled and raised as ``lost(detail)``."""
    try:
        started = _live_write(session, "ctl.record", [spec])
    except errors.ToolError as exc:
        _cancel(session)  # an answer that comes late would leave a job running
        raise lost(f"FL Studio did not confirm starting {what}: {exc.message}") from exc
    job = started.get("job") if isinstance(started, dict) else None
    if type(job) is not int or job < 1:
        _cancel(session)
        raise lost(f"FL Studio returned no valid job number for {what}.")
    deadline = session._monotonic() + seconds + JOB_OVERHEAD_SECONDS
    while session._monotonic() < deadline:
        try:
            status = _live_read(session, "ctl.job", [])
        except errors.ToolError as exc:
            _cancel(session)  # a job the engine stops following must not keep FL recording or playing
            raise lost(f"FL Studio stopped answering during {what}: {exc.message}") from exc
        if (
            isinstance(status, dict) and type(status.get("id")) is int and status["id"] == job
            and status.get("phase") in ("done", "failed")
        ):
            return status
        session._sleep(JOB_POLL_SECONDS)
    _cancel(session)
    raise lost(
        f"FL Studio did not finish {what} in {seconds + JOB_OVERHEAD_SECONDS:.0f} s; a dialog may be open in it."
    )


def _cancel(session: FLSession) -> None:
    """Ask the controller to stop a job the engine no longer waits for, and wait until it
    has left FL stopped and not recording; a controller that does not answer is logged."""
    try:
        if _live_write(session, "ctl.cancel", []) is None:
            return
        deadline = session._monotonic() + JOB_CANCEL_SECONDS
        while session._monotonic() < deadline:
            status = _live_read(session, "ctl.job", [])
            if not isinstance(status, dict) or status.get("phase") in ("done", "failed"):
                return
            session._sleep(JOB_POLL_SECONDS)
    except errors.ToolError as exc:
        log.warning("could not stop the job: %s", exc.message)
