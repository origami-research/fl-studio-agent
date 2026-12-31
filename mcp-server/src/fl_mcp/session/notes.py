"""Writing notes into the open song, and what the session knows of its notes.

The Bridge plugin is the only writer. "merge" adds notes (``add_notes``, FHD_AddNotesToPR);
"replace" gives FL the whole roll as a score file (``load_in_channel``, FHD_LoadInChannel), the
one route that carries every setting FL keeps for a note, so the notes a change did not touch
keep their slides, portamento, mute, fine pitch, release, filter and repeats. Both land in FL's
current pattern and selected channel, which ``run_edit`` sets and checks in the same turn. A write whose Bridge is not live, or does not answer the breaker's check, is refused
before anything reaches FL; the song's file is never edited and FL is never closed.

Note state (docs/27 "Note state"): FL has no live note getter, so a write takes FL's
acknowledgement of the command as the confirmation and, when FL can save, reads the
saved project instead. That state is recorded in the store, and
``read_notes``/``all_notes`` overlay it on the project FL loaded, so a read always
returns what FL has now.

A read never has FL save: the song may hold work the user has not chosen to save (design-decisions.md
ENGINE-SAVES). An overwrite deletes what is on the roll, so it is made only from notes read from the song's
file, while that is known to be the file FL has open and FL has nothing it lacks (``saved_roll``). FL checks
the second again in the turn that overwrites. A licensed FL saves its changes first, which also shows which
file is open. A trial cannot save, so there a roll with notes can be overwritten only in a song that had the
Bridge when FL opened it, until its first change.

A write FL did not confirm RAISES and is never sent twice. The breaker records the failure, and
the next write is checked first.
"""

from __future__ import annotations

import logging
import secrets
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar

from fl_mcp import errors, flp
from fl_mcp.contract import FLLicense
from fl_mcp.core.carriers.spool import text_hash
from fl_mcp.errors import NotePlaneUnavailable, WriteRejected
from fl_mcp.fl.paths import app_data_root
from fl_mcp.fl.process import pid_alive
from fl_mcp.schemas import ChannelRef, EditedNote, Note, NoteWriteMode, SavedSong, SpoolOp, Target
from fl_mcp.store import ProjectRevision, roll_revision

from . import controls
from .detect import (
    BRIDGE_HEARTBEAT_FRESH_SECONDS,
)
from .edits import Edit, SavedAs, run_edit
from .link import LIVE_ANSWER_SECONDS
from .live import SAVE_READBACK_DELAYS, SLOW_SAVE_DELAYS
from .songfile import NEVER_SAVED, UNREPORTED, SongFile

if TYPE_CHECKING:
    from .facade import FLSession

log = logging.getLogger(__name__)

T = TypeVar("T")

NOTE_TIMEOUT_SECONDS = 10.0


def refuse_if_bridge_stalled(session: FLSession) -> None:
    """A note write found no live Bridge: say so when the reason is a loaded
    Bridge whose GUI-thread tick has stopped (a locked Mac, a modal
    dialog). The producer must hear that diagnosis, not "FL is still loading".
    """
    heartbeat = session._report()
    if heartbeat.at is None or heartbeat.age <= BRIDGE_HEARTBEAT_FRESH_SECONDS:
        return
    if not pid_alive(heartbeat.pid):
        return  # FL itself is gone; the liveness path owns that story
    age = int(heartbeat.age)
    log.warning("the Bridge is loaded but has not ticked for %d s; FL's GUI thread is not pumping", age)
    raise errors.ToolError(
        "note_plane_unavailable",
        f"FL Studio has stopped responding to note edits for {age} s, so these notes were not written.",
        "FL is blocked, usually by a dialog or a locked screen. Wait a moment and retry the write.",
        retryable=True,
    )


def newer_save(session: FLSession) -> ProjectRevision | None:
    """The saved state that outdates what this session wrote before it. A file the trial scrambled says
    nothing newer. One that could not be read may, so it counts."""
    read = session.read_song()
    if isinstance(read, SongFile) and read.action == "save":
        return None
    return session.live.file.revision()


