"""Every tool result says what the engine did, the way a coding assistant lists its edits.

A UI shows ``actions`` as "what the assistant did" rows, so each sentence must
be a change FL confirmed or a measurement the engine took: built from what
the call returned, never from what was asked, never for a read or a failure.
For run they come from the fl calls the server served while the cell ran,
so a cell that fails partway still reports the changes FL already has.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from sdk_fakes import DEFAULT_CHANNELS, FakeSession, started_ahead
from session_fakes import RENDER_SPAN

from fl_mcp import errors, server
from fl_mcp.actions import GROUP_AT, MAX_ACTIONS, MAX_CHARS, ActionLog
from fl_mcp.kernel.host import KernelHost
from fl_mcp.kernel.launch import PosixLauncher, Workspace
from fl_mcp.schemas import (
    ChannelCheck,
    ChannelLevels,
    ChannelSound,
    CheckResult,
    MixerEffect,
    PlacedClip,
    PlaylistClip,
    PluginParam,
    RenderReceipt,
    RenderSpan,
    StemsReceipt,
    Target,
    WriteResult,
)
from fl_mcp.store import Store

NAMES = {0: "808 Kick", 1: "808 Clap", 2: "808 HiHat", 3: "808 Snare", 4: "FLEX Bass"}


def log() -> ActionLog:
    return ActionLog(lambda channel: NAMES[channel])


def levels(channel: int, volume: float = 0.8, pan: float = 0.0, pitch: int = 0) -> ChannelLevels:
    return ChannelLevels(channel=channel, volume=volume, pan=pan, pitch_semitones=pitch)


def check_result(master: float | None = -1.8, start_bar: int = 9, bars: int = 2) -> CheckResult:
    heard = [ChannelCheck(channel=i, name=NAMES[i], sounded=True, peak_dbfs=-6.0, mixer_track=i + 1) for i in range(5)]
    return CheckResult(
        start_bar=start_bar, bars=bars, seconds=4.0, master_peak_dbfs=master, channels=heard, summary="."
    )


def note_write(actions: ActionLog, channel: int, wrote: int, mode: str = "merge", total: int | None = None,
               pattern: int = 1, track: str | None = None) -> None:
    """A write the way the session reports it: FL's counts, for (channel, pattern)."""
    result = WriteResult(wrote=wrote, track=track or NAMES[channel], pattern=pattern, mode=mode, total=total)
    actions.called("write_notes", {"target": Target(pattern=pattern, channel=channel)}, result)


def volume(actions: ActionLog, channel: int, value: float) -> None:
    actions.called("set_channel_levels", {"channel": channel, "volume": value}, levels(channel, volume=value))


# -- one sentence per confirmed effect, in the contract's style -------------------


def test_each_kind_of_change_reads_as_one_plain_sentence():
    actions = log()
    actions.called("set_tempo", {"bpm": 122.0}, 122.0)
    note_write(actions, 0, 64, total=64)
    note_write(actions, 4, 212, "replace", total=212)
    note_write(actions, 1, 1, total=3, pattern=2)
    note_write(actions, 2, 0, "replace", total=0)
    actions.called(
        "set_plugin_param",
        {"channel": 4, "param": "filter cutoff", "value": 0.68},
        PluginParam(index=3, name="filter cutoff", value=0.68, display="68%", kind="continuous"),
    )
    actions.called(
        "set_plugin_param",
        {"channel": 4, "param": "wave", "value": "Saw"},
        PluginParam(index=4, name="wave", value=0.5, display="Saw", kind="enum", options=["Sine", "Saw"]),
    )
    volume(actions, 0, 0.6)
    actions.called(
        "set_channel_levels", {"channel": 1, "pan": -0.15, "pitch_semitones": 2}, levels(1, pan=-0.15, pitch=2)
    )
    actions.called("check", {}, check_result())
    actions.called("render_wav", {}, RenderReceipt(path=Path("r.wav"), span=_song_span(34.2)))
    actions.called("render_wav", {}, RenderReceipt(path=Path("r.wav"), span=RENDER_SPAN))
    actions.called("save_project", {}, None)
    actions.called("undo", {}, None)
    assert actions.sentences() == [
        "Set tempo to 122 BPM",
        "Wrote 64 notes to 808 Kick",
        "Replaced the notes on FLEX Bass (212 notes)",
        "Wrote 1 note to 808 Clap in pattern 2",
        "Cleared the notes on 808 HiHat",
        "Set FLEX Bass filter cutoff to 0.68",
        "Set FLEX Bass wave to Saw",
        "Set 808 Kick volume to 0.60",
        "Set 808 Clap pan to -0.15",
        "Set 808 Clap pitch to +2 semitones",
        "Checked bars 9-10: 5 of 5 tracks sound, master -1.8 dBFS",
        "Rendered 0:34",
        "Rendered 0:07 of pattern 1",
        "Saved the song",
        "Undid the last action in FL",
    ]


