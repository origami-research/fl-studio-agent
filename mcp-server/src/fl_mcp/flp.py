"""FLP file access, via flpkit - the extracted, open-source FLP library.

The single source of truth for the FLP wire format now lives at
https://github.com/clarkipeng/flpkit (extracted from this repo, where every
byte-level fact was corpus- and live-FL-verified). This module is the thin
seam between it and our typed world:

- New notes satisfy flpkit's NoteLike protocol. For edits to an existing
  roll, apply the changed fields to the original full-fidelity records.
- Only ``set_channel_levels`` re-wraps its result into the pydantic
  ``schemas.ChannelLevels`` the session's typed surface promises.

Format-level tests live in flpkit itself; this repo keeps the corpus
differential, the live-FL gates, and the tests of this seam.
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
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
    set_tempo,
)

from .schemas import ChannelLevels, EditedNote, NoteWriteMode

__all__ = [
    "LEVEL_MAX",
    "PAN_CENTRE",
    "VOLUME_DEFAULT",
    "ChannelLevels",
    "FlpChannel",
    "FlpError",
    "FlpNote",
    "FlpPlaylistItem",
    "FlpProject",
    "ProjectGuide",
    "notes_at",
    "project_guide",
    "read",
    "set_channel_levels",
    "set_tempo",
    "write_notes",
]


def write_notes(
    path: Path, notes: Sequence[flpkit.NoteLike], *, pattern: int, channel: int, mode: NoteWriteMode,
    event_size_overrides: Mapping[int, int] | None = None,
) -> list[FlpNote]:
    """Keep hidden performance data on notes edited in their original roll."""
    if mode == "replace" and any(isinstance(n, EditedNote) for n in notes):
        target = flpkit.Target(pattern=pattern, channel=channel)
        records = codec.read(path, flpkit.NotesFormat(), target, event_size_overrides=event_size_overrides)
        updated = list(notes)
        for i, n in enumerate(notes):
            if not isinstance(n, EditedNote):
                continue
            old = records[n.index] if n.index < len(records) else None
            original = n.original
            if old is None or (old.key, old.start, old.length, min(old.velocity, 1), old.pan) != (
                original.key, original.start, original.length, original.velocity, original.pan
            ):
                raise FlpError("The original note changed. Read the roll again before editing it.")
            updated[i] = replace(
                old, key=n.key, start=n.start, length=n.length, pan=n.pan,
                velocity=old.velocity if n.velocity == original.velocity else n.velocity,
            )
        notes = updated
    return flpkit.write_notes(
        path, notes, pattern=pattern, channel=channel, mode=mode, event_size_overrides=event_size_overrides,
    )


def set_channel_levels(
    path: Path,
    channel: int,
    *,
    volume: float | None = None,
    pan: float | None = None,
    pitch_semitones: int | None = None,
) -> ChannelLevels:
    """flpkit's patch-and-verify, re-wrapped into the typed schemas model."""
    levels = flpkit.set_channel_levels(
        path, channel, volume=volume, pan=pan, pitch_semitones=pitch_semitones
    )
    return ChannelLevels(
        channel=levels.channel,
        volume=levels.volume,
        pan=levels.pan,
        pitch_semitones=levels.pitch_semitones,
    )


# The project's own comments (FL's File > Project info): text, UTF-16 since FL 11.5.
EVENT_COMMENTS = 195
EVENT_VERSION = 199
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
    return flpkit.read(_RawPath(key.path.name, raw), event_size_overrides=overrides)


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
