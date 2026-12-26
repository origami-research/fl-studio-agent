"""v2 sdk: immediate execution, confirmed results, plain-Python errors.

Ported from v1's test_kernel.py, rewritten to immediate semantics: what was
"queue then flush" is now "applies on the call". v1 coverage that immediate
mode drops by design (noted per docs/21 reporting duty):

- queued-not-applied-until-flush / cell() flush-on-exit / no-flush-on-raise:
  there is no queue; the write IS the application.
- flush-stops-on-first-rejection: each call is atomic; a rejection raises at
  the failing line and later calls simply never run.
- stale-handle generation machinery: no cached manifest/handles exist; every
  read re-resolves against the session and returns confirmed state.
- undo_last returning the undone ActionEntry + shadow stale-marking: v2
  ``undo()`` sends FL's own undo; the store keeps its provenance-labeled
  claim (a shadow claim is exactly that - docs/21 provenance rule).
- bootstrap/manifest persistence: no manifest; channels come from snapshot().
"""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np
import pytest
from sdk_fakes import MIXER_TRACK_COUNT, FakeSession, StudioFake
from session_fakes import RENDER_SPAN

from fl_mcp import errors, sdk, theory
from fl_mcp.schemas import (
    Channel,
    ChannelLevels,
    MixerEffect,
    MixerSend,
    MixerTrack,
    Note,
    Target,
    WriteResult,
)
from fl_mcp.sdk import ChannelNotFound, connect
from fl_mcp.store import Store


@pytest.fixture
def fl(fake_session):
    return connect(fake_session)


def make_notes(*keys):
    return [Note(key=k, start=i, length=1) for i, k in enumerate(keys)]


# -- connect ------------------------------------------------------------------


def test_connect_uses_the_injected_session(fake_session):
    fl = connect(fake_session)
    assert [c.name for c in fl.channels] == ["Kick", "Bass", "Lead"]


# -- track resolution ----------------------------------------------------------


def test_track_resolves_by_index(fl):
    assert fl.pattern().track(2).channel == 2


def test_track_resolves_by_exact_name(fl):
    assert fl.pattern().track("Bass").channel == 1


def test_track_resolves_by_unambiguous_substring(fl):
    assert fl.pattern().track("bas").channel == 1


def test_track_exact_name_beats_substring(tmp_path, control):
    from fl_mcp.schemas import Channel
    from fl_mcp.store import Store

    session = FakeSession(
        store=Store("test", root=tmp_path),
        channels=[Channel(index=0, name="Bass"), Channel(index=1, name="Bass 2")],
        control=control,
    )
    assert connect(session).channel("Bass").index == 0


def test_track_unknown_name_lists_the_real_channels(fl):
    with pytest.raises(ChannelNotFound) as exc_info:
        fl.pattern().track("Nope")
    message = str(exc_info.value)
    assert "Kick" in message and "Bass" in message and "Lead" in message


def test_track_ambiguous_substring_raises(fl):
    with pytest.raises(ChannelNotFound) as exc_info:
        fl.pattern().track("a")  # matches Bass and Lead
    assert "ambiguous" in str(exc_info.value)


def test_channel_error_shows_relevant_indices_even_at_the_end_of_a_large_rack():
    channels = [Channel(index=i, name=f"Instrument {i}") for i in range(200)]
    channels += [Channel(index=i, name="Bass") for i in (200, 201)]
    with pytest.raises(ChannelNotFound, match="200: Bass, 201: Bass") as duplicate:
        sdk.FL._resolve_channel("Bass", channels)
    assert "Instrument" not in str(duplicate.value)
    with pytest.raises(ChannelNotFound, match=r"fl\.channels") as missing:
        sdk.FL._resolve_channel("Flute", channels)
    assert str(missing.value).count("Instrument") == 8


def test_track_out_of_range_index_raises(fl):
    with pytest.raises(ChannelNotFound):
        fl.pattern().track(9)


def test_channel_not_found_is_a_value_error(fl):
    with pytest.raises(ValueError):
        fl.pattern().track("Nope")


