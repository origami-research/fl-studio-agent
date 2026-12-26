"""The note lanes (docs/30 Surface 3 concrete Lanes) and the session's note state.

- **FileLane ("project-write")**: raw surgery via flpkit + an FL reload. The
  only lane that honors a pattern/channel target by construction - the
  pyscript/spool lane is TARGET-BLIND (a piano-roll script edits whichever
  score is open), so routing notes through it stamped target-claiming
  receipts on writes that all landed in one roll (dogfood, docs/21 A12).
- **BridgeLane ("bridge")**: live targeted notes via the native Bridge plugin
  over the transport. Eligible per call from evidence only - its ``can_serve``
  is the one-liner over ``core.router.bridge_provides``.

Note state (docs/27 "Note state"): FL has no live note getter, so a lane
returns the target's notes as FL now has them - the file lane re-reads the
bytes it wrote; the bridge lane takes FL's acknowledgement of the command as
the confirmation and, when FL can save, re-reads the saved project instead.
That state is recorded in the store, and ``read_notes``/``all_notes`` overlay
it on the project FL loaded, so a read always returns what FL has now.

Routing itself is ``core.router.route`` via ``fl_mcp.ops.notes`` - no note
branch lives here. A lane failure RAISES; it never silently falls through - a
bridge timeout is ambiguous (the command may still apply on a later tick), so
retrying the same notes on the file lane inside the same call could
double-apply. The breaker records the failure and the NEXT call routes around
the bridge.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from fl_mcp import errors, flp
from fl_mcp.contract import FLLicense
from fl_mcp.core.router import (
    FILE_PROVIDES,
    Capabilities,
    Operation,
    bridge_provides,
    satisfied,
)
from fl_mcp.errors import NotePlaneUnavailable, WriteRejected
from fl_mcp.fl.process import bridge_pid, fl_process_running, pid_alive
from fl_mcp.schemas import Note, Target
from fl_mcp.store import ProjectRevision, file_revision, roll_revision

from . import controls
from .detect import (
    BRIDGE_HEARTBEAT_FILE,
    BRIDGE_HEARTBEAT_FRESH_SECONDS,
    _selected_channel,
    read_heartbeat,
)
from .link import LIVE_ANSWER_SECONDS

if TYPE_CHECKING:
    from .facade import FLSession

log = logging.getLogger(__name__)

T = TypeVar("T")

# ActionEntry.id for writes that never went through the spool.
NO_COMMAND_ID = 0

# The bridge applies on its next tick; its spool poll answers well within this.
BRIDGE_RESPONSE_TIMEOUT_SECONDS = 10.0

# On FL 2026 for Mac, the new file appeared 25-35 ms after ctl.save replied.
# Check immediately, then back off through slower saves without resending the edit.
SAVE_READBACK_DELAYS = (0.0, 0.01, 0.01, 0.02, 0.04, 0.08)
# An undo has no other confirmation of the file, so it waits for a large song's save.
UNDO_SAVE_DELAYS = (*SAVE_READBACK_DELAYS, *[0.25] * 20)

# The op kinds these lanes execute (fl_mcp/ops/notes.py declares them).
NOTE_KINDS = ("write_notes", "clear_notes")


def refuse_if_bridge_stalled(session: FLSession) -> None:
    """A note write found no live Bridge: say so when the reason is a loaded
    session Bridge whose GUI-thread tick has stopped (a locked Mac, a modal
    dialog). The producer must hear that diagnosis, not "open the prepared song".
    """
    root = session.session_spool_root
    if root is None:
        return
    heartbeat = read_heartbeat(root / BRIDGE_HEARTBEAT_FILE)
    if heartbeat.at is None or heartbeat.age <= BRIDGE_HEARTBEAT_FRESH_SECONDS:
        return
    if not pid_alive(bridge_pid(root)):
        return  # FL itself is gone; the liveness path owns that story
    age = int(heartbeat.age)
    log.warning("the Bridge is loaded but has not ticked for %d s; FL's GUI thread is not pumping", age)
    raise errors.ToolError(
        "note_plane_unavailable",
        f"FL Studio has stopped responding to note edits for {age} s, so these notes were not written.",
        "FL is blocked, usually by a dialog or a locked screen. Wait a moment and retry the write.",
        retryable=True,
    )


def project_revision(session: FLSession) -> ProjectRevision | None:
    """Compare file revisions directly. FL and Python clocks can disagree,
    and replacing a file can preserve its timestamp."""
    if session.project is None:
        return None
    try:
        return file_revision(session.project)
    except OSError:
        return None


def known_notes(session: FLSession, target: Target) -> list[Note] | None:
    """The target's notes as FL has them now: this session's confirmed write,
    else the project (FL loaded it, or saved it since, so it holds the rest).
    None when neither exists: the session never saw that track's notes."""
    written = session.store.notes_at(target, project_revision(session))
    if written is not None:
        return written
    if session.project is None or not session.project.is_file():
        return None
    try:
        return _project_notes(session, target)[1]
    except (flp.FlpError, OSError):
        # A project caught mid-save by FL reads torn; that is "unknown", not a crash.
        log.exception("could not read pattern %d channel %d from %s", target.pattern, target.channel, session.project)
        return None


