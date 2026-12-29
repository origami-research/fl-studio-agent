"""The controller's jobs (ctl.record, ctl.job), stepped on a fake FL (controller_fakes.py).

Each test names the rule it holds: a job never leaves FL recording or playing, records and
hears only inside its window, and fails with a reason rather than waiting forever.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from controller_fakes import BAR, MIDI, PPQ, FakeFL

from fl_mcp.fl_scripts import device_FLMCP as flmcp


def run(fl: FakeFL, spec: dict, ticks: int = 2000) -> dict:
    job = flmcp._start_job([spec], {})["job"]
    for _ in range(ticks):
        fl.tick()
        status = flmcp._job_status([], {})
        if status["id"] == job and status["phase"] in ("done", "failed"):
            return status
    raise AssertionError(f"job still {flmcp._job_status([], {})['phase']}")


def ramp(start_bar: int, bars: int) -> dict:
    return {
        "mode": "record", "pattern": 7, "start": (start_bar - 1) * BAR, "length": bars * BAR,
        "target": {"kind": "channel", "channel": 3, "param": "volume"}, "points": [[0, 0.0], [bars * BAR, 1.0]],
        "marker": "Sweep",
    }


def test_a_playback_from_bar_1_to_the_songs_end_stops_when_fl_goes_back_to_the_start(monkeypatch):
    """From bar 1, FL going back to the song's start is not a position before the start,
    so a take over the whole song played on until its window ran out and failed
    (fl-mcp-03, 2026-11-10). Any step backwards ends the take."""
    fl = FakeFL(song_ticks=4 * BAR, loops=True, step=10)
    fl.install(monkeypatch)
    spec = {
        "mode": "play", "start": 0, "length": 4 * BAR,
        "target": {"kind": "mixer", "track": 1, "param": "volume"},
    }

    status = run(fl, spec)

    assert status["phase"] == "done" and status["error"] is None
    assert status["rows"] and all(0 <= tick < 4 * BAR for tick, _ in status["rows"])
    assert not fl.playing


def test_a_recording_lands_only_inside_its_window_with_the_straight_line_asked_for(monkeypatch):
    fl = FakeFL(song_ticks=16 * BAR)
    fl.install(monkeypatch)

    status = run(fl, ramp(9, 2))

    assert status["phase"] == "done" and status["error"] is None
    assert fl.pattern == 7 and fl.loop_mode == 1, "recorded into the pattern, in song mode"
    start, end = 8 * BAR, 10 * BAR
    assert fl.recorded and all(start <= tick < end for tick, _, _ in fl.recorded)
    for tick, event, value in fl.recorded:
        assert event == (3 << 16) + MIDI.REC_Chan_Vol
        assert abs(value / MIDI.FromMIDI_Max - (tick - start) / (2 * BAR)) < 1e-6
    assert status["events"] == len(fl.recorded)
    assert not fl.armed and not fl.playing, "a job never leaves FL recording or playing"


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("by_hand", [None, "running", "stopping", "disarming"])
def test_a_takes_own_undo_step_is_not_one_by_hand_and_any_other_is(monkeypatch, late, by_hand):
    """FL 26.2.3 makes a take's undo step after the turn that stopped it, and that one step was counted as the
    user's: every note known until then was forgotten. An edit by hand during the take still counts."""
    fl = FakeFL(song_ticks=16 * BAR)
    fl.step_lands_late = late
    fl.install(monkeypatch)
    flmcp._look()
    outside = flmcp._outside

    flmcp._start_job([ramp(9, 2)], {})
    while (job := flmcp._jobs["current"]) is not None:
        if job["phase"] == by_hand:
            fl.steps, by_hand = fl.steps + 1, "done"
        fl.tick()

    assert fl.steps == 1 + (by_hand == "done"), "the take's own step, and the one by hand"
    assert flmcp._outside - outside == (by_hand == "done")


def test_a_start_past_the_songs_end_adds_a_time_marker_so_fl_can_play_from_there(monkeypatch):
    # Live: setSongPos stopped at the song's end on an empty song; a marker extended it.
    fl = FakeFL(song_ticks=BAR - 1)
    fl.install(monkeypatch)

    status = run(fl, ramp(9, 1))

    assert fl.markers == [(8 * BAR, "Sweep")]
    assert status["first"] >= 8 * BAR


def test_playing_back_past_the_songs_end_reads_nothing_and_plays_nothing(monkeypatch):
    fl = FakeFL(song_ticks=BAR - 1)
    fl.install(monkeypatch)

    status = run(fl, {"mode": "play", "start": 8 * BAR, "length": PPQ, "tracks": True})

    assert status["phase"] == "done" and status["tracks"] == []
    assert fl.markers == [] and fl.pos == 0, "a readback adds nothing to the song"


