"""Note writes on a real song file: receipts, revision checks and what later reads return.

FL is faked as the Bridge's notes plus a save that writes them to the song. The
Bridge's own checks, target selection and failures live in test_session_bridge.py.
"""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import replace
from pathlib import Path

import flpkit
import pytest
from session_fakes import (
    FIVE_CHANNEL_PROJECT,
    HELLO,
    NOTES,
    TARGET,
    TEMPLATE_CHANNELS,
    FakeControl,
    FakeSpool,
    FakeStore,
    live_untargeted_bridge,
    make_session,
    score_notes,
    snapshot_answer,
    song_note,
)

from fl_mcp import errors, flp, sdk, theory
from fl_mcp.contract import FLLicense
from fl_mcp.kernel import wire
from fl_mcp.schemas import Note, SpoolResponse, Target, WriteResult
from fl_mcp.session import WriteRejected
from fl_mcp.store import file_revision

pytestmark = pytest.mark.usefixtures("known_install")


@pytest.fixture(autouse=True)
def bridge_ticking(monkeypatch, tmp_path):
    live_untargeted_bridge(monkeypatch, tmp_path)


@pytest.fixture()
def project(tmp_path) -> Path:
    """A real copy of the session template (5 channels, no notes)."""
    path = tmp_path / "agent.flp"
    shutil.copyfile(FIVE_CHANNEL_PROJECT, path)
    return path


def keys(notes) -> list[tuple[int, float]]:
    return [(n.key, n.start) for n in notes]


def live_template() -> FakeControl:
    """FL connected on the template song: the track label is FL's live channel name."""
    return FakeControl(hello=HELLO, handlers={"state.snapshot": lambda args: snapshot_answer(TEMPLATE_CHANNELS)})


class SongSpool(FakeSpool):
    """The Bridge on the open song. Its notes reach the song's file only when FL saves."""

    def __init__(self, project: Path, control: FakeControl) -> None:
        super().__init__({
            "ping": SpoolResponse(id=0, ok=True, op="ping"),
            "add_notes": SpoolResponse(id=0, ok=True, op="add_notes"),
            "load_in_channel": SpoolResponse(id=0, ok=True, op="load_in_channel"),
        })
        self.project = project
        self.control = control
        self.selected = {"channel": 0, "pattern": 1}
        self.live: dict[tuple[int, int], list[Note | flp.NoteRecord]] = {}
        self.steps: list[dict[tuple[int, int], list[Note | flp.NoteRecord]]] = []

    def take(self, op, **args):
        if op != "ping":
            self.steps.append(dict(self.live))
            roll = (self.selected["pattern"], self.selected["channel"])
            self.live[roll] = (
                score_notes(args["path"], roll[1]) if op == "load_in_channel" else [*self.live.get(roll, []), *args["notes"]]
            )
        super().take(op, **args)

    def save(self, _args=None) -> None:
        for pattern, channel in {roll for step in [*self.steps, self.live] for roll in step}:
            notes = self.live.get((pattern, channel), [])
            flpkit.write_notes(self.project, notes, channel=channel, pattern=pattern, mode="replace")
        stamp = max(time.time_ns(), self.project.stat().st_mtime_ns + 1_000)  # distinct on a coarse clock
        os.utime(self.project, ns=(stamp, stamp))

    def user_saves(self) -> None:
        self.control.saved(self.save)

    @property
    def edits(self) -> list[str]:
        return [op for op, _ in self.sent if op != "ping"]


def song_session(project: Path, control: FakeControl | None = None, fl_license: FLLicense = FLLicense.LICENSED):
    """A session with FL open on ``project``. On a licensed one each edit saves the song."""
    control = control or live_template()
    spool = SongSpool(project, control)
    selected = spool.selected
    control.handlers = {
        "channels.selectedChannel": lambda args: selected["channel"],
        "channels.selectOneChannel": lambda args: selected.update(channel=args[0]),
        "patterns.jumpToPattern": lambda args: selected.update(pattern=args[0]),
        "patterns.patternNumber": lambda args: selected["pattern"],
        "ctl.save": spool.save,
        **control.handlers,
    }
    session, store = make_session(control=control, transport=spool, project=project, fl_license=fl_license)
    return session, store, spool


