"""Arrange existing piano rolls. A part repeats at its own pattern's bar length."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, TypeAdapter

from .midi_export import save_midi
from .schemas import Note, PianoRoll, PlacedClip
from .session.arrangement import PATTERN_NAME_MAX
from .session.controls import bar_count, bar_start, bars_match

if TYPE_CHECKING:
    from .sdk import FL, Pattern

_Positive = Annotated[int, Field(strict=True, gt=0)]
_Factor = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
_Channel = Annotated[int, Field(strict=True, ge=0)] | str


class _Fill(BaseModel, extra="forbid"):
    channel: _Channel
    beats: _Factor
    hits: _Positive


class _Request(BaseModel, extra="forbid"):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=PATTERN_NAME_MAX)]
    bars: _Positive
    channels: list[_Channel] | None = None
    source_bar: _Positive | Literal["busy", "sparse"] = 1
    velocity: tuple[_Factor, _Factor] = (1.0, 1.0)
    gap_beats: Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)] = 0
    fill: _Fill | None = None


_REQUESTS = TypeAdapter(Annotated[list[_Request], Field(min_length=1)])
_BAR = TypeAdapter(_Positive)


class Section(BaseModel):
    """One planned pattern. start_bar counts from 1 in the plan, source_bar from 1
    in the loop. tracks maps channel indices to notes in beats from this section's
    start, beats_per_bar of them to a bar. starts counts notes per bar, including each voice of a chord.
    """

    name: str
    start_bar: int
    bars: int
    source_bar: int
    beats_per_bar: float
    tracks: dict[int, list[Note]]

    @property
    def starts(self) -> list[int]:
        counts = Counter(int(n.start // self.beats_per_bar) for part in self.tracks.values() for n in part)
        return [counts[i] for i in range(self.bars)]

    def __str__(self) -> str:
        return (f"{self.start_bar}-{self.start_bar + self.bars - 1} {self.name} "
                f"(source bar {self.source_bar}, {len(self.tracks)} channels) starts {self.starts}")

    def __repr__(self) -> str:
        return f"{self}. Read .tracks for notes."


# Channel, period in beats and the source notes. Each channel may play in several patterns.
_Part = tuple[int, float, list[Note]]


def _start(request: _Request, parts: list[_Part], beats_per_bar: float) -> int:
    """Find a contiguous passage in the longest part. Break ties at the first bar."""
    bars = round(max(period for _, period, _ in parts) / beats_per_bar)
    choice = request.source_bar
    if isinstance(choice, int):
        if choice > bars:
            raise ValueError(f"{request.name}: choose a source_bar from 1 to {bars}")
        return choice
    width = min(request.bars, bars)
    counts = [0] * bars
    for _, period, notes in parts:
        for n in notes:
            for i in range(int(n.start // beats_per_bar), bars, round(period / beats_per_bar)):
                counts[i] += 1
    score = sum(counts[:width])
    best, first = score, 1
    for i in range(width, bars):
        score += counts[i] - counts[i - width]
        if score and (not best or (score > best if choice == "busy" else score < best)):
            best, first = score, i - width + 2
    return first


def _slice(period: float, notes: list[Note], offset: float, end: float) -> list[Note]:
    """Intersect a repeating piano roll with the section, including held notes at the cut."""
    result = []
    into = offset % period
    for repeat in range(math.ceil((into + end) / period)):
        shift = repeat * period - into
        for note in notes:
            at = shift + note.start
            stop = min(end, at + note.length)
            if at >= end or (at < 0 and stop <= 0):
                continue
            start = max(at, 0)
            result.append(note.model_copy(update={"start": start, "length": stop - start}))
    return result


def _section(
    request: _Request, parts: list[_Part], bar: int, fill_channel: int | None, beats_per_bar: float
) -> Section:
    first = _start(request, parts, beats_per_bar)
    end = request.bars * beats_per_bar - request.gap_beats
    fill = request.fill
    if end <= 0 or (fill and fill.beats > end):
        raise ValueError(f"{request.name}: shorten the fill or gap so the section has room to play")
    by_channel = defaultdict(list)
    for channel, period, notes in parts:
        by_channel[channel].extend(_slice(period, notes, (first - 1) * beats_per_bar, end))
    tracks = {}
    for channel, part in by_channel.items():
        if not part:
            continue
        part.sort(key=lambda n: n.start)
        if fill and channel == fill_channel:
            at = end - fill.beats
            seed = next((n for n in reversed(part) if n.start <= at), part[0])
            step = fill.beats / fill.hits
            part = [n.model_copy(update={"length": min(n.length, at - n.start)}) for n in part if n.start < at]
            for i in range(fill.hits):
                part.append(seed.model_copy(update={"start": at + i * step, "length": min(step, seed.length)}))
        a, b = request.velocity
        if (a, b) != (1, 1):
            for n in part:
                n.velocity = min(1.0, n.velocity * (a + (b - a) * n.start / end))
        tracks[channel] = part
    if fill and fill_channel not in tracks:
        raise ValueError(f"{request.name}: choose a fill channel that plays in the selected passage")
    if not tracks:
        raise ValueError(f"{request.name}: no notes here, choose another passage or channels")
    return Section(name=request.name, start_bar=bar, bars=request.bars, source_bar=first,
                   beats_per_bar=beats_per_bar, tracks=tracks)


def plan(
    patterns: Sequence[Pattern], sections: Sequence[dict],
    read_rolls: Callable[[list[int]], list[PianoRoll]],
    channel_index: Callable[[str | int], int],
    beats_per_bar: float,
) -> tuple[Section, ...]:
    requests = _REQUESTS.validate_python(sections)
    sources = {p.number: p for p in patterns}
    if not sources or len(sources) != len(patterns):
        raise ValueError("Choose one or more source patterns, each just once")
    resolve = cache(channel_index)
    parts = []
    rolls = read_rolls(list(sources))
    if missing := sources.keys() - {p for p, _, _ in rolls}:
        raise ValueError(f"Choose patterns with notes. No notes found in {sorted(missing)}.")
    for number, channel, notes in rolls:
        period = math.ceil(sources[number].beats / beats_per_bar - 1e-9) * beats_per_bar
        if not period or any(n.start >= period or n.start + n.length > period for n in notes):
            raise ValueError(f"Check pattern {number} in FL. Its notes and reported length disagree.")
        parts.append((resolve(channel), period, notes))

    result = []
    bar = 1
    for request in requests:
        selected = parts
        if request.channels is not None:
            chosen = {resolve(ch) for ch in request.channels}
            if not chosen or chosen - {ch for ch, _, _ in parts}:
                raise ValueError(f"{request.name}: select channels that have notes in the source patterns")
            selected = [part for part in parts if part[0] in chosen]
        fill_channel = resolve(request.fill.channel) if request.fill else None
        result.append(_section(request, selected, bar, fill_channel, beats_per_bar))
        bar += request.bars
    return tuple(result)


def midi(sections: tuple[Section, ...], names: dict[int, str], tempo: float, path: Path) -> Path:
    markers = []
    parts: dict[int, list[Note]] = defaultdict(list)
    for section in sections:
        offset = (section.start_bar - 1) * section.beats_per_bar
        markers.append((offset, section.name))
        for channel, notes in section.tracks.items():
            parts[channel].extend(n.model_copy(update={"start": n.start + offset}) for n in notes)
    tracks = [(names[ch], parts[ch]) for ch in sorted(parts)]
    return save_midi(path, tempo, tracks, markers=markers, beats=sum(s.bars * s.beats_per_bar for s in sections))


def place(fl: FL, sections: tuple[Section, ...], bar: int) -> list[PlacedClip]:
    start = _BAR.validate_python(bar)
    playlist = fl.playlist
    session = fl._session
    last = max((clip.start + clip.length for clip in playlist), default=0)
    origin = bar_start(session, start)
    if origin < last:
        raise ValueError(f"Choose bar {bar_count(session, last) + 1} or later, after the existing clips")
    # A short bar and a long one can still add up to the planned section length.
    beat = origin
    for section in sections:
        if not bars_match(session, start + section.start_bar - 1, beat, section.bars, section.beats_per_bar):
            raise ValueError(f"The time signature of the song changes, or has changed, in the bars of {section.name}. "
                             "Plan the arrangement again, or choose bars that keep the project's time signature")
        beat += section.bars * section.beats_per_bar
    used = {clip.pattern for clip in playlist}
    clips = []
    for section in sections:
        pattern = fl.new_pattern(section.name)
        # A default pattern can already have a silent clip in the playlist.
        if pattern.number in used:
            raise ValueError(f"FL selected pattern {pattern.number}, which already has a clip. "
                             "Stopped before writing notes. Choose an unused pattern in FL.")
        used.add(pattern.number)
        for channel, notes in section.tracks.items():
            written = pattern.track(channel).write(notes, mode="replace")
            if written.total != len(notes):
                raise ValueError(f"Check pattern {pattern.number} in FL. Expected {len(notes)} notes on channel "
                                 f"{channel}, got {written.total}. Stopped before placing {section.name}.")
        if fl.pattern(pattern).beats > section.bars * section.beats_per_bar:
            raise ValueError(f"Shorten pattern {pattern.number} in FL. It would overlap the next section.")
        clips.extend(pattern.place(start + section.start_bar - 1))
    return clips