def _before_write(session: FLSession, op: Operation) -> list[Note] | None:
    """Use the lane's existing baseline read, after any required project save."""
    before = known_notes(session, op.target)
    if op.expected_revision is not None and (before is None or roll_revision(before) != op.expected_revision):
        raise WriteRejected(
            f"The original note roll changed or is unreadable in pattern {op.target.pattern}, "
            f"channel {op.target.channel}. No replacement was sent.",
            fix="Read the current notes and apply the change to that version.",
            retryable=False,
        )
    return before


def read_notes(session: FLSession, target: Target) -> list[Note]:
    notes = known_notes(session, target)
    if notes is None:
        raise NotePlaneUnavailable(
            f"The notes on pattern {target.pattern}, channel {target.channel} cannot be read.",
            fix="Check that the session has the saved project. Read this track again before changing it.",
            retryable=False,
        )
    return notes


def all_notes(
    session: FLSession, project: flp.FlpProject | None = None, *,
    patterns: set[int] | None = None, channel: int | None = None,
) -> dict[tuple[int, int], list[Note]]:
    """Every (pattern, channel)'s notes as FL has them now: the project FL
    loaded, with each target this session wrote replaced by its confirmed state."""
    def selected(p: int, c: int) -> bool:
        return (patterns is None or p in patterns) and (channel is None or c == channel)

    by_target: dict[tuple[int, int], list[Note]] = {}
    if session.project is not None and session.project.is_file():
        project = project or flp.read(session.project)
        for note in project.notes:
            if selected(note.pattern, note.channel):
                by_target.setdefault((note.pattern, note.channel), []).append(_tool_note(note, project.ppq))
    for target, notes in session.store.written(project_revision(session)).items():
        if selected(*target):
            by_target[target] = notes
    return by_target


def _commit(
    session: FLSession,
    op: Operation,
    before: list[Note],
    after: list[Note],
    backend: str,
    command_id: int,
) -> list[Note]:
    """Make ``after`` - the state FL confirmed - this session's state of the target.

    The store sets the state before it appends to the durable action log, so
    a failing log append cannot leave reads stale; that failure must not fail
    an edit FL already applied, and it is logged with its traceback (found
    live: a store-path bug made every applied write report a traceback)."""
    try:
        session.store.record_write(
            op.target, before, after, op.mode, backend, command_id, revision=project_revision(session)
        )
    except Exception:
        log.exception("action-log append failed after the %s backend applied", backend)
    # The agent-echo suppressant (docs/27 §5): report the confirmed state so
    # the observer's next diff never attributes this write to the user.
    session.observer.record_agent_write(op.target, after)
    return after