# -- writes: immediate, confirmed, atomic --------------------------------------


def test_write_applies_immediately_no_flush_exists(fl, fake_session):
    receipt = fl.pattern().track("Bass").write(make_notes("C4"))

    # v1 queued until flush(); v2 has no flush - the state is already there.
    assert fake_session.read_notes(Target(pattern=1, channel=1))[0].key == 60
    assert receipt.total == 1
    assert not hasattr(fl, "flush")
    assert not hasattr(fl, "cell")


def test_write_result_says_what_was_written_where_and_the_total(fl):
    fl.pattern().track("Bass").write(make_notes("C4"), mode="replace")
    result = fl.pattern().track("Bass").write(make_notes("E4", "G4"), mode="merge")

    # The whole target's state, not the request echo; named like the model named it.
    assert result == WriteResult(wrote=2, track="Bass", pattern=1, mode="merge", total=3)


def test_write_mode_defaults_to_merge(fl):
    fl.pattern().track("Bass").write(make_notes("C4"))
    receipt = fl.pattern().track("Bass").write(make_notes("E4"))
    assert receipt.total == 2


def test_write_normalizes_raw_note_inputs_at_the_sdk_boundary(fl):
    receipt = fl.pattern().track("Bass").write([{"key": "C4", "start": 0, "length": 1}], mode="replace")

    assert receipt.total == 1
    assert fl.pattern().track("Bass").notes()[0] == Note(key=60, start=0, length=1)


def test_invalid_note_range_raises_typed_sdk_error_before_write(fl, fake_session):
    with pytest.raises(errors.ToolError) as exc_info:
        fl.pattern().track("Bass").write([{"key": 128, "start": 0, "length": 1}])

    assert exc_info.value.category == "invalid_argument"
    assert "Track.write" in exc_info.value.message
    assert "key" in exc_info.value.message
    assert "Fix the argument" in exc_info.value.fix
    assert fake_session.store.last_action() is None


def test_invalid_write_mode_raises_typed_sdk_error_before_write(fl, fake_session):
    with pytest.raises(errors.ToolError) as exc_info:
        fl.pattern().track("Bass").write(make_notes("C4"), mode="append")

    assert exc_info.value.category == "invalid_argument"
    assert "Track.write" in exc_info.value.message
    assert "merge" in exc_info.value.message
    assert fake_session.store.last_action() is None


def test_rejected_write_raises_and_applies_nothing(fl, fake_session):
    fake_session.fail_next_write = errors.note_plane_unavailable(1, 2.0)

    with pytest.raises(errors.ToolError) as exc_info:
        fl.pattern().track("Bass").write(make_notes("C4"))

    assert exc_info.value.category == "note_plane_unavailable"
    assert fl.pattern().track("Bass").notes() == []
    assert fake_session.store.last_action() is None  # nothing recorded either


def test_rejection_halts_a_script_before_later_writes(fl, fake_session):
    """v1's flush-stops-on-first-rejection, in immediate form: the raise stops
    the caller's own code, so the Lead write below never happens."""
    fake_session.fail_next_write = errors.note_plane_unavailable(1, 2.0)

    with pytest.raises(errors.ToolError):
        fl.pattern().track("Bass").write(make_notes("C4"))
        fl.pattern().track("Lead").write(make_notes("E4"))  # unreached, exactly like plain Python

    assert fl.pattern().track("Lead").notes() == []


def test_clear_applies_immediately(fl):
    fl.pattern().track("Bass").write(make_notes("C4"))
    receipt = fl.pattern().track("Bass").write([], mode="replace")
    assert receipt.total == 0
    assert fl.pattern().track("Bass").notes() == []


