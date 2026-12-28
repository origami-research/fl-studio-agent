"""Quieting FL before a render or a meter check, and stopping it after a render.

Nothing starts until FL answers a ping, so neither begins in an FL that is still busy
with the requests before it (#309, #317). FL is stopped first and left to fall quiet:
its start command pauses a song that is playing. A render's stop afterwards is sent again
once FL answers when FL missed it, and one FL never confirmed is raised; it sends nothing
while FL plays. A meter check is the controller's own job (jobs.py), which stops FL itself.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from fl_mcp import errors

from .link import STOPPED_AFTER_SECONDS

if TYPE_CHECKING:
    from .facade import FLSession

log = logging.getLogger(__name__)

# How long FL may take to answer before playback, after which nothing is played:
# FL answers in milliseconds when it is well.
ANSWER_BEFORE_PLAY_SECONDS = 10.0
# How long a change FL did not answer (a stop, a mute restore) waits for FL before it is
# sent once more: as long as the session waits before it reports FL as stopped.
WAIT_FOR_FL_SECONDS = STOPPED_AFTER_SECONDS
# After stopping, for meters and tails of earlier playback to fall silent.
QUIET_SECONDS = 0.5
MAY_STILL_PLAY = "FL did not confirm it stopped, so it may still be playing."
STOP_FIX = "Stop FL's playback (space bar in FL) if it is still playing, then retry once FL answers."


def confirm_answering(session: FLSession, category: str, what: str) -> None:
    """Return once FL answers a ping; otherwise raise ``category``, saying nothing was played."""
    try:
        session.link.call("ping", timeout=ANSWER_BEFORE_PLAY_SECONDS)
    except errors.ToolError as exc:
        raise errors.ToolError(
            category,
            f"FL did not answer before {what}, so nothing was played: {exc.message}",
            f"Retry the {what} once FL answers again.",
            retryable=True,
        ) from exc


def again_once_answering(session: FLSession, send: Callable[[], object], what: str) -> errors.ToolError | None:
    """Send an idempotent change; when FL does not take it, wait up to WAIT_FOR_FL_SECONDS
    for FL to answer and send it once more. The last failure, or None once FL took it."""
    try:
        send()
    except errors.ToolError as first:
        log.warning("FL did not take %s; waiting for FL to answer: %s", what, first.message)
    else:
        return None
    try:
        session.link.call("ping", timeout=WAIT_FOR_FL_SECONDS)
    except errors.ToolError as exc:
        log.warning("FL did not answer within %gs after missing %s: %s", WAIT_FOR_FL_SECONDS, what, exc.message)
    try:
        send()
    except errors.ToolError as again:
        log.warning("FL did not take %s when sent again: %s", what, again.message)
        return again
    return None


def _stop(session: FLSession) -> errors.ToolError | None:
    """Stop FL's transport, sent again once FL answers if FL missed it (a repeated stop
    changes nothing). The last failure, or None once FL took it."""
    return again_once_answering(session, lambda: session.link.command("transport.stop"), "transport.stop")


def silence(session: FLSession, category: str, what: str, sleep: Callable[[float], None]) -> None:
    """Leave FL stopped and quiet before ``what`` plays."""
    confirm_answering(session, category, what)
    if (failed := _stop(session)) is not None:
        raise errors.ToolError(
            category, f"FL did not confirm it stopped before {what}, so nothing was played: {failed.message}", STOP_FIX
        )
    sleep(QUIET_SECONDS)


@contextmanager
def stopping(session: FLSession) -> Iterator[None]:
    """Stop FL however the block ends; a stop FL never confirmed is raised."""
    try:
        yield
    except errors.ToolError as failed:
        # A request FL did not answer (#317) is when the stop is most likely missed too: say so.
        if _stop(session) is None:
            raise
        raise errors.ToolError(
            failed.category, f"{failed.message} {MAY_STILL_PLAY}", STOP_FIX, retryable=failed.retryable
        ) from failed
    except BaseException:
        _stop(session)
        raise
    if (failed := _stop(session)) is not None:
        raise errors.ToolError(failed.category, f"{failed.message} {MAY_STILL_PLAY}", STOP_FIX, retryable=True)