def select_only(session: FLSession, channel: int, *, unchanged: str) -> None:
    """Select exactly ``channel`` in FL and confirm it before a Bridge command.

    The Bridge's host calls act on FL's selection: notes land in the first
    selected channel, and a loaded file in every selected one. The controller's
    ``select_channels`` selects that one channel and deselects the rest
    (``channels.selectOneChannel``); the readback is mandatory, so a Bridge
    command is never sent unless FL reports the requested channel.
    ``unchanged`` tells the caller's user what did not happen on a refusal.
    """
    response = session.link.request("select_channels", args=[[channel]], timeout=LIVE_ANSWER_SECONDS)
    if not response.ok:
        detail = response.err or "no detail"
        if errors.is_operation_unsafe(detail):
            raise errors.operation_unsafe("select_channels")
        raise errors.ToolError(
            "fl_api_error",
            f"FL Studio would not select channel {channel}: {detail}. {unchanged}",
            "Retry after FL finishes its current operation.",
            retryable=True,
        )
    selected = _selected_channel(session.link)
    if selected != channel:
        actual = "an unknown channel" if selected is None else f"channel {selected}"
        raise errors.ToolError(
            "fl_api_error",
            f"FL Studio stayed on {actual} instead of channel {channel}. {unchanged}",
            "Retry after FL settles.",
            retryable=True,
        )
    # selectedChannel(canBeNone=1, offset=1) is the second selected channel, or
    # the last one when fewer are selected (live, API 45), so it equals the first
    # only when exactly one channel is selected.
    also = session.link.call("channels.selectedChannel", [1, 1])
    if also != channel:
        raise errors.ToolError(
            "fl_api_error",
            f"FL Studio kept channel {also} selected beside channel {channel}. {unchanged}",
            "Retry after FL settles.",
            retryable=True,
        )


class FileLane:
    """Project-write: the file on disk is the source of truth; FL reloads to
    show it. write_notes verifies by re-reading the bytes it wrote."""

    name: Literal["project-write"] = "project-write"

    def __init__(self, session: FLSession) -> None:
        self._session = session

    def can_serve(self, op: Operation, caps: Capabilities) -> bool:
        return op.kind in NOTE_KINDS and satisfied(op.requires, FILE_PROVIDES)

    def apply(self, op: Operation, data: Sequence[Note]) -> list[Note]:
        # clear_notes IS a replace-with-empty write (ops/notes.py sends
        # data=[] and mode="replace"); one path serves both kinds.
        session = self._session
        target = op.target
        if session.project is None:
            # A live Bridge that could not verify the target channel, and no file to edit.
            log.warning("note write refused: the Bridge cannot target channel %s and no project file is configured",
                        target.channel)
            raise NotePlaneUnavailable(
                "FL Studio could not confirm which track to write to, so these notes were not written.",
                fix="FL may be busy. Retry the write in a moment.",
            )
        session._prepare_file_write()
        before = _before_write(session, op) or []
        try:
            flp.write_notes(session.project, list(data), pattern=target.pattern, channel=target.channel, mode=op.mode)
        except flp.FlpError as exc:
            log.warning("project-file %s did not verify: %s", op.kind, exc)
            raise WriteRejected(
                f"The notes could not be written: {exc}",
                fix="The song was left unchanged. Retry the write.",
            ) from exc
        ppq, after = _project_notes(session, target)
        if op.mode == "replace" and not data:
            _verify_roll(op, before, data, after, ppq)
        _commit(session, op, before, after, self.name, NO_COMMAND_ID)
        session._reload_fl()
        return after


# FL's piano roll window (midi.widPianoRoll, the ui module's window ids).
PIANO_ROLL_WINDOW = 3


def close_piano_roll(session: FLSession) -> None:
    """Close FL's piano roll before the Bridge adds or clears notes (FHD_AddNotesToPR).

    Issue #290, reproduced on a dev box 2026-11-02 (FL 2026 trial, a 4,000-note song):
    with the piano roll open while the Bridge wrote, FL froze during the next checks'
    playback and never answered again (3 of 3 runs); with it closed during the writes,
    the same writes and checks ran clean (4 of 4), including with the piano roll opened
    after the writes. The window is closed, never reopened: the user opens it again.
    A failure to close is logged and the write goes ahead; it is not worth losing it.
    """
    try:
        if session.link.call("ui.getVisible", [PIANO_ROLL_WINDOW]):
            session.link.command("ui.hideWindow", [PIANO_ROLL_WINDOW])
            log.info("closed FL's piano roll before a Bridge note edit (issue #290)")
    except errors.ToolError as exc:
        log.warning("could not close FL's piano roll before a Bridge note edit: %s", exc.message)