def test_pattern_clear_clears_every_track_that_has_notes_there(tmp_path):
    fl = connect(StudioFake(store=Store("clear", root=tmp_path / "store"), library=tmp_path / "library"))
    fl.new_pattern("Drop")
    fl.pattern(2).track("Kick").write(make_notes("C4"))
    fl.pattern(2).track("Bass").write(make_notes("C2"))
    fl.pattern().track("Lead").write(make_notes("E4"))

    results = fl.pattern("Drop").clear()

    assert [(r.track, r.pattern, r.total) for r in results] == [("Kick", 2, 0), ("Bass", 2, 0)]
    assert fl.pattern(2).track("Kick").notes() == [] and fl.pattern().track("Lead").notes() != []


def test_every_pattern_fl_hands_out_is_one_pattern_with_its_data_and_its_methods(tmp_path):
    """Arena runs, 2026-12-04: one model read .name off fl.pattern(n) and another called
    .place on an item of fl.patterns; those were two types, each lacking what the model
    asked of it. fl.pattern, fl.patterns, fl.new_pattern, Pattern.rename and the pattern
    of an automation take are all one Pattern."""
    fl = connect(StudioFake(store=Store("one-pattern", root=tmp_path / "store"), library=tmp_path / "library"))
    made = fl.new_pattern("Drop")
    found = fl.pattern("Drop")
    renamed = found.rename("Drop A")
    take = fl.new_pattern("Sweep").automate([{"position": 0, "value": 0.2}, {"position": 4, "value": 0.8}], bar=9)

    handed_out = [made, *fl.patterns, found, renamed, take.pattern]
    assert all(isinstance(p, sdk.Pattern) for p in handed_out)
    assert (found.number, found.name, found.beats) == (2, "Drop", 0.0)
    assert repr(renamed) == "Pattern(2 'Drop A', 0 beats)"
    assert [c.bar for c in fl.patterns[1].place([5])] == [5]
    fl.patterns[1].track("Kick").write(make_notes("C4"))
    assert fl.pattern("Drop A").track("Kick").notes() != []


def test_pattern_validates_its_argument(fl):
    with pytest.raises(errors.ToolError):
        fl.pattern(0)


# -- channel levels -----------------------------------------------------------


def test_track_set_channel_levels_validates_at_the_sdk_boundary(fl, fake_session):
    with pytest.raises(errors.ToolError) as exc_info:
        fl.channel("Bass").set_levels(volume=1.1)

    assert exc_info.value.category == "invalid_argument"
    assert "Channel.set_levels" in exc_info.value.message
    assert "volume" in exc_info.value.message
    assert fake_session.level_calls == []

    with pytest.raises(errors.ToolError) as exc_info:
        fl.channel("Bass").set_levels(pan=-1.1)

    assert exc_info.value.category == "invalid_argument"
    assert "pan" in exc_info.value.message
    assert fake_session.level_calls == []

    with pytest.raises(errors.ToolError) as exc_info:
        fl.channel("Bass").set_levels(pitch=49)

    assert exc_info.value.category == "invalid_argument"
    assert "pitch" in exc_info.value.message
    assert fake_session.level_calls == []


def test_track_set_channel_levels_returns_the_confirmed_receipt(fl, fake_session):
    confirmed = fl.channel("Bass").set_levels(volume=0.6, pan=-0.3, pitch=12)

    assert confirmed == ChannelLevels(channel=1, volume=0.6, pan=-0.3, pitch_semitones=12)
    assert fake_session.level_calls == [(1, 0.6, -0.3, 12)]


def test_track_pattern_is_validated_at_the_sdk_boundary(fl):
    with pytest.raises(errors.ToolError) as exc_info:
        fl.pattern(0).track("Bass")

    assert exc_info.value.category == "invalid_argument"
    assert "fl.pattern" in exc_info.value.message
    assert "pattern" in exc_info.value.message


def test_track_pattern_targets_are_independent(fl):
    fl.pattern().track("Bass").write(make_notes("C4"))
    sdk.Track(fl, 1, pattern=2).write(make_notes("G4"))

    assert [n.key for n in fl.pattern().track("Bass").notes()] == [60]
    assert [n.key for n in sdk.Track(fl, 1, pattern=2).notes()] == [67]