def test_a_write_returns_and_records_what_fl_saved(project):
    session, store, spool = song_session(project)

    result = session.write_notes(TARGET, NOTES, "merge")

    assert result == WriteResult(wrote=1, track="808 Kick", pattern=1, mode="merge", total=1)
    assert spool.edits == ["add_notes"]
    (write,) = store.writes
    assert write[0] == TARGET and write[3:] == ("merge", "bridge", spool.ids[-1])
    assert keys(write[2]) == keys(NOTES), "the recorded state is the saved song's readback"


SLID = flp.NoteRecord(  # every setting FL keeps, none at its default
    53, 0, 1, 128 / 127, pan=1, flags=0x4008, fine_pitch=114, u1=3, release=52, midi_channel=0x33, mod_x=77, mod_y=33,
    raw_values=True,
)
BENT = replace(SLID, flags=0x4000, fine_pitch=128, release=77, midi_channel=0x13, mod_y=128)


def song_records(project: Path, channel: int = 0) -> list[flp.NoteRecord]:
    return [n.record for n in flp.read(project).notes_in(1, channel)]


def kernel_track(session, channel: int = 0) -> sdk.Track:
    """A track whose reads and writes cross the kernel's wire, which carries only Note's fields."""
    class Kernel:
        def read_notes(self, *args):
            call = wire.encode_call("read_notes", args, {})
            notes = session.read_notes(**wire.decode_call(wire.parse_from_kernel(wire.encode(call))))
            return [Note(**n.model_dump()) for n in notes]

        def write_notes(self, *args):
            call = wire.encode_call("write_notes", args, {})
            return session.write_notes(**wire.decode_call(wire.parse_from_kernel(wire.encode(call))))

    return sdk.Track(sdk.FL(Kernel()), channel)


@pytest.mark.parametrize("fl_license", [FLLicense.LICENSED, FLLicense.TRIAL])
def test_edited_notes_keep_every_setting_fl_has_for_them(project, fl_license):
    """#490. The two notes look the same to the model, so only their place tells them apart."""
    flpkit.write_notes(project, [SLID, BENT], channel=0, pattern=1, mode="replace")
    session, _, spool = song_session(project, fl_license=fl_license)
    track = kernel_track(session)
    read = track.notes()
    assert read[0] == read[1] and (read[0].velocity, read[0].color) == (1.0, 3)

    edited = theory.transpose(read[::-1], 12)
    edited[0].velocity = 90 / 127
    track.write([*edited, Note(36, 1, 0)], mode="replace")

    session.link.control.saved(spool.save)
    bent, slid = replace(BENT, key=65, velocity=90 / 127), replace(SLID, key=65)
    assert song_records(project) == [bent, slid, flp.NoteRecord(36, 1, 0, 102 / 127)]
    session.live.saved()
    with pytest.raises(WriteRejected, match="changed"):
        track.write(read, mode="replace")
    track.write([*track.notes()[:2], Note(40, 2, 1)], mode="replace")
    spool.save()
    assert song_records(project)[:2] == [bent, slid]


def test_a_note_copied_to_another_roll_gets_fls_defaults(project):
    flpkit.write_notes(project, [SLID], channel=0, pattern=1, mode="replace")
    session, _, _ = song_session(project)
    copied = sdk.Track(sdk.FL(session), 0).notes()
    for mode in ("replace", "merge"):
        sdk.Track(sdk.FL(session), 1).write(copied, mode=mode)
    first = song_records(project, 1)[0]
    assert first == flp.NoteRecord(53, 0, 1, 1.0, pan=1, channel=1, midi_channel=3)
    assert song_records(project) == [SLID]


def test_a_replace_cannot_assign_a_slide_to_the_wrong_duplicate(project):
    flpkit.write_notes(project, [SLID, BENT], channel=0, pattern=1, mode="replace")
    session, _, spool = song_session(project)
    track = kernel_track(session)
    original = track.notes()
    # These look identical across the kernel wire. Their positions select different settings.
    user_saves(spool, BENT, SLID)
    saved = project.read_bytes()
    original[0].key += 1
    with pytest.raises(WriteRejected, match="changed"):
        track.write(original, mode="replace")
    assert not spool.edits and project.read_bytes() == saved


