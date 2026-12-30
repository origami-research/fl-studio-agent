"""A loop can be planned without touching FL, then appended as editable patterns."""

from types import SimpleNamespace

import pytest
import sdk_fakes
from sdk_fakes import StudioFake
from session_fakes import bars

from fl_mcp import errors, manual, sdk, theory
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


def test_window_intersects_exact_beats_and_keeps_arrangements_distinct(fl):
    clips = [
        PlaylistClip(track=1, start=0, length=3, pattern=1),
        PlaylistClip(track=2, start=1, length=4, pattern=2),
        PlaylistClip(track=3, start=3, length=1, channel=5, arrangement=1),
        PlaylistClip(track=None, start=3.125, length=0.125, pattern=1, arrangement=None),
        PlaylistClip(track=1, start=4, length=1, pattern=1),
    ]
    fl._session._clips = clips
    playlist = fl.playlist
    assert playlist.window(3, 1) == clips[1:4]
    assert playlist.window(3, 1, arrangement=0) == [clips[1]]
    assert playlist.window(3, 1, arrangement=1) == [clips[2]]
    assert playlist.window(3.25, 0.5) == clips[1:3]
    assert playlist.window(5, 1) == []
    assert playlist == clips


@pytest.mark.parametrize("args", [
    (-1, 2, None), (0, 0, None), (0, float("nan"), None), (0, float("inf"), None),
    (True, 1, None), (1e308, 1e308, None), (0, 4, -1), (0, 4, False),
])
def test_window_refuses_invalid_ranges_and_indices(fl, args):
    with pytest.raises(errors.ToolError, match=r"Playlist\.window"):
        fl.playlist.window(*args[:2], arrangement=args[2])


def test_pattern_diff_uses_the_read_baseline_even_if_the_model_edited_its_copy(fl):
    p = fl.pattern(1)
    saved = p.notes()
    saved[0][0].key = 70
    assert p.diff(saved) == {}
    p.track(0).write(saved[0], mode="replace")
    assert p.diff(saved)[0].added[0].key == 70
    assert p.diff(saved)[0].removed[0].key == 36


def test_a_replacement_cannot_mix_notes_from_two_reads_after_an_edit(fl):
    track = fl.pattern(1).track(0)
    first = track.notes()
    track.write([Note(65, 4, 1)])
    current = track.notes()
    with pytest.raises(errors.ToolError, match="different versions"):
        track.write([first[0], *current[1:]], mode="replace")
    assert track.notes() == current


def test_pattern_diff_reads_only_changes_from_the_same_pattern_and_session(fl):
    p = fl.pattern(1)
    p.track(1).write([Note(40, 0, 0)])
    p.track(2).write([Note(51, 1, 1)])
    before = p.notes()
    assert p.diff(before) == {}
    with p.edit() as rolls:
        rolls[0][1].pan = 0.75
    p.track(1).write([], mode="replace")
    p.track(14).write([Note(60, 3.125, 0.25)])
    changes = fl.pattern(1).diff(before)
    assert list(changes) == [0, 1, 14]
    (move,) = changes[0].moved
    assert move.from_ == before[0][1] and move.to.pan == 0.75
    assert changes[1].removed == before[1]
    assert changes[14].added == [Note(60, 3.125, 0.25)]
    assert p.diff(before) == changes
    for wrong in (fl.pattern(2).notes(), sdk.connect(fl._session).pattern(1).notes(), dict(before)):
        with pytest.raises(ValueError, match="same pattern and session"):
            p.diff(wrong)


def test_plan_reads_only_selected_rolls_and_one_rack_per_plan(fl, monkeypatch):
    host = fl._session
    reads, racks = [], []
    scene_rolls, names = host.scene_rolls, host.channel_names

    def rolls(patterns=None, channel=None):
        reads.append(patterns)
        return scene_rolls(patterns, channel)

    def channels():
        racks.append(True)
        return names()

    fl.pattern(1).track("Snare").write([Note(42, 0, 0, 0.652, 0.35, 7)])
    monkeypatch.setattr(host, "scene_rolls", rolls)
    monkeypatch.setattr(host, "channel_names", channels)
    monkeypatch.setattr(host, "read_notes", lambda *_: pytest.fail("reread a single roll"))
    plan = fl.arrange(1, [section(channels=["Kick", "Snare"]), section()])
    assert reads == [[1]] and len(racks) == 1
    assert plan.sections[0].tracks[1][0] == Note(42, 0, 0, 0.652, 0.35, 7)
    assert "1-2 A" in repr(plan.sections) and "Note(" not in repr(plan.sections)


def test_note_overview_keeps_the_rows_and_pattern_selection(fl):
    ns = new_namespace(fl)
    result = run_cell('score = fl.scene("notes")\nscore', ns)
    assert result.outcome == "ok" and "6 notes by pattern {1: 2, 2: 4}" in result.result
    assert "SceneNote(" not in result.result
    assert len(ns["score"].notes) == 6
    assert fl.scene("notes", channel="Pad", pattern=2).notes == ns["score"].notes[2:]
    assert not fl.scene("notes", channel="Pad", pattern=1).notes


