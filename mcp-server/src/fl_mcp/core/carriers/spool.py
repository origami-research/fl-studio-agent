"""The file-mailbox carrier: command/response directories between
the server and the code running inside FL (the Bridge).

UGLY(U2), quarantined: FL's embedded-Python sandbox. ``open()`` works only
inside FL's data tree and only 'Piano roll scripts' accepts writes;
``os.remove`` raises SystemError - so consumption is tombstones + a ledger,
never deletion. Every rule here was measured, not guessed (docs/21).

Wire layout, per spool root (the server is the only writer of ``commands/``,
the in-FL consumer the only writer of ``responses/`` and the ledger):

    <root>/commands/000001.json   SpoolCommand, atomically written
    <root>/commands/queue.json    {"proto": 2, "ids": [...]} - pending ids;
                                  the consumer iterates THIS, never listdir
                                  (directory scanning is unmeasured in FL's
                                  sandbox; open-read and exists are measured).
                                  An edit of the song is in no queue: the Bridge
                                  runs it only when the controller script names it
    <root>/responses/000001.json  SpoolResponse from the consumer
    <root>/consumed.json          the consumer's fail-closed applied-ids ledger

Commands are mirrored to every candidate root because FL's read grants are
wider than its write grants and differ per folder (measured, flpaths) - the
consumer reads from whichever root it can and records consumption in
whichever root accepts a write.
"""

from __future__ import annotations

import functools
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

from pydantic import ValidationError

from fl_mcp import errors
from fl_mcp.contract import ENV_SPOOL_ROOT
from fl_mcp.core import shared_file
from fl_mcp.fl.paths import SPOOL_SUBDIRS, fl_settings_dirs, fl_user_data_dir
from fl_mcp.schemas import SCHEMA_VERSION, SpoolCommand, SpoolResponse

from . import CarrierUnavailable

log = logging.getLogger(__name__)

QUEUE_FILE = "queue.json"
_RESPONSE_POLL_INTERVAL = 0.05


def text_hash(data: bytes) -> str:
    """FNV-1a, 64 bits, as the Bridge computes it: which bytes an edit means, not a secret."""
    value = 0xCBF29CE484222325
    for byte in data:
        value = (value ^ byte) * 0x100000001B3 & 0xFFFFFFFFFFFFFFFF
    return f"{value:016x}"


class SpoolUnavailable(CarrierUnavailable):
    """FL Studio's settings folder could not be found or written."""


