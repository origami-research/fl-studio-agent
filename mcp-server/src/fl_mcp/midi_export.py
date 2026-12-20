"""Write notes on an absolute beat grid. Convert to delta ticks after sorting all voices."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from .schemas import Note

if TYPE_CHECKING:
    import mido


def _save_verified(song: mido.MidiFile, fh: BinaryIO) -> None:
    import mido

    song.save(file=fh)
    fh.seek(0)
    saved = mido.MidiFile(file=fh, charset=song.charset)
    if (saved.type, saved.ticks_per_beat, saved.tracks) != (song.type, song.ticks_per_beat, song.tracks):
        raise OSError("MIDI readback differs from the intended tracks. Choose a new output path.")


def save_midi(
    path: Path, tempo: float, tracks: Sequence[tuple[str, list[Note]]], *,
    markers: Sequence[tuple[float, str]] = (), beats: float = 0,
) -> Path:
    import mido

    if path.suffix.lower() != ".mid":
        raise ValueError("Choose a new .mid file")
    multi = bool(markers) or len(tracks) > 1
    song = mido.MidiFile(type=int(multi), charset="utf-8")
    conductor = song.add_track()
    conductor.append(mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(tempo)))
    ppq = song.ticks_per_beat
    end = round(beats * ppq)
    previous = 0
    for beat, name in markers:
        tick = round(beat * ppq)
        conductor.append(mido.MetaMessage("marker", text=name, time=tick - previous))
        previous = tick
    if multi or not tracks:
        conductor.append(mido.MetaMessage("end_of_track", time=max(0, end - previous)))

    for index, (name, notes) in enumerate(tracks):
        track = song.add_track(name) if multi else conductor
        if not multi and name:
            track.name = name
        port, channel = divmod(index, 16)
        if port:
            track.append(mido.MetaMessage("midi_port", port=port))
        events = []
        for note in notes:
            start = round(note.start * ppq)
            stop = max(start + 1, round((note.start + note.length) * ppq))
            events.append((start, True, note.key, max(1, round(note.velocity * 127))))
            events.append((stop, False, note.key, 0))
        previous = 0
        # End a note before retriggering the same key on the same tick.
        for tick, on, key, velocity in sorted(events):
            track.append(mido.Message("note_on" if on else "note_off", channel=channel, note=key,
                                      velocity=velocity, time=tick - previous))
            previous = tick
        track.append(mido.MetaMessage("end_of_track", time=max(0, end - previous)))
    # Exclusive creation belongs outside cleanup. A failed open must never remove an existing take.
    fh = path.open("xb+")
    try:
        with fh:
            _save_verified(song, fh)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path