@pytest.mark.parametrize("lost", [
    {"flags": 0x4000}, {"fine_pitch": 120}, {"release": 64}, {"midi_channel": 3}, {"mod_x": 128}, {"mod_y": 128},
])
def test_a_setting_missing_from_fls_save_is_reported(project, lost):
    flpkit.write_notes(project, [SLID], channel=0, pattern=1, mode="replace")
    session, store, spool = song_session(project)
    track = sdk.Track(sdk.FL(session), 0)
    save = spool.save

    def losing(_):
        spool.live = {roll: [replace(n, **lost) for n in notes] for roll, notes in spool.live.items()}
        save()

    session.link.control.handlers["ctl.save"] = losing
    with pytest.raises(WriteRejected, match="did not confirm the requested notes"):
        track.write(theory.transpose(track.notes(), 1), mode="replace")
    assert not store.writes


@pytest.mark.parametrize("answer", ["done", "refused", "lost"])
def test_a_score_is_kept_only_while_fl_may_still_read_it(project, answer):
    session, _, spool = song_session(project)
    ok = SpoolResponse(id=0, ok=answer == "done", op="load_in_channel", err="no channel")
    spool.responses["load_in_channel"] = errors.note_plane_unavailable(2, 10) if answer == "lost" else ok
    if answer == "done":
        session.write_notes(TARGET, NOTES, "replace")
    else:
        with pytest.raises(errors.ToolError):
            session.write_notes(TARGET, NOTES, "replace")
    assert Path(spool.sent[-1][1]["path"]).exists() is (answer == "lost")


@pytest.mark.parametrize("changed", ["channel", "pattern", None])
def test_note_target_survives_the_kernel_until_dispatch(project, changed):
    control = live_template()
    control.handlers.update({
        "patterns.patternMax": lambda _: 1,
        "patterns.getPatternName": lambda _: "Verse",
        "patterns.getPatternLength": lambda _: 16,
        "channels.getChannelName": lambda _: "808 Kick",
    })
    session, store, spool = song_session(project, control)
    track = sdk.FL(session).pattern().track("808 Kick")
    args = wire.encode_call("write_notes", track._prepare(NOTES, "merge"), {})
    decoded = wire.decode_call(wire.parse_from_kernel(wire.encode(args)))
    if changed is None:
        assert session.write_notes(**decoded).total == 1 and spool.edits == ["add_notes"]
        return
    op = "channels.getChannelName" if changed == "channel" else "patterns.getPatternName"
    control.handlers[op] = lambda _: "Different"
    before = project.read_bytes()
    with pytest.raises(errors.ToolError, match="Different") as refused:
        session.write_notes(**decoded)
    assert refused.value.category == "unknown_target" and not refused.value.retryable
    assert not store.writes and not spool.edits and project.read_bytes() == before
    assert not any(op == "ctl.save" for op, _ in control.calls)


def test_replacing_from_an_old_read_cannot_erase_a_later_addition(project):
    session, _, spool = song_session(project)
    track = sdk.Track(sdk.FL(session), 0)
    track.write([Note(53, 0, 1)])
    saved = track.notes()
    # The first note still matches its original index. Only the roll changed.
    track.write([Note(65, 1, 1)])
    current = project.read_bytes()
    saved[0].velocity = 0.6
    with pytest.raises(WriteRejected, match="changed"):
        track.write(saved, mode="replace")
    assert project.read_bytes() == current
    assert [n.key for n in track.notes()] == [53, 65]
    assert spool.edits == ["add_notes", "add_notes"]