def test_a_playback_samples_the_control_and_the_active_tracks(monkeypatch):
    fl = FakeFL(song_ticks=16 * BAR)
    fl.install(monkeypatch)
    fl.values[(3 << 16)] = 0.25

    status = run(fl, {
        "mode": "play", "start": 4 * BAR, "length": BAR, "tracks": True,
        "target": {"kind": "channel", "channel": 3, "param": "volume"},
    })

    assert status["tracks"] == [2]
    assert status["rows"] and all(r[1] == 0.25 and 4 * BAR <= r[0] < 5 * BAR for r in status["rows"])
    assert not fl.armed and fl.recorded == [], "a playback records nothing"


@pytest.mark.parametrize("sounding", [3, 4, 5])
def test_a_clip_whose_note_sounds_for_one_tick_of_the_window_is_heard(monkeypatch, sounding):
    """FL shows a clip's track only while a note of it sounds. One reading, at the third tick, missed a clip on FL 26.2.3."""
    fl = FakeFL(song_ticks=16 * BAR)
    fl.install(monkeypatch)
    level = lambda track: 0.5 if track == 3 and flmcp._jobs["current"]["ticks"] == sounding else 0.0  # noqa: E731
    monkeypatch.setattr(flmcp, "playlist", SimpleNamespace(trackCount=lambda: 4, getTrackActivityLevel=level))

    assert run(fl, {"mode": "play", "start": 4 * BAR, "length": BAR, "tracks": True})["tracks"] == [3]


def test_a_playback_reports_a_few_samples_once_it_ends(monkeypatch):
    # A status carrying every tick's sample, polled while FL played, preceded FL going
    # silent in a take; the samples are thinned and sent once.
    fl = FakeFL(song_ticks=64 * BAR, step=8)
    fl.install(monkeypatch)
    spec = {"mode": "play", "start": 0, "length": 16 * BAR,
            "target": {"kind": "channel", "channel": 3, "param": "volume"}}
    job = flmcp._start_job([spec], {})["job"]
    for _ in range(200):
        fl.tick()
    running = flmcp._job_status([], {})
    assert running["id"] == job and running["phase"] == "running" and "rows" not in running

    status = running
    for _ in range(20000):
        fl.tick()
        status = flmcp._job_status([], {})
        if status["phase"] == "done":
            break
    assert status["phase"] == "done"
    assert 0 < len(status["rows"]) <= flmcp.SAMPLE_ROWS_MAX


def test_a_placement_holds_the_inert_mix_level_of_the_effect_that_passes_audio_through(monkeypatch):
    fl = FakeFL(song_ticks=16 * BAR)
    fl.install(monkeypatch)
    bridge = (((0 << 6) + 9) << 16) + MIDI.REC_Plug_MixLevel
    fl.values[bridge] = 1.0

    status = run(fl, {"mode": "record", "pattern": 4, "start": BAR, "length": PPQ,
                      "target": {"kind": "bridge"}, "points": None, "marker": "Verse"})

    assert status["events"] > 0
    assert {event for _, event, _ in fl.recorded} == {bridge}
    assert {value for _, _, value in fl.recorded} == {MIDI.FromMIDI_Max}, "the value it already had"


def test_fl_not_arming_fails_the_job_with_the_reason_and_leaves_fl_stopped(monkeypatch):
    fl = FakeFL(song_ticks=16 * BAR, arms=False)
    fl.install(monkeypatch)

    status = run(fl, ramp(2, 1))

    assert status["phase"] == "failed" and status["error"] == "FL did not arm recording"
    assert not fl.playing and fl.recorded == []


def test_one_job_at_a_time(monkeypatch):
    fl = FakeFL(song_ticks=16 * BAR)
    fl.install(monkeypatch)
    flmcp._start_job([ramp(2, 1)], {})

    with pytest.raises(RuntimeError, match="already running"):
        flmcp._start_job([ramp(4, 1)], {})


def test_a_recording_refuses_to_start_while_fl_already_records(monkeypatch):
    # Toggling record would stop the person's own recording.
    fl = FakeFL(song_ticks=16 * BAR)
    fl.install(monkeypatch)
    fl.armed = True

    with pytest.raises(RuntimeError, match="already recording"):
        flmcp._start_job([ramp(2, 1)], {})


def test_controls_map_to_fl_record_event_ids(monkeypatch):
    FakeFL().install(monkeypatch)
    effect = ((2 << 6) + 3) << 16

    assert flmcp._target_event({"kind": "channel", "channel": 5, "param": "pan"}) == (5 << 16) + MIDI.REC_Chan_Pan
    assert flmcp._target_event({"kind": "channel", "channel": 5, "param": 12}) == (5 << 16) + 0x8000 + 12
    assert flmcp._target_event({"kind": "mixer", "track": 2, "param": "volume"}) == (2 << 22) + MIDI.REC_Mixer_Vol
    assert flmcp._target_event({"kind": "effect", "track": 2, "slot": 3, "param": 4}) == (
        effect + MIDI.REC_Plug_Plugin_First + 4
    )
    with pytest.raises(ValueError, match="cannot automate"):
        flmcp._target_event({"kind": "mixer", "track": 2, "param": 4})


