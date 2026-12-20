"""Note routing on the file lane: readback receipts, honest failures.

The bridge lane's eligibility and behavior live in test_session_bridge.py.
Notes need a live Bridge, so here one ticks but no wire can verify its target
channel: every targeted write is project-write - and a connected control plane
must NOT divert it (the pyscript/spool lane is TARGET-BLIND, dogfood docs/21 A12).
"""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

import flpkit
import pytest
from flpkit.formats.notes import Note as FileNote
from session_fakes import (
    FIVE_CHANNEL_PROJECT,
    HELLO,
    NOTES,
    TARGET,
    TEMPLATE_CHANNELS,
    FakeControl,
    FakeSpool,
    FakeStore,
    isolate_spool,
    live_untargeted_bridge,
    make_session,
    snapshot_answer,
)

from fl_mcp import errors, flp, sdk, theory
from fl_mcp.kernel import wire
from fl_mcp.schemas import Note, Target, WriteResult
from fl_mcp.session import FLSession, NotePlaneUnavailable, WriteRejected


@pytest.fixture(autouse=True)
def bridge_ticking(monkeypatch, tmp_path):
    live_untargeted_bridge(monkeypatch, tmp_path)


@pytest.fixture()
def no_reload(monkeypatch):
    """Never let a unit test SIGKILL or launch FL; record the calls instead."""
    calls: list[bool] = []
    monkeypatch.setattr(FLSession, "_reload_fl", lambda self: calls.append(True))
    return calls


@pytest.fixture()
def project(tmp_path) -> Path:
    """A real copy of the session template (5 channels, no notes): the file
    lane's surgery and readback run unpatched."""
    path = tmp_path / "agent.flp"
    shutil.copyfile(FIVE_CHANNEL_PROJECT, path)
    return path


def keys(notes) -> list[tuple[int, float]]:
    return [(n.key, n.start) for n in notes]


def live_template() -> FakeControl:
    """FL connected on the template song: the track label is FL's live channel name."""
    return FakeControl(hello=HELLO, handlers={"state.snapshot": lambda args: snapshot_answer(TEMPLATE_CHANNELS)})


def test_notes_go_project_write_even_when_control_is_connected(project, no_reload):
    spool = FakeSpool()
    session, store = make_session(control=live_template(), transport=spool, project=project)

    result = session.write_notes(TARGET, NOTES, "merge")

    assert result == WriteResult(wrote=1, track="808 Kick", pattern=1, mode="merge", total=1)
    assert spool.sent == [], "the target-blind pyscript lane must never see a targeted write"
    (write,) = store.writes
    assert write[0] == TARGET and write[3:] == ("merge", "project-write", 0)
    assert keys(write[2]) == keys(NOTES), "the recorded state is the file's readback"
    assert no_reload == [True]


def test_edits_keep_performance_data_through_the_kernel_and_file_lane(project, no_reload):
    originals = [
        FileNote(53, 0, 1, 100 / 127, fine_pitch=114, release=52, midi_channel=3, mod_x=77),
        FileNote(53, 0, 1, 100 / 127, fine_pitch=128, release=77, mod_y=33),
    ]
    flpkit.write_notes(project, originals, channel=0, pattern=1, mode="replace")
    session, _ = make_session(control=live_template(), project=project)

    class LocalKernel:
        def read_notes(self, target):
            return session.read_notes(target)

        def write_notes(self, *args):
            call = wire.encode_call("write_notes", args, {})
            return session.write_notes(**wire.decode_call(wire.parse_from_kernel(wire.encode(call))))

    track = sdk.Track(sdk.FL(LocalKernel()), 0)
    notes = track.notes()
    assert notes[0] == notes[1] and notes[0].model_dump() == notes[1].model_dump()
    edited = theory.transpose(notes[::-1], 12)
    edited[0].velocity = 90 / 127
    track.write([*edited, Note(36, 1, 0)], mode="replace")
    target = flpkit.Target(pattern=1, channel=0)
    result = flpkit.codec.read(project, flpkit.NotesFormat(), target)
    assert result[:2] == [
        replace(originals[1], key=65, velocity=90 / 127),
        replace(originals[0], key=65),
    ]
    assert result[2].key == 36 and result[2].release == FileNote(36, 1, 0).release
    before = project.read_bytes()
    with pytest.raises(WriteRejected, match="original note changed"):
        track.write(notes, mode="replace")
    assert project.read_bytes() == before and no_reload == [True]


