"""fl.meters(): which channels actually sounded, from FL's own mixer meters.

The real FLSession, link and check run against the real controller job on a fake FL
(controller_fakes.py). The rules held here: a silent channel is reported silent with the
reason FL shows, a level is never claimed for a channel that cannot be told apart, the
meters never cross MIDI while FL plays (#317, #501), nothing plays until FL answers, FL is
left stopped, and no mute or solo state is touched. What the meters read on real FL is the
live gate (harness/live), not this file.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from controller_fakes import FakeFL
from session_fakes import (
    FIVE_CHANNEL_PROJECT,
    HELLO,
    FakeControl,
    bars,
    bridge_ticks,
    live_untargeted_bridge,
    make_session,
)

from fl_mcp import errors
from fl_mcp.fl_scripts import device_FLMCP as flmcp
from fl_mcp.schemas import Note, Target
from fl_mcp.session.attach import POLL_SECONDS
from fl_mcp.session.controls import overlaps_looped
from fl_mcp.session.jobs import JOB_POLL_SECONDS
from fl_mcp.session.playback import QUIET_SECONDS
from fl_mcp.store import file_revision

pytestmark = pytest.mark.usefixtures("known_install")

BUSY = errors.ToolError("control_plane_unavailable", "FL Studio is busy and did not answer in time.", "Retry.")

# idx, name, mixer track, muted
CHANNELS = [
    (0, "Kick", 1, False),
    (1, "Clap", 2, True),
    (2, "HiHat", 3, False),
    (3, "Snare", 4, False),
    (4, "Bass", 5, False),
    (5, "Sub", 5, False),
    (6, "Pad", 0, False),
]
MIXER = ["Master", "Kick", "Clap", "HiHat", "Snare", "Low end"]
STEP = 4  # ticks FL plays between two OnIdles


class PlayingFL(FakeControl):
    """FL and its controller script on one clock, which moves only while the engine waits.
    ``meters``: each mixer track's peak while playing, a level or a level for each tick."""

    def __init__(self, monkeypatch, meters: dict[int, float | Callable[[int], float]], *, loop_mode: int = 0,
                 playing: bool = False, song_last_tick: int = 1535) -> None:
        self.fl = FakeFL(song_last_tick, loops=True, loop_mode=loop_mode, step=STEP, idle_seconds=STEP / 192)
        self.fl.install(monkeypatch)
        self.fl.playing = playing
        self.fl.meters = {
            track: level if callable(level) else lambda now, level=level: level for track, level in meters.items()
        }
        self.sleeps: list[float] = []
        super().__init__(
            hello=HELLO,
            handlers={
                "state.undo_probe": lambda args: {} if self.song else {"saves": None},  # with no file, no Bridge either
                "state.snapshot": lambda args: self._snapshot(),
                "transport.getLoopMode": lambda args: self.fl.loop_mode,
                "general.getRecPPQ": lambda args: 96,
                **bars(96),
                "patterns.getPatternLength": lambda args: 64,  # 16th steps: 4 bars
                "transport.getSongLength": lambda args: self.fl.song_ticks,
                "transport.stop": lambda args: setattr(self.fl, "playing", False),
                "ctl.record": lambda args: flmcp._start_job(args, {}),
                "ctl.job": lambda args: flmcp._job_status(args, {}),
                "ctl.cancel": lambda args: flmcp._cancel_job(args, {}),
            },
        )

    def _snapshot(self) -> dict[str, Any]:
        return {
            "tempo": 120000,
            "ppq": 96,
            "playing": self.fl.playing,
            "song_pos": 0.0,
            "current_pattern": 1,
            "pattern_count": 1,
            "channels": [
                {"idx": i, "name": n, "muted": m, "vol": 0.78, "pan": 0.0, "target_mixer_track": t}
                for i, n, t, m in CHANNELS
            ],
            "mixer": [
                {"idx": i, "name": n, "vol": 0.8, "pan": 0.0, "muted": False, "solo": False}
                for i, n in enumerate(MIXER)
            ],
        }

    def now(self) -> float:
        return self.fl.clock

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        bridge_ticks()
        end = self.fl.clock + seconds
        while self.fl.clock < end:
            self.fl.tick()

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]


@pytest.fixture
def playing(monkeypatch):
    return lambda meters, **fl: PlayingFL(monkeypatch, meters, **fl)