@pytest.mark.parametrize("changed", ["channel", "pattern"])
def test_a_track_read_does_not_return_the_new_occupants_notes(project, changed):
    control = live_template()
    control.handlers.update({
        "patterns.patternMax": lambda _: 1,
        "patterns.getPatternName": lambda _: "Verse",
        "patterns.getPatternLength": lambda _: 16,
        "channels.getChannelName": lambda _: "808 Kick",
    })
    session, _, spool = song_session(project, control)
    track = sdk.FL(session).pattern().track("808 Kick")
    assert track.notes() == []
    user_saves(spool, Note(65, 1, 1))
    op = "channels.getChannelName" if changed == "channel" else "patterns.getPatternName"
    control.handlers[op] = lambda _: "Different"
    with pytest.raises(errors.ToolError, match="Different") as refused:
        track.notes()
    assert refused.value.category == "unknown_target" and not refused.value.retryable
    assert session.seen.notes(TARGET) == [] and not spool.edits


@pytest.mark.parametrize("read_first", [True, False])
def test_a_merge_readback_does_not_authorize_erasing_a_note_added_during_the_save(project, read_first):
    session, _, spool = song_session(project)
    track = kernel_track(session)
    if read_first:
        assert track.notes() == []

    def draws_then_saves(_):
        spool.live[1, 0].append(Note(65, 1, 1))
        spool.save()

    session.link.control.handlers["ctl.save"] = draws_then_saves
    assert track.write([Note(60, 0, 1)]).total == 2
    session.link.control.handlers["ctl.save"] = spool.save
    saved = project.read_bytes()
    with pytest.raises(WriteRejected, match="changed"):
        track.write([], mode="replace")
    assert spool.edits == ["add_notes"] and project.read_bytes() == saved
    assert keys(track.notes()) == [(60, 0), (65, 1)]
    assert track.write([], mode="replace").total == 0


def test_a_merge_readback_does_not_authorize_erasing_a_changed_setting(project):
    session, _, spool = song_session(project)
    track = kernel_track(session)
    user_saves(spool, SLID)
    assert len(track.notes()) == 1

    def bends_then_saves(_):
        spool.live[1, 0][0] = BENT
        spool.save()

    session.link.control.handlers["ctl.save"] = bends_then_saves
    assert track.write([Note(60, 1, 1)]).total == 2
    session.link.control.handlers["ctl.save"] = spool.save
    with pytest.raises(WriteRejected, match="changed"):
        track.write([], mode="replace")
    assert spool.edits == ["add_notes"] and song_records(project)[0] == BENT


@pytest.mark.parametrize("replacement", [[], [Note(60, 0, 1)]], ids=["clear", "fresh"])
def test_empty_read_protects_replacement_even_without_source_notes(project, replacement):
    session, _, spool = song_session(project)
    fl = sdk.FL(session)
    track = sdk.Track(fl, 0)
    assert track.notes() == []
    sdk.Track(fl, 0).write([Note(65, 1, 1)])
    current = project.read_bytes()
    for _ in range(2):  # Retrying the failed write must not discard its precondition.
        with pytest.raises(WriteRejected, match="changed") as refused:
            track.write(replacement, mode="replace")
        assert not refused.value.retryable
    assert project.read_bytes() == current and spool.edits == ["add_notes"]
    assert [n.key for n in track.notes()] == [65]
    assert track.write(replacement, mode="replace").total == len(replacement)
    # A completed write consumes the handle's previous read.
    assert track.write([Note(71, 0, 1)], mode="replace").total == 1


def user_saves(spool: SongSpool, *notes: Note, channel: int = 0, pattern: int = 1) -> None:
    """The producer puts these notes in FL by hand and saves the song."""
    spool.live[(pattern, channel)] = list(notes)
    spool.user_saves()