def test_notes_without_a_project_raise_even_when_control_is_connected(no_reload):
    """The Bridge ticks but cannot target and there is no file to fall back on."""
    session, store = make_session(control=FakeControl(hello=HELLO), project=None)

    with pytest.raises(errors.ToolError):
        session.write_notes(TARGET, NOTES, "merge")
    assert store.writes == []
    assert no_reload == []


def test_recording_failure_never_fails_an_applied_write(project, no_reload, caplog):
    """Found live: the store crashed AFTER the file write landed, so every
    applied write reported a traceback. The action log is history - its
    failure logs, and the result still reports the readback."""
    session, store = make_session(project=project)

    def boom(*a, **k):
        raise OSError("store root unwritable")

    store.record_write = boom
    with caplog.at_level("ERROR"):
        result = session.write_notes(TARGET, NOTES, "merge")

    assert result.total == 1
    assert any("action-log append failed" in r.message for r in caplog.records)


def test_project_write_records_the_readback_then_reloads(project, no_reload):
    session, store = make_session(project=project)
    session.write_notes(TARGET, NOTES, "replace")

    result = session.write_notes(TARGET, [Note(key=64, start=1, length=1)], "merge")

    assert result.total == 2
    before, after = store.writes[1][1], store.writes[1][2]
    assert keys(before) == [(60, 0)] and keys(after) == [(60, 0), (64, 1)]
    assert keys(session.read_notes(TARGET)) == [(60, 0), (64, 1)]
    assert no_reload == [True, True], "FL reloads once per write, after the store recorded"


def test_project_write_saves_live_state_before_writing_and_reloading(monkeypatch, project):
    from fl_mcp.session import controls, lifecycle

    events = []
    control = FakeControl(hello=HELLO)
    session, _ = make_session(control=control, project=project)
    monkeypatch.setattr(controls, "save_project", lambda session: events.append("save"))
    monkeypatch.setattr(flp, "write_notes", lambda *args, **kwargs: events.append("write") or [])
    monkeypatch.setattr(lifecycle, "reload_fl", lambda project, link: events.append("reload"))

    session.write_notes(TARGET, NOTES, "merge")

    assert events == ["save", "write", "reload"]


def test_project_write_skips_save_without_live_control(monkeypatch, project):
    from fl_mcp.session import controls, lifecycle

    events = []
    session, _ = make_session(project=project)
    monkeypatch.setattr(controls, "save_project", lambda session: events.append("save"))
    monkeypatch.setattr(flp, "write_notes", lambda *args, **kwargs: events.append("write") or [])
    monkeypatch.setattr(lifecycle, "reload_fl", lambda project, link: events.append("reload"))

    session.write_notes(TARGET, NOTES, "merge")

    assert events == ["write", "reload"]


def test_project_write_readback_mismatch_raises(monkeypatch, project, no_reload):
    def failing_write(path, notes, *, pattern, channel, mode):
        raise flp.FlpError("readback mismatch at note 3")

    monkeypatch.setattr(flp, "write_notes", failing_write)
    session, store = make_session(project=project)

    with pytest.raises(WriteRejected, match="could not be written"):
        session.write_notes(TARGET, NOTES, "merge")
    assert store.writes == []
    assert no_reload == [], "an unverified write must not reload FL"


def test_no_live_bridge_refuses_plainly_and_logs_why(monkeypatch, project, no_reload, caplog):
    """The Bridge is required: with none ticking (FL on another song, or none
    installed) a write must not save FL's open song, rewrite the file and relaunch
    FL, as the old file fallback did. It refuses and says how to fix it."""
    isolate_spool(monkeypatch)
    writes: list[bool] = []
    monkeypatch.setattr(flp, "write_notes", lambda *args, **kwargs: writes.append(True))
    control = FakeControl(hello=HELLO)
    session, store = make_session(control=control, project=project)

    with caplog.at_level("WARNING"), pytest.raises(errors.ToolError) as excinfo:
        session.write_notes(TARGET, NOTES, "merge")

    assert excinfo.value.category == "note_plane_unavailable"
    assert "song prepared for you" in excinfo.value.message
    assert "open the FLMCP Agent song" in excinfo.value.fix
    assert any("no live Bridge" in r.message for r in caplog.records)
    assert writes == [] and store.writes == [] and no_reload == []
    assert "ctl.save" not in [op for op, _ in control.calls]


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


