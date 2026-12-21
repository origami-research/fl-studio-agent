"""Local listening checks for original audio and optional matched excerpts for MCP."""

from __future__ import annotations

import math
from collections.abc import Callable
from pathlib import Path

import numpy as np
from pydantic import BaseModel, Field, StrictBool

from . import audio, errors, mix_preview
from .kernel import display
from .sampling import Sample
from .schemas import AudioReport, Sound

Source = str | Path | Sound


class Window(BaseModel):
    start: float = Field(strict=True, ge=0, allow_inf_nan=False)
    seconds: float | None = Field(strict=True, gt=0, allow_inf_nan=False)
    tempo: float | None = Field(strict=True, gt=0, le=1000, allow_inf_nan=False)
    attach: StrictBool

    def select(self, name: str, sample: Sample, duration: float) -> Sample:
        rate = sample.rate
        stop = duration if self.seconds is None else self.start + self.seconds
        if self.start >= duration or stop > duration + 0.5 / rate:
            raise ValueError(f"Choose a window within {name} ({duration:.4f} seconds)")
        data = sample.data[round(self.start * rate):round(stop * rate)]
        if not len(data):
            raise ValueError(f"Include at least one frame of {name}")
        if self.attach and (len(data) > rate * display.MAX_CLIP_SECONDS or data.size * 2 > display.MAX_BYTES):
            limit = min(display.MAX_CLIP_SECONDS, display.MAX_BYTES / (2 * rate * data.shape[1]))
            raise ValueError(f"Use start and seconds for a shorter clip of {name} (at most {math.floor(limit * 100) / 100:g} s)")
        return Sample(data, rate, sample.source)


class Difference(BaseModel):
    """First recording minus the second. Band shares are fractions of total energy.
    band_distance is the fraction that would have to move between bands to match.
    """

    level_lu: float | None
    band_distance: float | None
    bands: dict[str, float]

    def __str__(self) -> str:
        parts = []
        if self.level_lu is not None:
            parts.append(f"{self.level_lu:+.2f} LU")
        if self.band_distance is not None:
            parts.append(f"band distance {self.band_distance:.1%}")
            for name in sorted(self.bands, key=lambda k: -abs(self.bands[k]))[:2]:
                if abs(self.bands[name]) >= 0.0005:
                    parts.append(f"{name} {self.bands[name] * 100:+.1f} pp")
        return ", ".join(parts) or "unmeasurable"


def _difference(a: AudioReport, b: AudioReport) -> Difference:
    level = None
    if a.integrated_lufs is not None and b.integrated_lufs is not None:
        level = a.integrated_lufs - b.integrated_lufs
    bands = {k: v - b.bands[k] for k, v in a.bands.items() if k in b.bands}
    return Difference(level_lu=level, band_distance=audio.band_distance(a, b) if bands else None, bands=bands)


class ListeningReport(BaseModel):
    """Measurements within the selected window. Add start to peak_at for file time.
    change is take minus before. gap and previous_gap are take and before minus
    reference. change_at is the file time of the strongest quarter second of
    the waveform difference after matching levels. residual_dbfs is its RMS.
    Both are absent for identical or unaligned formats. clip_gain_db applies
    only to attached WAVs.
    """

    start: float
    take: AudioReport
    before: AudioReport | None
    reference: AudioReport | None
    change: Difference | None
    gap: Difference | None
    previous_gap: Difference | None
    change_at: float | None
    residual_dbfs: float | None
    clip_gain_db: dict[str, float]

    def __str__(self) -> str:
        lines = []
        for name, report in (("before", self.before), ("take", self.take), ("reference", self.reference)):
            if report is None:
                continue
            fields = [f"{name} {self.start:.3f}-{self.start + report.seconds:.3f}s"]
            if report.silent:
                fields.append("silent")
            if report.integrated_lufs is not None:
                fields.append(f"{report.integrated_lufs:.2f} LUFS")
            if report.peak_at is not None:
                fields.append(f"{report.true_peak_dbtp:.1f} dBTP at {self.start + report.peak_at:.3f}s")
            if report.clipped_samples:
                fields.append(f"{report.clipped_samples} clipped")
            if report.crest_db is not None:
                fields.append(f"crest {report.crest_db:.1f} dB")
            if report.low_mono_correlation is not None:
                fields.append(f"low corr {report.low_mono_correlation:.2f}")
            if report.bars and None in report.bars and not report.silent:
                fields.append(f"first silent bar {report.bars.index(None) + 1} in window")
            if name in self.clip_gain_db:
                fields.append(f"WAV {self.clip_gain_db[name]:+.2f} dB")
            lines.append(", ".join(fields))
        for label, change in (
            ("take - before", self.change), ("before - reference", self.previous_gap), ("take - reference", self.gap),
        ):
            if change is not None:
                lines.append(f"{label}: {change}")
        if self.clip_gain_db and any(r and r.integrated_lufs is None for r in (self.before, self.take, self.reference)):
            lines.append("WAVs unmatched (missing LUFS)")
        if self.residual_dbfs is not None:
            lines.append(f"strongest matched difference at {self.change_at:.3f}s ({self.residual_dbfs:.1f} dBFS RMS)")
        if not self.before and not self.reference and self.take.bands:
            lines.append("energy " + ", ".join(f"{k} {v:.1%}" for k, v in self.take.bands.items()))
        return "\n".join(lines)

    __repr__ = __str__