def test_writes_record_history_write_through(fl, fake_session):
    fl.pattern().track("Bass").write(make_notes("C4"), mode="replace")
    fl.pattern().track("Bass").write([], mode="replace")

    ops = [e.op for e in fake_session.store.history()]
    assert ops == ["add_notes", "clear_notes"]
    assert fake_session.store.last_action().backend == "project-write"


# -- reads return confirmed state ---------------------------------------------


def test_notes_returns_confirmed_state_from_the_store(fl):
    fl.pattern().track("Bass").write(make_notes("C4", "E4"))
    assert {n.key for n in fl.pattern().track("Bass").notes()} == {60, 64}


def test_notes_on_untouched_target_is_empty(fl):
    assert fl.pattern().track("Lead").notes() == []


def test_channels_lists_what_fl_has(fl):
    assert [c.name for c in fl.channels] == ["Kick", "Bass", "Lead"]


def test_check_reports_what_the_session_heard(fl):
    result = fl.meters(bars=1, start_bar=2)
    assert (result.start_bar, result.bars) == (2, 1)
    assert result.summary == "1 of 1 channels sounded in bars 2-2."


# -- tempo ---------------------------------------------------------------------


def test_set_tempo_returns_the_readback_not_the_echo(fl):
    result = fl.set_tempo(123.4567)
    assert result == 123.457  # FL's BPM-x-1000 quantization, not the request
    assert result != 123.4567


def test_tempo_property_reads_confirmed_state(fl):
    fl.set_tempo(128)
    assert fl.tempo == 128.0


def test_tempo_unconfirmed_raises_instead_of_guessing(tmp_path):
    """FL's live tempo or an error: never the saved song's (a trial FL never saves)."""
    from session_fakes import FIVE_CHANNEL_PROJECT, make_session

    session, _ = make_session(project=FIVE_CHANNEL_PROJECT)  # nothing answers
    with pytest.raises(errors.ToolError) as exc_info:
        _ = connect(session).tempo
    assert exc_info.value.category == "control_plane_unavailable"


def test_render_returns_the_confirmed_wav_path(fl, tmp_path):
    output = tmp_path / "mix.wav"

    assert fl.render(output) == output
    assert output.is_file()


def test_a_render_is_its_wav_path_and_says_what_played(fl, fake_session, tmp_path):
    """Model code reads the WAV and marks bars itself: the render is a Path (read_wav, open,
    soundfile take it) carrying the span FL played and the channels it heard."""
    render = fl.render(tmp_path / "bass.wav", bars=2, start_bar=3, solo="Bass", mute=["Kick", 2])

    assert isinstance(render, Path) and render.name == "bass.wav"
    assert render.span.start_bar == 3 and render.span.tempo_bpm == RENDER_SPAN.tempo_bpm
    assert (render.solo, render.mute) == ((1,), (0, 2))
    assert fake_session.renders[-1] == {
        "output": tmp_path / "bass.wav", "start_bar": 3, "bars": 2, "solo": (1,), "mute": (0, 2),
    }
    assert repr(render).startswith(f"Render({str(tmp_path / 'bass.wav')!r}, span=RenderSpan(")


def test_stems_are_one_render_per_channel_and_pick_their_own_channels(fl, tmp_path):
    stems = fl.render(tmp_path / "take.wav", stems="channels", bars=1)

    assert [(s.name, s.solo) for s in stems] == [("take-0.wav", (0,)), ("take-1.wav", (1,)), ("take-2.wav", (2,))]
    assert stems.skipped == () and repr(stems).endswith("skipped=())")
    with pytest.raises(errors.ToolError, match="leave out solo and mute"):
        fl.render(tmp_path / "take.wav", stems="channels", solo=["Bass"])


