"""FLP file access, via flpkit - the extracted, open-source FLP library.

The single source of truth for the FLP wire format now lives at
https://github.com/clarkipeng/flpkit (extracted from this repo, where every
byte-level fact was corpus- and live-FL-verified). This module is the thin
seam between it and our typed world:

- A read note is a ``Note`` that keeps FL's whole record of it (``tool_note``), so
  ``score`` can write it back with the settings ``Note`` has no field for.

Format-level tests live in flpkit itself; this repo keeps the corpus
differential, the live-FL gates, and the tests of this seam.
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

import flpkit
from flpkit import (
    LEVEL_MAX,
    PAN_CENTRE,
    VOLUME_DEFAULT,
    FlpChannel,
    FlpError,
    FlpNote,
    FlpPlaylistItem,
    FlpProject,
    codec,
)
from flpkit.formats.notes import EVENT_PATTERN_NEW, EVENT_PATTERN_NOTES, NOTE_SIZE, NotesFormat
from flpkit.formats.notes import Note as NoteRecord

from .schemas import Note

__all__ = [
    "LEVEL_MAX",
    "PAN_CENTRE",
    "VOLUME_DEFAULT",
    "FlpChannel",
    "FlpError",
    "FlpNote",
    "FlpPlaylistItem",
    "FlpProject",
    "NoteRecord",
    "ProjectGuide",
    "SongNote",
    "note_records",
    "notes_at",
    "project_guide",
    "read",
    "score",
    "tool_note",
]


@dataclass(frozen=True)
class SongNote(FlpNote):
    """One note of a song, with FL's whole record of it."""

    record: NoteRecord = field(kw_only=True)


NOTE_COLOR = 0x0F  # of a record's midi_channel; the bits above are portamento and mute


def tool_note(record: NoteRecord) -> Note:
    """FL's note in tool units, keeping the record for a write back."""
    note = Note(
        key=record.key,
        start=record.start,
        length=record.length,
        velocity=min(record.velocity, 1.0),  # FL stores 0..128; 127 is full here
        pan=record.pan,
        color=record.midi_channel & NOTE_COLOR,
    )
    note._record = record
    return note


def note_records(notes: Iterable[Note], ppq: int) -> list[NoteRecord]:
    """FL's record of each note as it is now: what it was read with, with its own fields put in, in
    the steps FL stores. A new note has FL's defaults."""
    records = []
    for note in notes:
        base = note._record or NoteRecord(key=note.key, start=0, length=0)
        records.append(replace(
            base,
            key=note.key,
            start=int(note.start * ppq + 0.5) / ppq,
            length=int(note.length * ppq + 0.5) / ppq,
            # FL's 128 reads as 1.0, so an untouched velocity keeps what FL has.
            velocity=base.velocity if note.velocity == min(base.velocity, 1.0) else note.velocity,
            pan=note.pan,
            midi_channel=base.midi_channel & ~NOTE_COLOR | note.color,
            raw_values=True,
        ))
    return NotesFormat().decode(NotesFormat().encode(records, ppq), ppq)


EVENT_VERSION = 199
SCORE_KIND = 16  # the FLhd header's format number for a score


def score(records: Sequence[NoteRecord], ppq: int, fl_version: tuple[int, int, int, int]) -> bytes:
    """FL's score file (.fsc): one roll's notes with every setting FL keeps for a note. ``fl_version`` is of the FL
    that will read it: an older one than the score names stops at a dialog until the user closes it."""
    body = (
        codec.frame_event(EVENT_VERSION, ".".join(map(str, fl_version)).encode() + b"\0")
        + codec.frame_event(EVENT_PATTERN_NEW, bytes(2))
        + codec.frame_event(EVENT_PATTERN_NOTES, NotesFormat().encode(records, ppq))
    )
    header = SCORE_KIND.to_bytes(2, "little") + (1).to_bytes(2, "little") + ppq.to_bytes(2, "little")
    return b"FLhd" + len(header).to_bytes(4, "little") + header + b"FLdt" + len(body).to_bytes(4, "little") + body


# The project's own comments (FL's File > Project info): text, UTF-16 since FL 11.5.
EVENT_COMMENTS = 195
_CACHE_LIMIT = 8


@dataclass(frozen=True)
class ProjectGuide:
    """What the project's comments say: per channel name, what it is for; and the rest.

    One rule: a line ``<channel name>: <text>`` describes that channel (the packaged
    template writes its palette this way, docs/07); every other line is a project note.
    """

    about: dict[str, str] = field(default_factory=dict)
    notes: str | None = None