def test_a_render_says_which_bars_and_channels_it_heard():
    """A range, a solo and stems read differently from a full render, so the record of what
    the model listened to is exact."""
    range_span = RenderSpan(source="song", start_bar=9, beats=8.0, tempo_bpm=120.0, seconds=4.0)
    actions = log()
    actions.called("render_wav", {}, RenderReceipt(path=Path("b.wav"), span=range_span, solo=[4]))
    actions.called("render_wav", {}, RenderReceipt(path=Path("m.wav"), span=_song_span(34.0), mute=[0, 1]))
    stems = [RenderReceipt(path=Path(f"s{i}.wav"), span=range_span, solo=[i]) for i in range(3)]
    actions.called("render_stems", {}, StemsReceipt(stems=stems))
    # Channels with no notes in the bars are not played; the sentence says how many.
    actions.called("render_stems", {}, StemsReceipt(stems=stems[:2], skipped=[2, 3, 4]))
    actions.called("render_stems", {}, StemsReceipt(stems=stems[:1], skipped=[4]))
    first_bars = RenderSpan(source="song", beats=8.0, tempo_bpm=120.0, seconds=4.0)
    actions.called("render_wav", {"bars": 2}, RenderReceipt(path=Path("i.wav"), span=first_bars))
    assert actions.sentences() == [
        "Rendered 0:04 of bars 9-10, solo FLEX Bass",
        "Rendered 0:34, muting 808 Kick, 808 Clap",
        "Rendered 3 stems, each 0:04 of bars 9-10",
        "Rendered 2 stems, each 0:04 of bars 9-10; skipped 3 channels with no notes",
        "Rendered 1 stem, each 0:04 of bars 9-10; skipped 1 channel with no notes",
        "Rendered 0:04 of bars 1-2",
    ]


def test_a_render_that_recorded_silence_says_so():
    """A silent solo or stem is an answer the model must see before it measures the WAV."""
    span = RenderSpan(source="song", start_bar=9, beats=8.0, tempo_bpm=120.0, seconds=4.0)
    actions = log()
    actions.called("render_wav", {}, RenderReceipt(path=Path("b.wav"), span=span, solo=[4], silent=True))
    stems = [RenderReceipt(path=Path(f"s{i}.wav"), span=span, solo=[i], silent=i == 1) for i in range(3)]
    actions.called("render_stems", {}, StemsReceipt(stems=stems))
    assert actions.sentences() == [
        "Rendered 0:04 of bars 9-10, solo FLEX Bass; it recorded silence",
        "Rendered 3 stems, each 0:04 of bars 9-10; silent: 808 Clap",
    ]


def _song_span(seconds: float) -> RenderSpan:
    return RenderSpan(source="song", beats=seconds * 2, tempo_bpm=120.0, seconds=seconds)


