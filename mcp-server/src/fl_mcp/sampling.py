"""One decoded recording, reused across analysis, transcription and edits."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cached_property
from itertools import pairwise
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel

from . import sample_files, scene, sound_index
from .audio import _band_powers
from .kernel.wire import MAX_AUDIO_BYTES
from .schemas import Note


class BarProfile(BaseModel):
    """One four-beat bar. rms_db is dBFS or None for silence, bands are energy shares.
    change is the fraction of spectral energy redistributed since the preceding bar.
    """

    bar: int
    hits: int
    rms_db: float | None
    bands: dict[str, float]
    change: float | None


class SampleProfile(BaseModel):
    """Pitch is a steady sound's estimated MIDI key. Key and tempo are estimates
    unless tempo was supplied. Onsets are seconds from the recording's start.
    """

    seconds: float
    pitch: float | None
    tempo: float | None
    key: str | None
    confidence: str
    onsets: list[float]
    bars: list[BarProfile]


def positive(value: float, name: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"Choose a positive finite {name}")
    return value


def _fade(x: np.ndarray, attack: int, release: int) -> None:
    for view, n in ((x, attack), (x[::-1], release)):
        if n:
            count = min(n, len(view))
            view[:count] *= np.linspace(0, 1, count)[:, None]


@dataclass(frozen=True, repr=False, eq=False)
class Sample:
    """A recording decoded once by fl.sample. Edits write new workspace files.
    Durations are seconds unless in beats. Frame zero is the first beat.
    """

    data: np.ndarray
    rate: int
    source: dict

    def __post_init__(self):
        if not len(self.data) or not np.isfinite(self.data).all() or self.data.shape[1] not in (1, 2):
            raise ValueError("Choose nonempty mono or stereo audio with finite samples")
        self.data.flags.writeable = False

    def __repr__(self):
        return f"Sample({len(self.data) / self.rate:.3f}s, {self.rate} Hz, {self.data.shape[1]} ch)"

    @cached_property
    def _mono(self) -> np.ndarray:
        return self.data.mean(axis=1)

    @cached_property
    def _pitch_frames(self):
        return sound_index.pitch_frames(self._mono, self.rate)

    @cached_property
    def _bounds(self) -> tuple[int, int]:
        # Use either channel so an out-of-phase stereo hit doesn't disappear.
        amplitude = np.max(np.abs(self.data), axis=1)
        audible = amplitude > amplitude.max() * 0.01
        if not audible.any():
            return 0, 0
        return int(audible.argmax()), len(amplitude) - int(audible[::-1].argmax())

    @cached_property
    def _attacks(self) -> np.ndarray:
        """Positive spectral flux, refined to individual frames for slicing.
        Pad the front so a hit exactly on beat one is eligible too.
        """
        from scipy.ndimage import median_filter
        from scipy.signal import find_peaks

        hop = max(1, round(self.rate * 0.005))
        size = 4 * hop
        padded = np.pad(self._mono, size)
        frames = np.lib.stride_tricks.sliding_window_view(padded, size)[::hop]
        taper = np.hanning(size)
        flux = np.zeros(len(frames))
        # Keep the spectrum in blocks even on a full-length reference.
        for i in range(1, len(frames), 512):
            mag = np.abs(np.fft.rfft(frames[i - 1:i + 512] * taper))
            rise = np.maximum(0, np.diff(mag, axis=0))
            flux[i:i + len(rise)] = np.linalg.norm(rise, axis=1)
        first, end = self._bounds
        if not end:
            return np.array([], dtype=int)
        floor = median_filter(flux, size=21)
        peaks, _ = find_peaks(flux, height=floor * 2 + flux.max() * 0.03, distance=6)
        attacks = [first]
        for peak in peaks:
            start = max(0, int(peak * hop - size))
            region = np.abs(self._mono[start:start + size])
            if region.size and region.max():
                frame = start + int(np.argmax(region >= 0.1 * region.max()))
                if attacks[-1] + 6 * hop <= frame < end:
                    attacks.append(frame)
        return np.asarray(attacks, dtype=int)

    def profile(self, *, tempo: float | None = None, pitch: bool = False) -> SampleProfile:
        """Find attacks, estimate key and tempo and measure changes by four-beat bar.
        Pass the known tempo for exact bar boundaries. Automatic tempo needs a pulse
        and may be half or double. pitch=True also measures a one-shot's root note.
        For a mixed song, fl.separate lets you inspect individual stems.
        """
        import librosa

        onsets = self._attacks / self.rate
        if tempo is None and len(onsets) >= 4:
            hop = max(1, round(0.005 * self.rate))
            pulses = np.zeros(1 + len(self.data) // hop)
            pulses[self._attacks // hop] = 1
            estimate, _ = librosa.beat.beat_track(onset_envelope=pulses, sr=self.rate, hop_length=hop)
            tempo = float(np.asarray(estimate).item()) or None
        bars = []
        chroma = np.zeros(12)
        previous = None
        stride = self.rate * 4 if tempo is None else 240 * self.rate / positive(tempo, "tempo")
        if stride < 1:
            raise ValueError("Tempo would give less than one frame per bar")
        for i in range(math.ceil(len(self.data) / stride)):
            start, end = round(i * stride), round((i + 1) * stride)
            block = self.data[start:end]
            if not len(block):
                continue
            if len(block) >= 2048 and np.any(block):
                chroma += librosa.feature.chroma_stft(y=self._mono[start:end], sr=self.rate, tuning=0, norm=None).sum(axis=1)
            if tempo is None:
                continue
            energy = float(np.mean(block ** 2))
            powers = _band_powers(block, self.rate)
            total = sum(powers.values())
            bands = {k: v / total if total else 0.0 for k, v in powers.items()}
            change = None if previous is None else sum(abs(v - previous[k]) for k, v in bands.items()) / 2
            hits = np.searchsorted(self._attacks, [start, end])
            bars.append(BarProfile(bar=i + 1, hits=int(hits[1] - hits[0]), bands=bands, change=change,
                                   rms_db=10 * math.log10(energy) if energy else None))
            previous = bands
        key, confidence = None, "none"
        if len(onsets) >= 3 and np.sum(chroma > chroma.max() * 0.1) >= 3:
            key, confidence = scene._infer_key(dict(enumerate(chroma.tolist())))
            if confidence == "low":
                key = None
        root = None
        if pitch:
            frames = self._pitch_frames if len(self.data) <= 3 * self.rate else sound_index.pitch_frames(self._mono[:3 * self.rate], self.rate)
            root = sound_index.steady_pitch(frames)
        return SampleProfile(seconds=len(self.data) / self.rate, pitch=root, tempo=tempo,
                             key=key, confidence=confidence, onsets=onsets.tolist(), bars=bars)

    def notes(self, tempo: float, *, min_seconds: float = 0.07, midi: str | Path | None = None) -> list[Note]:
        """Transcribe a single sung or played line into editable notes at this tempo.
        Low-confidence frames and notes shorter than min_seconds are omitted.
        Pass a fresh .mid path to write the same performance as a MIDI file.
        For chords or a mix, isolate a single line first.
        """
        from scipy.ndimage import median_filter

        beat = positive(tempo, "tempo") / 60
        positive(min_seconds, "minimum note length")
        hz, sounding, probability, step = self._pitch_frames
        keep = sounding & np.isfinite(hz) & (probability >= sound_index.MIN_VOICING)
        keys = np.full(len(hz), -1)
        keys[keep] = np.rint(69 + 12 * np.log2(hz[keep] / 440)).astype(int)
        # Reject a single spurious pitch frame or gap without quantizing time.
        keys = median_filter(keys, size=3, mode="nearest")
        boundaries = np.r_[0, np.flatnonzero(np.diff(keys)) + 1, len(keys)]
        notes = []
        peak = float(np.abs(self._mono).max())
        for a, b in pairwise(boundaries):
            end = min(float(b * step), len(self.data) / self.rate)
            start = float(a * step)
            if keys[a] < 0 or end - start < min_seconds or not peak:
                continue
            velocity = np.max(np.abs(self._mono[round(start * self.rate):round(end * self.rate)])) / peak
            notes.append(Note(int(keys[a]), start * beat, (end - start) * beat, float(velocity)))
        if midi is not None:
            _save_midi(Path(midi), notes, tempo)
        return notes

    def groove(
        self, tempo: float, notes: Sequence[Note] | None = None, *,
        grid: float = 0.25, cycle: float | None = None, strength: float = 1.0,
    ) -> list[Note]:
        """Extract hits as C4 notes with relative velocities, or move existing notes
        toward the nearest hit in their grid slot. grid and the optional repeating
        cycle are beats. strength blends timing from unchanged (0) to matched (1).
        Pitches, lengths, velocities and unmatched notes stay intact on transfer.
        """
        scale = positive(tempo, "tempo") / (60 * self.rate)
        positive(grid, "grid")
        if not 0 <= strength <= 1:
            raise ValueError("Use a groove strength between 0 and 1")
        hits = self._attacks
        ends = np.r_[hits[1:], len(self.data)]
        if notes is None:
            peak = np.max(np.abs(self._mono))
            return [Note(60, a * scale, (b - a) * scale, np.max(np.abs(self._mono[a:b])) / peak)
                    for a, b in zip(hits, ends, strict=True)] if len(hits) else []
        if cycle is not None:
            slots = round(positive(cycle, "cycle") / grid)
            if not slots or not math.isclose(slots * grid, cycle):
                raise ValueError("Use a cycle that contains a whole number of grid steps")
        offsets = {}
        for when in hits * scale:
            if cycle is not None and when >= cycle:
                continue
            slot = round(when / grid)
            offset = when - slot * grid
            key = slot if cycle is None else slot % slots
            if key not in offsets or abs(offset) < abs(offsets[key]):
                offsets[key] = offset
        moved = []
        for note in notes:
            slot = round(note.start / grid)
            key = slot if cycle is None else slot % slots
            target = slot * grid + offsets[key] if key in offsets else note.start
            start = max(0.0, note.start + strength * (target - note.start))
            moved.append(note.model_copy(update={"start": float(start)}))
        return moved

    def chop(self, count: int = 16, *, by: Literal["grid", "onset"] = "grid") -> list[Path]:
        """Write numbered WAVs for sampler channels. grid cuts equal sections.
        onset takes up to count detected attacks in time order, each to the next
        attack. Leading silence is excluded. No detections gives an empty list.
        """
        if type(count) is not int or not 1 <= count <= len(self.data):
            raise ValueError("Choose a positive count with at least one frame per pad")
        if by == "grid":
            edges = np.linspace(0, len(self.data), count + 1, dtype=int)
        elif by == "onset":
            edges = np.r_[self._attacks, len(self.data)][:count + 1]
        else:
            raise ValueError("Choose grid or onset")
        if len(edges) < 2:
            return []
        directory = sample_files.folder("chops")
        pads = []
        for number, (a, b) in enumerate(pairwise(edges), 1):
            data = self.data[a:b].copy()
            # A short release avoids a discontinuity without softening the hit.
            _fade(data, 0, min(round(self.rate * 0.002), len(data) // 4))
            source = {**self.source, "slice_seconds": [a / self.rate, b / self.rate]}
            pads.append(sample_files.write(directory / f"pad-{number:02d}.wav", data, self.rate, source))
        return pads

    def edit(
        self, *, start: float = 0, end: float | None = None, trim: bool = False, reverse: bool = False,
        semitones: float = 0, seconds: float | None = None, loop: bool = False,
        attack: float = 0, release: float = 0, gain_db: float = 0,
    ) -> Path:
        """Cut [start, end), optionally reverse, transpose, fit to seconds, apply fades
        and gain. trim removes outer silence below 40 dB down from peak before
        reversing. Stretch preserves pitch. loop=True repeats with crossfades instead
        of stretching, useful for sustaining a short sound. Returns a new WAV path.
        """
        if not all(math.isfinite(n) for n in (start, attack, release, semitones, gain_db)) or min(start, attack, release) < 0:
            raise ValueError("Use finite settings and nonnegative start, attack and release")
        a = round(start * self.rate)
        b = len(self.data) if end is None else round(positive(end, "end") * self.rate)
        if not a < b <= len(self.data):
            raise ValueError("Choose a nonempty range inside the sample")
        if trim:
            first, end_frame = Sample(self.data[a:b], self.rate, self.source)._bounds
            if not end_frame:
                raise ValueError("The selected range is silent. Choose a different range.")
            a, b = a + first, a + end_frame
        n = b - a if seconds is None else round(positive(seconds, "duration") * self.rate)
        if not n or max(n, b - a) * self.data.shape[1] * 4 + 80 > MAX_AUDIO_BYTES:
            raise ValueError("Choose a duration that fits in a workspace sample")
        if abs(semitones) > 127 or (b - a) * 2 ** (semitones / 12) * self.data.shape[1] * 4 > MAX_AUDIO_BYTES:
            raise ValueError("Use a smaller pitch shift or shorter sample")
        x = self.data[a:b].copy()
        if reverse:
            x = x[::-1].copy()
        if semitones or (n != len(x) and not loop):
            import librosa

            if semitones:
                x = librosa.effects.pitch_shift(x.T, sr=self.rate, n_steps=semitones).T
            if n != len(x) and not loop:
                x = librosa.effects.time_stretch(x.T, rate=len(x) / n).T
        if loop:
            x = _repeat(x, n, self.rate)
        _fade(x, round(attack * self.rate), round(release * self.rate))
        x *= 10 ** (gain_db / 20)
        directory = sample_files.folder("edit")
        source = {**self.source, "slice_seconds": [a / self.rate, b / self.rate]}
        return sample_files.write(directory / f"{directory.name}.wav", x, self.rate, source)


def _repeat(x: np.ndarray, frames: int, rate: int) -> np.ndarray:
    """Overlap adjacent copies with a linear crossfade, preserving channel phase."""
    if frames <= len(x):
        return x[:frames]
    overlap = min(len(x) // 2, round(rate * 0.01))
    if not overlap:
        return np.resize(x, (frames, x.shape[1]))
    ramp = np.linspace(0, 1, overlap)[:, None]
    period = x[:-overlap].copy()
    period[:overlap] = x[-overlap:] * (1 - ramp) + x[:overlap] * ramp
    out = np.resize(period, (frames, x.shape[1]))
    out[:overlap] = x[:overlap]
    return out


def _save_midi(path: Path, notes: list[Note], tempo: float) -> None:
    import mido

    if path.suffix.lower() != ".mid":
        raise ValueError("Choose a new .mid file for the transcription")
    song = mido.MidiFile(type=0)
    track = song.add_track()
    track.append(mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(tempo)))
    previous = 0
    for note in notes:
        start, end = (round(t * song.ticks_per_beat) for t in (note.start, note.start + note.length))
        start = max(start, previous)
        track.append(mido.Message("note_on", note=note.key, velocity=max(1, round(note.velocity * 127)), time=start - previous))
        track.append(mido.Message("note_off", note=note.key, time=max(1, end - start)))
        previous = max(start + 1, end)
    with path.open("xb") as fh:
        song.save(file=fh)
