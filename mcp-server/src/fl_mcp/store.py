"""This session's note state and its durable action log. Pure data.

FL has no live note getter (PROBE_VERDICT Q1, re-checked 2026-10-18), so the
note state of a target this session wrote is the state FL confirmed for that
write; every other target is whatever the project held when FL loaded it,
and a later save of the project (FL saving its live state) supersedes the
records from a different file revision (docs/27 "Note state"). Neither counts once FL
shows a change fl did not make (session/live.py). The state is in memory on purpose: it describes the
FL session this server drives, and a later server must not inherit claims
about an FL that has since been reset. The action log (before/after hashes
and the structured delta per write) is durable history. No FL IO here - the
session feeds it, tools read it.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import TypeAdapter

from fl_mcp.fl import paths

from .schemas import (
    SCHEMA_VERSION,
    ActionEntry,
    Note,
    NoteDelta,
    NoteMove,
    NoteWriteMode,
    Target,
)

# A moved note must land within this window to pair as dragged rather than
# count as delete+insert. Beats for time, semitones for pitch.
MOVE_START_WINDOW_BEATS = 1.0
MOVE_PITCH_WINDOW_SEMITONES = 12

_HASH_LEN = 16  # 64 bits of sha256; ample for per-project note sets

# A pair sitting exactly on the window edge still IS a move; confidence floors
# here instead of hitting 0 (NoteMove requires confidence > 0).
_MIN_MOVE_CONFIDENCE = 0.001


# Device, file identifier, size and nanosecond mtime. Session caches only.
ProjectRevision = tuple[int, int, int, int]
NoteState = dict[tuple[int, int], tuple[ProjectRevision | None, list[Note]]]


def file_revision(project: Path) -> ProjectRevision:
    stat = project.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


@dataclass(frozen=True)
class Seen:
    """The notes the caller last read or wrote in each roll of one song. A replacement is made from
    these, so it may only land while FL still has them (session/notes.py)."""

    # A key with None for its pattern or channel was read whole: a roll it did not list was empty.
    rolls: dict[tuple[int | None, int | None], list[Note]] = field(default_factory=dict)

    def read(self, pattern: int | None, channel: int | None, rolls: dict[tuple[int, int], list[Note]]) -> Seen:
        kept = {
            (p, c): notes for (p, c), notes in self.rolls.items()
            if pattern not in (None, p) or channel not in (None, c)
        }
        return Seen({**kept, (pattern, channel): [], **rolls})

    def copied(self, source: int, dest: int) -> Seen:
        """FL made pattern ``dest`` a copy of ``source``, so the caller knows as much of it."""
        rolls = {(p, c): notes for (p, c), notes in self.rolls.items() if p != dest}
        return Seen(rolls | {(dest, c): notes for (p, c), notes in rolls.items() if p == source})

    def notes(self, target: Target) -> list[Note] | None:
        """None: the caller never read or wrote this roll."""
        p, c = target.pattern, target.channel
        return next((self.rolls[key] for key in ((p, c), (p, None), (None, c), (None, None)) if key in self.rolls), None)


class Store:
    """Per-session note state plus a durable action log. Thread-safe: MCP dispatches concurrently."""

    def __init__(self, project_key: str, root: Path | None = None) -> None:
        self.project_key = project_key
        self.root = root if root is not None else paths.project_dir(project_key)
        self.actions_path = self.root / "actions.jsonl"
        self._lock = threading.Lock()
        self._notes: NoteState = {}

    def record_write(
        self,
        target: Target,
        before: list[Note],
        after: list[Note],
        mode: NoteWriteMode,
        backend: str,
        command_id: int,
        *,
        revision: ProjectRevision | None = None,
    ) -> NoteDelta:
        """Make ``after`` the target's state, then append the ActionEntry.

        The state is set first: the write already landed in FL, so a failing
        log append (raised to the caller) must not leave reads stale."""
        delta = diff_notes(before, after)
        with self._lock:
            self._notes[(target.pattern, target.channel)] = (revision, list(after))
            entry = ActionEntry(
                id=command_id,
                op="clear_notes" if not after and mode == "replace" else "add_notes",
                target=target,
                mode=mode,
                backend=backend,
                before_hash=noteset_hash(before),
                after_hash=noteset_hash(after),
                delta=delta,
                summary=(
                    f"+{len(delta.added)} -{len(delta.removed)} ~{len(delta.moved)}"
                    f" -> {len(after)} notes at {target.pattern}:{target.channel}"
                ),
            )
            self.root.mkdir(parents=True, exist_ok=True)
            with self.actions_path.open("a", encoding="utf-8") as f:
                f.write(entry.model_dump_json(by_alias=True))
                f.write("\n")
        return delta

    def notes_at(self, target: Target, revision: ProjectRevision | None = None) -> list[Note] | None:
        """Use a live write only while the song still has the same saved revision."""
        with self._lock:
            entry = self._notes.get((target.pattern, target.channel))
            if entry is None or (revision is not None and entry[0] != revision):
                return None
            return list(entry[1])

    def written(self, revision: ProjectRevision | None = None) -> dict[tuple[int, int], list[Note]]:
        """Same revision boundary as notes_at for a whole-song read."""
        with self._lock:
            return {
                key: list(notes)
                for key, (saved, notes) in self._notes.items()
                if revision is None or saved == revision
            }

    def snapshot(self) -> NoteState:
        """The note state now, for ``restore`` after FL took the writes back."""
        with self._lock:
            return dict(self._notes)

    def restore(self, notes: NoteState) -> None:
        with self._lock:
            self._notes = dict(notes)

    def history(self) -> Iterator[ActionEntry]:
        with self._lock:
            if not self.actions_path.is_file():
                return iter(())
            lines = self.actions_path.read_text(encoding="utf-8").splitlines()
        return (ActionEntry.model_validate_json(line) for line in lines if line.strip())


# -- pure functions ---------------------------------------------------------------

_ROLL = TypeAdapter(list[Note])


def roll_revision(notes: list[Note]) -> str:
    """Bind a replacement to the ordered, unrounded editable fields, including duplicates.

    The action log deliberately rounds and ignores order. A replacement cannot do
    either because each source index also selects hidden performance data.
    """
    return hashlib.sha256(_ROLL.dump_json(notes)).hexdigest()


def note_hash(note: Note) -> str:
    """Value hash of the canonical form - spelling-independent."""
    payload = {"v": SCHEMA_VERSION, **note.canonical()}
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:_HASH_LEN]


def noteset_hash(notes: list[Note]) -> str:
    """Order-independent hash of a note set."""
    member_hashes = sorted(note_hash(n) for n in notes)
    blob = json.dumps({"v": SCHEMA_VERSION, "notes": member_hashes}, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:_HASH_LEN]


def diff_notes(old: list[Note], new: list[Note]) -> NoteDelta:
    """Structured delta: added/removed, with near-matches paired as moved."""
    old_hashes = [note_hash(n) for n in old]
    new_hashes = [note_hash(n) for n in new]
    rem_old = Counter(old_hashes) - Counter(new_hashes)
    rem_new = Counter(new_hashes) - Counter(old_hashes)

    removed: list[Note] = []
    for n, h in zip(old, old_hashes, strict=True):
        if rem_old[h] > 0:
            removed.append(n)
            rem_old[h] -= 1

    added: list[Note] = []
    for n, h in zip(new, new_hashes, strict=True):
        if rem_new[h] > 0:
            added.append(n)
            rem_new[h] -= 1

    moved, paired_old_idx, paired_new_idx = _pair_moves(removed, added)
    return NoteDelta(
        added=[n for idx, n in enumerate(added) if idx not in paired_new_idx],
        removed=[n for idx, n in enumerate(removed) if idx not in paired_old_idx],
        moved=moved,
    )


# -- the one helper ----------------------------------------------------------------


def _pair_moves(removed: list[Note], added: list[Note]) -> tuple[list[NoteMove], set[int], set[int]]:
    """Greedy nearest-match within (MOVE_START_WINDOW_BEATS,
    MOVE_PITCH_WINDOW_SEMITONES) so a dragged note reads as moved."""
    candidates: list[tuple[float, int, int, Note, Note]] = []
    for old_idx, old in enumerate(removed):
        for new_idx, new in enumerate(added):
            start_delta = abs(old.start - new.start)
            pitch_delta = abs(old.key - new.key)
            if start_delta > MOVE_START_WINDOW_BEATS or pitch_delta > MOVE_PITCH_WINDOW_SEMITONES:
                continue
            # Normalized so 0 = identical position/pitch, 1 = at the window edge.
            distance = (
                start_delta / MOVE_START_WINDOW_BEATS + pitch_delta / MOVE_PITCH_WINDOW_SEMITONES
            ) / 2
            candidates.append((distance, old_idx, new_idx, old, new))
    candidates.sort(key=lambda c: (c[0], c[1], c[2]))  # closest first

    moves: list[NoteMove] = []
    paired_from: set[int] = set()
    paired_to: set[int] = set()
    for distance, old_idx, new_idx, old, new in candidates:
        if old_idx in paired_from or new_idx in paired_to:
            continue
        paired_from.add(old_idx)
        paired_to.add(new_idx)
        confidence = max(round(1.0 - distance, 3), _MIN_MOVE_CONFIDENCE)
        moves.append(NoteMove(from_=old, to=new, confidence=confidence))
    return moves, paired_from, paired_to