def current_song(session: FLSession, what: str) -> flp.FlpProject:
    """The song's file, when with fl's writes it says what FL has now. Never has FL save the song."""
    project = session.song(what)
    if not session.live.whole:
        raise NotePlaneUnavailable(
            f"FL Studio has changes since the song was opened or saved that fl cannot read, so {what} are unknown.",
            fix="fl.tempo, fl.channels and fl.mixer still read what FL has now, and notes can still be added. " + (
                "To read or change the rest, the song has to be saved in a licensed FL Studio."
                if session.fl_license is FLLicense.TRIAL
                else "To read the rest, save the song: fl.save() does, with every change the user has not saved, or "
                "the user does in FL Studio. Then read again."
            ),
            retryable=False,
        )
    return project


def known_notes(session: FLSession, target: Target) -> list[Note] | None:
    """The target's notes as FL has them now, or None when that cannot be known."""
    try:
        return read_notes(session, target)
    except NotePlaneUnavailable as exc:
        log.info("pattern %d channel %d is unknown: %s", target.pattern, target.channel, exc.message)
        return None


def _empty_but_for_writes(session: FLSession, pattern: int) -> bool:
    """Whether every track of the pattern that fl has not written is empty: FL reports a pattern
    nothing was ever put in, and fl's writes, none outdated by a later save, are all that happened to it
    since."""
    outdated = session.store.written().keys() - session.store.written(newer_save(session)).keys()
    if any(written == pattern for written, _ in outdated):
        return False
    if pattern in session.live.empty:
        return True
    try:
        fresh = session.link.call("patterns.isPatternDefault", [pattern])
    except errors.ToolError as exc:
        log.info("FL did not say whether pattern %d is empty: %s", pattern, exc.message)
        return False
    if fresh:
        session.live.empty.add(pattern)
    return bool(fresh)


class Roll(NamedTuple):
    """A roll as the song's file has it, and what shows that FL still has that file open unchanged."""

    notes: list[Note]
    saved: SavedAs


def saved_roll(session: FLSession, target: Target) -> Roll:
    """The target's notes, known well enough to delete: read from the song's file while FL has nothing the
    file lacks. Raises, before FL is asked for any edit, when they cannot be."""
    what = f"the notes on pattern {target.pattern}, channel {target.channel}"
    session.learn_song_file()  # Save As gives the song another file
    clean = session.live.clean()
    session.live.may_edit(f"So {what} were not replaced.")
    if session.fl_license is FLLicense.TRIAL:
        if not clean:
            raise errors.unsaved_in_trial(f"{what} were not replaced")
    elif not clean:
        _save(session, SLOW_SAVE_DELAYS, f"So {what} were not replaced")
    so = f"So {what} were not replaced"
    saved, project = _known_file(session, what, so), session.song(what)
    # In this order: an edit made since the file was read sets FL's flag, and a save changes the file.
    clean = session.live.clean()
    session.live.may_edit(f"So {what} were not replaced.")
    if not clean:
        raise _not_in_file(f"{so}.")
    _known_file(session, what, so)
    notes = [flp.tool_note(n.record) for n in project.notes_in(target.pattern, target.channel)]
    return Roll(notes, saved)


def _not_in_file(so: str) -> WriteRejected:
    return WriteRejected(
        f"FL Studio has changes that are not in the song's file yet. {so}",
        "The user saves the song in FL Studio. Then read the notes again before replacing them.",
    )


def _is_known(session: FLSession) -> bool:
    """Whether the song's file is the one FL has open, and the one an app that keeps copies of it means."""
    return session.live.file.is_open() and (session.host_file is None or session.is_host_file())


def _other_file(session: FLSession, so: str) -> errors.ToolError:
    return errors.other_file_open(
        so, trial=session.fl_license is FLLicense.TRIAL, by_app=session.host_file is not None)