def _locate(samples: dict[str, Sample], reports: dict[str, AudioReport]) -> tuple[float | None, float | None]:
    if "before" not in samples:
        return None, None
    a, b = samples["before"], samples["take"]
    pair = [reports["before"], reports["take"]]
    if a.rate != b.rate or a.data.shape != b.data.shape or any(r.integrated_lufs is None for r in pair):
        return None, None
    target = mix_preview.match_target(pair)
    ga, gb = (10**((target - r.integrated_lufs) / 20) for r in pair)
    width = max(1, round(a.rate / 4))
    # Compare equal windows. Include the end even when it falls between windows.
    last = max(0, len(a.data) - width)
    best, offset = 0, 0
    for i in range(0, last + width, width):
        i = min(i, last)
        delta = ga * a.data[i:i + width] - gb * b.data[i:i + width]
        power = float(np.mean(delta**2, dtype=np.float64))
        if power > best:
            best, offset = power, i
    return (offset / a.rate, 10 * math.log10(best)) if best else (None, None)


def _attach(samples: dict[str, Sample], reports: dict[str, AudioReport]) -> dict[str, float]:
    shown = display.current
    if shown is None:
        raise ValueError("attach=True needs an MCP run with an audio-capable client")
    if len(shown.clips) + len(samples) > display.MAX_CLIPS:
        raise ValueError(f"Attach at most {display.MAX_CLIPS} clips per run")
    target = mix_preview.match_target(list(reports.values())) if all(
        r.integrated_lufs is not None for r in reports.values()
    ) else None
    gains, clips = {}, []
    for name, sample in samples.items():
        report = reports[name]
        gain = target - report.integrated_lufs if target is not None else min(0, -(report.true_peak_dbtp or 0))
        gains[name] = gain
        pcm = np.rint(sample.data * (32768 * 10**(gain / 20))).clip(-32768, 32767).astype("<i2")
        clips.append(display.AudioClip(label=name, rate=sample.rate, channels=pcm.shape[1], pcm=pcm.tobytes()))
    shown.clips.extend(clips)
    return gains


def listen(load: Callable[[Source], Sample], sources: dict[str, Source | None], window: Window) -> ListeningReport:
    span = getattr(sources["take"], "span", None)
    prior = getattr(sources["before"], "span", None)
    if prior and span and prior != span:
        raise ValueError("Use the same render span for before and take")
    samples, reports = {}, {}
    for name, source in sources.items():
        if source is None and name != "take":
            continue
        if not isinstance(source, Source):
            raise errors.invalid_argument("fl.listen", f"Pass a Render, a workspace path or a Sound for {name}")
        sample = load(source)
        duration = len(sample.data) / sample.rate
        if source_span := getattr(source, "span", None):
            duration = min(duration, source_span.seconds)
        selected = window.select(name, sample, duration)
        if window.attach or (name != "reference" and sources["before"] is not None):
            samples[name] = selected
        bpm = window.tempo or (source_span.tempo_bpm if source_span else None)
        reports[name] = audio.analyze_samples(selected.data, selected.rate, tempo=bpm)
    take, before, ref = reports["take"], reports.get("before"), reports.get("reference")
    if before and abs(before.seconds - take.seconds) > 1 / min(before.sample_rate, take.sample_rate):
        raise ValueError("Use equal-length edits or select a shared window with seconds")
    offset, residual = _locate(samples, reports)
    return ListeningReport(
        change_at=None if offset is None else window.start + offset, residual_dbfs=residual,
        start=window.start, take=take, before=before, reference=ref,
        change=_difference(take, before) if before else None,
        gap=_difference(take, ref) if ref else None,
        previous_gap=_difference(before, ref) if before and ref else None,
        clip_gain_db=_attach(samples, reports) if window.attach else {},
    )