def test_a_job_stops_fl_first_when_it_is_already_playing(monkeypatch):
    # start() is FL's play/pause: called while FL plays, it would pause, not record.
    fl = FakeFL(song_ticks=16 * BAR)
    fl.install(monkeypatch)
    fl.playing, fl.pos = True, 5

    status = run(fl, ramp(5, 1))

    assert status["phase"] == "done" and status["first"] >= 4 * BAR
    assert fl.recorded and not fl.playing and not fl.armed


@pytest.mark.parametrize(("playhead", "error"), [
    (None, "playback was stopped"),  # the person pressed stop
    (5 * BAR, "playback jumped back before the take ended"),
])
def test_a_take_that_ends_early_fails_and_leaves_fl_stopped(monkeypatch, playhead, error):
    fl = FakeFL(song_ticks=16 * BAR)
    fl.install(monkeypatch)
    flmcp._start_job([ramp(5, 4)], {})
    while (flmcp._job_status([], {})["last"] or 0) < 6 * BAR:
        fl.tick()

    if playhead is None:
        fl.playing, fl.pos = False, 0  # FL rewinds a stopped song
    else:
        fl.pos = playhead
    for _ in range(400):
        fl.tick()

    status = flmcp._job_status([], {})
    assert status["phase"] == "failed" and error in status["error"]
    assert not fl.playing and not fl.armed


def test_a_playback_refuses_to_start_while_fl_records(monkeypatch):
    fl = FakeFL(song_ticks=16 * BAR)
    fl.install(monkeypatch)
    fl.armed = True

    with pytest.raises(RuntimeError, match="already recording"):
        flmcp._start_job([{"mode": "play", "start": 0, "length": PPQ, "tracks": True}], {})


def test_an_arm_fl_shows_after_the_job_failed_is_undone_before_it_reports(monkeypatch):
    fl = FakeFL(song_ticks=16 * BAR, arms=False)
    fl.install(monkeypatch)
    flmcp._start_job([ramp(2, 1)], {})
    while flmcp._job_status([], {})["phase"] != "cleanup":
        fl.tick()
    fl.armed, fl.arms = True, True  # FL's arm lands late, after the job gave up on it

    for _ in range(400):
        fl.tick()
        if flmcp._job_status([], {})["phase"] == "failed":
            break
    for _ in range(3):
        fl.tick()  # the disarm FL shows a tick later

    assert flmcp._job_status([], {})["error"] == "FL did not arm recording"
    assert not fl.armed and not fl.playing


def test_a_cancelled_job_leaves_fl_stopped_and_not_recording(monkeypatch):
    fl = FakeFL(song_ticks=16 * BAR)
    fl.install(monkeypatch)
    job = flmcp._start_job([ramp(5, 4)], {})["job"]
    while flmcp._job_status([], {})["phase"] != "running":
        fl.tick()

    assert flmcp._cancel_job([], {}) == job
    for _ in range(400):
        fl.tick()
        if flmcp._job_status([], {})["phase"] == "failed":
            break

    assert flmcp._job_status([], {})["error"] == "the engine stopped waiting for it"
    assert not fl.playing and not fl.armed
    assert flmcp._cancel_job([], {}) is None, "nothing left to cancel"


def test_the_controller_does_not_answer_fls_per_change_callbacks(monkeypatch):
    """FL calls OnRefresh and OnDirtyMixerTrack for every change it shows, every few
    milliseconds while automation plays a mixer volume; a SysEx event for each, which the
    engine never read, went out until FL stopped answering for good (fl-mcp-03, 2026-11-10).
    OnRefresh only marks that a pattern was drawn again: it calls nothing in FL."""
    for callback in ("OnDirtyChannel", "OnDirtyMixerTrack"):
        assert not hasattr(flmcp, callback), callback
    for name in ("general", "patterns", "channels", "mixer", "transport", "device"):
        monkeypatch.setattr(flmcp, name, None, raising=False)
    monkeypatch.setattr(flmcp, "midi", SimpleNamespace(HW_Dirty_Patterns=1024), raising=False)
    monkeypatch.setattr(flmcp, "_redrawn", False)
    flmcp.OnRefresh(4 | 256)  # a mixer volume on the move
    assert not flmcp._redrawn
    flmcp.OnRefresh(1024 | 256)
    assert flmcp._redrawn


