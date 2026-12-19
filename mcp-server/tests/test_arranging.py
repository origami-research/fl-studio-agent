"""A loop can be planned without touching FL, then appended as editable patterns."""

import pytest
from sdk_fakes import StudioFake

from fl_mcp import sdk
from fl_mcp.kernel.cell import new_namespace, run_cell
from fl_mcp.schemas import Note, PlaylistClip
from fl_mcp.store import Store


@pytest.fixture
def fl(tmp_path):
    fake = StudioFake(store=Store("arrange", root=tmp_path / "store"), library=tmp_path / "library")
    fl = sdk.connect(fake)
    fl.pattern(1).track("Kick").write([Note(36, 0, 0.25), Note(37, 3.125, 0.125, 0.6, 0.25, 4)])
    pad = fl.new_pattern("Chords")
    pad.track("Pad").write([Note(60, 0, 6), Note(64, 0, 6), Note(67, 4, 0.5), Note(69, 12, 1)])
    return fl


def section(**edits):
    return {"name": "A", "bars": 2, **edits}


def test_layered_parts_keep_microtiming_color_and_independent_periods(fl):
    before = fl.scene("notes")
    plan = fl.arrange([fl.pattern(1), "Chords"], [section(source_bar=2), section(bars=1, source_bar=4)])
    first, second = plan.sections
    assert (first.start_bar, second.start_bar) == (1, 3)
    assert first.starts == [5, 2]
    assert first.tracks[14] == [Note(60, 0, 2), Note(64, 0, 2), Note(67, 0, 0.5)]
    assert first.tracks[0][-1] == Note(37, 7.125, 0.125, 0.6, 0.25, 4)
    assert second.tracks[14] == [Note(69, 0, 1)]
    assert "1-2 A" in str(plan) and "source bar 2" in str(plan)
    assert fl.scene("notes") == before and len(fl.patterns) == 2 and len(fl.playlist) == 1
    first.tracks[0].clear()
    assert plan.sections[0].tracks[0] == [
        *fl.pattern(1).track("Kick").notes(), Note(36, 4, 0.25), Note(37, 7.125, 0.125, 0.6, 0.25, 4)
    ]


def test_windows_use_selected_channels_skip_silence_and_break_ties_early(fl):
    plan = fl.arrange([1, 2], [
        section(source_bar="busy"), section(bars=1, source_bar="sparse", channels=["Pad"]),
        section(bars=1, source_bar="busy", channels=[0]), section(bars=6, source_bar="sparse"),
    ])
    busy, sparse, kick, long = plan.sections
    assert (busy.source_bar, sparse.source_bar, kick.source_bar, long.source_bar) == (1, 2, 1, 1)
    assert list(sparse.tracks) == [14] and sparse.starts == [3]
    assert long.starts == [4, 3, 2, 3, 4, 3]
    assert fl.arrange(2, [section(source_bar=4)]).sections[0].starts == [1, 2]


def test_build_uses_the_local_hit_and_ends_at_the_requested_cut(fl):
    fl.pattern(1).track("Snare").write([Note(48, 1, 3, 0.8, 0.75, 9)])
    build = section(bars=1, gap_beats=0.5, velocity=[0.5, 2],
                    fill={"channel": "Snare", "beats": 1, "hits": 4})
    part = fl.arrange(1, [build]).sections[0]
    snare = part.tracks[1]
    assert [n.start for n in snare] == [1, 2.5, 2.75, 3, 3.25]
    assert [n.length for n in snare] == [1.5, 0.25, 0.25, 0.25, 0.25]
    assert {(n.key, n.color, n.pan) for n in snare} == {(48, 9, 0.75)}
    assert all(n.start + n.length <= 3.5 for notes in part.tracks.values() for n in notes)
    assert part.tracks[0][0].velocity == 0.4
    assert snare[0].velocity < snare[-1].velocity == 1
    assert fl.pattern(1).track("Snare").notes() == [Note(48, 1, 3, 0.8, 0.75, 9)]


def test_step_notes_and_notes_on_the_cut_are_not_lost_or_doubled(fl):
    fl.pattern(1).track(0).write([Note(36, 0, 0), Note(37, 3, 0), Note(38, 4, 0)], mode="replace")
    first, second = fl.arrange(1, [section(bars=1, gap_beats=1), section(bars=1, source_bar=2)]).sections
    assert first.tracks[0] == [Note(36, 0, 0)]
    assert second.tracks[0] == [Note(38, 0, 0)]


def test_placement_uses_new_patterns_and_preserves_whole_bar_rests(fl):
    source = fl.pattern(1).track(0).notes()
    namespace = new_namespace(fl)
    cell = run_cell("plan=fl.arrange(1,[dict(name='A', bars=2, gap_beats=4),dict(name='B',bars=1)])", namespace)
    assert cell.outcome == "ok" and not cell.actions
    placed = run_cell("clips=plan.place(5)", namespace)
    assert placed.outcome == "ok", placed.traceback
    assert [(c.pattern, c.bar, c.beats) for c in namespace["clips"]] == [(3, 5, 4), (4, 7, 4)]
    assert [(c.pattern, c.start) for c in fl.playlist] == [(1, 0), (3, 16), (4, 24)]
    fl.pattern(3).track(0).write([Note(12, 0, 1)], mode="replace")
    assert fl.pattern(1).track(0).notes() == fl.pattern(4).track(0).notes() == source