def test_sentences_use_what_fl_returned_not_what_was_asked():
    """FL snaps values (tempo to 1/1000 BPM, a stepped control to its steps), and a replace
    reports the count FL has afterwards."""
    actions = log()
    actions.called("set_tempo", {"bpm": 122.00049}, 122.0)
    actions.called(
        "set_plugin_param",
        {"channel": 4, "param": "cutoff", "value": 0.6849},
        PluginParam(index=0, name="cutoff", value=0.7, display="0.7", kind="continuous"),
    )
    volume(actions, 0, 0.6)
    note_write(actions, 3, 16, "replace", total=12)  # FL kept 12: two pairs landed on the same step
    assert actions.sentences() == [
        "Set tempo to 122 BPM",
        "Set FLEX Bass cutoff to 0.70",
        "Set 808 Kick volume to 0.60",
        "Replaced the notes on 808 Snare (12 notes)",
    ]


def test_reads_add_no_action():
    actions = log()
    for method in ("read_notes", "plugin_params", "channel_names", "snapshot", "tempo"):
        actions.called(method, {}, [])
    assert actions.sentences() == []


def test_check_variants_say_what_the_meters_could_tell():
    shared = check_result(master=None, start_bar=3, bars=1)
    shared.channels[0].sounded = None
    shared.channels[1].sounded = False
    actions = log()
    actions.called("check", {}, shared)
    assert actions.sentences() == ["Checked bar 3: 3 of 5 tracks sound, 1 not measurable alone, master silent"]


def test_a_sentence_that_cannot_be_written_never_fails_the_call():
    """FL already has the change; a missing label must not turn success into an error."""

    def unreadable(channel: int) -> str:
        raise RuntimeError("names unavailable")

    actions = ActionLog(unreadable)
    volume(actions, 0, 0.6)
    actions.called("set_tempo", {"bpm": 100.0}, 100.0)
    assert actions.sentences() == ["Set tempo to 100 BPM"]


# -- grouping: changes of one kind in a row read as one sentence ---------------------


def test_a_run_of_one_kind_collapses_into_one_sentence():
    actions = log()
    actions.called("set_tempo", {"bpm": 122.0}, 122.0)
    for channel, value in [(0, 0.6), (1, 0.42), (2, 0.3), (3, 0.5), (4, 0.7)]:
        volume(actions, channel, value)
    for channel in range(5):
        note_write(actions, channel, 16, "replace", total=16)
    actions.called("render_wav", {}, RenderReceipt(path=Path("r.wav"), span=_song_span(34.0)))
    assert actions.sentences() == [
        "Set tempo to 122 BPM",
        "Set volume on 5 tracks: 808 Kick 0.60, 808 Clap 0.42, 808 HiHat 0.30, 808 Snare 0.50, FLEX Bass 0.70",
        "Replaced the notes on 5 tracks: 808 Kick (16), 808 Clap (16), 808 HiHat (16), 808 Snare (16), "
        "FLEX Bass (16)",
        "Rendered 0:34",
    ]


def test_clearing_a_pattern_names_each_track_fl_cleared_and_nothing_when_none_had_notes():
    actions = log()
    cleared = [WriteResult(wrote=0, track=NAMES[c], pattern=2, mode="replace", total=0) for c in (0, 3)]
    actions.called("clear_pattern", {"pattern": 2}, cleared)
    actions.called("clear_pattern", {"pattern": 3}, [])
    assert actions.sentences() == ["Cleared the notes in pattern 2: 808 Kick, 808 Snare"]