def test_a_recording_reports_its_widest_step_between_ticks_per_span(monkeypatch):
    """The engine reads playback within one recording step of the line (a recorded value
    holds until the next tick's), so the job reports how wide that step was in each of 64
    spans of the take: one slow tick widens only its own span."""
    fl = FakeFL(song_ticks=16 * BAR, step=12)
    fl.install(monkeypatch)

    status = run(fl, ramp(9, 2))

    assert len(status["gaps"]) == flmcp.SAMPLE_ROWS_MAX
    # a span the ticks skipped holds 0; the engine also uses each span's neighbours
    assert set(status["gaps"]) <= {0, 12} and status["gaps"].count(12) >= flmcp.SAMPLE_ROWS_MAX // 2


def hit(tick, level=0.5):
    """A drum hit at ``tick``: its meter jumps there and falls back within a beat."""
    return lambda now: level * max(0.0, 1 - (now - tick) / PPQ) if now >= tick else 0.0


def listen(fl: FakeFL, start_bar: int, bars: int) -> dict:
    """The kick on meter 1, the clap on meter 2, in the bars asked for."""
    spec = {"mode": "listen", "start": (start_bar - 1) * BAR, "length": bars * BAR, "meters": [1, 2]}
    return run(fl, spec | ({} if fl.loop_mode else {"lap": fl.lap}))


@pytest.mark.parametrize("loop_mode", [0, 1])
def test_a_listen_hears_the_bars_asked_for_and_no_more(monkeypatch, loop_mode):
    """Issue #501: read over MIDI, the first beat of the next bar counted and the last
    sixteenth of the bar did not. FL keeps the mode it was in, pattern or song."""
    fl = FakeFL(song_ticks=16 * BAR, step=4, loop_mode=loop_mode)
    fl.meters = {1: hit(BAR), 2: hit(BAR - PPQ // 4)}
    fl.install(monkeypatch)

    first = listen(fl, 1, 1)
    assert first["phase"] == "done" and dict(first["peaks"]) == {1: 0.0, 2: 0.5}
    assert dict(listen(fl, 2, 1)["peaks"])[1] > 0.4
    assert fl.loop_mode == loop_mode and not fl.playing and fl.recorded == [] and fl.markers == []


def test_a_listen_past_a_patterns_end_hears_its_next_pass(monkeypatch):
    """Bars 4-5 of a four-bar pattern: its last bar, then its first."""
    fl = FakeFL(step=4, loop_mode=0)
    fl.meters = {1: lambda now: 0.5 if now < PPQ else 0.0, 2: hit(BAR)}
    fl.install(monkeypatch)

    status = listen(fl, 4, 2)

    assert status["phase"] == "done" and dict(status["peaks"]) == {1: 0.5, 2: 0.0}
    assert status["last"] >= 5 * BAR - 4, "both bars played"


def test_a_listen_to_the_songs_end_does_not_hear_it_start_over(monkeypatch):
    fl = FakeFL(song_ticks=4 * BAR, step=4, loops=True, loop_mode=1)
    fl.meters = {1: lambda now: 0.5 if now < PPQ else 0.0, 2: hit(4 * BAR - 40)}
    fl.install(monkeypatch)

    status = listen(fl, 4, 1)

    assert status["phase"] == "done" and dict(status["peaks"]) == {1: 0.0, 2: 0.5}


@pytest.mark.parametrize("loop_mode", [0, 1])
@pytest.mark.parametrize(("moved_to", "error"), [
    (None, "playback was stopped"),
    (0, "playback jumped back"),
    (3 * BAR, "of the bars passed between two readings"),  # skipped, or FL too busy to read them
])
def test_a_listen_that_missed_part_of_its_bars_fails(monkeypatch, loop_mode, moved_to, error):
    """What nobody heard is not reported as silent."""
    fl = FakeFL(song_ticks=16 * BAR, step=4, loop_mode=loop_mode)
    fl.install(monkeypatch)
    flmcp._start_job([{"mode": "listen", "start": BAR, "length": 2 * BAR, "meters": [1], "lap": fl.lap}], {})
    while (flmcp._job_status([], {})["last"] or 0) < 2 * BAR - PPQ:
        fl.tick()
    fl.playing, fl.pos = moved_to is not None, moved_to or 0
    for _ in range(400):
        fl.tick()

    status = flmcp._job_status([], {})
    assert status["phase"] == "failed" and error in status["error"]
    assert not fl.playing


def test_a_playhead_that_stands_still_ends_the_job_and_a_slow_song_does_not(monkeypatch):
    """A job waits for FL's playhead, not for the time the tempo read at the start promised:
    tempo automation may slow a song down."""
    fl = FakeFL(song_ticks=16 * BAR, step=1)
    fl.install(monkeypatch)
    assert run(fl, ramp(2, 4))["phase"] == "done"

    fl.step = 0
    status = run(fl, ramp(2, 1))
    assert status["phase"] == "failed" and "playhead stood still" in status["error"]
    assert not fl.playing and not fl.armed
