"""Patterns, their clips in the song, and automation, live through FL's recording.

The controller is scripted with the answers FL 2026 gave live (controller API 45,
docs/research/arrangement-automation-live-2026-11-09.md): findFirstNextEmptyPat selects the
next empty pattern, clonePattern copies into a chosen one, a recording job reports how many
values FL took, and FL adds a pattern's clip only before that pattern's first clip. Each test
names the rule it holds: results are FL's readback, nothing is recorded before an argument is
known good, and automation is accepted only when FL plays it back as asked.
"""

from __future__ import annotations

import itertools
import shutil
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from session_fakes import HELLO, FakeControl, bars, live_untargeted_bridge, make_session, snapshot_answer

from fl_mcp import budget, errors, flp, scene, sdk
from fl_mcp.actions import ActionLog
from fl_mcp.schemas import AutomationPoint, Note, PatternInfo, PlacedClip, Target
from fl_mcp.session import WriteRejected
from fl_mcp.session import arrangement as arrangement_mod
from fl_mcp.session.notes import all_notes
from fl_mcp.template import template_path

pytestmark = pytest.mark.usefixtures("known_install")

PPQ = 96
CHANNELS = ["Kick", "Bass", "Lead", "Pad"]
LEAD_PARAMS = ["Volume", "Filter cutoff", "Filter resonance"]


class FakeSong:
    """FL's patterns, recording jobs and playback as the controller answers them."""

    def __init__(self) -> None:
        self.names = {1: "Pattern 1"}  # the template's pattern 1, already in the song
        self.lengths = {1: 16}  # 16th steps
        self.selected = 1
        self.jobs: list[dict[str, Any]] = []
        self.active: dict[int, list[int]] = {}  # start tick -> tracks FL reports playing there
        self.new_tracks: tuple[int, ...] = ()
        self.first_note = 0.0  # beats into a clip: FL reports its track only as that note sounds
        self.events = 3
        self.playback_offset = 0.0
        self.playback_lag = 0  # ticks: FL plays the value it recorded this much earlier
        self.gaps: list[int] = []  # the recording's widest step per span of the take, as the controller reports
        self.flat: float | None = None  # FL plays this value back, whatever was recorded
        self.fail: str | None = None

    def default(self, n: int) -> bool:
        """Empty and unchanged: never named or given notes."""
        return n not in self.names

    def status(self, args: list[Any]) -> dict[str, Any]:
        spec = self.jobs[-1]
        status = {"id": len(self.jobs), "phase": "failed" if self.fail else "done", "error": self.fail}
        if spec["mode"] == "record":
            self.active.setdefault(spec["start"], []).extend(self.new_tracks)
            status["events"] = self.events
            status["gaps"] = list(self.gaps)
            return status
        status["tracks"] = [
            track for clip, tracks in self.active.items() for track in tracks
            if spec["start"] - PPQ // 10 <= clip + self.first_note * PPQ <= spec["start"] + spec["length"] + PPQ // 4
        ]
        record = next((j for j in reversed(self.jobs) if j["mode"] == "record" and j["start"] == spec["start"]), None)
        rows = []
        if record and spec.get("target"):
            points = record["points"]
            for tick in range(spec["start"], spec["start"] + spec["length"], 24):
                at = max(0, tick - spec["start"] - self.playback_lag)
                value = _line(points, at) if self.flat is None else self.flat
                rows.append([tick, value + self.playback_offset])
        status["rows"] = rows
        return status

    def handlers(self) -> dict[str, Any]:
        def next_empty(args):
            self.selected = next(n for n in range(1, 1000) if self.default(n))

        def clone(args):
            source, dest = args
            self.lengths[dest] = self.lengths[source]
            self.names[dest] = f"{self.names[source]} #2"

        def rename(args):
            number, name = args
            self.names[number] = name

        def start(args):
            self.jobs.append(dict(args[0]))
            return {"job": len(self.jobs)}

        return {
            "state.snapshot": lambda args: snapshot_answer(CHANNELS),
            "mixer.getCurrentTempo": lambda args: 120000,
            "general.getRecPPQ": lambda args: PPQ,
            **bars(PPQ),
            "patterns.patternMax": lambda args: 999,
            "patterns.patternCount": lambda args: len(self.lengths),
            "patterns.patternNumber": lambda args: self.selected,
            "patterns.findFirstNextEmptyPat": next_empty,
            "patterns.isPatternDefault": lambda args: self.default(args[0]),
            "patterns.getPatternName": lambda args: self.names.get(args[0], f"Pattern {args[0]}"),
            "patterns.getPatternLength": lambda args: self.lengths.get(args[0], 16),
            "patterns.setPatternName": rename,
            "patterns.clonePattern": clone,
            "plugins.getParamCount": lambda args: len(LEAD_PARAMS) if args[0] == 2 else 0,
            "plugins.getParamName": lambda args: LEAD_PARAMS[args[0]],
            "plugins.getParamValue": lambda args: 0.5,
            "channels.getChannelName": lambda args: CHANNELS[args[0]],
            "mixer.trackCount": lambda args: 8,
            "mixer.isTrackPluginValid": lambda args: tuple(args) == (3, 0),
            "plugins.getPluginName": lambda args: "Fruity Filter",
            "ctl.record": start,
            "ctl.job": self.status,
        }