def _saved_as(session: FLSession) -> SavedAs | None:
    """The song's file as it is now, for FL to compare with what it has open. None: FL is not seen to have it open."""
    revision = session.live.file.revision()
    saves = session.live.file.saves
    if session.project is None or revision is None or saves is None or not _is_known(session):
        return None
    _, _, size, modified = revision
    return session.live.outside, saves, str(session.project.absolute()), size, modified


def _known_file(session: FLSession, what: str, so: str) -> SavedAs:
    """``_saved_as``, or why ``what`` is unknown. ``so``: what was therefore not done."""
    if (saved := _saved_as(session)) is not None:
        return saved
    if session.song_file in (NEVER_SAVED, UNREPORTED):
        session.song(what)  # raises that reason
    raise _other_file(session, so)


def require_saved(session: FLSession) -> SavedSong:
    """The file FL has open, once it is known to be and FL says, in one turn of its main thread, that the file
    holds everything. Raises otherwise. Only reads: FL is never asked to save."""
    session.learn_song_file()
    clean = session.live.look()
    saved = _known_file(session, "its unsaved changes", "So its unsaved changes are unknown")
    session.song("its unsaved changes")
    _, _, path, size, modified = saved
    if not clean:  # fl can know of a change that the controller script no longer does (editor.py PatternNamed)
        raise _may_be_unsaved("the song may have changes that its file does not")
    song = {"saved": True, "path": path, "size": size, "modified_ns": modified}
    answer = session.link.call("state.saved", list(saved))
    if answer != song or [type(answer[k]) for k in song] != [bool, str, int, int]:  # 1 is not true here
        raise _may_be_unsaved(answer.get("why") if isinstance(answer, dict) else f"FL Studio answered {answer!r}")
    return SavedSong(saved=True, path=path, size=size, modified_ns=modified)


def _may_be_unsaved(why: str) -> errors.ToolError:
    return errors.ToolError(
        "operation_unsafe",
        f"The open song may have unsaved work: {why}. Nothing was changed.",
        "The user saves the song in FL Studio, then check again.",
    )


def save_song(session: FLSession) -> None:
    """Save the song, and see that FL wrote it to a file. A song nothing has changed is as saved as it can be. FL
    can then make no save (evidence of issue #471), and nothing would show whether one is to come, so it is not asked."""
    session.learn_song_file()
    if session.live.clean():
        _may_save(session)
    elif not _save(session, SLOW_SAVE_DELAYS):
        raise _other_file(session, "It was asked to save, and wrote no file that fl could see")


def _may_save(session: FLSession, so: str = "So it was not saved") -> None:
    """Raise when FL cannot save the song, or an app that keeps copies of one file means another than the open one."""
    controls.require_can_save(session)
    if session.host_file is not None and not _is_known(session):
        raise _other_file(session, so)


def _save(session: FLSession, delays: Sequence[float], so: str = "So it was not saved") -> bool:
    """Have FL save the song, which has changes. Whether FL was seen to write it, ``delays`` after it at the latest.
    With no app that keeps copies, the save shows which file is open."""
    _may_save(session, so)
    if not controls.save_project(session, delays):
        return False
    session.live.saved()
    return True


def require_saves(session: FLSession, undone: str) -> None:
    """Refuse, before its first edit, a call that overwrites notes more than once: the first overwrite is a
    change of the song, so the next needs FL to save it. ``undone`` says what was therefore not done."""
    if session.fl_license is FLLicense.TRIAL:
        raise errors.unsaved_in_trial(undone)
    session.learn_song_file()
    session.song("its notes")


def _before_write(
    session: FLSession, target: Target, mode: NoteWriteMode, seen: list[Note] | None,
    expected_revision: str | None, ppq: int,
) -> tuple[list[Note] | None, SavedAs | None]:
    """The notes the write starts from, and for one that overwrites them, what FL must still have open.
    ``seen``: the notes the caller takes the roll to have. Where FL cannot save, or its file cannot be read, a
    roll known to be empty is added to instead, which deletes nothing if it is not."""
    before, saved = known_notes(session, target), None
    if mode == "replace":
        can_save = session.fl_license is not FLLicense.TRIAL and not isinstance(session.read_song(), SongFile)
        if can_save or before != []:
            before, saved = saved_roll(session, target)
        # A source index also selects hidden settings. Two notes identical on the
        # kernel wire can trade places without changing the roll's public revision.
        if seen is not None and not same_notes(seen, before, ppq, ordered=expected_revision is not None):
            raise roll_changed(target)
    if expected_revision is not None and (before is None or roll_revision(before) != expected_revision):
        raise roll_changed(target)
    return before, saved


