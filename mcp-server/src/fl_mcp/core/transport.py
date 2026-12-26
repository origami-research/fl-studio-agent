"""One send path over interchangeable carriers (docs/30 Surface 2).

Transport owns everything the carriers must agree on and therefore must not
each re-implement: arg validation (schemas.OP_ARGS), the sequence-numbered id
space, and the pick of the best LIVE carrier per call. A carrier owns only
its medium's framing.

Within one client, command IDs resume past the consumed ledger and
every artifact any carrier left behind (carriers.spool.resume_next_id), and a
command that hops carriers - a send-time refusal such as an oversized
datagram - keeps its id, so the consumer's fail-closed ledger dedupes no
matter which medium delivers first.

A timeout does NOT hop: an unanswered command may still apply on a later tick
(docs/22), so re-sending it through another carrier could double-apply. The
session's breaker owns retry policy (docs/27 §3); this module only guarantees
that each attempt keeps its id across carriers. Independent processes can
overlap integer ids, so a successful edit also needs a matching receipt.
"""

from __future__ import annotations

import secrets
import threading
from pathlib import Path
from typing import Any, cast

from fl_mcp.errors import ToolError
from fl_mcp.schemas import OP_ARGS, SpoolCommand, SpoolOp, SpoolResponse, valid_project_epoch

from .carriers import Carrier, CarrierUnavailable
from .carriers.spool import resume_next_id, spool_roots

_MUTATIONS = frozenset({"add_notes", "clear_notes", "load_in_channel", "load_audio_clip"})


def _wrong_project() -> ToolError:
    return ToolError(
        "operation_unsafe",
        "I couldn't confirm the original project. No edit was sent.",
        "Check the open project and reconnect before editing.",
    )


def _receipt(carrier: Carrier, cmd: SpoolCommand, timeout: float) -> SpoolResponse:
    try:
        response = carrier.await_response(cmd.id, timeout)
    except ToolError as exc:
        # A carrier can retry a ping. After dispatch only the transport knows
        # that a fresh request could apply a second edit.
        if cmd.op in _MUTATIONS and exc.retryable:
            raise ToolError(exc.category, exc.message, exc.fix, candidates=exc.candidates) from exc
        raise
    # The ledger's integer sequence can collide across independently started
    # clients. A cached reply must prove which write actually reached FL.
    if cmd.op in _MUTATIONS and (
        response.outcome_unknown or (response.duplicate and not response.ok)
        or response.id != cmd.id or response.op != cmd.op
        or response.request_id != cmd.request_id or response.project_epoch != cmd.project_epoch
    ):
        raise ToolError(
            "operation_unsafe",
            "FL Studio's reply did not match this edit. Its outcome is unknown.",
            "Inspect the open song before retrying. The edit may already have been applied.",
        )
    return response


class Transport:
    """One send path; carriers listed best-capability first (UDP before the
    file spool), each asked ``is_live()`` per call - evidence, never a flag."""

    def __init__(self, carriers: list[Carrier], *, roots: list[Path] | None = None) -> None:
        """``roots`` is the id-resume seam (tmp_path in tests); defaults to
        the real spool tree, where the consumer's ledger lives regardless of
        which carrier delivers."""
        self._carriers = carriers
        # The lock serializes id allocation: MCP dispatches tool calls on
        # concurrent threads, and two sends sharing an id correlates the wrong
        # FL response to the wrong command.
        self._lock = threading.Lock()
        self._project_epoch: str | None = None
        self._roots = list(roots) if roots is not None else spool_roots()
        self._next_id: int | None = None
        self._sent: dict[int, Carrier] = {}  # id -> the carrier that took it

    @property
    def project_epoch(self) -> str | None:
        return self._project_epoch

    def bind_project(self, epoch: str) -> None:
        """A session may confirm the same Bridge project, never change it."""
        with self._lock:
            if not valid_project_epoch(epoch) or self._project_epoch not in (None, epoch):
                raise _wrong_project()
            self._project_epoch = epoch

    def command(self, op: str, **args: Any) -> SpoolCommand:
        """Schema-validated (schemas.OP_ARGS), sequence-numbered. Resolve
        unions at the boundary: the consumer sees the validated, normalized
        form ("C4" is already 60), never the caller's raw input."""
        if op not in OP_ARGS:
            raise ValueError(f"unknown spool op {op!r}; expected one of {sorted(OP_ARGS)}")
        validated = OP_ARGS[op](**args).model_dump(mode="json")
        with self._lock:
            # Doctor binds a project without sending a command. Leave the
            # full history scan until the first allocation, under its lock.
            if self._next_id is None:
                self._next_id = resume_next_id(self._roots)
            # The membership check above is what makes this cast honest.
            cmd = SpoolCommand(id=self._next_id, op=cast(SpoolOp, op), args=validated)
            if op in _MUTATIONS:
                if self._project_epoch is None:
                    raise _wrong_project()
                # Old consumers reject v3 instead of silently ignoring the binding.
                cmd.proto = 3
                cmd.project_epoch = self._project_epoch
                cmd.request_id = secrets.token_hex(16)
            self._next_id += 1
        return cmd

    def request(self, cmd: SpoolCommand, timeout: float) -> SpoolResponse:
        """docs/30 Surface 2, frozen: dispatch on the best live carrier and
        block for that carrier's response."""
        return _receipt(self._dispatch(cmd), cmd, timeout)

    # The staged halves request() composes - today's call-sites send, record
    # bookkeeping, then block; both shapes share the one dispatch rule.

    def send(self, op: str, **args: Any) -> SpoolCommand:
        cmd = self.command(op, **args)
        self._sent[cmd.id] = self._dispatch(cmd)
        return cmd

    def await_response(self, command: SpoolCommand, timeout: float) -> SpoolResponse:
        carrier = self._sent.pop(command.id, None)
        if carrier is None:
            raise CarrierUnavailable(f"command {command.id} was not sent by this transport")
        return _receipt(carrier, command, timeout)

    def _dispatch(self, cmd: SpoolCommand) -> Carrier:
        """The ONE carrier decision (R4 B3-1, generic): the first live carrier
        takes the command; a send-time refusal (CarrierUnavailable) falls
        through to the next WITH THE SAME ID."""
        if cmd.op in _MUTATIONS and (
            cmd.proto != 3 or self._project_epoch is None or cmd.project_epoch != self._project_epoch
            or not valid_project_epoch(cmd.request_id)
        ):
            raise _wrong_project()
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