def _line(points: list[list[float]], tick: float) -> float:
    for (t0, v0), (t1, v1) in itertools.pairwise(points):
        if tick <= t1:
            return v0 + (v1 - v0) * (tick - t0) / (t1 - t0)
    return points[-1][1]


@pytest.fixture
def song(monkeypatch, tmp_path):
    monkeypatch.setattr(arrangement_mod, "require_record_question_off", lambda version: None)
    fake = FakeSong()
    control = FakeControl(hello=HELLO, handlers=fake.handlers())
    project = tmp_path / "opened.flp"
    shutil.copyfile(template_path(), project)  # a readable song
    monkeypatch.setattr(scene, "clips_from_project", lambda _: [])  # with an empty playlist
    live_untargeted_bridge(monkeypatch, tmp_path)
    session, _ = make_session(control=control, project=project)
    return fake, session, control


def records(fake: FakeSong) -> list[dict[str, Any]]:
    return [j for j in fake.jobs if j["mode"] == "record"]


# -- patterns -------------------------------------------------------------------------


def test_a_new_pattern_is_fls_next_empty_one_named_as_asked(song):
    fake, session, _ = song

    made = session.new_pattern("Drop")

    assert made == PatternInfo(number=2, name="Drop", beats=4.0)
    assert fake.names[2] == "Drop"


def test_a_copy_holds_the_source_and_its_own_name(song):
    fake, session, control = song
    fake.names[2], fake.lengths[2] = "Verse", 32

    made = session.new_pattern("Verse 2", copy_of="Verse")

    assert made == PatternInfo(number=3, name="Verse 2", beats=8.0)
    assert ("patterns.clonePattern", [2, 3]) in control.calls


def test_an_overlong_name_is_refused_before_any_pattern_is_touched(song):
    fake, session, control = song

    with pytest.raises(errors.ToolError, match="1 to 64 characters"):
        session.new_pattern("x" * 65)
    assert not [op for op, _ in control.calls if op.startswith("patterns.find")]


def test_a_rename_fl_does_not_keep_raises_with_what_fl_shows(song):
    fake, session, control = song
    control.handlers["patterns.setPatternName"] = lambda args: None

    with pytest.raises(WriteRejected, match="named pattern 1 'Pattern 1', not 'Intro'"):
        session.rename_pattern(1, "Intro")


# -- placing clips ----------------------------------------------------------------------


