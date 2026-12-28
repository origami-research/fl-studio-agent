"""Measure timing, pitch, placement and files through the agent's public surface."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import mido
import numpy as np
import pytest
import soundfile

from fl_mcp import flp, sample_files, sdk, sounds, template
from fl_mcp.errors import ToolError
from fl_mcp.schemas import Channel, ChannelSound, Note

RATE = 22050


@pytest.fixture
def fl(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return sdk.FL(None)


def tone(hz, seconds=0.5, rate=RATE):
    return 0.3 * np.sin(2 * np.pi * hz * np.arange(round(rate * seconds)) / rate)


def wav(name, data, rate=RATE):
    path = Path(name)
    soundfile.write(path, data, rate, subtype="PCM_16")
    return path


def test_monophonic_transcription_returns_editable_notes_and_the_same_midi(fl):
    gap = np.zeros(RATE // 4)
    take = fl.sample(wav("line.wav", np.r_[tone(440), gap, tone(523.25)]))
    notes = take.notes(120, midi="line.mid")
    assert [n.key for n in notes] == [69, 72]
    assert notes[0].start == pytest.approx(0, abs=0.12)
    assert notes[1].start == pytest.approx(1.5, abs=0.12)
    assert notes[0].length == pytest.approx(1.0, abs=0.12)
    events = list(mido.MidiFile("line.mid"))
    assert [e.note for e in events if e.type == "note_on"] == [69, 72]
    assert [e.note for e in events if e.type == "note_off"] == [69, 72]
    assert [e.tempo for e in events if e.type == "set_tempo"] == [500000]
    with pytest.raises(FileExistsError):
        take.notes(120, midi="line.mid")


def test_silence_does_not_become_a_note_a_key_or_a_pad(fl):
    clip = fl.sample(wav("silence.wav", np.zeros(RATE)))
    info = clip.profile(tempo=120, pitch=True)
    assert info.key is None and info.pitch is None and info.onsets == []
    assert info.bars[0].rms_db is None
    assert clip.groove(120) == clip.notes(120) == clip.chop(by="onset") == []
    with pytest.raises(ValueError, match="silent"):
        clip.edit(trim=True)


def clicks():
    signal = np.zeros(RATE * 2)
    for when, v in zip((0, 0.29, 0.5, 0.79), (0.8, 0.4, 0.6, 0.4), strict=True):
        signal[round(when * RATE)] = v
    return signal


def test_onsets_keep_beat_one_and_transfer_swing_without_touching_velocity_or_pitch(fl):
    clip = fl.sample(wav("hits.wav", clicks()))
    hits = clip.groove(120)
    assert [n.start for n in hits] == pytest.approx([0, 0.58, 1, 1.58], abs=0.001)
    assert [n.velocity for n in hits] == pytest.approx([1, 0.5, 0.75, 0.5], abs=0.001)
    notes = [Note(63, 0.5, 0.3, 0.4), Note(65, 2.5, 0.2), Note(64, 3.25, 1)]
    moved = clip.groove(120, notes, cycle=2, strength=0.5)
    assert [n.start for n in moved] == pytest.approx([0.54, 2.54, 3.25], abs=0.001)
    assert [n.start for n in notes] == [0.5, 2.5, 3.25]
    assert [n.model_dump(exclude={"start"}) for n in moved] == [n.model_dump(exclude={"start"}) for n in notes]
    with pytest.raises(ValueError, match="whole number"):
        clip.groove(120, notes, cycle=1.1)
    slices = clip.chop(2, by="onset")
    assert len(slices) == 2
    x, rate = fl.read_wav(slices[-1])
    assert x[0, 0] == pytest.approx(0.4, abs=1e-4)
    assert len(x) / rate == pytest.approx(0.21, abs=1e-4)


def test_cut_into_sixteen_pads_preserves_stereo_frames_rate_and_input(fl):
    data = np.stack([tone(220), tone(660)], axis=1)
    path = wav("melody.wav", data)
    original = path.read_bytes()
    take = fl.sample(path)
    pads = take.chop()
    assert len(set(pads)) == 16
    assert sum(soundfile.info(p).frames for p in pads) == len(data)
    assert all(soundfile.info(p).channels == 2 and soundfile.info(p).samplerate == RATE for p in pads)
    assert path.read_bytes() == original
    assert not take.data.flags.writeable
    assert take.chop()[0] != pads[0]


def test_timing_and_sound_design_trim_fades_and_loop(fl):
    # Real online one-shots can have half a second of leading silence.
    silent = np.zeros(RATE // 2)
    hit = np.linspace(0.2, 0.6, RATE // 10)
    clip = fl.sample(wav("hit.wav", np.r_[silent, hit, silent]))
    assert clip.groove(120)[0].start == 1
    x, sr = fl.read_wav(clip.edit(trim=True, reverse=True, gain_db=-6))
    assert len(x) == len(hit)
    np.testing.assert_allclose(x[:, 0], hit[::-1] * 10 ** (-6 / 20), atol=0.0001)
    pad, sr = fl.read_wav(clip.edit(trim=True, seconds=2, loop=True, attack=0.1, release=0.25))
    assert len(pad) == 2 * sr
    assert pad[0, 0] == pad[-1, 0] == 0
    assert np.max(np.abs(np.diff(pad[:, 0]))) < 0.01


def test_pitch_shift_and_duration_have_independent_controls(fl):
    take = fl.sample(wav("lead.wav", tone(220, seconds=1)))
    shifted = fl.sample(take.edit(semitones=12, seconds=1.5))
    assert len(shifted.data) == round(1.5 * RATE)
    spectrum = np.abs(np.fft.rfft(shifted.data[:, 0]))
    assert np.argmax(spectrum) * RATE / len(shifted.data) == pytest.approx(440, abs=2)
    assert take.profile(pitch=True).pitch == pytest.approx(57, abs=0.2)


@pytest.mark.parametrize("args", [{"start": -1}, {"start": 1, "end": 0.5}, {"end": 3},
                                   {"seconds": 0}, {"seconds": 1e6}, {"release": -1}, {"gain_db": np.nan}])
def test_refuse_invalid_edits_before_creating_files(fl, args):
    clip = fl.sample(wav("tiny.wav", tone(220)))
    with pytest.raises(ValueError):
        clip.edit(**args)
    assert not list(Path.cwd().glob("edit-*"))


def test_reference_profile_finds_frequency_change_in_the_right_bar(fl):
    clip = fl.sample(wav("ref.wav", np.r_[tone(80, 2), tone(80, 2), tone(3500, 2)]))
    bars = clip.profile(tempo=120).bars
    assert len(bars) == 3 and bars[0].change is None
    assert bars[0].bands["bass"] > 0.99 and bars[2].bands["high_mid"] > 0.99
    assert bars[1].change < 0.01 and bars[2].change > 0.99


def test_context_preview_ranking_level_match_and_candidate_identity(fl):
    backing = wav("bass.wav", tone(80, 2))
    other = wav("bright.wav", tone(3000, rate=44100), 44100)
    low = wav("low.wav", tone(80))
    silence = wav("silent.wav", np.zeros(RATE))
    notes = [Note(60, 0, 0), Note(60, 2, 0)]
    choices = [low, silence, other]
    shortlist = fl.preview_samples(backing, choices, notes, tempo=120)
    assert [p.index for p in shortlist] == [2, 0]
    assert shortlist[0].overlap < shortlist[1].overlap
    bed, sr = fl.read_wav(backing)
    rms = []
    for p in shortlist:
        audio, rate = fl.read_wav(p.path)
        assert rate == sr and audio.shape == (len(bed), 2)
        assert np.max(np.abs(audio)) <= 1
        rms.append(np.sqrt(np.mean((audio - bed) ** 2)))
    assert rms[0] == pytest.approx(rms[1], rel=1e-5)
    chosen, = fl.preview_samples(backing, choices, notes, tempo=120, limit=1, reference=low)
    assert chosen.index == 0 and chosen.similarity == pytest.approx(1.0)
    # The reference plays the same transposed, clipped notes as the candidates,
    # even when the recording and backing have different sample rates.
    shifted = [Note(48, 0.137, 0.31), Note(72, 3.9, 0)]
    match, = fl.preview_samples(backing, choices, shifted, tempo=120, limit=1, reference=other)
    assert match.index == 2 and match.similarity == pytest.approx(1.0)
    with pytest.raises(ValueError, match="reference is silent"):
        fl.preview_samples(backing, choices, shifted, tempo=120, reference=silence)
    with pytest.raises(ValueError, match="tempo"):
        fl.preview_samples(backing, choices, notes)
    with pytest.raises(ValueError, match="audible note"):
        fl.preview_samples(backing, choices, [Note(60, 10, 1)], tempo=120)


def test_a_bank_keeps_origins_through_edits_and_detects_changed_or_missing_wavs(fl):
    path = wav("found.wav", tone(400))
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    metadata = dict(file=path.name, source="https://example.org/a", rights="unverified", sha256=sha)
    Path("source.json").write_text(json.dumps(metadata))
    edited = fl.sample(path).edit(reverse=True)
    bank = fl.collect_samples({"one": edited, "two": edited, "original": path, "missing": "lost.wav"})
    assert bank.files["one"] == bank.files["two"]
    assert set(bank.missing) == {"missing"}
    record = json.loads(bank.manifest.read_text())["files"]["one"]
    assert record["rights"] == "unverified" and record["source"] == metadata["source"]
    assert record["original_sha256"] == sha
    assert fl.open_bank(bank.manifest) == bank
    bank.files["original"].unlink()
    bank.files["one"].write_bytes(b"changed")
    updated = fl.open_bank(bank.manifest)
    assert not updated.files and len(updated.missing) == 4


def test_bank_does_not_follow_files_outside_folder(fl):
    bank = fl.collect_samples({"one": wav("local.wav", tone(200))})
    data = json.loads(bank.manifest.read_text())
    data["files"]["one"]["file"] = "../local.wav"
    bank.manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="filename"):
        fl.open_bank(bank.manifest)


def test_collect_saved_project_limits_lookups_and_reports_unavailable_references(fl, monkeypatch, tmp_path):
    path = wav("beat.wav", tone(200))
    refs = [path.name, "", "../outside.wav", "/private/no.wav", "D:\\Samples\\unavailable.wav"]
    project = SimpleNamespace(channels=[SimpleNamespace(index=i, sample_path=ref) for i, ref in enumerate(refs)])
    monkeypatch.setattr(sample_files.flp, "read", lambda _: project)
    bank = fl.collect_samples({"4": path}, project=tmp_path / "song.flp")
    assert set(bank.files) == {"0", "4"} and set(bank.missing) == {"2", "3"}
    assert not Path("outside.wav").exists()


def test_live_collection_exposes_only_logical_library_paths_and_unresolved_names(tmp_path):
    lib = sounds.Library(stock=tmp_path, packs=tmp_path, search=tmp_path / "index")
    refs = [tmp_path / "Packs/Drums/one.wav", "/private/unknown.wav"]
    project = SimpleNamespace(channels=[SimpleNamespace(index=i, sample_path=str(ref)) for i, ref in enumerate(refs)])
    assert sample_files.project_refs(project, lib) == {0: "Packs/Drums/one.wav", 1: "unknown.wav"}


def test_replacements_check_every_choice_first_and_a_refused_load_names_what_stays(fake_session, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    fl = sdk.connect(fake_session)
    loaded = []
    monkeypatch.setattr(fake_session, "channel_names", lambda: [Channel(index=0, name="a"), Channel(index=1, name="b")])

    def load(target, name, audio):
        channel = target.index
        if channel == 1:
            raise ToolError("fl_api_error", "refused", "Retry.")
        loaded.append(channel)
        return ChannelSound(channel=channel, name="loaded", kind="sample", sound=name)

    monkeypatch.setattr(fake_session, "load_audio", load)
    hit = wav("hit.wav", tone(550))
    with pytest.raises(ToolError, match="no file"):
        fl.replace_samples({"a": hit, 1: "missing.wav"})
    with pytest.raises(ValueError, match="twice"):
        fl.replace_samples({"a": hit, 0: hit})
    assert loaded == []
    with pytest.raises(ToolError, match=r"Stopped at channel 1. Already changed, and kept: channel 0\. refused") as stopped:
        fl.replace_samples({0: hit, 1: hit})
    assert loaded == [0] and not stopped.value.retryable
    with pytest.raises(ToolError) as refused:
        fl.replace_samples({1: hit})
    assert refused.value.message == "refused", "nothing was changed before it"
    assert fl.replace_samples({0: hit})[0].channel == 0


def test_shipped_song_resolves_factory_aliases_to_real_library_names():
    refs = sample_files.project_refs(flp.read(template.template_path()))
    assert refs and all(sounds.is_library_path(path) for path in refs.values())
    assert all("%" not in path and "\\" not in path for path in refs.values())
