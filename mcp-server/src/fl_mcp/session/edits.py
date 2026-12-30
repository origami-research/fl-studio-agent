"""One edit of the open song by the Bridge: the engine writes the command, and the controller script
puts FL on the target and has the Bridge run it, in one turn of FL's main thread (``ctl.edit``).

The Bridge claims a command in its receipt before it asks FL for anything, so an edit is refused or
unknown by its receipt, and applied only when the script's answer agrees. Nothing here sends an edit twice.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from fl_mcp import errors
from fl_mcp.core.carriers import CarrierUnavailable
from fl_mcp.core.shared_file import Unreadable
from fl_mcp.fl.process import known_fl_pids
from fl_mcp.schemas import ChannelRef, ChannelTarget, SpoolOp

if TYPE_CHECKING:
    from .facade import FLSession

log = logging.getLogger(__name__)

# The Bridge drops a command it was asked about a second ago (kMaxTurn, native/bridge), so after
# this one that is withdrawn and has no receipt never ran and never will.
TAKEN_UP_SECONDS = 1.5

# The song as its file has it: FL's count of edits by hand, what the Bridge says of its saves
# (live.py OpenFile), and the file's path, size and time in ns.
SavedAs = tuple[int, list[int], str, int, int]


@dataclass(frozen=True)
class Edit:
    """What became of an edit. ``none``: FL was asked for nothing. ``unknown``: FL may have done it."""

    id: int
    outcome: Literal["applied", "none", "unknown"]
    why: str = ""  # for the user, when it was not applied
    cause: errors.ToolError | None = None  # of ``none``, when the controller did not get or did not take the request

    def not_done(self, so: str) -> errors.ToolError:
        """The error of a ``none``. Only its cause can say that nothing was sent, or that FL was busy, and so
        that the edit can be asked for again. Anything else is FL's refusal."""
        if self.cause is None:
            return errors.WriteRejected(so, "For the next edit the user asks for, read the song again first.")
        # The Bridge's records show that it did not run, which a lost answer alone could not say.
        fix = self.cause.fix.replace(errors.IF_AN_EDIT, f"{errors.STOP} Do not repeat this edit.")
        return errors.ToolError(
            self.cause.category, so, fix, retryable=self.cause.retryable, refused=self.cause.refused
        )


def run_edit(
    session: FLSession,
    op: SpoolOp,
    args: dict[str, Any],
    *,
    timeout: float,
    pattern: int | None = None,
    channel: ChannelTarget | None = None,
    start: int | None = None,
    saved: SavedAs | None = None,
) -> Edit:
    """Run ``op`` once with ``pattern`` and ``channel`` selected, that channel alone and still under the
    name in its ref, and the playlist selected from the tick ``start``; none of it when FL is anywhere
    else, or, for one that overwrites, when the song is not the file ``saved`` any more."""
    index, name = channel if isinstance(channel, ChannelRef) else (channel, None)
    target = {"pattern": pattern, "channel": index, "name": name, "start": start,
              "saved": saved}
    with session._transport_use():
        edit = _run(session, op, args, timeout, target)
    if edit.outcome == "applied":
        session.breaker.record_success()
        return edit
    log.warning("%s %d: %s. %s", op, edit.id, edit.outcome, edit.why)
    if known_fl_pids() == []:
        session.breaker.record_hard_failure(f"{op} command {edit.id} failed; FL not running")
    else:
        session.breaker.record_soft_failure()
    return edit


def _run(session: FLSession, op: SpoolOp, args: dict[str, Any], timeout: float, target: dict[str, Any]) -> Edit:
    transport = session.transport
    command = transport.command(op, **args)
    command.expires_at = int(time.time() + timeout)
    try:
        text_hash = transport.offer(command)
    except CarrierUnavailable as exc:
        log.warning("%s %d was not offered: %s", op, command.id, exc)
        cause = errors.NotePlaneUnavailable("FL Studio could not be reached.", "Check that FL Studio is running, then retry.")
        return Edit(command.id, "none", cause.message, cause)
    ran: bool | None = None  # None: nobody said whether the Bridge ran it
    why, cause = "", None
    try:
        reply = session.link.request("ctl.edit", [command.id, text_hash, target], timeout=timeout)
    except errors.ToolError as exc:
        why, cause = exc.message, exc
    else:
        if reply.ok and isinstance(reply.ret, dict):
            ran, why = reply.ret.get("ran"), f"{reply.ret.get('why') or 'FL Studio did not say why'}."
        elif errors.is_operation_unsafe(reply.err or ""):  # FL was busy and the script did nothing
            cause = errors.operation_unsafe("ctl.edit")
            ran, why = False, cause.message
        else:  # raised before the script asked the Bridge to run anything
            ran, why = False, f"FL Studio answered: {reply.err or 'no detail'}."
    try:
        transport.withdraw(command.id)
        receipt = transport.receipt(command.id)
        if receipt is None and ran is None:
            # The Bridge may have taken it up just before; by now it has claimed the edit or dropped it.
            session._sleep(TAKEN_UP_SECONDS)
            receipt = transport.receipt(command.id)
            ran = False
    except (CarrierUnavailable, OSError, Unreadable) as exc:
        log.warning("%s %d left no readable record: %s", op, command.id, exc)
        return Edit(command.id, "unknown", "FL Studio left no readable record of this edit.")
    if receipt is None:
        if ran is False:
            return Edit(command.id, "none", why, cause)
        return Edit(command.id, "unknown", "FL Studio left no record of this edit.")
    ours = (
        (receipt.id, receipt.op, receipt.request_id, receipt.project_epoch)
        == (command.id, command.op, command.request_id, command.project_epoch)
    )
    # A receipt alone does not say the edit went where the script checked: both must say it ran.
    if receipt.outcome_unknown or receipt.duplicate or not ours or (receipt.ok and not ran):
        return Edit(command.id, "unknown", "FL Studio did not confirm this edit.")
    if receipt.ok:
        return Edit(command.id, "applied")
    log.warning("the Bridge refused %s %d: %s", op, command.id, receipt.err)
    return Edit(command.id, "none", "FL Studio refused it.")