def test_a_patterns_clips_go_in_from_the_last_bar_back(song):
    # FL adds a pattern's clip only before its first clip (live), so 17 must go in before 1.
    fake, session, _ = song
    fake.names[2], fake.lengths[2] = "Chorus", 32
    fake.new_tracks = (6,)

    clips = session.place("Chorus", [1, 17])

    assert [j["start"] for j in records(fake)] == [16 * 4 * PPQ, 0]
    assert [c.bar for c in clips] == [1, 17]
    assert all(j["target"] == {"kind": "bridge"} and j.get("points") is None for j in records(fake))


def test_a_bar_after_the_patterns_first_clip_is_refused_before_anything_records(song):
    fake, session, _ = song
    fake.names[2], fake.lengths[2] = "Chorus", 32
    fake.new_tracks = (6,)
    session.place("Chorus", [9])
    before = len(fake.jobs)

    with pytest.raises(errors.ToolError, match="clip only before its first one") as raised:
        session.place("Chorus", [13, 25])
    assert "copy_of=2" in raised.value.fix
    assert len(fake.jobs) == before


def test_a_clips_track_is_the_one_fl_newly_reports_playing(song):
    fake, session, _ = song
    fake.names[2], fake.lengths[2] = "Chorus", 32
    start = 8 * 4 * PPQ
    fake.active[start] = [1]  # FL already plays track 1 at bar 9

    fake.new_tracks = (5,)

    (clip,) = session.place("Chorus", [9])

    assert clip == PlacedClip(pattern=2, name="Chorus", bar=9, beats=8.0, track=5)
    assert session._placed == [(clip, 32)], "the playlist read adds what FL added this session"


def test_a_partial_placement_identifies_earlier_bars_and_does_not_invite_replay(song):
    fake, session, control = song
    fake.new_tracks = (6,)

    def status(args):
        if len(records(fake)) == 2:
            fake.events = 0
        return fake.status(args)

    control.handlers["ctl.job"] = status
    with pytest.raises(errors.ToolError) as refused:
        session.place(1, [3, 5, 9])
    assert not refused.value.retryable and "fl.playlist" in refused.value.fix
    assert "bar 5" in refused.value.message and "9" in refused.value.message
    assert [c.bar for c, _ in session._placed] == [9]
    assert len(records(fake)) == 2


def test_lost_playback_after_recording_leaves_the_clip_unconfirmed(song):
    fake, session, control = song

    def status(args):
        if records(fake) and fake.jobs[-1]["mode"] == "play":
            raise errors.control_plane_unavailable("ctl.job", 1)
        return fake.status(args)

    control.handlers["ctl.job"] = status
    control.handlers["ctl.cancel"] = lambda args: None
    with pytest.raises(WriteRejected) as refused:
        session.place(1, [9])
    assert not refused.value.retryable
    assert session._placed == []
    assert_unconfirmed_at_bar_9(session)


def assert_unconfirmed_at_bar_9(session):
    """FL may have the clip, so no read says the bar is empty until FL saves the song."""
    (clip,) = session.playlist()
    assert (clip.pattern, clip.start, clip.confirmed) == (1, 32.0, False)
    start, unchecked = session.first_clip_beat(1)
    assert start is None and "bar 9 was never confirmed" in unchecked, "and it does not refuse a retry"
    session.project.write_bytes(session.project.read_bytes() + b"\0")
    session.control.saves += 1
    session.control.report()
    assert session.playlist() == [], "the saved file says what the song holds"