def test_only_changes_in_a_row_group_so_the_order_and_final_state_stay_true():
    """Review of #257: grouping across the whole call moved later changes ahead of a
    clear, a different-mode write or an undo, and told the wrong final state."""
    cleared = log()
    for channel in (0, 3, 2):
        note_write(cleared, channel, 16, "replace", total=16)
    note_write(cleared, 0, 0, "replace", total=0)
    note_write(cleared, 0, 8, "replace", total=8)
    assert cleared.sentences() == [
        "Replaced the notes on 3 tracks: 808 Kick (16), 808 Snare (16), 808 HiHat (16)",
        "Cleared the notes on 808 Kick",
        "Replaced the notes on 808 Kick (8 notes)",  # FL has 8, and the list ends saying so
    ]
    mixed = log()
    note_write(mixed, 0, 4)
    note_write(mixed, 0, 16, "replace", total=16)
    note_write(mixed, 0, 4, total=20)
    note_write(mixed, 0, 4, total=24)
    assert mixed.sentences() == [
        "Wrote 4 notes to 808 Kick",
        "Replaced the notes on 808 Kick (16 notes)",
        "Wrote 4 notes to 808 Kick",
        "Wrote 4 notes to 808 Kick",
    ]
    undone = log()
    for bpm in (100.0, 110.0):
        undone.called("set_tempo", {"bpm": bpm}, bpm)
    undone.called("undo", {}, None)
    undone.called("set_tempo", {"bpm": 120.0}, 120.0)
    assert undone.sentences() == [
        "Set tempo to 100 BPM",
        "Set tempo to 110 BPM",
        "Undid the last action in FL",
        "Set tempo to 120 BPM",
    ]


def test_an_interleaved_pass_keeps_every_change_in_order():
    actions = log()
    for channel in range(3):
        note_write(actions, channel, 16, "replace", total=16)
        volume(actions, channel, 0.5)
    assert actions.sentences() == [
        "Replaced the notes on 808 Kick (16 notes)", "Set 808 Kick volume to 0.50",
        "Replaced the notes on 808 Clap (16 notes)", "Set 808 Clap volume to 0.50",
        "Replaced the notes on 808 HiHat (16 notes)", "Set 808 HiHat volume to 0.50",
    ]


def test_two_of_a_kind_stay_separate():
    actions = log()
    for channel in (0, 1):
        volume(actions, channel, 0.5)
    assert actions.sentences() == ["Set 808 Kick volume to 0.50", "Set 808 Clap volume to 0.50"]
    assert GROUP_AT == 3


def test_a_run_keeps_each_targets_latest_value_and_adds_up_merges():
    actions = log()
    for value in (0.2, 0.4, 0.6):
        volume(actions, 0, value)
    for wrote in (16, 8, 4):
        note_write(actions, 0, wrote)
    for bpm in (100.0, 110.0, 120.0):
        actions.called("set_tempo", {"bpm": bpm}, bpm)
    assert actions.sentences() == ["Set 808 Kick volume to 0.60", "Wrote 28 notes to 808 Kick", "Set tempo to 120 BPM"]


def test_changes_are_told_apart_by_channel_and_pattern_not_by_name():
    """Review of #257: two channels named alike merged into one item and miscounted."""
    names = {0: "Sampler", 1: "Kick", 2: "Sampler"}
    actions = ActionLog(lambda channel: names[channel])
    for channel, value in [(0, 0.9), (1, 0.5), (2, 0.3)]:
        volume(actions, channel, value)
    for pattern in (1, 2, 3):
        note_write(actions, 1, 8, "replace", total=8, pattern=pattern, track="Kick")
    assert actions.sentences() == [
        "Set volume on 3 tracks: Sampler (channel 0) 0.90, Kick 0.50, Sampler (channel 2) 0.30",
        "Replaced the notes on 1 track: Kick (8), Kick in pattern 2 (8), Kick in pattern 3 (8)",
    ]


def test_parameter_sweeps_group_per_track():
    actions = log()
    for index, (name, value) in enumerate([("cutoff", 0.68), ("resonance", 0.3), ("attack", 0.1)]):
        actions.called(
            "set_plugin_param",
            {"channel": 4, "param": name, "value": value},
            PluginParam(index=index, name=name, value=value, display=str(value), kind="continuous"),
        )
    assert actions.sentences() == ["Set 3 parameters on FLEX Bass: cutoff 0.68, resonance 0.30, attack 0.10"]