@pytest.mark.parametrize("known_by", ["track", "pattern", "song", "write"])
@pytest.mark.parametrize("replacement", ["fresh", "clear pattern"])
def test_a_users_edit_nobody_has_read_is_never_replaced(project, known_by, replacement):
    control = live_template()
    control.handlers["patterns.patternMax"] = lambda args: 1
    session, _, spool = song_session(project, control)
    fl = sdk.FL(session)
    {
        "track": lambda: session.read_notes(TARGET),
        "pattern": lambda: session.scene_rolls([1]),  # lists no channel 0: that says it is empty
        "song": lambda: session.scene_rolls(),
        "write": lambda: session.write_notes(TARGET, NOTES, "merge"),
    }[known_by]()
    user_saves(spool, Note(65, 1, 1))
    theirs, sent = project.read_bytes(), list(spool.edits)
    replace_it = {
        "fresh": lambda: sdk.Track(fl, 0).write([Note(71, 0, 1)], mode="replace"),
        "clear pattern": lambda: session.clear_pattern(1),
    }[replacement]
    for _ in range(2):  # waiting or trying again is no answer: only reading is
        with pytest.raises(WriteRejected, match="changed") as refused:
            replace_it()
        assert not refused.value.retryable
    assert project.read_bytes() == theirs and spool.edits == sent
    assert session.write_notes(TARGET, [Note(72, 2, 1)], "merge").total == 2
    with pytest.raises(WriteRejected, match="changed"):  # adding to their notes is not reading them
        replace_it()

    assert keys(session.read_notes(TARGET)) == [(65, 1), (72, 2)]
    replace_it()  # at once: they have been read


@pytest.mark.parametrize("elsewhere", [{"channel": 1}, {"pattern": 2}])
def test_a_users_edit_on_another_roll_does_not_stop_a_replace(project, elsewhere):
    session, _, spool = song_session(project)
    session.scene_rolls()
    user_saves(spool, Note(65, 1, 1), **elsewhere)
    assert session.write_notes(TARGET, NOTES, "replace").total == 1


def test_a_save_that_changed_nothing_does_not_stop_a_replace(project, monkeypatch):
    """FL rounds a note to its own steps. fl's note coming back rounded is not a user's edit."""
    session, _, spool = song_session(project)
    monkeypatch.setattr(session.note_writer, "_saved_state", lambda *_: None)  # FL's save came late
    session.write_notes(TARGET, [Note(60, 1 / 3, 1 / 3, 0.49, pan=0.3)], "replace")
    spool.user_saves()
    assert session.write_notes(TARGET, NOTES, "replace").total == 1


def test_a_song_the_trial_saved_keeps_its_notes_and_still_takes_more(project, monkeypatch):
    """A trial scrambles the pattern numbers it saves, so its file cannot show what a replacement would delete."""
    session, _, spool = song_session(project, fl_license=FLLicense.TRIAL)
    session.write_notes(TARGET, NOTES, "replace")
    spool.user_saves()
    read = flp.read

    def scrambled(path, **given):
        saved = read(path, **given)
        return replace(saved, trial_saved=True, notes=tuple(replace(n, pattern=2825) for n in saved.notes))

    monkeypatch.setattr(flp, "read", scrambled)
    with pytest.raises(errors.NotePlaneUnavailable, match="scrambles the songs it saves"):
        session.write_notes(TARGET, [Note(71, 0, 1)], "replace")
    assert spool.edits == ["add_notes"], "the first write filled an empty roll; the refused one never reached FL"
    assert session.write_notes(TARGET, [Note(71, 2, 1)], "merge").wrote == 1
    assert keys(session.read_notes(TARGET)) == [*keys(NOTES), (71, 2)]


def test_a_copied_pattern_is_known_as_well_as_its_source(project):
    session, store, _ = song_session(project)
    session.scene_rolls()
    session.write_notes(TARGET, NOTES, "replace")
    session.copy_pattern_notes(1, 2)
    copy = Target(pattern=2, channel=0)
    assert not session.note_writer.changed(copy)
    store.record_write(copy, NOTES, [Note(65, 1, 1)], "replace", "live", 0, revision=file_revision(project))
    assert session.note_writer.changed(copy)


def test_an_unconfirmed_target_without_a_song_file_is_never_written(project):
    """FL does not say which pattern and channel it has selected, and there is no file to read."""
    control = FakeControl(hello=HELLO)
    spool = SongSpool(project, control)
    session, store = make_session(control=control, transport=spool, project=None)

    with pytest.raises(errors.NotePlaneUnavailable) as unreadable:
        session.read_notes(TARGET)
    assert "are unknown" in unreadable.value.message and "replace" not in unreadable.value.fix
    with pytest.raises(errors.ToolError):
        session.write_notes(TARGET, NOTES, "merge")
    assert store.writes == [] and spool.edits == []