class BridgeLane:
    """Live targeted notes via the native Bridge plugin, which consumes the
    same v2 spool as the pyscript but is not target-blind: as an effect it can
    set PatNum on FHD_AddNotesToPR (licensed SDK declaration; PROBE_VERDICT Q2)."""

    name: Literal["bridge"] = "bridge"

    def __init__(self, session: FLSession) -> None:
        self._session = session

    def can_serve(self, op: Operation, caps: Capabilities) -> bool:
        return op.kind in NOTE_KINDS and satisfied(op.requires, bridge_provides(op, caps))

    def apply(self, op: Operation, data: Sequence[Note]) -> list[Note] | None:
        session = self._session
        target, notes, mode = op.target, list(data), op.mode
        before = _before_write(session, op)
        if not notes and mode == "merge":
            return before  # nothing to add: FL is not touched
        close_piano_roll(session)
        ppq = self._ppq() if notes else None
        # The Bridge writes to whichever channel is selected when the command arrives, so
        # nothing may run between this confirmed selection and the send. It stays selected.
        if target.channel is not None:
            select_only(session, target.channel, unchanged="No notes were written.")
        # The wire writes notes with add_notes and empties a track with clear_notes, so a
        # replace with no notes is a clear, as it is on the file lane.
        if notes:
            command_id = self._send("add_notes", target=target, notes=notes, mode=mode, ppq=ppq)
        else:
            command_id = self._send("clear_notes", target=target)
        # FHD_AddNotesToPR has no getter. A fresh FL save outranks the acknowledgement.
        saved = self._saved_state(target, command_id)
        if saved is not None:
            ppq, after = saved
            _verify_roll(op, before or [], notes, after, ppq)
        elif target.channel is not None and (now := _selected_channel(session.link)) not in (None, target.channel):
            raise WriteRejected(
                f"Channel {now} was selected in FL Studio during this edit to channel {target.channel}, "
                "so the edit may have changed either one.",
                fix="Ask the user to check both channels, and to undo in FL Studio if the wrong one changed. "
                    "Do not repeat the edit before that.",
                retryable=False,
            )
        elif mode == "replace":
            after = notes
        elif before is not None:
            after = [*before, *notes]
        else:
            # A merge onto a track this session never saw: FL has the notes,
            # but what else is on the track is unknown, so nothing is recorded.
            log.info("bridge command %d merged onto an unknown baseline; state not recorded", command_id)
            return None
        return _commit(session, op, before or [], after, self.name, command_id)

    def _send(self, op: str, **args: Any) -> int:
        """Spool one command and block for the bridge's response; returns the
        command id. A refusal or timeout raises - never a maybe - and the
        breaker learns the outcome either way (docs/27 §3)."""
        session = self._session
        with session._transport_use():
            cmd = session.transport.send(op, **args)
            try:
                resp = session.transport.await_response(cmd, timeout=BRIDGE_RESPONSE_TIMEOUT_SECONDS)
            except errors.ToolError:
                # An unacked command with FL gone is the hard-failure signature
                # (the command may have been the trigger); a live FL that missed
                # the window is soft - re-ping before the next bridge use.
                if fl_process_running():
                    session.breaker.record_soft_failure()
                else:
                    session.breaker.record_hard_failure(f"{op} command {cmd.id} unacked; FL not running")
                raise
        if not resp.ok:
            session.breaker.record_soft_failure()
            log.warning("the Bridge refused spool command %d (%s): %s", cmd.id, op, resp.err)
            raise WriteRejected(
                "FL Studio refused the note edit, so nothing was written.",
                fix="Retry the write.",
            )
        session.breaker.record_success()
        return cmd.id

    def _ppq(self) -> int | None:
        """The PPQ stamp for spooled note commands: FL's live one (the hello's
        getRecPPQ), as every other read is live; the song FL opened only when the
        controller does not answer (the Bridge, which takes the notes, may still).
        None lets the consumer fall back (the bridge assumes 96 and flags it in its
        response summary)."""
        session = self._session
        hello = session._ensure_hello()
        if hello is not None:
            return hello.ppq
        if session.project is not None and session.project.is_file():
            try:
                return flp.read(session.project).ppq
            except flp.FlpError:
                log.exception("could not read ppq from %s", session.project)
        return None

    def _saved_state(self, target: Target, command_id: int) -> tuple[int, list[Note]] | None:
        """FL's saved post-write state of the target, when FL can save.

        Saving through FL closes the live-to-file boundary without a reload,
        so the parsed file is a readback of the live session, but only if the
        save rewrote that file. ctl.save is acknowledged whether or not it did
        (FL may have another song open, or not have written the file yet);
        reading the project then returned the notes from before the write
        (none on an empty channel), so a real write read "(0)" in its action
        sentence and was recorded with no notes.
        A trial FL cannot save, and a session without a readable project has
        nothing to save to; these, a save that left the file as it was, and a
        failed save leave FL's acknowledgement as the confirmation (None here).
        """
        session = self._session
        if session.fl_license is FLLicense.TRIAL or session.project is None or not session.project.is_file():
            return None
        try:
            saved = read_next_save(session, lambda: _project_notes(session, target), SAVE_READBACK_DELAYS)
        except errors.ToolError:
            log.exception("bridge command %d applied; its saved-state readback failed", command_id)
            return None
        if saved is None:
            log.warning(
                "bridge command %d applied, but no new readable save appeared at %s. "
                "FL's acknowledgement confirms the write", command_id, session.project,
            )
        return saved