def test_a_list_of_stems_records_exactly_those_channels(fl, fake_session, tmp_path):
    """The override for the notes rule: named channels are recorded, notes or not."""
    stems = fl.render(tmp_path / "take.wav", stems=["Bass", 2], bars=1)

    assert [(s.name, s.solo) for s in stems] == [("take-1.wav", (1,)), ("take-2.wav", (2,))]
    with pytest.raises(ChannelNotFound, match="No channel matching 'Nope'"):
        fl.render(tmp_path / "take.wav", stems=["Nope"])
    with pytest.raises(errors.ToolError) as excinfo:
        fl.render(tmp_path / "take.wav", stems=[])
    assert excinfo.value.category == "invalid_argument"


def test_the_scene_mixer_and_tempo_are_plain_objects_in_run(fl, fake_session):
    """What get_scene reads, the mixer and the tempo are reachable as Python objects."""
    fake_session.mixer_tracks = lambda: [MixerTrack(index=0, name="Master"), MixerTrack(index=1, name="Drums", solo=True)]
    assert [(t.name, t.solo) for t in fl.mixer] == [("Master", False), ("Drums", True)]
    with pytest.raises(errors.ToolError, match="cannot be read in this session"):  # no song, as get_scene
        fl.scene()
    with pytest.raises(errors.ToolError, match='detail must be "summary" or "notes"'):
        fl.scene(detail="all")


def test_the_channels_and_the_mixer_print_a_line_each_and_keep_their_data(fl, fake_session):
    """Models print fl.scene(), fl.channels, fl.patterns and fl.mixer together (arena,
    2026-11): fl.mixer alone was about 12,600 characters on the starting project, with FL's
    float noise and a whole MixerSend per route. The printouts are a line per object with
    levels rounded; the objects still hold FL's exact values and every field."""
    fake_session.live_channels = lambda: [
        Channel(index=0, name="Kick", volume=0.7799999999999999, mixer_track=4, about="the kick"),
        Channel(index=1, name="Pad", pan=-0.41953125037252903, muted=True),
    ]
    fake_session.mixer_tracks = lambda: [
        MixerTrack(index=0, name="Master", volume=0.7999999998137355,
                   effects=[MixerEffect(mixer_track=0, slot=7, plugin="Maximus")]),
        MixerTrack(index=14, name="Lead", solo=True, sends=[
            MixerSend(source=14, target=113, on=True, level=0.8), MixerSend(source=14, target=120, on=True, level=0.8),
            MixerSend(source=14, target=114, on=True, level=0.25), MixerSend(source=14, target=2, on=False),
        ]),
    ]

    channels, mixer = fl.channels, fl.mixer

    assert repr(channels) == (
        "Channels (index 'name' -> mixer track, volume):\n"
        "  0 'Kick' -> 4, vol 0.78\n"
        "  1 'Pad', vol 0.78, pan -0.42, muted"
    )
    assert channels[0].about == "the kick" and channels[0].volume == 0.7799999999999999
    assert repr(channels[0]) == "Channel(0 'Kick' -> 4, vol 0.78)"
    assert mixer.empty == MIXER_TRACK_COUNT - 2
    assert repr(mixer) == (
        "mixer tracks in use (index 'name', volume; effects slot:plugin; sends track:level):\n"
        "  0 'Master', vol 0.8; effects 7:Maximus\n"
        "  14 'Lead', vol 0.8, solo; sends 113:0.8, 120:0.8, 114:0.25\n"
        f"  (+ {MIXER_TRACK_COUNT - 2} empty mixer tracks)"
    )
    assert mixer[0].volume == 0.7999999998137355 and isinstance(mixer[0].effects[0], sdk.Effect)
    assert [s.target for s in mixer[14].sends] == [113, 120, 114, 2], "a send that is off stays in the data"


@pytest.mark.parametrize("kwargs", [{"bars": True}, {"bars": 2.5}, {"start_bar": "3"}, {"start_bar": 0}, {"stems": "tracks"}])
def test_render_arguments_are_checked_in_the_kernel_before_any_play(fl, fake_session, tmp_path, kwargs):
    """The wire's codec would coerce True or "3" to an int, so the SDK checks them strictly first."""
    with pytest.raises(errors.ToolError) as excinfo:
        fl.render(tmp_path / "x.wav", **kwargs)
    assert excinfo.value.category == "invalid_argument"
    assert fake_session.renders == []