@pytest.fixture
def song(monkeypatch, tmp_path) -> Path:
    """The song FL opened: the template (no notes; pattern 1 on the playlist's first four bars)."""
    project = tmp_path / "agent.flp"
    shutil.copyfile(FIVE_CHANNEL_PROJECT, project)
    live_untargeted_bridge(monkeypatch, tmp_path)
    return project


def seeded(control: PlayingFL, project: Path | None):
    """A session whose note record holds what each channel was written."""
    session, store = make_session(control=control, monotonic=control.now, sleep=control.sleep, project=project)
    beat = lambda b: [Note(key=60, start=b, length=1)]  # noqa: E731 - one expression
    revision = file_revision(project) if project else None
    for channel in (0, 1, 3, 4, 5, 6):
        store.record_write(Target(pattern=1, channel=channel), [], beat(0), "replace", "bridge", channel + 1, revision=revision)
    store.record_write(Target(pattern=1, channel=2), [], beat(12), "replace", "bridge", 9, revision=revision)  # bar 4 only
    return session


def by_name(result) -> dict[str, Any]:
    return {c.name: c for c in result.channels}


def test_check_reports_each_channel_with_the_reason_it_was_silent(song, playing):
    # Kick's meter jumps once to 0.5 (-6 dBFS) and falls back: the loudest reading is
    # kept. Track 4 (Snare) never moves.
    result = seeded(playing({0: 0.9, 1: hit(400), 5: 0.25, 2: 0.3}), song).check(1, 2)

    assert (result.start_bar, result.bars, result.seconds) == (1, 2, 4.0)
    assert result.master_peak_dbfs == -0.9
    ch = by_name(result)
    assert (ch["Kick"].sounded, ch["Kick"].peak_dbfs, ch["Kick"].reason) == (True, -6.0, None)
    # Muted in FL: silent, even though something sounded on its mixer track.
    assert (ch["Clap"].sounded, ch["Clap"].peak_dbfs, ch["Clap"].reason) == (False, None, "it is muted")
    assert (ch["HiHat"].sounded, ch["HiHat"].reason) == (False, "it has no notes in bars 1-2")
    assert (ch["Snare"].sounded, ch["Snare"].reason) == (False, "it made no sound; check its instrument and levels")
    # Two channels on one mixer track are measured together, and say so.
    assert ch["Bass"].sounded is True and ch["Bass"].reason == "measured together with Sub on mixer track 5"
    assert ch["Sub"].peak_dbfs == -12.0
    # Straight into the master: not measurable on its own, never guessed.
    assert ch["Pad"].sounded is None and ch["Pad"].peak_dbfs is None
    assert "straight into the master" in ch["Pad"].reason
    assert result.summary.startswith("3 of 7 channels sounded in bars 1-2; the master peaked at -0.9 dBFS.")
    assert "Snare (it made no sound; check its instrument and levels)" in result.summary


def test_check_plays_from_the_bar_asked_and_leaves_fl_stopped_with_mutes_untouched(song, playing):
    """The engine starts one job for every track and only asks whether it is done: a request
    for the meters every 50 ms left FL not answering (#317), and came too late (#501)."""
    control = playing({1: 0.5})
    seeded(control, song).check(3, 1)

    ops = control.ops()
    spec = next(args[0] for op, args in control.calls if op == "ctl.record")
    assert spec == {"mode": "listen", "start": 2 * 384, "length": 384, "meters": [0, 1, 2, 3, 4, 5], "lap": 1536}
    assert control.fl.playing is False
    assert not [op for op in ops if "mute" in op.lower() or "solo" in op.lower()]
    # The Bridge ticks once, earlier meters settle, then one bar at 120 BPM: two seconds.
    assert control.sleeps[:2] == [POLL_SECONDS, QUIET_SECONDS]
    assert set(ops[ops.index("ctl.record") + 1:]) == {"ctl.job"}
    assert 2.0 <= sum(control.sleeps[2:]) <= 2.0 + 2 * JOB_POLL_SECONDS


def hit(tick: int, level: float = 0.5) -> Callable[[int], float]:
    """A drum hit at ``tick``: its meter jumps there and falls back within a beat."""
    return lambda now: level * max(0.0, 1 - (now - tick) / 96) if now >= tick else 0.0