def test_an_effects_parameters_read_as_the_effect_they_are_on():
    actions = log()
    limiter = MixerEffect(mixer_track=17, slot=0, plugin="Fruity Limiter")
    for index, (name, value) in enumerate([("Comp threshold", 0.1), ("Comp ratio", 1.0), ("Comp release time", 0.3)]):
        actions.called(
            "set_effect_param",
            {"effect": limiter, "param": name, "value": value},
            PluginParam(index=8 + index, name=name, value=value, display=str(value), kind="continuous"),
        )
    actions.called(
        "set_effect_param",
        {"effect": MixerEffect(mixer_track=0, slot=7, plugin="Fruity Balance"), "param": "Gain", "value": 0.5},
        PluginParam(index=0, name="Gain", value=0.5, display="0.5", kind="continuous"),
    )
    assert actions.sentences() == [
        "Set 3 parameters on the effect in slot 0 of mixer track 17: Comp threshold 0.10, Comp ratio 1.00, "
        "Comp release time 0.30",
        "Set Gain to 0.50 on the effect in slot 7 of the master",
    ]


def test_repeats_are_counted_and_the_list_is_bounded():
    """Review of #257: `while True: fl.undo()` grew the list without bound (time in fl
    calls is not charged to the cell)."""
    actions = log()
    for _ in range(5):
        actions.called("undo", {}, None)
    for _ in range(3):
        actions.called("save_project", {}, None)
    assert actions.sentences() == ["Undid 5 actions in FL", "Saved the song (3 times)"]

    flood = log()
    for i in range(1000):
        flood.called("set_tempo", {"bpm": 100.0 + i}, 100.0 + i)
        flood.called("undo", {}, None)
    listed = flood.sentences()
    assert len(listed) == MAX_ACTIONS + 1 == 201
    assert listed[:2] == ["Set tempo to 100 BPM", "Undid the last action in FL"]
    assert listed[-1] == "and 1800 more actions"


def test_groups_list_every_item_and_only_pathological_sentences_are_cut():
    """The UI shows one line and expands on click, so a sentence carries every item;
    only a runaway size (a name thousands of characters long) is cut."""
    actions = ActionLog(lambda channel: f"Track number {channel} with a long descriptive name")
    for channel in range(12):
        volume(actions, channel, 0.5)
    note_write(actions, 0, 4, track="A" * 5000)
    grouped, runaway = actions.sentences()
    assert grouped == "Set volume on 12 tracks: " + ", ".join(
        f"Track number {channel} with a long descriptive name 0.50" for channel in range(12)
    )
    assert len(runaway) == MAX_CHARS == 2000 and runaway.endswith("...")


# -- run: the server records every fl call it serves for the cell --------------------


@pytest.fixture
def session(tmp_path) -> FakeSession:
    return FakeSession(store=Store("actions", root=tmp_path / "store"), channels=DEFAULT_CHANNELS)


@pytest.fixture
def host(session, tmp_path):
    kernel = KernelHost(session, Workspace.create(tmp_path / "kernel"), PosixLauncher(), os.environ)
    yield kernel
    kernel.close()


def _ctx(**context: object) -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace(params=None, lifespan_context=dict(context)))


def run(host: KernelHost, code: str):
    return server.run(code, _ctx(kernel=host))


def test_a_cell_reports_its_writes_and_keeps_them_past_a_mid_cell_error(host, session):
    result = run(
        host,
        "fl.set_tempo(122)\n"
        "kick = theory.drums('x...x...x...x...' * 4)\n"
        "fl.pattern().track('Kick').write(kick, mode='replace')\n"
        "fl.channel('Bass').set_levels(volume=0.6)\n"
        "fl.channel('Bass').set_param('Cutoff', 0.68)\n"
        "fl.pattern().track('Lead').notes()\n"  # a read: no action
        "fl.pattern().track('Nope')\n"  # raises: the cell stops here
        "fl.set_tempo(90)\n",
    )
    assert result.outcome == "error" and "No channel matching 'Nope'" in result.traceback
    assert result.actions == [
        "Set tempo to 122 BPM",
        "Replaced the notes on Kick (16 notes)",
        "Set Bass volume to 0.60",
        "Set Bass Cutoff to 0.68",
    ]