@pytest.mark.parametrize("bad", [
    {"bars": True}, {"bars": 0}, {"name": "  "}, {"source_bar": 5}, {"channels": []},
    {"channels": ["Guitar"]}, {"velocity": [1, float("inf")]}, {"gap_beats": 8}, {"channnels": [0]},
    {"fill": {"channel": 0, "beats": 9, "hits": 2}}, {"fill": {"channel": 0, "beats": 1, "hits": 0}},
    {"channels": [0], "fill": {"channel": "Pad", "beats": 1, "hits": 2}},
])
def test_bad_late_section_never_creates_the_first_pattern(fl, bad):
    with pytest.raises(ValueError):
        fl.arrange([1, 2], [section(), section(**bad)])
    assert len(fl.patterns) == 2 and len(fl.playlist) == 1


def test_duplicate_sources_empty_patterns_and_empty_passages_are_explicit(fl):
    with pytest.raises(ValueError, match="once"):
        fl.arrange([2, "Chords"], [section()])
    with pytest.raises(ValueError, match="No notes"):
        fl.arrange(fl.new_pattern("Empty"), [section()])
    with pytest.raises(ValueError, match="no notes"):
        fl.arrange(2, [section(bars=1, source_bar=3)])


def test_placement_rechecks_the_live_playlist_and_the_channel_names(fl):
    plan = fl.arrange(1, [section()])
    fl._session._clips.append(PlaylistClip(track=7, channel=11, start=16, length=4.25))
    with pytest.raises(ValueError, match="bar 7"):
        plan.place(6)
    fl._session._rename(0, name="Another")
    with pytest.raises(ValueError, match="fresh plan"):
        plan.place(7)
    assert len(fl.patterns) == 2 and len(fl.playlist) == 2


def test_an_unexpected_readback_stops_before_placement(fl, monkeypatch):
    plan = fl.arrange(1, [section(), section()])
    write = fl._session.write_notes

    def missing(*args, **kwargs):
        return write(*args, **kwargs).model_copy(update={"total": 0})

    monkeypatch.setattr(fl._session, "write_notes", missing)
    with pytest.raises(ValueError, match="Stopped before placing"):
        plan.place(5)
    assert len(fl.patterns) == 3 and len(fl.playlist) == 1


def test_an_empty_pattern_that_already_has_a_clip_must_stay_silent(fl):
    fl._session._clips.append(PlaylistClip(track=2, start=0, length=4, pattern=3))
    with pytest.raises(ValueError, match="already has a clip"):
        fl.arrange(1, [section()]).place(5)
    assert not fl.pattern(3).track(0).notes()
    assert len(fl.playlist) == 2


def test_midi_has_parallel_voices_markers_rests_and_no_fl_writes(fl, tmp_path):
    import mido

    fl.set_tempo(96)
    plan = fl.arrange([1, 2], [section(name="Keys", channels=["Pad"]), section(name="Beats", channels=[0], gap_beats=4)])
    dest = tmp_path / "sections.mid"
    assert plan.midi(dest) == dest
    song = mido.MidiFile(dest)
    assert song.type == 1 and len(song.tracks) == 3
    conductor, drums, chords = song.tracks
    assert [t.name for t in [drums, chords]] == ["Kick", "Pad"]
    assert [e.tempo for e in conductor if e.type == "set_tempo"] == [mido.bpm2tempo(96)]
    assert [(e.text, e.time) for e in conductor if e.type == "marker"] == [("Keys", 0), ("Beats", 8 * song.ticks_per_beat)]
    assert all(sum(e.time for e in t) == 16 * song.ticks_per_beat for t in song.tracks)
    assert song.length == pytest.approx(10)
    assert [(e.note, e.time) for e in chords if e.type == "note_on"][:2] == [(60, 0), (64, 0)]
    onsets = [(e.note, e.time, e.velocity) for e in drums if e.type == "note_on"]
    assert onsets == [(36, 8 * song.ticks_per_beat, 102), (37, round(2.875 * song.ticks_per_beat), 76)]
    assert len(fl.patterns) == 2 and len(fl.playlist) == 1
    saved = dest.read_bytes()
    with pytest.raises(FileExistsError):
        plan.midi(dest)
    assert dest.read_bytes() == saved
    with pytest.raises(ValueError, match="mid"):
        plan.midi(tmp_path / "song.flp")


def test_midi_releases_the_previous_note_before_a_repeat(fl, tmp_path):
    import mido

    fl.pattern(1).track(0).write([Note(38, 0, 4)], mode="replace")
    path = fl.arrange(1, [section()]).midi(tmp_path / "repeat.mid")
    song = mido.MidiFile(path)
    assert [(e.type, e.time) for e in song.tracks[1] if not e.is_meta] == [
        ("note_on", 0), ("note_off", 4 * song.ticks_per_beat),
        ("note_on", 0), ("note_off", 4 * song.ticks_per_beat),
    ]


def test_record_prompt_blocks_the_first_write_but_not_midi_export(fl, tmp_path, monkeypatch):
    from fl_mcp import errors
    from fl_mcp.fl import install
    from fl_mcp.session import FLSession

    monkeypatch.setattr(install.sys, "platform", "darwin")
    monkeypatch.setattr(install, "reg_xml_path", lambda: tmp_path / "reg.xml")
    monkeypatch.setattr(StudioFake, "check_placement", FLSession.check_placement)
    plan = fl.arrange(1, [section()])
    with pytest.raises(errors.ToolError, match="asks what to record"):
        plan.place(5)
    assert len(fl.patterns) == 2 and len(fl.playlist) == 1
    assert plan.midi(tmp_path / "draft.mid").is_file()