# The notes are not the ones the model read, and someone else may have changed them.
NOTES_CHANGED = "For the next edit the user asks for, read the notes again first."


def roll_changed(target: Target) -> WriteRejected:
    return WriteRejected(
        f"The original note roll changed or is unreadable in pattern {target.pattern}, "
        f"channel {target.channel}. No replacement was sent.",
        NOTES_CHANGED,
    )


def read_notes(session: FLSession, target: Target) -> list[Note]:
    written = session.store.notes_at(target, newer_save(session))
    if written is not None:
        return written
    try:
        return _project_notes(session, target, f"the notes on pattern {target.pattern}, channel {target.channel}")[1]
    except NotePlaneUnavailable:
        if _empty_but_for_writes(session, target.pattern):
            return []
        raise


def all_notes(
    session: FLSession, project: flp.FlpProject | None = None, *,
    patterns: set[int] | None = None, channel: int | None = None,
) -> dict[tuple[int, int], list[Note]]:
    """Every (pattern, channel)'s notes as FL has them now: the project FL
    loaded, with each target this session wrote replaced by its confirmed state."""
    def selected(p: int, c: int) -> bool:
        return (patterns is None or p in patterns) and (channel is None or c == channel)

    by_target: dict[tuple[int, int], list[Note]] = {}
    try:
        project = project or current_song(session, "its notes")
    except NotePlaneUnavailable:
        if patterns is None or not all(_empty_but_for_writes(session, p) for p in patterns):
            raise
    for note in project.notes if project else ():
        if selected(note.pattern, note.channel):
            by_target.setdefault((note.pattern, note.channel), []).append(flp.tool_note(note.record))
    for target, notes in session.store.written(newer_save(session)).items():
        if selected(*target):
            by_target[target] = notes
    return by_target


def readable_notes(session: FLSession, pattern: int) -> dict[tuple[int, int], list[Note]]:
    """The pattern's rolls that can be read: all of them, or, when the song cannot be read,
    only those this session wrote. For a use where a missing roll claims nothing."""
    try:
        return all_notes(session, patterns={pattern})
    except NotePlaneUnavailable as exc:
        log.info("pattern %d is only partly known: %s", pattern, exc.message)
        written = session.store.written(newer_save(session))
        return {target: notes for target, notes in written.items() if target[0] == pattern}


def _commit(
    session: FLSession,
    target: Target,
    before: list[Note],
    after: list[Note],
    mode: NoteWriteMode,
    command_id: int,
) -> list[Note]:
    """Make ``after`` - the state FL confirmed - this session's state of the target.

    The store sets the state before it appends to the durable action log, so
    a failing log append cannot leave reads stale; that failure must not fail
    an edit FL already applied, and it is logged with its traceback (found
    live: a store-path bug made every applied write report a traceback)."""
    try:
        session.store.record_write(
            target, before, after, mode, "bridge", command_id, revision=session.live.file.revision()
        )
    except Exception:
        log.exception("action-log append failed after the Bridge applied command %d", command_id)
    return after


# FL's piano roll window (midi.widPianoRoll, the ui module's window ids).
PIANO_ROLL_WINDOW = 3


