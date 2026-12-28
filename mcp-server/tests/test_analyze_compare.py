"""Acoustic measurements on fl: fl.analyze -> AudioReport and fl.compare -> AudioComparison."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import soundfile
from sdk_fakes import StudioFake

from fl_mcp import errors, sdk
from fl_mcp.audio import AUDIO_BANDS, analyze_samples
from fl_mcp.kernel.cell import new_namespace, run_cell
from fl_mcp.schemas import AudioComparison, AudioReport, RenderReceipt, RenderSpan
from fl_mcp.sdk import Render, connect
from fl_mcp.store import Store

BAND_NAMES = tuple(name for name, _, _ in AUDIO_BANDS)


@pytest.fixture
def fl(fake_session):
    return connect(fake_session)


def _wav(path: Path, samples: np.ndarray, rate: int = 48_000, *, subtype: str = "FLOAT") -> Path:
    soundfile.write(path, samples, rate, subtype=subtype)
    return path


def test_analyze_reports_silence_without_dividing_by_zero(fl, tmp_path):
    zero = _wav(tmp_path / "zero.wav", np.zeros((48_000, 2)), 48_000)
    hiss = _wav(tmp_path / "hiss.wav", np.full((48_000, 2), 1e-5), 48_000)

    for path in (zero, hiss):
        report = fl.analyze(path)
        assert isinstance(report, AudioReport)
        assert (report.seconds, report.sample_rate, report.channels) == (1.0, 48_000, 2)
        assert report.silent is True
        assert report.integrated_lufs is None
        assert report.true_peak_dbtp is None
        assert report.clipped_samples == 0
        assert report.crest_db is None
        assert report.stereo_correlation is None
        assert report.low_mono_correlation is None
        assert report.bands == {}
        assert report.bars is None
        assert str(report) == "silent, 1.00 s (48000 Hz, 2 ch)"
        assert repr(report) == f"AudioReport({report})"

    with_tempo = fl.analyze(zero, tempo=120.0)
    assert with_tempo.bars == [None]
    assert "bars [silent]" in str(with_tempo)


def test_analyze_handles_empty_and_sub_block_one_shots_cleanly(fl, tmp_path):
    empty = analyze_samples(np.zeros((0, 2)), 48_000, tempo=120.0)
    assert empty.silent is True and empty.seconds == 0.0 and empty.bars == []

    # 150 ms drum hit: shorter than BS.1770's 400 ms gating block, yet clearly audible.
    rate = 48_000
    t = np.arange(int(0.15 * rate)) / rate
    hit = 0.8 * np.sin(2 * np.pi * 60 * t) * np.exp(-t * 20)
    short = _wav(tmp_path / "kick_hit.wav", np.stack([hit, hit], axis=1), rate)

    report = fl.analyze(short)
    assert report.silent is False
    assert report.integrated_lufs is None
    expected_peak_db = 20 * np.log10(float(np.max(np.abs(hit))))
    assert report.true_peak_dbtp is not None and report.true_peak_dbtp == pytest.approx(expected_peak_db, abs=0.2)
    assert report.crest_db is not None and report.crest_db > 3.0
    assert sum(report.bands.values()) == pytest.approx(1.0)


def test_analyze_detects_intersample_true_peak_above_0_dbtp_and_clipping(fl, tmp_path):
    """fs/4 cosine shifted by pi/4 sits below 0.92 on every raw sample (even in 16-bit PCM),
    while its reconstructed waveform peaks above +2 dBTP between samples."""
    rate = 48_000
    n = np.arange(rate)
    intersample = 1.3 * np.cos(n * np.pi / 2 - np.pi / 4)
    assert np.max(np.abs(intersample)) < 0.93
    path = _wav(tmp_path / "hot.wav", np.stack([intersample, intersample], axis=1), rate, subtype="PCM_16")

    raw, _ = fl.read_wav(path)
    assert np.max(np.abs(raw)) < 0.93  # raw sample peak misses the clip completely

    report = fl.analyze(path)
    assert report.silent is False
    assert report.true_peak_dbtp is not None and report.true_peak_dbtp > 2.0
    assert report.clipped_samples > 0
    assert "clipped" in str(report)


def test_analyze_catches_out_of_phase_sub_bass_even_when_overall_stereo_correlates(fl, tmp_path):
    rate = 48_000
    t = np.arange(2 * rate) / rate
    sub = 0.35 * np.sin(2 * np.pi * 55 * t)
    highs = 0.55 * np.sin(2 * np.pi * 2500 * t)
    # Full-band signal correlates positively because the louder 2.5 kHz tone is in phase,
    # while the 55 Hz sub is 180 degrees out of phase and will cancel in mono.
    stereo = np.stack([highs + sub, highs - sub], axis=1)
    path = _wav(tmp_path / "phase_issue.wav", stereo, rate)

    report = fl.analyze(path)
    assert report.stereo_correlation is not None and report.stereo_correlation > 0.3
    assert report.low_mono_correlation is not None and report.low_mono_correlation < -0.95
    # Out-of-phase sub energy is still counted in the spectrum (never cancelled by L+R averaging).
    assert report.bands["sub"] > 0.2

    mono = _wav(tmp_path / "mono.wav", highs[:, None], rate)
    mono_report = fl.analyze(mono)
    assert mono_report.channels == 1
    assert mono_report.stereo_correlation is None
    assert mono_report.low_mono_correlation is None


@pytest.mark.parametrize(
    ("hz", "expected_band"),
    [
        (40.0, "sub"),
        (100.0, "bass"),
        (300.0, "low_mid"),
        (1000.0, "mid"),
        (3500.0, "high_mid"),
        (9000.0, "high"),
    ],
)
def test_analyze_places_each_frequency_into_its_band_and_sums_to_one(fl, tmp_path, hz, expected_band):
    rate = 48_000
    t = np.arange(rate) / rate
    # Taper 5 ms at each end so 4x polyphase oversampling sees no step discontinuity at t=0.
    fade = int(0.005 * rate)
    window = np.ones(rate)
    window[:fade] = np.linspace(0.0, 1.0, fade)
    window[-fade:] = np.linspace(1.0, 0.0, fade)
    tone = 0.25 * np.sin(2 * np.pi * hz * t) * window
    report = fl.analyze(_wav(tmp_path / f"{expected_band}.wav", tone[:, None], rate))

    assert tuple(report.bands) == BAND_NAMES
    assert sum(report.bands.values()) == pytest.approx(1.0)
    assert report.bands[expected_band] > 0.99
    assert report.crest_db == pytest.approx(3.01, abs=0.1)


def test_analyze_reads_per_bar_levels_from_render_span_and_ignores_capture_tail(fl, tmp_path):
    """A 4-bar render at 120 BPM plays 8.0 s plus FL's 0.5 s tail (8.5 s on disk).
    fl.analyze(render) uses render.span.tempo_bpm automatically and reports 4 bars, not 5."""
    rate = 44_100
    bar_frames = 2 * rate  # 4 beats at 120 BPM = 2.0 s
    t = np.arange(bar_frames) / rate
    tone = np.sin(2 * np.pi * 220 * t)
    bars_audio = np.concatenate(
        [
            0.10 * tone,  # bar 1: quiet intro
            0.40 * tone,  # bar 2: +12 dB louder
            np.zeros(bar_frames),  # bar 3: silent break
            0.80 * tone,  # bar 4: +6 dB peak section
            np.zeros(rate // 2),  # 0.5 s post-stop capture tail
        ]
    )
    wav_path = _wav(tmp_path / "render.wav", np.stack([bars_audio, bars_audio], axis=1), rate)
    render = Render.of(
        RenderReceipt(
            path=wav_path,
            span=RenderSpan(source="song", start_bar=1, bars=4, beats=16.0, tempo_bpm=120.0, seconds=8.0),
        )
    )

    report = fl.analyze(render)
    assert report.bars is not None and len(report.bars) == 4
    b1, b2, b3, b4 = report.bars
    assert b3 is None
    assert b1 is not None and b2 is not None and b4 is not None
    assert b2 - b1 == pytest.approx(12.0, abs=0.2)
    assert b4 - b2 == pytest.approx(6.0, abs=0.2)
    assert "bars [" in str(report) and "silent" in str(report)


def test_compare_measures_level_and_band_deltas_and_kick_bass_low_overlap_ducking(fl, tmp_path):
    rate = 44_100
    t = np.arange(4 * rate) / rate
    since_beat = t % 0.5  # 120 BPM quarter-note kick

    kick = 0.8 * np.sin(2 * np.pi * 55 * since_beat) * np.exp(-since_beat * 14)
    steady_bass = 0.45 * np.sin(2 * np.pi * 82.4 * t)
    duck_curve = np.clip(since_beat / 0.25, 0.03, 1.0)
    ducked_bass = steady_bass * duck_curve
    bright_hat = 0.3 * np.sin(2 * np.pi * 8_000 * t) * np.exp(-since_beat * 30)

    kick_wav = _wav(tmp_path / "kick.wav", np.stack([kick, kick], axis=1), rate)
    steady_wav = _wav(tmp_path / "bass_steady.wav", np.stack([steady_bass, steady_bass], axis=1), rate)
    ducked_wav = _wav(tmp_path / "bass_ducked.wav", np.stack([ducked_bass, ducked_bass], axis=1), rate)
    hat_wav = _wav(tmp_path / "hat.wav", np.stack([bright_hat, bright_hat], axis=1), rate)

    unducked = fl.compare(kick_wav, steady_wav)
    ducked = fl.compare(kick_wav, ducked_wav)
    against_hat = fl.compare(kick_wav, hat_wav)

    assert isinstance(unducked, AudioComparison)
    assert unducked.low_overlap is not None and ducked.low_overlap is not None
    assert unducked.low_overlap > 0.5
    assert ducked.low_overlap < 0.28
    assert ducked.low_overlap < unducked.low_overlap - 0.25
    assert against_hat.low_overlap == 0.0

    # Pure +6 dB boost on one band while leaving another untouched.
    before_sig = 0.2 * np.sin(2 * np.pi * 100 * t) + 0.2 * np.sin(2 * np.pi * 1000 * t)
    after_sig = 0.4 * np.sin(2 * np.pi * 100 * t) + 0.2 * np.sin(2 * np.pi * 1000 * t)
    before = _wav(tmp_path / "before.wav", np.stack([before_sig, before_sig], axis=1), rate)
    after = _wav(tmp_path / "after.wav", np.stack([after_sig, after_sig], axis=1), 48_000)

    diff = fl.compare(before, _wav(tmp_path / "after48.wav", np.repeat(0.4 * np.sin(2 * np.pi * 100 * (np.arange(4 * 48_000) / 48_000))[:, None] + 0.2 * np.sin(2 * np.pi * 1000 * (np.arange(4 * 48_000) / 48_000))[:, None], 2, axis=1), 48_000))
    assert diff.lufs_delta is not None and diff.lufs_delta > 1.5
    assert diff.true_peak_delta is not None and diff.true_peak_delta > 3.0
    assert tuple(diff.band_deltas_db) == BAND_NAMES
    assert diff.band_deltas_db["bass"] == pytest.approx(6.02, abs=0.1)
    assert diff.band_deltas_db["mid"] == pytest.approx(0.0, abs=0.1)
    assert "LUFS +" in str(diff) and "low overlap" in str(diff)
    assert repr(diff) == f"AudioComparison({diff})"
    assert after.is_file()


def test_compare_with_silent_input_returns_none_deltas(fl, tmp_path):
    rate = 48_000
    silent = _wav(tmp_path / "silent.wav", np.zeros((rate, 2)), rate)
    tone = _wav(tmp_path / "tone.wav", (0.2 * np.sin(2 * np.pi * 440 * np.arange(rate) / rate))[:, None], rate)

    for comp in (fl.compare(silent, tone), fl.compare(tone, silent)):
        assert comp.lufs_delta is None
        assert comp.true_peak_delta is None
        assert comp.band_deltas_db == {}
        assert comp.low_overlap is None
        assert str(comp) == "silent input"


def test_analyze_and_compare_accept_library_sounds_and_validate_arguments(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    studio = connect(StudioFake(store=Store("audio", root=tmp_path / "store"), library=tmp_path / "library"))
    sample_a, sample_b = studio.sounds("kick", kind="sample", limit=2)

    rep = studio.analyze(sample_a, tempo=120)
    assert rep.silent is False and rep.bars is not None
    comp = studio.compare(sample_a, sample_b)
    assert comp.low_overlap == pytest.approx(1.0, abs=0.01)

    for bad_tempo in (0, -90.0, True, "120", float("nan"), float("inf")):
        with pytest.raises(errors.ToolError) as exc_info:
            studio.analyze(sample_a, tempo=bad_tempo)  # type: ignore[arg-type]
        assert exc_info.value.category == "invalid_argument"

    with pytest.raises(errors.ToolError) as exc_info:
        studio.analyze(123)  # type: ignore[arg-type]
    assert exc_info.value.category == "invalid_argument"

    with pytest.raises(errors.ToolError) as exc_info:
        studio.compare(sample_a, None)  # type: ignore[arg-type]
    assert exc_info.value.category == "invalid_argument"


def test_misreading_audio_report_or_comparison_in_run_names_its_real_attributes(fake_session, tmp_path):
    path = _wav(tmp_path / "t.wav", np.zeros((48_000, 2)), 48_000)
    fl = sdk.connect(fake_session)
    namespace = {**new_namespace(fl), "wav": path}

    bad_attr = run_cell("fl.analyze(wav).loudness", namespace)
    assert bad_attr.outcome == "error"
    assert "Fix: AudioReport has no attribute 'loudness'; its attributes are " in bad_attr.traceback
    assert "integrated_lufs" in bad_attr.traceback

    bad_sub = run_cell("fl.compare(wav, wav)['lufs_delta']", namespace)
    assert bad_sub.outcome == "error"
    assert "Fix: AudioComparison is not a dict or list: read its attributes, " in bad_sub.traceback