def read_next_save(session: FLSession, read: Callable[[], T], delays: Sequence[float]) -> T | None:
    """Save the song through FL and ``read`` its file once FL has replaced it; None when
    no new readable file appeared within ``delays``."""
    before = project_revision(session)
    if before is None:
        return None  # nothing to tell a new file from
    controls.save_project(session)
    for delay in delays:
        if delay:
            session._sleep(delay)
        try:
            if project_revision(session) not in (None, before):
                return read()
        except (OSError, flp.FlpError):
            # FL can remove or lock the file before its replacement is readable.
            continue
    return None


def save_undone(session: FLSession) -> None:
    """Make the song file hold what FL went back to. Each edit on a licensed FL saves the
    song, so after an undo the file, and every read that falls back to it, has the undone edit."""
    cause: errors.ToolError | None = None
    try:
        saved = read_next_save(session, lambda: flp.read(session.project), UNDO_SAVE_DELAYS)
    except errors.ToolError as exc:
        saved, cause = None, exc
    if saved is None:
        raise errors.ToolError(
            "fl_api_error",
            "The change was undone in FL Studio, but FL did not save the song afterwards, so its file still has the change.",
            "Do not undo again. Save the song with fl.save(), then read the notes before editing.",
        ) from cause
    session.observer.reseed()


def _tool_note(note: flp.FlpNote, ppq: int) -> Note:
    """One decoded project note in tool units."""
    return Note(
        key=note.key,
        start=note.position / ppq,
        length=note.length / ppq,
        velocity=min(note.velocity / 127, 1.0),
        pan=note.pan / 128,
        color=int(getattr(note, "color", 0)),
    )


def _project_notes(session: FLSession, target: Target) -> tuple[int, list[Note]]:
    """Decode one target from the project file."""
    project = flp.read(session.project)
    return project.ppq, [_tool_note(n, project.ppq) for n in project.notes_in(target.pattern, target.channel)]


def _verify_roll(op: Operation, before: list[Note], added: Sequence[Note], after: list[Note], ppq: int) -> None:
    """Compare note multiplicities at FL tick precision. FL can requantize expression."""
    def events(roll: Sequence[Note], minimum: int = 0) -> Counter[tuple[int, int, int]]:
        return Counter(
            (n.key, int(n.start * ppq + 0.5), max(minimum, int(n.length * ppq + 0.5))) for n in roll
        )

    # The Bridge writes at least one tick. Existing FL step notes can have zero length.
    expected = events(added, 1)
    actual = events(after)
    if op.mode == "merge":
        expected.update(events(before))
        if expected <= actual:
            return
    elif expected == actual:
        return
    target = op.target
    wanted = "the requested notes" if added else "an empty roll"
    raise WriteRejected(
        f"FL's save did not confirm {wanted} in pattern {target.pattern}, channel {target.channel}.",
        fix=f"Check fl.pattern({target.pattern}).track({target.channel}).notes() before editing again.",
        retryable=False,
    )