@dataclass(frozen=True)
class _FileKey:
    path: Path
    mtime_ns: int
    size: int
    digest: bytes


@dataclass(frozen=True)
class _RawPath:
    name: str
    raw: bytes

    def read_bytes(self) -> bytes:
        return self.raw


_cache_lock = threading.Lock()
_read_cache: OrderedDict[tuple[_FileKey, tuple[tuple[int, int], ...] | None], FlpProject] = OrderedDict()
_project_text_cache: OrderedDict[_FileKey, str | None] = OrderedDict()


def _fingerprint(path: Path) -> tuple[_FileKey, bytes]:
    resolved = Path(path).expanduser().resolve()
    raw = resolved.read_bytes()
    stat = resolved.stat()
    digest = hashlib.blake2b(raw, digest_size=16).digest()
    return _FileKey(resolved, stat.st_mtime_ns, stat.st_size, digest), raw


def _overrides_key(overrides: Mapping[int, int] | None) -> tuple[tuple[int, int], ...] | None:
    return None if overrides is None else tuple(sorted(overrides.items()))


def _put(cache: OrderedDict, key, value) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > _CACHE_LIMIT:
        cache.popitem(last=False)


def _read_project_from_raw(key: _FileKey, raw: bytes, overrides: Mapping[int, int] | None) -> FlpProject:
    project = flpkit.read(_RawPath(key.path.name, raw), event_size_overrides=overrides)
    stream = codec.Stream(codec.chunks(raw)[1], overrides)
    records = [
        record
        for event_id, offset, size in stream
        if event_id == EVENT_PATTERN_NOTES and size % NOTE_SIZE == 0
        for record in NotesFormat().decode(bytes(stream[offset : offset + size]), project.ppq)
    ]
    return replace(project, notes=tuple(
        SongNote(**vars(note), record=record) for note, record in zip(project.notes, records, strict=True)
    ))


def read(path: Path, *, event_size_overrides: Mapping[int, int] | None = None) -> FlpProject:
    key, raw = _fingerprint(path)
    cache_key = (key, _overrides_key(event_size_overrides))
    with _cache_lock:
        if cache_key in _read_cache:
            _read_cache.move_to_end(cache_key)
            return _read_cache[cache_key]
    project = _read_project_from_raw(key, raw, event_size_overrides)
    with _cache_lock:
        cached = _read_cache.get(cache_key)
        if cached is not None:
            _read_cache.move_to_end(cache_key)
            return cached
        _put(_read_cache, cache_key, project)
    return project


def notes_at(
    path: Path,
    pattern: int,
    channel: int,
    *,
    event_size_overrides: Mapping[int, int] | None = None,
) -> list[FlpNote]:
    return read(path, event_size_overrides=event_size_overrides).notes_in(pattern, channel)


def _project_text_from_raw(raw: bytes) -> str | None:
    _header, data = codec.chunks(raw)
    stream = codec.Stream(data)
    text, unicode = None, True
    for event_id, offset, size in stream:
        if event_id == EVENT_VERSION:
            version = bytes(stream[offset : offset + size]).decode("ascii", "replace").rstrip("\0")
            unicode = tuple(int(x) for x in version.split(".")[:2] if x.isdigit()) >= (11, 5)
        elif event_id == EVENT_COMMENTS:
            payload = bytes(stream[offset : offset + size])
            text = (payload.decode("utf-16-le", "replace") if unicode else payload.decode("latin-1")).rstrip("\0")
            break
    return text or None


def _project_text(path: Path) -> str | None:
    key, raw = _fingerprint(path)
    with _cache_lock:
        if key in _project_text_cache:
            _project_text_cache.move_to_end(key)
            return _project_text_cache[key]
    text = _project_text_from_raw(raw)
    with _cache_lock:
        if key in _project_text_cache:
            _project_text_cache.move_to_end(key)
            return _project_text_cache[key]
        _put(_project_text_cache, key, text)
    return text


def project_guide(path: Path, channel_names: Sequence[str]) -> ProjectGuide:
    text = _project_text(path)
    if not text:
        return ProjectGuide()
    names = set(channel_names)
    about: dict[str, str] = {}
    notes = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        name, sep, rest = line.partition(": ")
        if sep and name in names and name not in about:
            about[name] = rest.strip()
        elif line.strip():
            notes.append(line.strip())
    return ProjectGuide(about=about, notes="\n".join(notes) or None)
