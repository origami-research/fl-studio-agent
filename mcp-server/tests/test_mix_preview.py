"""Check audible results on disk through the same SDK used in a workspace-only run."""

from pathlib import Path

import numpy as np
import pytest
import soundfile

from fl_mcp import mix_preview, sdk
from fl_mcp.kernel.cell import new_namespace, run_cell
from fl_mcp.schemas import RenderReceipt, RenderSpan

RATE = 24000


@pytest.fixture
def fl(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return sdk.FL(None)


def tone(hz, rate=RATE):
    return np.sin(2 * np.pi * hz * np.arange(rate) / rate)


def wav(name, data, rate=RATE):
    path = Path(name + ".wav")
    soundfile.write(path, data, rate, subtype="FLOAT")
    return path


def matched(fl, *paths):
    measures = [fl.analyze(p) for p in paths]
    assert all(r.clipped_samples == 0 and r.true_peak_dbtp < 0 for r in measures)
    assert np.ptp([r.integrated_lufs for r in measures]) < 0.01


def test_match_uses_energy_not_reference_volume_and_keeps_the_performance(fl):
    song = 0.1 * tone(100) + 0.2 * tone(960)
    mix = wav("mix", np.column_stack([song, -song]))
    # Different frequencies, pitches, stereo layout, duration and sample rate.
    voice = 0.2 * tone(90, 48000) + 0.1 * tone(1010, 48000)
    ref = wav("target", np.tile(voice, 2), 48000)
    a = fl.match_reference(mix, ref, max_db=4)
    b = fl.match_reference(mix, wav("soft", voice / 4, 48000), max_db=4)
    assert a.gain_db == {"bass": 4, "mid": -4}
    assert a.before_db == pytest.approx(b.before_db)
    assert a.after_db == pytest.approx(b.after_db)
    assert all(abs(a.after_db[k]) < abs(a.before_db[k]) for k in a.gain_db)
    data, rate = fl.read_wav(a.after)
    assert rate == RATE and data.shape == (RATE, 2)
    np.testing.assert_allclose(data[:, 0], -data[:, 1])
    spec = abs(np.fft.rfft(data[:, 0]))
    assert set(np.argsort(spec)[-2:]) == {100, 960}
    assert len(fl.read_wav(a.reference)[0]) == 96000
    assert a.after.parent != b.after.parent
    matched(fl, a.before, a.after, a.reference)
    matched(fl, b.before, b.after, b.reference)


def test_selected_bands_only_and_identity_match(fl):
    x = tone(90) + tone(980) + tone(3000)
    a = wav("a", 0.1 * x)
    b = wav("b", 0.1 * (x + tone(90) + tone(3000)))
    preview = fl.match_reference(a, b, bands=["bass"], max_db=1)
    assert preview.gain_db == {"bass": 1}
    assert abs(preview.after_db["bass"]) < abs(preview.before_db["bass"])
    identity = fl.match_reference(a, wav("louder", 0.2 * x), max_db=3)
    np.testing.assert_allclose(fl.read_wav(identity.before)[0], fl.read_wav(identity.after)[0], atol=1e-7)


def test_level_match_preserves_time_and_checks_true_peak_even_between_frames(fl):
    hot = 1.3 * np.cos(np.arange(RATE) * np.pi / 2 - np.pi / 4)
    hot[RATE // 2:] *= 0.7
    assert abs(hot).max() < 1
    files = [wav("a", hot), wav("b", hot * 0.93), wav("c", hot * 0.97)]
    snapshots = [f.read_bytes() for f in files]
    assert fl.analyze(files[0]).true_peak_dbtp > 0
    paths = fl.level_match(files)
    matched(fl, *paths)
    for path, source, snapshot in zip(paths, files, snapshots, strict=True):
        assert source.read_bytes() == snapshot and path != source
        assert fl.sample(path).source["source"] == source.name
        normalized, _ = fl.read_wav(path)
        np.testing.assert_allclose(normalized[:, 0] / normalized[0, 0], hot / hot[0], atol=1e-6)


def test_duck_links_channels_and_preserves_the_trigger_and_dry_gaps(fl):
    bass = wav("bass", np.tile([0.2, -0.1], (RATE, 1)))
    key = np.zeros(RATE)
    key[RATE // 2:RATE // 2 + 2] = 0.5
    key[3 * RATE // 4] = -0.25
    kick = wav("kick", key)
    p = fl.duck(bass, kick, depth_db=6, attack_ms=10, release_ms=100)
    data, rate = fl.read_wav(p.stem)
    reduction = 20 * np.log10(data[:, 0] / data[0, 0])
    assert rate == RATE
    np.testing.assert_allclose(data[:, 0], -2 * data[:, 1])
    assert reduction.min() == pytest.approx(-6)
    assert reduction[RATE // 2 - 120] == pytest.approx(-3)
    assert reduction[RATE // 2 + 1 + 1200] == pytest.approx(-3)
    assert reduction[3 * RATE // 4] == pytest.approx(-3)
    assert np.all(reduction[:RATE // 2 - 240] == 0) and np.all(reduction[-2000:] == 0)
    np.testing.assert_array_equal(fl.read_wav(kick)[0][:, 0], key)
    matched(fl, p.before, p.after)


def test_strongest_low_overlap_and_peak_are_located_in_seconds(fl):
    burst = tone(80)
    burst[:int(RATE * 0.6)] = 0
    burst[int(RATE * 0.7):] = 0
    kick = wav("kick", 0.4 * burst)
    bass = wav("bass", 0.2 * tone(65))
    before = fl.compare(kick, bass)
    assert 0.6 <= before.low_overlap_at < 0.72
    assert 0.59 < fl.analyze(kick).peak_at < 0.71
    dipped = fl.duck(bass, kick, depth_db=12, attack_ms=8, release_ms=80)
    assert fl.compare(kick, dipped.stem).low_overlap < before.low_overlap
    silent = wav("silent", burst * 0)
    assert fl.analyze(silent).peak_at is None
    assert fl.compare(silent, bass).low_overlap_at is None
    assert fl.compare(kick, wav("hat", tone(8000) * 0.2)).low_overlap_at is None


def test_duck_refuses_same_length_render_from_wrong_bars(fl):
    def render(bar):
        span = RenderSpan(source="song", start_bar=bar, bars=1, beats=4, tempo_bpm=120, seconds=2)
        return sdk.Render.of(RenderReceipt(path=wav(str(bar), tone(90)), span=span))

    with pytest.raises(ValueError, match="span"):
        fl.duck(render(1), render(2), depth_db=3, attack_ms=5, release_ms=100)


@pytest.mark.parametrize("bands", [[], ["mids"], "mid", ["high"]])
def test_unusable_band_selection_leaves_no_preview(fl, bands):
    a = wav("a", 0.2 * tone(100))
    with pytest.raises(ValueError, match="band"):
        fl.match_reference(a, a, bands=bands, max_db=4)
    assert not list(Path.cwd().glob("mix-*"))


@pytest.mark.parametrize("change", [{"depth_db": -2}, {"attack_ms": float("inf")}, {"release_ms": 0}])
def test_duck_refuses_invalid_controls(fl, change):
    a = wav("a", tone(100))
    settings = dict(depth_db=2, attack_ms=1, release_ms=150)
    with pytest.raises(ValueError):
        fl.duck(a, a, **(settings | change))


def test_inaudible_or_unaligned_audio_is_not_processed(fl):
    a = wav("a", 0.2 * tone(100))
    silent = wav("silence", tone(100) * 0)
    with pytest.raises(ValueError, match="audible"):
        fl.match_reference(a, silent, max_db=4)
    with pytest.raises(ValueError, match="both recordings"):
        fl.match_reference(a, wav("high", tone(1400)), max_db=3)
    with pytest.raises(ValueError, match="max_db"):
        fl.match_reference(a, a, max_db=True)
    for trigger in [wav("length", tone(100)[:-1]), wav("rate", tone(100), 48000), silent]:
        with pytest.raises(ValueError):
            fl.duck(a, trigger, depth_db=2, attack_ms=2, release_ms=100)
    assert not list(Path.cwd().glob("mix-*"))


def test_level_match_validates_all_takes_before_writing(fl, monkeypatch):
    a = wav("a", 0.2 * tone(100))
    with pytest.raises(ValueError, match="at least two"):
        fl.level_match([a])
    with pytest.raises(ValueError, match=r"0\.4"):
        fl.level_match([a, wav("short", tone(100)[:100])])
    monkeypatch.setattr(mix_preview, "MAX_AUDIO_BYTES", 2048)
    with pytest.raises(ValueError, match="shorter"):
        fl.level_match([a, a])
    assert not list(Path.cwd().glob("mix-*"))


def test_kernel_works_offline_and_never_writes_to_fl(fl):
    wav("a", 0.1 * tone(100) + 0.2 * tone(1000))
    wav("b", 0.2 * tone(100) + 0.1 * tone(1000))
    cell = run_cell(
        "m=fl.match_reference('a.wav','b.wav',max_db=3)\n"
        "d=fl.duck('a.wav','b.wav',depth_db=5,attack_ms=10,release_ms=80)\n"
        "assert len(fl.level_match([d.after,m.after])) == 2\n"
        "print(m.gain_db)", new_namespace(fl),
    )
    assert cell.outcome == "ok", cell.traceback
    assert not cell.actions and "bass" in cell.stdout