def test_recording_failure_never_fails_an_applied_write(project, caplog):
    """Found live: the store crashed AFTER the write landed, so every applied
    write reported a traceback. The action log is history - its failure logs,
    and the result still reports the readback."""
    session, store, _ = song_session(project)

    def boom(*a, **k):
        raise OSError("store root unwritable")

    store.record_write = boom
    with caplog.at_level("ERROR"):
        result = session.write_notes(TARGET, NOTES, "merge")

    assert result.total == 1
    assert any("action-log append failed" in r.message for r in caplog.records)


def test_a_merge_records_the_notes_before_and_after(project):
    session, store, _ = song_session(project)
    session.write_notes(TARGET, NOTES, "replace")

    result = session.write_notes(TARGET, [Note(key=64, start=1, length=1)], "merge")

    assert result.total == 2
    before, after = store.writes[1][1], store.writes[1][2]
    assert keys(before) == [(60, 0)] and keys(after) == [(60, 0), (64, 1)]
    assert keys(session.read_notes(TARGET)) == [(60, 0), (64, 1)]


def test_concurrent_session_write_raises_retryable_error(tmp_path):
    session, _ = make_session(project=tmp_path / "agent.flp")
    session._write_lock.acquire()
    try:
        with pytest.raises(errors.ConcurrentWrite) as excinfo:
            session.write_notes(TARGET, NOTES, "merge")
    finally:
        session._write_lock.release()
    assert excinfo.value.category == "concurrent_write"
    assert excinfo.value.retryable is True


def test_a_replace_with_no_notes_clears_the_track(project):
    session, _, spool = song_session(project)
    session.write_notes(TARGET, NOTES, "replace")

    result = session.write_notes(TARGET, [], "replace")

    assert result == WriteResult(wrote=0, track="808 Kick", pattern=1, mode="replace", total=0)
    assert session.read_notes(TARGET) == []
    assert spool.edits == ["load_in_channel", "load_in_channel"]


def test_clear_pattern_clears_each_track_with_notes_and_never_fls_clear_pattern(project):
    """FL's patterns.clearPattern opens a modal confirm and FL stops answering until it is
    closed (live, FL 2026, 2026-12-03), so fl.clear_pattern clears each track's notes instead."""
    control = live_template()
    control.handlers["patterns.patternMax"] = lambda args: 3
    session, _, _ = song_session(project, control)
    kick, bass, other = Target(pattern=2, channel=0), Target(pattern=2, channel=1), Target(pattern=1, channel=0)
    for target in (kick, bass, other):
        session.write_notes(target, NOTES, "replace")

    results = session.clear_pattern(2)

    assert [(r.pattern, r.total) for r in results] == [(2, 0), (2, 0)]
    assert session.read_notes(kick) == [] and session.read_notes(bass) == []
    assert keys(session.read_notes(other)) == keys(NOTES), "another pattern keeps its notes"
    assert "patterns.clearPattern" not in [op for op, _ in control.calls]


def test_clear_pattern_older_snapshot_cannot_erase_a_later_addition(project):
    for channel in range(3):
        flpkit.write_notes(project, [Note(53, 0, 1)], channel=channel, pattern=1, mode="replace")
    control = live_template()
    control.handlers["patterns.patternMax"] = lambda args: 1
    session, store, spool = song_session(project, control)
    assert [c for _, c, _ in session.scene_rolls([1])] == [0, 1, 2]
    write, saved = session.note_writer.write, []

    def edited_just_before(target, *given, **known):
        if target.channel == 1:  # the producer adds a note and saves once the clear has begun
            control.saved(lambda: flpkit.write_notes(
                project, [Note(65, 1, 1)], channel=1, pattern=1, mode="merge"))
            saved.append(project.read_bytes())
        return write(target, *given, **known)

    session.note_writer.write = edited_just_before
    with pytest.raises(errors.ToolError, match="Cleared 1 of 3") as failure:
        session.clear_pattern(1)
    assert not failure.value.retryable
    assert "original note roll changed" in failure.value.message
    assert "channel 1" in failure.value.message and "fl.pattern(1).notes()" in failure.value.fix
    assert saved == [project.read_bytes()] and spool.edits == ["load_in_channel"]
    assert [entry[0].channel for entry in store.writes] == [0]
    assert [[n.key for n in notes] for _, _, notes in session.scene_rolls([1])] == [[53, 65], [53]]