class SpoolCarrier:
    """The Carrier contract over the file mailbox."""

    def __init__(self, roots: Callable[[], list[Path]]) -> None:
        """``roots`` names the mailbox of the FL being controlled, read at each use."""
        self._roots = roots

    def is_live(self) -> bool:
        """Always eligible: the mailbox is the base medium every other carrier
        falls back to, and its availability is only decidable by writing (FL's
        grants differ per folder - measured), where failure carries the
        actionable message."""
        return True

    def send(self, cmd: SpoolCommand) -> None:
        """Atomically written and queued in every root that accepts writes."""
        self._write(cmd, queued=True)

    def _write(self, cmd: SpoolCommand, *, queued: bool) -> str:
        """The command's text, in every root that accepts writes."""
        roots = self._roots()
        if not roots:
            raise SpoolUnavailable(
                "Could not tell which FL Studio to send this to, or found no FL Studio settings folder "
                f"({fl_user_data_dir() / 'FL Studio' / 'Settings'}). Open one FL Studio."
            )
        text = cmd.model_dump_json(indent=2) + "\n"
        failures: list[str] = []
        for root in roots:
            try:
                # The Bridge makes its own folder: without it, no Bridge reads this command.
                (root / "commands").mkdir(exist_ok=True)
                shared_file.write_text(root / "commands" / f"{cmd.id:06d}.json", text)
                if queued:
                    self._update_queue(root, add=cmd.id)
            except (OSError, shared_file.Unreadable) as exc:
                failures.append(f"{root}: {exc}")
        if len(failures) == len(roots):
            raise SpoolUnavailable(
                "Could not write to any spool location:\n  " + "\n  ".join(failures)
            )
        return text

    def await_response(self, cmd_id: int, timeout: float) -> SpoolResponse:
        """Block for the in-FL consumer's confirmation; raises ToolError
        (note_plane_unavailable) on timeout - never claims unverified success.

        On timeout stop queued copies. A consumer may already have read one or
        applied the command before its reply was lost."""
        deadline = time.monotonic() + timeout
        try:
            while (response := self._read_response(cmd_id)) is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise errors.note_plane_unavailable(cmd_id, timeout)
                time.sleep(min(_RESPONSE_POLL_INTERVAL, remaining))
        except errors.ToolError:
            self._forget(cmd_id, tombstone=True)
            raise
        self._forget(cmd_id, tombstone=False)
        return response

    # -- edits, which the controller script has the Bridge run --------------------

    def offer(self, cmd: SpoolCommand) -> str:
        """Write an edit for the Bridge to run when the controller script says so; it is in no queue.
        Returns the hash of its text, the same in every root."""
        return text_hash(self._write(cmd, queued=False).encode())

    def receipt(self, cmd_id: int) -> SpoolResponse | None:
        """What the Bridge says became of an edit; None when it never claimed it. The file is the claim:
        nothing deletes it."""
        return self._read_response(cmd_id)

    def withdraw(self, cmd_id: int) -> None:
        """The Bridge no longer takes up this edit. Raises when that is not certain."""
        roots = self._roots()
        if not roots:
            raise SpoolUnavailable("FL Studio's mailbox is gone.")
        for root in roots:
            shared_file.write_object(root / "commands" / f"{cmd_id:06d}.json", {"consumed": True, "id": cmd_id})

    # -- wire-format jobs -------------------------------------------------------

    def _read_response(self, cmd_id: int) -> SpoolResponse | None:
        for root in self._roots():
            path = root / "responses" / f"{cmd_id:06d}.json"
            payload = shared_file.read_object(path)
            if payload is None:
                continue
            try:
                return SpoolResponse.model_validate(payload)
            except ValidationError as exc:
                raise shared_file.Unreadable(path, "it is not a reply to a command") from exc
        return None

    def _forget(self, cmd_id: int, *, tombstone: bool) -> None:
        """Drop a settled command from every queue; tombstone a cancelled one so
        the consumer treats it exactly like an applied-and-consumed command.

        Each step runs on its own: one that fails must not leave the other undone."""
        for root in self._roots():
            steps = [functools.partial(self._update_queue, root, remove=cmd_id)]
            if tombstone:
                path = root / "commands" / f"{cmd_id:06d}.json"
                steps.insert(0, functools.partial(shared_file.write_object, path, {"consumed": True, "id": cmd_id}))
            for step in steps:
                try:
                    step()
                except (OSError, shared_file.Unreadable):
                    # The consumer's ledger still refuses a replay; a stale queue
                    # entry only costs a skip.
                    log.exception("could not settle command %d under %s", cmd_id, root)

    def _update_queue(self, root: Path, *, add: int | None = None, remove: int | None = None) -> None:
        """Change one root's pending-ids index. Other copies of this server change it too."""
        path = root / "commands" / QUEUE_FILE
        with shared_file.locked(path):
            payload = shared_file.read_object(path)
            ids = [] if payload is None else payload.get("ids")
            if not isinstance(ids, list) or any(type(i) is not int for i in ids):
                raise shared_file.Unreadable(path, "it does not hold a list of command numbers")
            pending = set(ids)
            if add is not None:
                pending.add(add)
            pending.discard(remove)
            shared_file.write_object(path, {"proto": SCHEMA_VERSION, "ids": sorted(pending)})


def spool_roots() -> list[Path]:
    """The session spool override, or measured writable FL settings roots."""
    override = os.environ.get(ENV_SPOOL_ROOT)
    if override:
        return [Path(override)]
    return [settings / sub for settings in fl_settings_dirs() for sub in SPOOL_SUBDIRS]


def mailbox_roots(pid: int | None) -> list[Path]:
    """The mailbox of the Bridge in FL process ``pid``: every file either side writes is in it.
    None, when it is not known which FL is meant, has none."""
    return [] if pid is None else [root / str(pid) for root in spool_roots()]