def close_piano_roll(session: FLSession) -> None:
    """Close FL's piano roll before the Bridge changes notes.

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


class NoteWriter:
    """Live notes via the native Bridge plugin."""

    def __init__(self, session: FLSession) -> None:
        self._session = session

    def changed(self, target: Target) -> bool:
        """Whether FL has other notes on the target than the caller last read or wrote there."""
        seen = self._session.seen.notes(target)
        now = None if seen is None else known_notes(self._session, target)
        return seen is not None and now is not None and not same_notes(seen, now, self.ppq())

    def write(
        self, target: Target, data: Sequence[Note], mode: NoteWriteMode, *, channel: ChannelRef | None = None,
        seen: list[Note] | None = None, expected_revision: str | None = None,
    ) -> list[Note] | None:
        """The target's notes afterwards, or None when a merge left its total unknown. Refused when the target's
        channel is not ``channel`` any more, and a replacement when the roll does not have the notes ``seen``."""
        session = self._session
        session._require_note_path()
        notes = list(data)
        ppq, fl_version = self.ppq(), session.link.fl_version
        if fl_version is None:
            raise errors.control_plane_unavailable("ctl.hello", LIVE_ANSWER_SECONDS)
        before, saved = _before_write(session, target, mode, seen, expected_revision, ppq)
        if not notes and saved is None:
            return before  # nothing to add: FL is not touched
        notes = [_with_settings(before or [], n) for n in notes]
        close_piano_roll(session)
        if saved is not None:
            edit = self._replace(target, channel, flp.score(flp.note_records(notes, ppq), ppq, fl_version), saved)
        else:
            edit = self._run("add_notes", target, channel, target=target, notes=notes, ppq=ppq)
        if edit.outcome != "applied":
            raise _not_written(session, target, edit, saved)
        # Neither host call has a getter. A fresh FL save outranks the acknowledgement.
        readback = self._saved_state(target, edit.id)
        if readback is not None:
            ppq, after = readback
            _verify_roll(target, mode, before or [], notes, after, ppq)
        elif mode == "replace":
            after = notes
        elif before is not None:
            after = [*before, *notes]
        else:
            # A merge onto a track this session never saw: FL has the notes,
            # but what else is on the track is unknown, so nothing is recorded.
            log.info("bridge command %d merged onto an unknown baseline; state not recorded", edit.id)
            return None
        return _commit(session, target, before or [], after, mode, edit.id)

    def _replace(self, target: Target, channel: ChannelRef | None, score: bytes, saved: SavedAs) -> Edit:
        """Replace the roll with the score's notes. FL reads the file while the edit runs; when it is not
        known whether it did, the file stays."""
        path = app_data_root() / "scores" / f"{secrets.token_hex(8)}.fsc"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(score)
        edit = self._run("load_in_channel", target, channel, saved=saved, path=str(path), hash=text_hash(score))
        if edit.outcome != "unknown":
            _remove(path)
        return edit

    def _run(
        self, op: SpoolOp, on: Target, channel: ChannelRef | None, *, saved: SavedAs | None = None, **args: Any
    ) -> Edit:
        return run_edit(
            self._session, op, args, pattern=on.pattern, channel=channel or on.channel,
            timeout=NOTE_TIMEOUT_SECONDS, saved=saved,
        )

    def ppq(self) -> int:
        """FL's live ticks per beat (the hello's getRecPPQ), which place every note."""
        hello = self._session._ensure_hello()
        if hello is None:
            raise errors.control_plane_unavailable("ctl.hello", LIVE_ANSWER_SECONDS)
        return hello.ppq

    def _saved_state(self, target: Target, command_id: int) -> tuple[int, list[Note]] | None:
        """FL's saved post-write state of the target, when FL can save. That save holds every other
        change in the song too, also one the user makes meanwhile (design-decisions.md ENGINE-SAVES).

        Saving through FL closes the live-to-file boundary without a reload,
        so the parsed file is a readback of the live session, but only once
        FL was seen to write it: ctl.save is acknowledged before that, and
        whether or not it does.
        A trial FL cannot save, and a session without a readable project has
        nothing to save to; these, a save that left the file as it was, and a
        failed save leave FL's acknowledgement as the confirmation (None here).
        """
        session = self._session
        if session.fl_license is FLLicense.TRIAL or session.project is None:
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
    if not _save(session, delays):
        return None
    for delay in delays:
        if delay:
            session._sleep(delay)
        try:
            return read()
        except NotePlaneUnavailable:
            # FL can remove or lock the file before its replacement is readable.
            continue
    return None


def _not_written(session: FLSession, target: Target, edit: Edit, saved: SavedAs | None) -> errors.ToolError:
    where = f"pattern {target.pattern}, channel {target.channel}"
    if edit.outcome == "none":
        clean = session.live.clean()
        if session.live.changed:
            return errors.song_changed(f"No notes were written to {where}. {edit.why}")
        if saved is not None and not clean:
            return _not_in_file(f"No notes were written to {where}. {edit.why}")
        if saved is not None and _saved_as(session) != saved:
            return WriteRejected(f"No notes were written to {where}. {edit.why}", NOTES_CHANGED)
        return edit.not_done(f"No notes were written to {where}. {edit.why}")
    return WriteRejected(
        f"The notes may have been written to {where}. {edit.why}",
        "They can look at the notes there in FL Studio. Do not repeat the edit.",
    )


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError as exc:  # FL already answered, so this cannot fail the edit
        log.warning("could not delete the score %s: %s", path, exc)


def _with_settings(before: Sequence[Note], note: Note) -> Note:
    """The note to write: an edited one with the settings FL has for the note it was read as, any
    other one with FL's defaults."""
    plain = Note(**{name: getattr(note, name) for name in Note.model_fields})
    if isinstance(note, EditedNote):
        if note.index >= len(before) or before[note.index] != note.original:
            raise WriteRejected("The original note changed.", NOTES_CHANGED)
        plain._record = before[note.index]._record
    return plain