def test_clear_notes_is_project_write_even_when_connected(project, no_reload):
    spool = FakeSpool()
    session, _ = make_session(control=live_template(), transport=spool, project=project)
    session.write_notes(TARGET, NOTES, "replace")

    result = session.clear_notes(TARGET)

    assert result == WriteResult(wrote=0, track="808 Kick", pattern=1, mode="replace", total=0)
    assert session.read_notes(TARGET) == []
    assert spool.sent == []


def test_clear_pattern_clears_each_track_with_notes_and_never_fls_clear_pattern(project, no_reload):
    """FL's patterns.clearPattern opens a modal confirm and FL stops answering until it is
    closed (live, FL 2026, 2026-12-03), so fl.clear_pattern clears each track's notes instead."""
    control = live_template()
    control.handlers["patterns.patternMax"] = lambda args: 3
    session, _ = make_session(control=control, project=project)
    kick, bass, other = Target(pattern=2, channel=0), Target(pattern=2, channel=1), Target(pattern=1, channel=0)
    for target in (kick, bass, other):
        session.write_notes(target, NOTES, "replace")

    results = session.clear_pattern(2)

    assert [(r.pattern, r.total) for r in results] == [(2, 0), (2, 0)]
    assert session.read_notes(kick) == [] and session.read_notes(bass) == []
    assert keys(session.read_notes(other)) == keys(NOTES), "another pattern keeps its notes"
    assert "patterns.clearPattern" not in [op for op, _ in control.calls]


def test_read_notes_prefers_the_store(monkeypatch, project):
    store = FakeStore()
    store.record_write(TARGET, [], NOTES, "replace", "bridge", 1)
    monkeypatch.setattr(
        flp, "notes_at", lambda *a: pytest.fail("must not touch the file when the store answers")
    )
    session, _ = make_session(store=store, project=project)

    assert session.read_notes(TARGET) == NOTES


def test_selected_rolls_overlay_the_file_including_clears(monkeypatch, project):
    _one_file_note(monkeypatch, 127)
    session, store = make_session(project=project)
    saved = Target(pattern=1, channel=0)
    added = Target(pattern=2, channel=1)
    assert session.scene_rolls([1]) == [(1, 0, session.read_notes(saved))]
    store.record_write(saved, session.read_notes(saved), [], "replace", "bridge", 1)
    store.record_write(added, [], NOTES, "replace", "bridge", 2)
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
            notes=(flp.FlpNote(position=96, length=48, key=60, channel=0, velocity=velocity, pan=64, pattern=1),),
        ),
    )


def test_an_unwritten_target_reads_the_project_every_time(monkeypatch, project):
    """No caching: the store holds only this session's writes, so a project
    re-read (after FL saved, say) is never shadowed by an old read."""
    _one_file_note(monkeypatch, 127)
    session, store = make_session(project=project)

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
            notes=(flp.FlpNote(position=96, length=0, key=36, channel=0, velocity=100, pan=64, pattern=1),),
        ),
    )
    session, _store = make_session(project=project)

    (note,) = session.read_notes(TARGET)

    assert (note.key, note.start, note.length) == (36, 1.0, 0.0)


def test_read_notes_clamps_fl_raw_velocity_128(monkeypatch, project):
    """FL's 128 byte value decodes to the SDK's full-scale unit value."""
    _one_file_note(monkeypatch, 128)
    session, _store = make_session(project=project)

    assert session.read_notes(TARGET)[0].velocity == 1.0


def test_read_notes_with_no_source_raises():
    session, _ = make_session()
    with pytest.raises(NotePlaneUnavailable):
        session.read_notes(TARGET)