def test_a_refused_call_is_not_an_action(host, session):
    session.fail_next_write = errors.ToolError(
        "note_plane_unavailable", "FL Studio refused the note edit, so nothing was written.", "Retry it."
    )
    result = run(
        host,
        "try:\n"
        "    fl.pattern().track('Kick').write([Note(key=36, start=0, length=1)])\n"
        "except Exception as exc:\n"
        "    print('refused')\n"
        "fl.pattern().track('Kick').write([Note(key=36, start=0, length=1)])\n",
    )
    assert result.outcome == "ok" and result.stdout == "refused\n"
    assert result.actions == ["Wrote 1 note to Kick"]


def test_a_cell_with_only_reads_or_no_fl_calls_has_no_actions(host):
    assert run(host, "fl.tempo, fl.channels, fl.channel('Bass').params()").actions == []
    assert run(host, "1 + 1").actions == []


def test_actions_belong_to_the_cell_that_made_them(host):
    assert run(host, "fl.set_tempo(100)").actions == ["Set tempo to 100 BPM"]
    assert run(host, "fl.set_tempo(101)").actions == ["Set tempo to 101 BPM"]


def test_a_lost_kernel_still_reports_what_fl_already_has(host):
    result = run(host, "fl.pattern().track('Kick').write([Note(key=36, start=0, length=1)])\nimport os\nos._exit(3)")
    assert result.outcome == "kernel_lost"
    assert result.actions == ["Wrote 1 note to Kick"]


def test_an_interrupted_cell_still_reports_what_fl_already_has(session, tmp_path):
    kernel = started_ahead(
        KernelHost(
            session, Workspace.create(tmp_path / "slow"), PosixLauncher(), os.environ, run_budget=1.0, interrupt_grace=2.0
        )
    )
    try:
        result = run(kernel, "fl.set_tempo(100)\nfl.pattern().track('Kick').write([Note(36, 0, 1)])\nwhile True:\n    pass")
    finally:
        kernel.close()
    assert result.outcome == "interrupted"
    assert result.actions == ["Set tempo to 100 BPM", "Wrote 1 note to Kick"]


def test_meters_and_render_from_code_are_listed(host):
    result = run(host, "fl.meters(bars=1, start_bar=2)\nfl.render('mix.wav')")
    assert result.actions == ["Checked bar 2: 1 of 1 tracks sound, master -6.0 dBFS", "Rendered 0:07 of pattern 1"]


def test_added_channel_is_visible_even_before_the_first_note() -> None:
    actions = log()
    added = ChannelSound(channel=7, name="Air", sound="air.wav", kind="sample")
    actions.called("add_channel", {"sound": "requested.wav"}, added)
    assert actions.sentences() == ["Added channel 7 (Air)"]


def test_pattern_placement_separates_verified_bars_from_ambiguous_ones():
    actions = log()
    actions.called("place", {"bars": [99]}, [])
    assert not actions.sentences()
    clips = [
        PlacedClip(pattern=2, name="Chorus", bar=bar, beats=4, track=track)
        for bar, track in [(1, None), (5, 2), (9, None)]
    ]
    actions.called("place", {"bars": [99]}, clips)
    assert actions.sentences() == [
        "Placed Chorus in the song at bar 5",
        "FL did not confirm the placement of Chorus at bars 1, 9",
    ]


@pytest.mark.parametrize("method", ["place_audio", "place_sound"])
def test_audio_placement_reports_returned_clips_only(method: str) -> None:
    actions = log()
    actions.called(method, {"bars": [3]}, [])
    assert not actions.sentences()
    clips = [PlaylistClip(track=None, start=0, length=1.5, channel=7),
             PlaylistClip(track=None, start=4, length=1.5, channel=7)]
    actions.called(method, {"bars": [99]}, clips)
    assert actions.sentences() == [
        "Placed audio from channel 7 at beat 0 for 1.5 beats",
        "Placed audio from channel 7 at beat 4 for 1.5 beats",
    ]