def test_pattern_notes_are_exact_independent_snapshots(fl):
    pattern = fl.pattern(1)
    pattern.track("Snare").write([Note(36, 0, 0, 0.652, 0.35, 7)])
    rolls = pattern.notes()
    assert rolls == {i: pattern.track(i).notes() for i in (0, 1)}
    header, columns, kick, snare = repr(rolls).splitlines()
    assert header.startswith("3 notes") and columns.split() == ["channel", "count", "MIDI", "velocity"]
    assert kick.split() == ["0", "2", "36-37", "76-102"]
    assert snare.split() == ["1", "1", "36-36", "83-83"]
    rolls[1][0].pan = 1
    assert pattern.notes()[1][0].pan == 0.35
    pattern.track(0).write([], mode="replace")
    assert set(pattern.notes()) == {1} and len(rolls[0]) == 2
    with pytest.raises(KeyError, match=r"channel 0.*\[1\].*write"):
        pattern.notes()[0]
    assert repr(fl.new_pattern("Empty").notes()) == "No notes in this pattern."


def test_run_example_only_reads_and_keeps_a_snapshot_for_a_later_edit(fl):
    p = fl.pattern(1)
    p.track(0).write([], mode="replace")
    p.track(1).write([Note(60, 0, 1, 0.5)])
    p.track(14).write([Note(72, 2, 0.5, 1)])
    before = p.notes()
    namespace = new_namespace(fl)
    out = run_cell(manual.PATTERN_EXAMPLE, namespace)
    assert out.outcome == "ok", out.traceback
    assert out.stdout.strip() == repr(before) and p.notes() == before
    out = run_cell("""
with p.edit() as rolls:
    print(rolls)
    for notes in rolls.values():
        for n in notes:
            n.velocity *= 0.9
print(p.notes())
changed = p.diff(before)
""", namespace)
    assert out.outcome == "ok", out.traceback
    assert p.notes() == {1: [Note(60, 0, 1, 0.45)], 14: [Note(72, 2, 0.5, 0.9)]}
    assert out.stdout.strip() == f"{before!r}\n{p.notes()!r}"
    assert set(namespace["changed"]) == {1, 14}


def test_edit_writes_only_changed_channels_and_accepts_transposed_copies(fl, monkeypatch):
    p = fl.pattern(1)
    p.track(1).write([Note(60, 0, 1, 0.4)])
    host = fl._session
    writes = []
    write = host.write_notes

    def record(target, notes, mode, check):
        writes.append((target.pattern, target.channel, mode))
        return write(target, notes, mode, check)

    monkeypatch.setattr(host, "write_notes", record)
    before = p.notes()
    with p.edit() as rolls:
        for notes in rolls.values():
            for n in notes:
                n.velocity = min(n.velocity, 90 / 127)
    assert writes == [(1, 0, "replace")]
    after = p.notes()
    assert [n.velocity for n in after[0]] == [90 / 127, 0.6]
    assert after[1] == before[1]
    with p.edit() as rolls:
        rolls[1] = theory.transpose(rolls[1], 12)
        rolls[0][1].pan = 0.8
    assert writes[1:] == [(1, 0, "replace"), (1, 1, "replace")]
    assert p.notes()[1][0].key == 72 and p.notes()[0][1].pan == 0.8
    with p.edit():
        pass
    assert len(writes) == 3


def test_edit_validates_the_whole_pattern_before_first_write(fl):
    p = fl.pattern(1)
    p.track(1).write([Note(60, 0, 1)])
    before = p.notes()
    with pytest.raises(errors.ToolError, match="velocity"), p.edit() as rolls:
        rolls[0][0].key += 1
        rolls[1][0].velocity = 90
    with pytest.raises(RuntimeError, match="stop"), p.edit() as rolls:
        rolls[0][0].key += 1
        raise RuntimeError("stop")
    assert p.notes() == before


def test_edit_refuses_to_overwrite_a_roll_changed_during_the_block(fl):
    p = fl.pattern(1)
    p.track(1).write([Note(60, 0, 1)])
    before = p.notes()
    with pytest.raises(ValueError, match="Channel 1 changed"), p.edit() as rolls:
        rolls[0][0].key += 1
        rolls[1][0].key += 1
        p.track(1).write([Note(61, 1, 1)])
    after = p.notes()
    assert after[0] == before[0]
    assert [n.key for n in after[1]] == [60, 61]