@pytest.mark.parametrize(("stage", "value"), [
    ("before", None), ("before", "1"), ("after", [True]), ("after", [0]),
    ("record", False), ("record", -1), ("record", "1"),
])
def test_placement_needs_valid_playback_and_event_evidence(song, stage, value):
    fake, session, control = song
    fake.new_tracks = (3,)

    def status(args):
        actual = fake.status(args)
        phase = "record" if fake.jobs[-1]["mode"] == "record" else "after" if records(fake) else "before"
        if stage == phase:
            actual["events" if phase == "record" else "tracks"] = value
        return actual

    control.handlers["ctl.job"] = status
    with pytest.raises(WriteRejected) as refused:
        session.place(1, [5])
    assert not refused.value.retryable
    assert len(records(fake)) == int(stage != "before")
    assert session._placed == []
    assert [c.confirmed for c in session.playlist()] == [False] * (stage != "before")


def test_a_placement_fl_recorded_nothing_for_raises(song):
    fake, session, _ = song
    fake.names[2], fake.lengths[2] = "Chorus", 32
    fake.events = 0

    with pytest.raises(WriteRejected, match="recorded nothing at bar 5"):
        session.place("Chorus", [5])
    assert session.playlist() == [], "FL recorded nothing, so it added nothing"


def test_a_job_fl_stops_raises_its_reason(song):
    fake, session, _ = song
    fake.names[2], fake.lengths[2] = "Chorus", 32
    fake.fail = "FL did not arm recording"

    with pytest.raises(WriteRejected, match="FL did not arm recording"):
        session.place("Chorus", [5])


@pytest.mark.parametrize("job", [None, True, 0])
def test_recording_cannot_succeed_with_a_missing_or_invalid_receipt(song, job):
    _, session, control = song
    control.handlers["ctl.record"] = lambda _: {"job": job}
    control.handlers["ctl.job"] = lambda _: {"id": job, "phase": "done", "events": 1}
    control.handlers["ctl.cancel"] = lambda _: None
    with pytest.raises(WriteRejected, match="job number") as refused:
        session.place(1, [1])
    assert not refused.value.retryable and session.first_clip_beat(1)[0] is None
    assert [op for op, _ in control.calls].count("ctl.cancel") == 1


