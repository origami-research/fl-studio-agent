"""Check the numbers against known edits and listen to the actual PCM over MCP."""

import io

import numpy as np
import pytest
import soundfile
from pydantic import ValidationError

from fl_mcp import sdk
from fl_mcp.contract import RunResult
from fl_mcp.errors import ToolError
from fl_mcp.kernel import display, wire
from fl_mcp.kernel.cell import new_namespace, run_cell
from fl_mcp.schemas import RenderReceipt, RenderSpan

RATE = 24000


@pytest.fixture
def fl(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return sdk.FL(None)


def wav(name, data, rate=RATE):
    path = name + ".wav"
    soundfile.write(path, data, rate, subtype="FLOAT")
    return path


def tone(hz=440, rate=RATE):
    return 0.1 * np.sin(2 * np.pi * hz * np.arange(rate) / rate)


def test_a_louder_edit_can_get_closer_in_tone_and_farther_in_level(fl):
    base = wav("base", tone(90))
    edit = wav("edit", tone(800) * 4)
    ref = wav("ref", tone(800))
    report = fl.listen(edit, before=base, reference=ref)
    assert report.gap.band_distance < 1e-6
    assert report.previous_gap.band_distance > 0.99
    assert abs(report.previous_gap.level_lu) < 3
    assert report.gap.level_lu == pytest.approx(12.0412, abs=0.001)
    assert report.change.bands["bass"] < -0.99
    assert "take - reference: +12.04 LU" in repr(report)
    assert not report.clip_gain_db


def test_find_a_changed_quarter_second_without_losing_the_file_offset(fl):
    x = np.tile(tone(), 3)
    before = wav("before", x)
    x[RATE * 3 // 2:RATE * 7 // 4] *= -1
    report = fl.listen(wav("after", x), before=before, start=1, seconds=1)
    assert report.change_at == 1.5
    assert report.residual_dbfs == pytest.approx(-17, abs=0.1)
    assert report.change.level_lu == pytest.approx(0, abs=0.05)
    assert "1.500s" in str(report)
    assert fl.listen(before, before=before).change_at is None


def test_report_locations_silence_clips_and_low_end_cancellation(fl):
    x = np.concatenate((np.zeros(RATE), tone(80) * 12, np.zeros(RATE)))
    take = wav("edit", np.column_stack((x, -x)))
    report = fl.listen(take, before=wav("silent", np.zeros(len(x))), start=1, tempo=240)
    assert report.take.clipped_samples > 0 and report.take.low_mono_correlation < -0.99
    assert "clipped" in str(report) and "first silent bar 2" in str(report)
    assert report.before.silent and report.change.level_lu is report.change.band_distance is None
    assert report.residual_dbfs is None
    assert "silent" in str(report)


def test_render_excludes_capture_tail_and_rejects_misaligned_bars(fl):
    def render(bar):
        path = wav(str(bar), np.concatenate((tone(), np.ones(RATE // 2))))
        span = RenderSpan(source="song", start_bar=bar, bars=1, beats=4, tempo_bpm=240, seconds=1)
        return sdk.Render.of(RenderReceipt(path=path, span=span))

    report = fl.listen(render(2))
    assert report.take.seconds == 1 and len(report.take.bars) == 1
    assert not report.take.clipped_samples
    with pytest.raises(ToolError, match="same render span"):
        fl.listen(render(1), before=render(2))


def test_require_a_real_shared_window_but_allow_other_rates_and_reference_lengths(fl):
    short = wav("a", tone())
    long = wav("b", np.tile(tone(rate=48000), 2), 48000)
    with pytest.raises(ToolError, match="equal-length"):
        fl.listen(long, before=short)
    report = fl.listen(long, before=short, seconds=1)
    assert report.change_at is None
    assert report.change.level_lu == pytest.approx(0, abs=0.05)
    assert fl.listen(long, reference=short).reference.seconds == 1


@pytest.mark.parametrize("kwargs", [
    {"start": -1}, {"start": 1}, {"seconds": 0}, {"seconds": float("nan")},
    {"seconds": 1.1}, {"seconds": 0.000001}, {"tempo": -10}, {"attach": "yes"},
])
def test_invalid_windows_and_flags_fail_without_sending_anything(fl, kwargs):
    with pytest.raises(ToolError):
        fl.listen(wav("a", tone()), **kwargs)


def test_attach_short_and_silent_clips_without_fake_loudness(fl):
    wav("a", tone()[:1200])
    wav("b", np.zeros(1200))
    result = run_cell('fl.listen("a.wav", before="b.wav", attach=True)', new_namespace(fl))
    assert result.outcome == "ok" and result.audio == ["before", "take"]
    assert "WAVs unmatched" in result.result and "0.00 LUFS" not in result.result
    quiet, hit = [soundfile.read(io.BytesIO(c.wav()))[0] for c in result.clips]
    assert not quiet.any()
    np.testing.assert_allclose(hit, tone()[:1200], atol=2**-15)


def test_attachment_limits_are_atomic_and_reset_across_runs(fl):
    wav("long", np.tile(tone(), 11))
    ns = new_namespace(fl)
    invalid = run_cell('fl.listen("long.wav", attach=True)', ns)
    assert not invalid.clips and "shorter clip" in invalid.traceback
    call = 'fl.listen("long.wav", before="long.wav", seconds=1, attach=True)'
    excess = run_cell(call + "\n" + call, ns)
    assert "at most 3 clips" in excess.traceback and not excess.clips
    assert len(run_cell(call, ns).clips) == 2
    assert not run_cell('fl.listen("long.wav", seconds=1)', ns).clips


def test_only_verified_pcm_and_labels_cross_the_wire():
    clip = display.AudioClip(label="take", rate=24000, channels=2, pcm=b"\x80" * 4)
    done = wire.Done(result=RunResult(outcome="ok", stdout="", actions=[], audio=["fake"]), clips=[clip])
    message = wire.encode(done)
    assert wire.parse_from_kernel(message).run_result().audio == ["take"]
    for bad in (message.replace(b'"channels":2', b'"channels":3'), message.replace(b'"take"', b'"fake"')):
        with pytest.raises(ValidationError):
            wire.parse_from_kernel(bad)
    for pcm in (b"", b"abc", b"\0" * (24000 * 4 * 10 + 4), b"\0" * (display.MAX_BYTES + 4)):
        with pytest.raises(ValidationError):
            display.AudioClip(label="take", rate=24000, channels=2, pcm=pcm)
    with pytest.raises(ValidationError):
        wire.Done(result=done.result, clips=[clip] * 4)


def test_recheck_an_eq_preview_without_changing_the_source(fl):
    baseline = wav("mix", tone(90) * 2 + tone(1000))
    reference = wav("ref", tone(90) + tone(1000) * 2)
    first = fl.listen(baseline, reference=reference)
    preview = fl.match_reference(baseline, reference, max_db=6)
    result = fl.listen(preview.after, before=baseline, reference=reference)
    assert result.before == first.take
    assert result.previous_gap == first.gap
    assert result.gap.band_distance < result.previous_gap.band_distance
    matched = fl.listen(preview.after, before=preview.before, reference=preview.reference)
    assert matched.gap.level_lu == pytest.approx(0, abs=0.01)
    assert matched.change.level_lu == pytest.approx(0, abs=0.01)


def test_a_run_with_no_audio_keeps_the_original_result_shape(fl):
    result = run_cell("1 + 1", new_namespace(fl))
    assert "audio" not in result.model_dump(mode="json")
    assert not result.clips