def test_a_solo_channel_that_does_not_exist_lists_the_real_ones(fl, tmp_path):
    with pytest.raises(sdk.ChannelNotFound, match="Kick"):
        fl.render(tmp_path / "x.wav", solo=["Tuba"])


def test_save_sends_the_project_save_operation(fl, control):
    assert fl.save() is None
    assert control.ops == ["ctl.save"]


def test_read_wav_loads_synthetic_pcm(fl, tmp_path):
    path = tmp_path / "samples.wav"
    frames = np.array([[-32768, 0], [0, 32767]], dtype="<i2")
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(44100)
        wav.writeframes(frames.tobytes())

    samples, sample_rate = fl.read_wav(path)

    assert sample_rate == 44100
    np.testing.assert_allclose(samples, [[-1.0, 0.0], [0.0, 32767 / 32768]])


def test_read_wav_of_a_missing_file_says_so_at_once(fl, fake_session, tmp_path, monkeypatch):
    """The audit of 0.1.14: fl.read_wav("q.wav") took 14.8 s to fail on a fresh box, searching
    the whole library for names like it. A name that is neither a file here nor a library
    path is refused in the kernel, without asking the engine; a library path still is."""
    monkeypatch.chdir(tmp_path)
    asked: list[str] = []
    fake_session.sound_file = lambda sound: asked.append(sound) or pytest.fail("the engine was asked")

    with pytest.raises(errors.ToolError, match=r"there is no file 'q\.wav'") as raised:
        fl.read_wav("q.wav")
    assert raised.value.category == "invalid_argument"
    assert "Render fl.render returned" in raised.value.message
    assert asked == []

    fake_session.sound_file = lambda sound: asked.append(sound) or (_ for _ in ()).throw(
        errors.invalid_argument("fl.read_wav", "FL has no sample there")
    )
    with pytest.raises(errors.ToolError, match="FL has no sample there"):
        fl.read_wav("Packs/Drums/Kicks/Nope.wav")
    assert asked == ["Packs/Drums/Kicks/Nope.wav"]


# -- plugin params -------------------------------------------------------------


def test_params_limit_and_set_param_validate_at_the_sdk_boundary(fl):
    assert [param.name for param in fl.channel("Bass").params(limit=1)] == ["Cutoff"]

    with pytest.raises(errors.ToolError) as exc_info:
        fl.channel("Bass").params(limit=-1)
    assert exc_info.value.category == "invalid_argument"
    assert "Channel.params" in exc_info.value.message
    assert "limit" in exc_info.value.message

    with pytest.raises(errors.ToolError) as exc_info:
        fl.channel("Bass").set_param(0, 2.0)
    assert exc_info.value.category == "invalid_argument"
    assert "Channel.set_param" in exc_info.value.message
    assert "value" in exc_info.value.message


@pytest.mark.parametrize(("track", "slot"), [(-1, 0), (17, 10), (17, -1), (17, True), ("17", 0)])
def test_an_effect_outside_the_mixers_slots_is_refused_at_the_sdk_boundary(fl, track, slot):
    with pytest.raises(errors.ToolError) as exc_info:
        fl.mixer[track].effect(slot)
    assert exc_info.value.category == "invalid_argument"
    assert ("fl.mixer" if track in (-1, "17") else "MixerTrack.effect") in exc_info.value.message


def test_an_effects_params_and_set_param_work_like_a_tracks(fl):
    limiter = fl.mixer[17].effect(0)

    assert (limiter.mixer_track, limiter.slot, limiter.plugin) == (17, 0, "Fruity Limiter")
    assert [param.name for param in limiter.params("res")] == ["Resonance"]
    assert limiter.set_param("Cutoff", 0.2).value == 0.2
    with pytest.raises(errors.ToolError, match=r"Effect\.set_param"):
        limiter.set_param(0, 2.0)