def test_clear_pattern_without_a_readable_song_cannot_claim_an_empty_pattern():
    control = live_template()
    control.handlers["patterns.patternMax"] = lambda args: 1
    session, store = make_session(control=control, project=None)
    with pytest.raises(errors.ToolError, match="its notes are unknown"):
        session.clear_pattern(1)
    assert not store.writes


def test_read_notes_prefers_the_store(monkeypatch, project):
    store = FakeStore()
    store.record_write(TARGET, [], NOTES, "replace", "bridge", 1, revision=file_revision(project))
    monkeypatch.setattr(
        flp, "notes_at", lambda *a: pytest.fail("must not touch the file when the store answers")
    )
    session, _ = make_session(store=store, project=project)

    assert session.read_notes(TARGET) == NOTES


def test_selected_rolls_overlay_the_file_including_clears(monkeypatch, project):
    _one_file_note(monkeypatch, 127)
    session, store = make_session(control=FakeControl(hello=HELLO), project=project)
    saved = Target(pattern=1, channel=0)
    added = Target(pattern=2, channel=1)
    assert session.scene_rolls([1]) == [(1, 0, session.read_notes(saved))]
    revision = file_revision(project)
    store.record_write(saved, session.read_notes(saved), [], "replace", "bridge", 1, revision=revision)
    store.record_write(added, [], NOTES, "replace", "bridge", 2, revision=revision)
    assert session.scene_rolls([1]) == []
    assert session.scene_rolls([1, 2], channel=0) == []
    assert session.scene_rolls() == [(2, 1, NOTES)]
    assert session.scene_rolls([2], channel=1) == [(2, 1, session.read_notes(added))]


def _one_file_note(monkeypatch, velocity: int) -> None:
    monkeypatch.setattr(
        flp,
        "read",
        lambda path: flp.FlpProject(
            ppq=96,
            tempo=None,
            channels=(),
            notes=(song_note(60, 96, 48, velocity=velocity),),
        ),
    )


def test_an_unwritten_target_reads_the_project_every_time(monkeypatch, project):
    """No caching: the store holds only this session's writes, so a project
    re-read (after FL saved, say) is never shadowed by an old read."""
    _one_file_note(monkeypatch, 127)
    session, store = make_session(control=FakeControl(hello=HELLO), project=project)

    notes = session.read_notes(TARGET)

    assert notes == [Note(key=60, start=1.0, length=0.5, velocity=1.0, pan=0.5)]
    assert store.writes == [] and store.written() == {}


def test_step_notes_read_as_fl_has_them(monkeypatch, project):
    """FL stores a step-sequencer hit as a length-0 note; users' projects are full of
    them, so reading one must not fail validation (live: get_scene and check both
    failed on a user's project, 2026-10-23)."""
    monkeypatch.setattr(
        flp,
        "read",
        lambda path: flp.FlpProject(
            ppq=96,
            tempo=None,
            channels=(),
            notes=(song_note(36, 96, 0),),
        ),
    )
    session, _store = make_session(control=FakeControl(hello=HELLO), project=project)

    (note,) = session.read_notes(TARGET)

    assert (note.key, note.start, note.length) == (36, 1.0, 0.0)


def test_read_notes_clamps_fl_raw_velocity_128(monkeypatch, project):
    """FL's 128 byte value decodes to the SDK's full-scale unit value."""
    _one_file_note(monkeypatch, 128)
    session, _store = make_session(control=FakeControl(hello=HELLO), project=project)

    assert session.read_notes(TARGET)[0].velocity == 1.0


def test_read_notes_with_no_source_raises():
    """Nothing answers for the song: the read fails, and is never an empty track."""
    session, _ = make_session()
    with pytest.raises(errors.ToolError):
        session.read_notes(TARGET)
