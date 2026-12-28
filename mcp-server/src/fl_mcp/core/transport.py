"""One send path over interchangeable carriers (docs/30 Surface 2).

Transport owns everything the carriers must agree on and therefore must not
each re-implement: arg validation (schemas.OP_ARGS), command ids, and the pick
of the best LIVE carrier per call. A carrier owns only its medium's framing.

Ids are random, so clients sharing one FL do not have to agree on a counter,
and a command that hops carriers - a send-time refusal such as an oversized
datagram - keeps its id, so the consumer's fail-closed ledger dedupes no
matter which medium delivers first.

A timeout does NOT hop: an unanswered command may still apply on a later tick
(docs/22), so re-sending it through another carrier could double-apply. The
session's breaker owns retry policy (docs/27 §3); this module only guarantees
that each attempt keeps its id across carriers.
"""

from __future__ import annotations

import secrets
import threading
from typing import Any, cast

from fl_mcp.errors import ToolError
from fl_mcp.schemas import BRIDGE_PROTO, OP_ARGS, SpoolCommand, SpoolOp, SpoolResponse, valid_project_epoch

from .carriers import Carrier, CarrierUnavailable
from .carriers.spool import SpoolCarrier

_MAX_ID = 2**31 - 1  # the Bridge holds an id in a C int
_EDITS = frozenset({"add_notes", "load_in_channel", "load_audio_clip"})


def _wrong_project() -> ToolError:
    return ToolError(
        "operation_unsafe",
        "I couldn't confirm the original project. No edit was sent.",
        "Check the open project and reconnect before editing.",
    )


class Transport:
    """One send path; carriers listed best-capability first (UDP before the
    file spool), each asked ``is_live()`` per call - evidence, never a flag.

    An edit of the song takes no carrier: ``offer`` leaves it in the mailbox, and the controller
    script has the Bridge run it from there (``session/edits.py``)."""

    def __init__(self, carriers: list[Carrier], mailbox: SpoolCarrier) -> None:
        self._carriers = carriers
        self._mailbox = mailbox
        # MCP dispatches tool calls on concurrent threads: one project binding at a time.
        self._lock = threading.Lock()
        self._project_epoch: str | None = None
        self._sent: dict[int, Carrier] = {}  # id -> the carrier that took it

    @property
    def project_epoch(self) -> str | None:
        return self._project_epoch

    def bind_project(self, epoch: str) -> None:
        """Bind the first Bridge project, or confirm the bound one. Only release_project lets go of it."""
        with self._lock:
            if not valid_project_epoch(epoch) or self._project_epoch not in (None, epoch):
                raise _wrong_project()
            self._project_epoch = epoch

    def release_project(self) -> None:
        """The session follows FL to another song: the next one confirmed is bound."""
        with self._lock:
            self._project_epoch = None

    def command(self, op: str, **args: Any) -> SpoolCommand:
        """Schema-validated (schemas.OP_ARGS), with its own id. Resolve
        unions at the boundary: the consumer sees the validated, normalized
        form ("C4" is already 60), never the caller's raw input."""
        if op not in OP_ARGS:
            raise ValueError(f"unknown spool op {op!r}; expected one of {sorted(OP_ARGS)}")
        validated = OP_ARGS[op](**args).model_dump(mode="json")
        # The membership check above is what makes this cast honest.
        cmd = SpoolCommand(id=secrets.randbelow(_MAX_ID) + 1, op=cast(SpoolOp, op), args=validated)
        if op in _EDITS:
            with self._lock:
                epoch = self._project_epoch
            if epoch is None:
                raise _wrong_project()
            cmd.proto = BRIDGE_PROTO
            cmd.project_epoch = epoch
            cmd.request_id = secrets.token_hex(16)
        return cmd

    def send(self, op: str, **args: Any) -> SpoolCommand:
        """Put a command that edits nothing on the best live carrier. Sent, an edit would run whenever the
        Bridge got to it, on whatever the user had selected by then; the Bridge refuses it."""
        if op in _EDITS:
            raise ValueError(f"{op} edits the song: offer it to the controller script, never send it")
        cmd = self.command(op, **args)
        self._sent[cmd.id] = self._dispatch(cmd)
        return cmd

    def await_response(self, command: SpoolCommand, timeout: float) -> SpoolResponse:
        carrier = self._sent.pop(command.id, None)
        if carrier is None:
            raise CarrierUnavailable(f"command {command.id} was not sent by this transport")
        return carrier.await_response(command.id, timeout)

    def offer(self, command: SpoolCommand) -> str:
        """Leave an edit for the Bridge; the hash of its text says which one the script means."""
        if command.op not in _EDITS:
            raise ValueError(f"{command.op} edits nothing: send it")
        if command.project_epoch is None or command.project_epoch != self._project_epoch:
            raise _wrong_project()
        return self._mailbox.offer(command)

    def receipt(self, command_id: int) -> SpoolResponse | None:
        """What the Bridge says became of an edit; None when it never claimed it."""
        return self._mailbox.receipt(command_id)

    def withdraw(self, command_id: int) -> None:
        self._mailbox.withdraw(command_id)

    def _dispatch(self, cmd: SpoolCommand) -> Carrier:
        """The ONE carrier decision (R4 B3-1, generic): the first live carrier
        takes the command; a send-time refusal (CarrierUnavailable) falls
        through to the next WITH THE SAME ID."""
        last: CarrierUnavailable | None = None
        for carrier in self._carriers:
            if not carrier.is_live():
                continue
            try:
                carrier.send(cmd)
            except CarrierUnavailable as exc:
                last = exc
                continue
            return carrier
        raise last or CarrierUnavailable(f"no live carrier took command {cmd.id}")
