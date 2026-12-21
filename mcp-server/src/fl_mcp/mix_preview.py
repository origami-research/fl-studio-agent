"""Offline previews in the run workspace. No writes to FL, no implicit mastering target."""

from __future__ import annotations

import math
from collections.abc import Sequence
from pathlib import Path

import numpy as np
from pydantic import BaseModel

from . import audio, sample_files
from .kernel.wire import MAX_AUDIO_BYTES
from .sampling import Sample, positive
from .schemas import AudioReport


class ReferenceMatch(BaseModel):
    """Three loudness-matched WAVs. before_db and after_db give the reference's
    band energy share minus the mix's in dB. Positive means more in the reference.
    gain_db gives the requested EQ at each selected band center, before level matching.
    Bands absent from either recording are omitted. Only the mix supplies sound to after.
    """

    before: Path
    after: Path
    reference: Path
    before_db: dict[str, float]
    after_db: dict[str, float]
    gain_db: dict[str, float]


class DuckPreview(BaseModel):
    """before and after are loudness-matched sums of the two parts.
    stem is the ducked part alone, with its original level between dips.
    """

    before: Path
    after: Path
    stem: Path


def _measure(take: Sample) -> AudioReport:
    if take.data.size * 4 + 80 > MAX_AUDIO_BYTES:
        raise ValueError("Use a shorter excerpt for the mix preview")
    report = audio.analyze_samples(take.data, take.rate)
    if report.integrated_lufs is None or report.true_peak_dbtp is None:
        raise ValueError("Level matching needs audible audio at least 0.4 seconds long in each take")
    return report


def match_target(reports: Sequence[AudioReport]) -> float:
    # Attenuate only. Leave one 16-bit step below full scale for output rounding.
    ceiling = 20 * math.log10(1 - 2**-15)
    return min(r.integrated_lufs + min(0, ceiling - r.true_peak_dbtp) for r in reports)


def _matched(takes: dict[str, tuple[Sample, AudioReport]]) -> list[Path]:
    target = match_target([r for _, r in takes.values()])
    directory = sample_files.folder("mix")
    paths = []
    for label, (take, report) in takes.items():
        gain = target - report.integrated_lufs
        path = sample_files.write(directory / f"{label}.wav", take.data * 10**(gain / 20), take.rate,
                                  {**take.source, "level_gain_db": gain})
        paths.append(path)
    return paths


def level_match(takes: Sequence[Sample]) -> list[Path]:
    return _matched({f"take-{i}": (t, _measure(t)) for i, t in enumerate(takes, 1)})


def _difference(mix: AudioReport, reference: AudioReport) -> dict[str, float]:
    return {
        name: 10 * math.log10(reference.bands[name] / share)
        for name, share in mix.bands.items()
        if min(share, reference.bands[name]) > audio._BAND_FLOOR
    }


def _equalize(mix: Sample, gains: dict[str, float]) -> Sample:
    from scipy.signal import firwin2, oaconvolve

    nyquist = mix.rate / 2
    # Anchor the broad curve in each band. Unity anchors keep unselected bands flat
    # at their centers. Convolve with zero padding so the ending never wraps to the start.
    hz, amplitudes = [], []
    for name, lo, hi in audio.AUDIO_BANDS:
        if lo >= nyquist:
            break
        upper = min(hi or nyquist, nyquist)
        hz.append(math.sqrt(lo * upper) if lo else upper / 2)
        amplitudes.append(10 ** (gains.get(name, 0) / 20))
    # One period of the lowest anchor on each side of the center tap.
    taps = 2 * math.ceil(mix.rate / hz[0]) + 1
    kernel = firwin2(taps, [0, *hz, nyquist], [amplitudes[0], *amplitudes, amplitudes[-1]], fs=mix.rate)
    data = oaconvolve(mix.data, kernel[:, None], mode="same", axes=0)
    return Sample(data, mix.rate, {**mix.source, "eq_db": gains})


def match_reference(mix: Sample, reference: Sample, max_db: float, bands: Sequence[str] | None) -> ReferenceMatch:
    positive(max_db, "max_db")
    original, target = _measure(mix), _measure(reference)
    before = _difference(original, target)
    if bands is not None and (isinstance(bands, str) or not bands or set(bands) - original.bands.keys()):
        raise ValueError(f"Choose a list of bands from {', '.join(original.bands)}")
    gains = {name: max(-max_db, min(db, max_db)) for name, db in before.items()
             if bands is None or name in bands}
    if not gains:
        raise ValueError("No selected band carries energy in both recordings. Choose other bands or excerpts.")
    edited = _equalize(mix, gains)
    result = _measure(edited)
    a, b, ref = _matched({"before": (mix, original), "after": (edited, result), "reference": (reference, target)})
    return ReferenceMatch(before=a, after=b, reference=ref, before_db=before,
                          after_db=_difference(result, target), gain_db=gains)


def _ramp(values: np.ndarray, frames: float) -> np.ndarray:
    """Envelope of all preceding peaks, each falling to zero over frames."""
    if frames <= 1:
        return values
    t = np.arange(len(values)) / frames
    return np.clip(np.maximum.accumulate(values + t) - t, 0, 1)


def duck(part: Sample, trigger: Sample, depth_db: float, attack_ms: float, release_ms: float) -> DuckPreview:
    if part.rate != trigger.rate or len(part.data) != len(trigger.data):
        raise ValueError("Use two stems from the same span at the same sample rate")
    positive(depth_db, "depth_db")
    attack = positive(attack_ms, "attack_ms") / 1000 * part.rate
    release = positive(release_ms, "release_ms") / 1000 * part.rate
    peak = np.abs(trigger.data).max(axis=1)
    if not peak.max() or not part.data.any():
        raise ValueError("Choose an audible trigger and part")
    peak /= peak.max()
    # Look ahead to the next attack and follow the preceding release. Use max
    # instead of summing overlapping dips so a roll never exceeds depth_db.
    envelope = np.maximum(_ramp(peak[::-1], attack)[::-1], _ramp(peak, release))
    data = part.data * (10 ** (-depth_db / 20 * envelope[:, None]))
    inputs = [part.source, trigger.source]
    source = {"source": "duck", "inputs": inputs, "depth_db": depth_db,
              "attack_ms": attack_ms, "release_ms": release_ms}
    before = Sample(trigger.data + part.data, part.rate, {"source": "sum", "inputs": inputs})
    after = Sample(trigger.data + data, part.rate, {"source": "sum", "inputs": [trigger.source, source]})
    a, b = _matched({"before": (before, _measure(before)), "after": (after, _measure(after))})
    stem = sample_files.write(a.parent / "stem.wav", data, part.rate, source)
    return DuckPreview(before=a, after=b, stem=stem)