def test_an_empty_effect_slot_is_refused_where_it_is_asked_for(fl):
    with pytest.raises(errors.ToolError, match="mixer track 17 has no effect in slot 1") as raised:
        fl.mixer[17].effect(1)
    assert raised.value.category == "invalid_argument"


def test_every_effect_the_sdk_hands_out_is_live(tmp_path, monkeypatch):
    """An effect is one kind of object wherever the model meets it: fl.mixer's effects and
    fl.channel(...).load().effect have params() like MixerTrack.effect's. Four of 28 showcase runs
    (2026-11-15) called .params() on a loaded effect and met a plain record instead."""
    monkeypatch.chdir(tmp_path)
    fl = connect(StudioFake(store=Store("effects", root=tmp_path / "store"), library=tmp_path / "library"))

    loaded = fl.channel("Pad").load("Plugin presets/Effects/Fruity Free Filter/LowPass 16000.fst")
    assert isinstance(loaded.effect, sdk.Effect)
    assert [p.name for p in loaded.effect.params("cut")] == ["Cutoff"]
    assert loaded.effect.set_param("Cutoff", 0.3).value == 0.3

    bass_eq = next(t for t in fl.mixer if t.index == 25).effects[0]
    assert isinstance(bass_eq, sdk.Effect) and bass_eq.plugin == "Fruity Parametric EQ 2"
    assert bass_eq.params(limit=1)
    assert fl.mixer[25].effect(0) == bass_eq


def test_set_param_accepts_index_or_name_and_returns_readback(fl):
    assert fl.channel("Bass").set_param(0, 0.75) == sdk.PluginParam(
        index=0, name="Cutoff", value=0.75, display="0.75", kind="continuous"
    )
    assert fl.channel("Bass").set_param("Cutoff", 0.25) == sdk.PluginParam(
        index=0, name="Cutoff", value=0.25, display="0.25", kind="continuous"
    )


# -- transport -----------------------------------------------------------------


def test_undo_takes_back_the_last_call(fl, fake_session):
    fl.undo()
    assert fake_session.undone == [None]


def test_a_draft_takes_back_its_changes_on_exit(fl, fake_session):
    with fl.draft():
        pass
    assert fake_session.undone == [7]


def test_a_draft_keeps_its_changes_when_told_to(fl, fake_session):
    with fl.draft() as d:
        d.keep()
    assert fake_session.undone == []


def test_a_draft_takes_its_changes_back_when_the_block_raises(fl, fake_session):
    with pytest.raises(RuntimeError), fl.draft():
        raise RuntimeError("stop")
    assert fake_session.undone == [7]


# -- theory integration (fl_mcp/theory.py, imported untouched) -----------------


def test_drums_pattern_writes_through_track(fl):
    # theory.drums returns v2 schemas.Note since the cutover, so its output
    # composes with Track.write directly - no conversion step exists anymore.
    receipt = fl.pattern().track("Kick").write(theory.drums("x---x---x---x---"), mode="replace")
    assert receipt.total == 4


def test_chord_composes_with_write(fl):
    notes = [Note(key=k, start=0, length=4) for k in theory.chord("C4", "maj7")]
    receipt = fl.pattern().track("Bass").write(notes, mode="replace")
    assert receipt.total == 4
    assert {n.key for n in fl.pattern().track("Bass").notes()} == {60, 64, 67, 71}


def test_transpose_round_trips_through_confirmed_reads(fl):
    fl.pattern().track("Lead").write(make_notes("C4", "E4"), mode="replace")
    shifted = theory.transpose(fl.pattern().track("Lead").notes(), 12)
    receipt = fl.pattern().track("Lead").write(shifted, mode="replace")
    assert receipt.total == 2
    assert {n.key for n in fl.pattern().track("Lead").notes()} == {72, 76}


def test_a_mixer_track_handle_asks_fl_nothing_until_a_field_is_read(fake_session):
    reads = []
    fake_session.mixer_tracks = lambda: reads.append(1) or []
    handle = connect(fake_session).mixer[5]
    assert handle.index == 5 and reads == []
    assert handle.name == "Insert 5" and reads == [1]