def test_a_job_whose_status_fl_stops_answering_is_cancelled(song):
    """The engine gives up on a job it can no longer follow and asks the controller to stop
    it, so FL is not left recording after the call failed (#328 review)."""
    fake, session, control = song
    fake.names[2], fake.lengths[2] = "Chorus", 32

    def silent(args):
        raise errors.ToolError("control_plane_unavailable", "FL Studio is busy and did not answer in time.", "Retry.")

    control.handlers["ctl.job"] = silent
    control.handlers["ctl.cancel"] = lambda args: None

    with pytest.raises(WriteRejected, match="stopped answering during") as failure:
        session.place("Chorus", [5])
    assert not failure.value.retryable and "may be in the song" in failure.value.fix
    assert [op for op, _ in control.calls].count("ctl.cancel") == 1


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_placing_refuses_while_fl_would_ask_what_to_record(monkeypatch, platform):
    # The question is modal: a recording started under it waits for a person.
    import fl_mcp.fl.install as install

    # Exercise the record-question path without changing the installation under the session.
    monkeypatch.setattr(arrangement_mod, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(install, "fl_settings", lambda section, major: {})
    fake = FakeSong()
    fake.names[2], fake.lengths[2] = "Chorus", 32
    session, _ = make_session(control=FakeControl(hello=HELLO, handlers=fake.handlers()))

    with pytest.raises(errors.ToolError, match="asks what to record") as raised:
        session.place("Chorus", [5])
    assert "Don't show this in the future" in raised.value.fix
    assert fake.jobs == []


def test_placing_reads_the_record_question_of_the_fl_being_controlled(monkeypatch):
    """Issue #479: the newest installed FL had answered its question; the older one running had not."""
    import fl_mcp.fl.install as install

    monkeypatch.setattr(arrangement_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(install, "sys", SimpleNamespace(platform="win32"))
    keys = {r"Software\Image-Line\FL Studio 26\RMC": {"PopupRec": "1"}}
    monkeypatch.setattr(install, "CurrentUserRegistry", lambda: SimpleNamespace(values=lambda path: keys.get(path, {})))
    fake = FakeSong()
    fake.names[2], fake.lengths[2] = "Chorus", 32
    older = HELLO.model_copy(update={"fl_version": (25, 2, 5, 5319)})
    session, _ = make_session(control=FakeControl(hello=older, handlers=fake.handlers()))

    with pytest.raises(errors.ToolError, match="asks what to record"):
        session.place("Chorus", [5])
    assert fake.jobs == []

    keys[r"Software\Image-Line\FL Studio 25\DSTITF"] = {"PopupRec": "1"}  # where FL 2025 writes the answer
    arrangement_mod.require_record_question_off((25, 2, 5, 5319))


# -- automation -------------------------------------------------------------------------


SWEEP = [AutomationPoint(position=0, value=0.1), AutomationPoint(position=16, value=0.9)]


def test_automation_records_into_the_pattern_it_is_given(song):
    fake, session, _ = song

    take = session.automate(SWEEP, bar=13, pattern=session.new_pattern("Lead Filter cutoff").number, param="cutoff", channel=2)

    (job,) = records(fake)
    assert job["target"] == {"kind": "channel", "channel": 2, "param": 1}
    assert job["start"] == 12 * 4 * PPQ and job["length"] == 16 * PPQ
    assert job["points"] == [[0, 0.1], [16 * PPQ, 0.9]]
    assert take.target == "Lead Filter cutoff" and take.pattern.name == "Lead Filter cutoff"
    assert take.max_error < 1e-9 and take.points[0].value == pytest.approx(0.1)


def test_automation_fl_plays_back_away_from_the_line_raises(song):
    fake, session, _ = song
    fake.playback_offset = 0.1

    with pytest.raises(WriteRejected, match=r"up to 0\.10 away"):
        session.automate(SWEEP, bar=13, pattern=session.new_pattern("Take").number, param="volume", channel=1)


def test_automation_that_would_not_fit_in_the_run_is_refused_before_anything_is_recorded(song):
    """#333: it plays twice in real time, so 16 beats at 120 BPM hold FL for 16 s."""
    fake, session, _ = song

    number = session.new_pattern("Take").number
    with budget.serving(budget.RunBudget.starting_now(10.0)), pytest.raises(errors.ToolError) as refused:
        session.automate(SWEEP, bar=13, pattern=number, param="cutoff", channel=2)

    assert refused.value.category == "run_budget_exceeded"
    assert "takes about 16 s" in refused.value.message
    assert fake.jobs == []


PUMP = [
    AutomationPoint(position=b + x, value=v) for b in range(4) for x, v in ((0, 0.25), (0.35, 0.8), (0.98, 0.8))
]


def test_a_dip_on_each_kick_passes_within_one_recording_step(song):
    """FL plays a recorded value until the next tick's, so where a pumping dip falls or
    recovers steeply its playback trails the line by up to one recording step: live, 0.55
    off at the exact position (fl-mcp-03, 2026-11-10). Within the step it matches."""
    fake, session, _ = song
    fake.playback_lag = 4  # ticks, about one OnIdle tick at 120 BPM
    fake.gaps = [4] * 64

    take = session.automate(PUMP, bar=1, pattern=session.new_pattern("Take").number, param="volume", mixer_track=3)

    assert take.max_error < 0.01  # the points reach FL in whole ticks


def test_a_dip_played_back_later_than_the_recording_step_raises(song):
    fake, session, _ = song
    fake.gaps, fake.playback_lag = [4] * 64, 12

    with pytest.raises(WriteRejected, match="away from the values asked for"):
        session.automate(PUMP, bar=1, pattern=session.new_pattern("Take").number, param="volume", mixer_track=3)


def test_spans_shorter_than_a_step_use_the_step_that_ended_after_them(song):
    """A short take has spans shorter than one idle tick, so most spans hold no step; each read
    still allows the step that covers it."""
    fake, session, _ = song
    fake.playback_lag = 4
    fake.gaps = [4 if i % 3 == 2 else 0 for i in range(64)]

    take = session.automate(PUMP, bar=1, pattern=session.new_pattern("Take").number, param="volume", mixer_track=3)

    assert take.max_error < 0.01


def test_one_slow_tick_widens_the_check_only_where_it_happened(song):
    """A playback that never moved (nothing recorded) must fail even when one idle tick of the
    recording was slow: a step as wide as the dip's release, allowed everywhere, would let a
    flat line pass (review of #325)."""
    fake, session, _ = song
    fake.gaps = [4] * 64
    fake.gaps[0] = 2 * PPQ
    fake.flat = 0.8

    with pytest.raises(WriteRejected, match="away from the values asked for"):
        session.automate(PUMP, bar=1, pattern=session.new_pattern("Take").number, param="volume", mixer_track=3)


def test_automation_batches_the_parameter_search_on_a_large_instrument(song):
    fake, session, control = song
    control.handlers["plugins.getParamCount"] = lambda _: 597
    control.handlers["plugins.getParamName"] = lambda args: f"Band {args[0]}"
    session.automate(SWEEP, bar=1, pattern=session.new_pattern("Take").number, param="Band 596", channel=2)
    assert records(fake)[0]["target"]["param"] == 596
    ops = [op for op, _ in control.calls]
    assert ops.count("state.plugin_params") == 1
    assert ops.count("plugins.getParamName") <= 1


def test_automation_rejects_an_effect_swapped_during_lookup(song):
    fake, session, control = song
    number = session.new_pattern("Take").number
    control.handlers["plugins.getParamCount"] = lambda _: 3

    def swap(args):
        control.handlers["plugins.getPluginName"] = lambda _: "Another plugin"
        return LEAD_PARAMS[args[0]]

    control.handlers["plugins.getParamName"] = swap
    with pytest.raises(errors.ToolError, match="Another plugin"):
        session.automate(SWEEP, bar=1, pattern=number, param="cutoff", mixer_track=3, slot=0)
    assert not records(fake)


@pytest.mark.parametrize("action", ["place", "automate", "rename", "copy", "resolve", "clear"])
def test_an_old_pattern_handle_cannot_target_another_pattern(song, action):
    fake, session, control = song
    fl = sdk.FL(session)
    pattern = fl.new_pattern("Verse")
    fake.names[pattern.number] = "Chorus"
    with pytest.raises(ValueError, match="frozen"):
        pattern.name = "Chorus"
    with pytest.raises(errors.ToolError, match="Chorus"):
        if action == "place":
            pattern.place(1)
        elif action == "automate":
            pattern.automate(SWEEP, bar=1, channel=1)
        elif action == "copy":
            fl.new_pattern("Extra", copy_of=pattern)
        elif action == "resolve":
            fl.pattern(pattern)
        elif action == "clear":
            pattern.clear()
        else:
            pattern.rename("Intro")
    assert not any(op == "patterns.clonePattern" for op, _ in control.calls)
    assert not fake.jobs and fake.names[pattern.number] == "Chorus"


def test_automation_rechecks_the_bound_pattern_after_lookup(song):
    fake, session, control = song
    pattern = sdk.FL(session).new_pattern("Verse")

    def switch(_):
        fake.names[pattern.number] = "Chorus"
        return PPQ

    control.handlers["general.getRecPPQ"] = switch
    with pytest.raises(errors.ToolError, match="Chorus") as refused:
        pattern.automate(SWEEP, bar=1, channel=1)
    assert refused.value.category == "unknown_target" and not fake.jobs


def test_an_effect_parameter_is_found_on_its_mixer_slot(song):
    fake, session, control = song
    filter_params = ["Mix", "Cutoff freq", "Resonance"]
    control.handlers["plugins.getParamCount"] = lambda args: 3
    control.handlers["plugins.getParamName"] = lambda args: filter_params[args[0]]

    take = session.automate(SWEEP, bar=1, pattern=session.new_pattern("Take").number, param="cutoff", mixer_track=3, slot=0)

    assert records(fake)[0]["target"] == {"kind": "effect", "track": 3, "slot": 0, "param": 1}
    assert take.target == "Fruity Filter Cutoff freq on mixer track 3"


def test_automation_needs_exactly_one_control_owner(song):
    _, session, _ = song

    with pytest.raises(errors.ToolError, match="exactly one of channel and mixer_track"):
        session.automate(SWEEP, bar=1, pattern=session.new_pattern("Take").number, param="volume")
    with pytest.raises(errors.ToolError, match='"volume" or "pan"'):
        session.automate(SWEEP, bar=1, pattern=session.new_pattern("Take").number, param="cutoff", mixer_track=3)


def test_automating_a_pattern_again_must_start_where_its_clip_does(song):
    fake, session, _ = song
    first = session.automate(SWEEP, bar=13, pattern=session.new_pattern("Take").number, param="volume", channel=1)

    again = session.automate(SWEEP, bar=13, param="volume", channel=1, pattern=first.pattern.number)
    assert again.pattern.number == first.pattern.number
    with pytest.raises(errors.ToolError, match="starts at bar 13, not bar 17"):
        session.automate(SWEEP, bar=17, param="volume", channel=1, pattern=first.pattern.number)


def test_a_new_pattern_automates_itself_and_again_over_the_same_bar(song):
    fake, session, _ = song
    fl = sdk.FL(session)
    first = fl.new_pattern("Filter sweep").automate(SWEEP, bar=13, param="volume", channel="Bass")

    again = fl.pattern(first.pattern.number).automate(SWEEP, bar=13, param="volume", channel="Bass")
    assert again.pattern.number == first.pattern.number


def test_recorded_events_alone_cannot_confirm_a_placement(song):
    fake, session, _ = song
    fake.new_tracks = ()

    with pytest.raises(errors.ToolError, match="played no new clip of Pattern 1 at bar 9"):
        session.place(1, [9])
    assert session._placed == []
    assert_unconfirmed_at_bar_9(session)


def test_a_trial_save_does_not_say_whether_an_unconfirmed_clip_is_there(song, monkeypatch):
    _, session, _ = song
    with pytest.raises(WriteRejected):
        session.place(1, [9])
    read = flp.read
    monkeypatch.setattr(flp, "read", lambda path, **given: replace(read(path, **given), trial_saved=True))
    session.project.write_bytes(session.project.read_bytes() + b"\0")

    assert [c.bar for c, _ in session.unconfirmed_clips()] == [9]


def test_a_clip_confirmed_on_a_retry_is_listed_once(song):
    fake, session, _ = song
    with pytest.raises(WriteRejected):
        session.place(1, [9])
    fake.new_tracks = (5,)

    session.place(1, [9])

    assert [(c.start, c.track, c.confirmed) for c in session.playlist()] == [(32.0, 5, True)]


def test_a_clip_heard_on_two_new_tracks_has_no_track(song):
    fake, session, _ = song
    fake.new_tracks = (2, 5)

    assert session.place(1, [9])[0].track is None


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("first_note", [0.0, 0.1, 1.0, 2.5, 3.75])
def test_a_clip_is_confirmed_wherever_its_first_note_falls(song, first_note, known):
    """Notes fl does not know are not notes at the start of the clip."""
    fake, session, control = song
    fake.new_tracks, fake.first_note = (5,), first_note
    if known:
        session.store.record_write(
            Target(pattern=1, channel=1), [], [Note(key=48, start=first_note, length=0.25)], "replace", "bridge", 1,
            revision=session.live.file.revision(),
        )
    else:
        control.handlers["state.undo_probe"] = lambda args: {"clean": False}  # since the file, and not by fl
        session.live.forget()
        with pytest.raises(errors.NotePlaneUnavailable):
            all_notes(session, patterns={1})

    assert session.place(1, [9])[0].track == 5
    end = (8 * 4 + 4) * PPQ
    assert all(j["start"] + j["length"] <= end for j in fake.jobs if j["mode"] == "play"), "the clip can be the song's last"


def test_the_action_sentences_say_what_fl_now_has(song):
    fake, session, _ = song
    fake.new_tracks = (5,)
    fake.names[2], fake.lengths[2] = "Chorus", 32
    log = ActionLog(track_name=session.track_name)

    log.called("place", {"pattern": "Chorus", "bars": [1, 9]}, session.place("Chorus", [1, 9]))
    log.called("automate", {}, session.automate(SWEEP, bar=13, pattern=session.new_pattern("Take").number, param="volume", channel=1))

    assert log.sentences() == [
        "Placed Chorus in the song at bars 1, 9",
        "Automated Bass volume over bars 13-16 in pattern 3",
    ]


def test_a_song_whose_clips_cannot_be_read_still_takes_a_clip_and_says_so(song):
    fake, session, _ = song
    fake.new_tracks = (5,)
    session.project.write_bytes(b"torn")
    log = ActionLog(track_name=session.track_name)

    (clip,) = session.place(1, [3])
    log.called("place", {"pattern": 1, "bars": [3]}, [clip])

    assert clip.track == 5 and "clips are unknown" in clip.unchecked
    assert log.sentences()[1].startswith("Earlier clips of this pattern could not be checked.")


# -- the SDK's arguments ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("points", "why"),
    [
        ([{"position": 1, "value": 0.1}, {"position": 4, "value": 0.9}], "first point is at beat 0"),
        ([{"position": 0, "value": 0.1}, {"position": 0, "value": 0.9}], "positions must increase"),
        ([{"position": 0, "value": 0.1}, {"position": 4, "value": 0.9, "tension": 0.5}], "straight lines"),
        ([{"position": 0, "value": 0.1}], "at least 2"),
    ],
)
def test_automation_points_are_checked_before_fl_records_anything(song, points, why):
    fake, session, _ = song

    with pytest.raises(errors.ToolError, match=why):
        sdk.FL(session).pattern(1).automate(points, bar=5, channel="Bass")
    assert fake.jobs == []


def test_place_takes_one_bar_or_several(song):
    fake, session, _ = song
    fake.names[2], fake.lengths[2] = "Chorus", 32
    fake.new_tracks = (6,)
    fl = sdk.FL(session)

    assert [c.bar for c in fl.pattern("Chorus").place(25)] == [25]
    with pytest.raises(errors.ToolError, match="greater than or equal to 1"):
        fl.pattern("Chorus").place([0])


def test_stems_and_meters_hear_the_clips_placed_this_session(song, monkeypatch, tmp_path):
    # A take's stems of an arranged build found "no channel has notes": the check read
    # only the song FL opened, not the clips placed since.
    from fl_mcp.schemas import Note, PlaylistClip, SessionState
    from fl_mcp.session import controls

    fake, session, control = song
    control.handlers.update({"transport.getLoopMode": lambda args: 1, "transport.getSongLength": lambda args: 32 * 4 * PPQ})
    session.project = tmp_path / "song.flp"
    session.project.write_bytes(b"")
    monkeypatch.setattr(type(session), "playlist", lambda self: [PlaylistClip(track=None, start=64.0, length=16.0, pattern=3)])
    monkeypatch.setattr(type(session), "all_notes", lambda self: {(3, 1): [Note(40, 0, 1)]})
    state = SessionState(ppq=PPQ, channels=[c for c in session.channel_names()])

    heard = controls.playing_notes(session, state, 64.0, 80.0, "fl.render")

    assert heard == {0: False, 1: True, 2: False, 3: False}