def _project_notes(session: FLSession, target: Target, what: str = "these notes") -> tuple[int, list[Note]]:
    """Decode one target from the project file."""
    project = current_song(session, what)
    return project.ppq, [flp.tool_note(n.record) for n in project.notes_in(target.pattern, target.channel)]


SLIDE = 0x0008  # of a record's flags


def _settings(notes: Sequence[Note], ppq: int) -> list[flp.NoteRecord]:
    """The notes with every setting a score carries. FL puts in the channel itself and renumbers the groups."""
    return [
        replace(r, channel=0, group=0, flags=r.flags & SLIDE) for r in flp.note_records(notes, ppq)
    ]


def same_notes(a: Sequence[Note], b: Sequence[Note], ppq: int, *, ordered: bool = False) -> bool:
    """Compared as FL stores them, so FL's rounding is no difference."""
    left, right = _settings(a, ppq), _settings(b, ppq)
    return left == right if ordered else Counter(left) == Counter(right)


def seen_after_merge(seen: list[Note], added: Sequence[Note], after: list[Note], ppq: int) -> list[Note]:
    """FL can round the additions. A save with extra notes or changed originals
    confirms the merge, but the caller has never seen those other changes."""
    if len(after) == len(seen) + len(added) and Counter(_settings(seen, ppq)) <= Counter(_settings(after, ppq)):
        return after
    return seen


def _verify_roll(
    target: Target, mode: NoteWriteMode, before: list[Note], added: Sequence[Note], after: list[Note], ppq: int
) -> None:
    """Check FL's save against what was sent: a replaced roll in every setting, a merged one by the
    key and ticks of its notes, as FL can requantize the expression the Bridge gives it."""
    if mode == "replace":
        if same_notes(added, after, ppq):
            return
    else:
        def events(roll: Sequence[Note], minimum: int = 0) -> Counter[tuple[int, int, int]]:
            return Counter(
                (n.key, int(n.start * ppq + 0.5), max(minimum, int(n.length * ppq + 0.5))) for n in roll
            )

        # The Bridge writes at least one tick. Existing FL step notes can have zero length.
        if events(before) + events(added, 1) <= events(after):
            return
    wanted = "the requested notes" if added else "an empty roll"
    raise WriteRejected(
        f"FL's save did not confirm {wanted} in pattern {target.pattern}, channel {target.channel}.",
        f"fl.pattern({target.pattern}).track({target.channel}).notes() shows what FL has.",
    )