@pytest.mark.parametrize("loop_mode", [0, 1])
def test_only_the_bars_asked_for_are_heard(loop_mode, song, playing):
    """Issue #501: bar 1 was heard on a timer that ran past its end, so a kick on the first
    beat of bar 2 counted. A clap on bar 1's last sixteenth still does."""
    peaks = {1: hit(384), 4: hit(360)}  # Kick on bar 2, Snare on the last sixteenth of bar 1
    session = seeded(playing(peaks, loop_mode=loop_mode), song)
    first = by_name(session.check(1, 1))
    session.hand_back()  # as at the end of a run
    assert (first["Kick"].sounded, first["Snare"].sounded) == (False, True)
    second = by_name(seeded(playing(peaks, loop_mode=loop_mode), song).check(2, 1))
    assert second["Kick"].sounded is True


def test_a_bar_over_before_the_first_meter_reading_is_unknown(song, playing):
    control = playing({1: 0.5}, loop_mode=1)
    control.handlers.update(bars(96, per_bar=0.25))
    control.fl.step = 12  # the first reading would be at tick 24, in the next bar
    with pytest.raises(errors.ToolError, match="Which channels sound in bars 1-1 is unknown") as exc:
        seeded(control, song).check(1, 1)
    assert not exc.value.retryable and not control.fl.playing


def test_one_meter_reading_just_inside_a_short_bar_counts(song, playing):
    control = playing({1: 0.5}, loop_mode=1)
    control.handlers.update(bars(96, per_bar=0.25))
    control.fl.step = 11
    assert by_name(seeded(control, song).check(1, 1))["Kick"].sounded is True


def test_a_song_that_ends_inside_the_bars_is_heard_to_its_end(song, playing):
    control = playing({1: hit(1500), 4: hit(0)}, loop_mode=1)
    ch = by_name(seeded(control, song).check(4, 2))
    assert (ch["Kick"].sounded, ch["Snare"].sounded) == (True, False)  # not the song starting over


@pytest.mark.parametrize("moved_to", [None, 0])
def test_fl_stopped_or_moved_partway_leaves_the_bars_unknown(moved_to, song, playing):
    """What nobody heard is not reported as silent (#501)."""
    control = playing({1: 0.5}, loop_mode=1)
    session = seeded(control, song)

    def touched(args):
        if (control.fl.pos or 0) > 600:
            control.fl.playing, control.fl.pos = moved_to is not None, 0
        return flmcp._job_status(args, {})

    control.handlers["ctl.job"] = touched
    with pytest.raises(errors.ToolError, match="FL stopped or moved before bars 2-3 had played") as excinfo:
        session.check(2, 2)
    assert "Which channels sound in bars 2-3 is unknown" in excinfo.value.message
    assert excinfo.value.retryable is True and control.fl.playing is False


def test_fl_that_never_plays_is_an_error_not_silence(song, playing):
    control = playing({1: 0.5})
    control.fl.starts = False
    with pytest.raises(errors.ToolError, match="is unknown"):
        seeded(control, song).check(1, 1)


def test_a_song_that_slows_down_is_heard_to_the_end(song, playing):
    """Tempo automation: the bars take as long as FL's playhead takes, not the tempo read first."""
    control = playing({1: hit(1440)}, loop_mode=1)
    session = seeded(control, song)
    control.fl.step = 1
    assert by_name(session.check(1, 4))["Kick"].sounded is True


def test_fl_that_stops_answering_partway_is_told_to_stop_and_the_bars_are_unknown(song, playing):
    control = playing({1: 0.5})
    lost = iter([BUSY])

    def job(args):
        if control.fl.playing and (busy := next(lost, None)):
            raise busy
        return flmcp._job_status(args, {})

    control.handlers["ctl.job"] = job
    with pytest.raises(errors.ToolError, match="Which channels sound in bars 1-2 is unknown") as excinfo:
        seeded(control, song).check(1, 2)
    assert "stopped answering during the meter check of bars 1-2" in excinfo.value.message
    assert "ctl.cancel" in control.ops() and control.fl.playing is False


@pytest.mark.parametrize("answer", [None, [[1, 0.5]], [[0, "loud"]]])
def test_malformed_meter_peaks_are_an_error(answer, song, playing):
    control = playing({1: 0.5})
    control.handlers["ctl.job"] = lambda args: flmcp._job_status(args, {}) | {"peaks": answer}
    with pytest.raises(errors.ToolError) as excinfo:
        seeded(control, song).check(1, 1)
    assert excinfo.value.category == "fl_api_error"