def test_edit_stops_on_a_short_write_without_reapplying_earlier_changes(fl, monkeypatch):
    p = fl.pattern(1)
    for channel in (1, 14):
        p.track(channel).write([Note(60, 0, 1)])
    host = fl._session
    write = host.write_notes
    writes = []

    def drop_one(target, notes, mode, check):
        writes.append(target.channel)
        return write(target, notes[:-1] if target.channel == 1 else notes, mode, check)

    monkeypatch.setattr(host, "write_notes", drop_one)
    problem = r"pattern 1, channel 1.*count of 1, got 0.*Skipped the remaining edits \(1\)"
    with pytest.raises(ValueError, match=problem), p.edit() as rolls:
        for notes in rolls.values():
            notes[0].key += 1
    assert writes == [0, 1]
    after = p.notes()
    assert after[0][0].key == 37 and 1 not in after and after[14][0].key == 60


@pytest.mark.parametrize("change", [
    lambda r: r.clear(),
    lambda r: r[0].pop(),
    lambda r: r[0].reverse(),
    lambda r: r[0].__setitem__(0, Note(36, 0, 0.25)),
])
def test_edit_refuses_lost_note_identity(fl, change):
    p = fl.pattern(1)
    before = p.notes()
    with pytest.raises(ValueError, match=r"Track\.write"), p.edit() as rolls:
        change(rolls)
    assert p.notes() == before


def test_pattern_midi_keeps_midi_keys_tempo_and_occupied_rolls(fl, tmp_path):
    import mido

    pattern = fl.pattern(1)
    pattern.track("Snare").write([Note(60, 0.5, 0, 95 / 127)])
    before = pattern.notes()
    path = tmp_path / "roll.mid"
    assert pattern.midi(path) == path
    song = mido.MidiFile(path, charset="utf-8")
    assert song.type == 1 and pattern.notes() == before
    assert mido.tempo2bpm(song.tracks[0][0].tempo) == pytest.approx(fl.tempo, abs=0.001)
    assert [t.name for t in song.tracks[1:]] == ["Kick", "Snare"]
    ppq = song.ticks_per_beat
    assert [(m.note, m.velocity, m.time) for m in song.tracks[2] if not m.is_meta] == [
        (60, 95, ppq // 2), (60, 0, 1),
    ]
    for track in song.tracks:
        assert sum(m.time for m in track) == pattern.beats * ppq
    with pytest.raises(FileExistsError):
        pattern.midi(path)
    with pytest.raises(ValueError, match="no notes"):
        fl.new_pattern("Empty").midi(tmp_path / "empty.mid")
    assert not (tmp_path / "empty.mid").exists()


def test_midi_checks_the_saved_file_and_removes_only_its_own_failed_export(fl, tmp_path, monkeypatch):
    import mido

    path = tmp_path / "one.mid"
    pattern = fl.pattern(1)
    pattern.midi(path)
    single = mido.MidiFile(path, charset="utf-8")
    assert single.type == 0 and single.tracks[0].name == "Kick"
    original = path.read_bytes()
    save = mido.MidiFile.save

    def wrong_tempo(song, file):
        tempo = next(m for m in song.tracks[0] if m.type == "set_tempo")
        tempo.tempo += 1
        save(song, file=file)
        tempo.tempo -= 1

    monkeypatch.setattr(mido.MidiFile, "save", wrong_tempo)
    with pytest.raises(FileExistsError):
        pattern.midi(path)
    assert path.read_bytes() == original
    with pytest.raises(OSError, match="MIDI readback"):
        pattern.midi(tmp_path / "wrong.mid")
    assert not (tmp_path / "wrong.mid").exists()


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


def test_equal_section_lengths_do_not_hide_a_shifted_bar(fl, monkeypatch):
    # Bars 5 and 6 change to 3/4 and 5/4. Bar 7 still starts on beat 24, but
    # the second repetition of the loop would start on beat 20 instead of 19.
    plan = fl.arrange(1, [section()])

    def marked(ppq):
        answers = bars(ppq)
        original = answers["arrangement.currentTimeHint"]

        def hint(args):
            tick = args[1]
            if 19 * ppq <= tick < 24 * ppq:
                step, rest = divmod(tick - 19 * ppq, ppq // 4)
                return f"6:{step + 1}:{rest}"
            return original(args)

        return {**answers, "arrangement.currentTimeHint": hint}

    monkeypatch.setattr(sdk_fakes, "bars", marked)
    with pytest.raises(ValueError, match="time signature"):
        plan.place(5)
    assert len(fl.patterns) == 2 and len(fl.playlist) == 1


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
    running = SimpleNamespace(fl_version=(26, 1, 6, 5639))
    monkeypatch.setattr(fl._session.link, "confirm_host", lambda: running)
    (tmp_path / "reg.xml").write_text("<XMLReg/>")  # settings FL has not answered the question in
    plan = fl.arrange(1, [section()])
    with pytest.raises(errors.ToolError, match="asks what to record"):
        plan.place(5)
    assert len(fl.patterns) == 2 and len(fl.playlist) == 1
    assert plan.midi(tmp_path / "draft.mid").is_file()
