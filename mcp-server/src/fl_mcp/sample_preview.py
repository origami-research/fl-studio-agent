"""Compare one-shot candidates against one backing capture, entirely in memory."""

from __future__ import annotations

import heapq
import math
from collections.abc import Iterable, Sequence
from fractions import Fraction
from pathlib import Path

import numpy as np
from pydantic import BaseModel

from . import sample_files
from .audio import AUDIO_BANDS
from .kernel.wire import MAX_AUDIO_BYTES
from .sampling import Sample, positive
from .schemas import Note


class SamplePreview(BaseModel):
    """Index into the original candidates, audition WAV and spectral overlap
    with the backing (0..1). With a reference, similarity is to its band balance.
    """

    index: int
    path: Path
    overlap: float
    similarity: float | None


def _spectrum(x: np.ndarray, rate: int) -> np.ndarray:
    """Six bands every 50 ms, so sounds occupying different beats don't collide."""
    width = max(2, round(rate / 20))
    hz = np.fft.rfftfreq(width, 1 / rate)
    filters = np.stack([(hz >= low) & (hz < (high or np.inf)) for _, low, high in AUDIO_BANDS], axis=1)
    result = np.empty((math.ceil(len(x) / width), len(AUDIO_BANDS)))
    for i in range(0, len(result), 256):
        block = x[i * width:(i + 256) * width]
        if len(block) % width:
            block = np.pad(block, ((0, -len(block) % width), (0, 0)))
        frames = block.reshape(-1, width, x.shape[1])
        power = (np.abs(np.fft.rfft(frames, axis=1)) ** 2).sum(axis=2)
        result[i:i + len(frames)] = np.sqrt(power @ filters)
    return result


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    denom = np.linalg.norm(a) * np.linalg.norm(b)
    return min(1.0, float(np.sum(a * b) / denom)) if denom else 0.0


def _play(sample: Sample, backing: Sample, notes: Sequence[Note], tempo: float) -> np.ndarray:
    from scipy.signal import resample_poly

    beat = backing.rate * 60 / tempo
    out = np.zeros((len(backing.data), 2))
    for key in {n.key for n in notes}:
        ratio = backing.rate / sample.rate * 2 ** ((60 - key) / 12)
        # Bound the polyphase filter length even for irrational pitch ratios.
        factor = Fraction(ratio).limit_denominator(2048)
        audio = sample.data[:math.ceil(len(out) / ratio)]
        pitched = resample_poly(audio, factor.numerator, factor.denominator, axis=0)
        for note in notes:
            if note.key != key or not note.velocity:
                continue
            start = round(note.start * beat)
            length = min(round(note.length * beat), len(pitched)) if note.length else len(pitched)
            dst = out[start:start + length]
            if len(dst):
                balance = np.minimum(1.0, [2 * (1 - note.pan), 2 * note.pan])
                dst += pitched[:len(dst)] * balance * note.velocity
    return out


def preview(backing: Sample, candidates: Iterable[Sample], notes: Sequence[Note], tempo: float,
            limit: int, level_db: float, reference: Sample | None) -> list[SamplePreview]:
    positive(tempo, "tempo")
    if type(limit) is not int or limit < 1 or not math.isfinite(level_db):
        raise ValueError("Use a positive integer limit and finite level_db")
    if len(backing.data) * 8 + 80 > MAX_AUDIO_BYTES:
        raise ValueError("Use a shorter backing for the preview")
    if not any(n.velocity and round(n.start * backing.rate * 60 / tempo) < len(backing.data) for n in notes):
        raise ValueError("Place at least one audible note inside the backing")
    base = _spectrum(backing.data, backing.rate)
    target = None
    if reference is not None:
        # Compare what was played on the same time grid. Pitch, clipping at
        # note ends and off-grid attacks all affect the measured band balance.
        target = _spectrum(_play(reference, backing, notes, tempo), backing.rate).mean(axis=0)
        if not target.any():
            raise ValueError("The reference is silent with these notes. Check its attack and note lengths.")
    level = math.sqrt(float(np.mean(backing.data ** 2)))
    if not level:
        raise ValueError("Use an audible backing for comparison")
    level *= 10 ** (level_db / 20)

    def compare():
        for index, sample in enumerate(candidates):
            track = _play(sample, backing, notes, tempo)
            rms = math.sqrt(float(np.mean(track ** 2)))
            if not rms:
                continue
            bands = _spectrum(track, backing.rate)
            overlap = _cosine(base, bands)
            similarity = None if target is None else _cosine(target, bands.mean(axis=0))
            rank = overlap if similarity is None else -similarity
            track *= level / rms
            yield rank, index, overlap, similarity, track, sample.source

    best = heapq.nsmallest(limit, compare(), key=lambda row: (row[0], row[2]))
    if not best:
        raise ValueError("No candidate sounded in the preview. Check the files and note lengths.")
    # Use the same headroom across the shortlist, including its unchanged backing.
    gain = 1 / max(1, max(float(np.abs(backing.data + row[4]).max()) for row in best))
    directory = sample_files.folder("preview")
    results = []
    for _, index, overlap, similarity, track, source in best:
        path = sample_files.write(directory / f"mix-{index + 1}.wav", (backing.data + track) * gain, backing.rate,
                                  {"source": "preview", "inputs": [backing.source, source]})
        results.append(SamplePreview(index=index, path=path, overlap=overlap, similarity=similarity))
    return results