def test_nothing_plays_until_fl_answers(song, playing):
    control = playing({1: 0.5})
    control.handlers["ping"] = lambda args: (_ for _ in ()).throw(BUSY) if "state.snapshot" in control.ops() else "pong"
    with pytest.raises(errors.ToolError, match="nothing was played") as excinfo:
        seeded(control, song).check(1, 1)

    assert excinfo.value.retryable is True
    assert "ctl.record" not in control.ops()


def test_an_older_controller_is_refused_before_fl_plays(song, playing):
    control = playing({1: 0.5})
    control.hello = HELLO.model_copy(update={"script_ver": "0.2.4", "script_build": None})
    with pytest.raises(errors.ToolError) as excinfo:
        seeded(control, song).check(1, 1)

    assert "controller script from another release" in excinfo.value.message
    assert "fl-mcp-install" in excinfo.value.fix
    assert "ctl.record" not in control.ops()


def test_check_stops_a_playing_song_first_and_lets_its_meters_fall(song, playing):
    control = playing({1: 0.5}, playing=True)
    seeded(control, song).check(1, 1)

    ops = control.ops()
    assert ops.index("transport.stop") < ops.index("ctl.record")
    assert control.fl.playing is False


@pytest.mark.parametrize(("start_bar", "bars"), [(0, 2), (1, 0), (1, 9), (True, 2)])
def test_check_refuses_bad_spans_before_playing(start_bar, bars, song, playing):
    control = playing({})
    with pytest.raises(errors.ToolError) as excinfo:
        seeded(control, song).check(start_bar, bars)
    assert excinfo.value.category == "invalid_argument"
    assert "ctl.record" not in control.ops()


def test_check_past_the_end_of_the_pattern_names_its_length(song, playing):
    control = playing({})
    with pytest.raises(errors.ToolError) as excinfo:
        seeded(control, song).check(5, 1)
    assert "pattern 1 is 4 bars long; start at bar 1 to 4" in excinfo.value.message
    assert "ctl.record" not in control.ops()


def test_check_in_song_mode_with_an_empty_playlist_says_nothing_would_play(song, playing):
    control = playing({}, loop_mode=1, song_last_tick=0)
    with pytest.raises(errors.ToolError) as excinfo:
        seeded(control, song).check(1, 2)
    assert excinfo.value.message == "FL is in song mode and its playlist is empty, so nothing would play."
    assert "ctl.record" not in control.ops()


def test_check_in_song_mode_reads_which_patterns_play_from_the_playlist(song, playing):
    """The template's playlist holds pattern 1 for its first four bars, so bars
    5-6 play nothing on the playlist: every silent channel says so."""
    control = playing({}, loop_mode=1, song_last_tick=3071)
    result = seeded(control, song).check(5, 2)

    assert {c.reason for c in result.channels if c.name != "Clap"} == {"it has no notes in bars 5-6"}
    assert result.summary.startswith("0 of 7 channels sounded in bars 5-6; the master stayed silent.")


def test_a_check_that_hears_tracks_but_a_silent_master_says_nothing_reaches_the_mix(song, playing):
    control = playing({1: 0.5})
    result = seeded(control, song).check(1, 1)
    assert by_name(result)["Kick"].sounded is True
    assert result.master_peak_dbfs is None
    assert "nothing reaches the master" in result.summary


def test_without_the_song_fl_opened_no_channel_is_called_silent_on_the_note_record(playing):
    """The note record is only half the picture without the song FL opened, so
    the meters alone decide: a sounding shared track is not pinned on anyone."""
    control = playing({5: 0.25})
    ch = by_name(seeded(control, None).check(1, 2))
    assert ch["HiHat"].reason == "it made no sound; check its instrument and levels"
    assert ch["Bass"].sounded is True and ch["Sub"].sounded is True


def test_a_note_in_a_looping_pattern_counts_on_every_pass():
    note = Note(key=60, start=3, length=0.5)  # the last beat of a one-bar pattern
    assert overlaps_looped(note, start=4, end=8, length=4)  # second pass
    assert not overlaps_looped(note, start=0, end=3, length=4)
    held = Note(key=60, start=3, length=2)  # rings into the next bar
    assert overlaps_looped(held, start=4, end=4.5, length=8)


def test_a_check_after_fl_stopped_answering_says_it_may_be_frozen():
    """Issue #290: an FL that answered and then froze is named as such, not as still starting."""
    session, _ = make_session(control=FakeControl(hello=None))
    session.link.stopped_answering = True
    session.link.hello = lambda: None

    with pytest.raises(errors.ToolError, match="stopped answering") as excinfo:
        session.check(1, 2)
    assert excinfo.value.retryable is False
