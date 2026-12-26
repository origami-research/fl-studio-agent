"""The bridge lane rides capability detection + a circuit breaker - no flag.

FL_MCP_BRIDGE is DEAD (docs/27 §2, doctrine #54). Eligibility is evidence,
per call: a fresh proto-matched heartbeat, a wire-verified selected channel
(the bridge cannot see its own channel - heartbeat chan= is always -1,
VERDICT Q2), and a ping-gated breaker. Receipts never trust the bridge's
echo; test_session_notes.py stays authoritative for the file lane.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from flpkit import FlpNote
from session_fakes import (
    BRIDGE_EPOCH,
    FIVE_CHANNEL_PROJECT,
    HELLO,
    NOTES,
    TARGET,
    FakeControl,
    FakeSpool,
    bridge_identity,
    make_session,
)

from fl_mcp import errors, flp, sdk
from fl_mcp.actions import ActionLog
from fl_mcp.contract import FLLicense
from fl_mcp.core.router import route
from fl_mcp.observer import UserEditing
from fl_mcp.ops import notes as ops_notes
from fl_mcp.schemas import Note, SpoolResponse, Target
from fl_mcp.session import FLSession, WriteRejected
from fl_mcp.session import detect as detect_mod
from fl_mcp.session import notes as notes_mod
from fl_mcp.session.detect import (
    BRIDGE_HEARTBEAT_FILE,
    REOPEN_PROBE_MIN_INTERVAL_SECONDS,
    BridgeBreaker,
    Capabilities,
    read_heartbeat,
)
from fl_mcp.session.notes import BridgeLane, FileLane

pytestmark = pytest.mark.usefixtures("known_install")

PING_OK = SpoolResponse(id=0, ok=True, op="ping")
BRIDGE_OK = SpoolResponse(id=0, ok=True, op="add_notes", notes_written=999)  # 999: a lying echo


def write_heartbeat(path: Path, *, unix_time: int | None = None, proto: int | None = 2, abi: str | None = "ok") -> None:
    """A heartbeat as L4's bridge writes it (docs/27 §6): chan=-1 always (no
    FL getter for the selected channel exists), pat=-1 until a first write."""
    lines = ["tick=12", "applied=0", bridge_identity().rstrip(), "backend=bridge"]
    lines.append(f"unix_time={int(time.time()) if unix_time is None else unix_time}")
    if proto is not None:
        lines.append(f"proto={proto}")
    if abi is not None:
        lines.append(f"abi={abi}")
    lines += ["pat=-1", "chan=-1"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def routed(session: FLSession) -> str:
    """Which lane served the last write: the backend the session recorded."""
    return session.store.writes[-1][4]


def template_copy(tmp_path: Path) -> Path:
    """A real copy of the session template, for writes that route to the file lane."""
    path = tmp_path / "agent.flp"
    shutil.copyfile(FIVE_CHANNEL_PROJECT, path)
    return path


@pytest.fixture()
def no_reload(monkeypatch):
    """Never let a unit test SIGKILL or launch FL; record the calls instead."""
    calls: list[bool] = []
    monkeypatch.setattr(FLSession, "_reload_fl", lambda self: calls.append(True))
    return calls


@pytest.fixture()
def bridge_env(tmp_path, monkeypatch):
    """Spool rooted at tmp_path, heartbeat fresh + proto-matched; tests
    degrade it."""
    monkeypatch.setattr(detect_mod, "spool_roots", lambda: [tmp_path])
    heartbeat = tmp_path / BRIDGE_HEARTBEAT_FILE
    write_heartbeat(heartbeat)
    return heartbeat


def selected_channel_control(channel: int = 0) -> FakeControl:
    """A live wire answering the R2 §3.2 guard: which channel is selected."""
    selected = {"channel": channel}
    return FakeControl(hello=HELLO, handlers={
        "channels.selectedChannel": lambda args: selected["channel"],
        "select_channels": lambda args: selected.update(channel=args[0][0]),
    })


def rewrite(project: Path) -> None:
    """A distinct save even with NTFS 100 ns ticks and a coarse Python clock."""
    before = project.stat().st_mtime_ns
    stamp = max(time.time_ns(), before + 1_000)
    os.utime(project, ns=(stamp, stamp))
    assert project.stat().st_mtime_ns != before


def fl_saves_to(control: FakeControl, project: Path) -> FakeControl:
    """FL answering ctl.save by rewriting ``project``, the song it has open."""
    control.handlers["ctl.save"] = lambda args: rewrite(project)
    return control


def fake_project(*, ppq: int = 96, notes=(), channels=()):
    rows = tuple(notes)

    def notes_in(pattern: int, channel: int | None = None):
        return [n for n in rows if n.pattern == pattern and (channel is None or n.channel == channel)]

    return SimpleNamespace(ppq=ppq, notes=rows, channels=channels, notes_in=notes_in)


def project_flp(monkeypatch, tmp_path, *, ppq=192, file_notes=2):
    """The flp seams the bridge path touches: ppq for the stamp, notes_at for
    the readback. write_notes raises - the bridge path must never file-write."""
    notes = [
        FlpNote(position=0, length=96, key=60, channel=TARGET.channel, velocity=100, pan=64, pattern=TARGET.pattern)
        for _ in range(file_notes)
    ]
    monkeypatch.setattr(flp, "read", lambda path: fake_project(ppq=ppq, notes=notes))

    def never(*a, **k):
        raise AssertionError("the bridge path must not write the project file")

    monkeypatch.setattr(flp, "write_notes", never)
    project = tmp_path / "agent.flp"
    project.write_bytes(b"FLhd")
    return project


# -- eligibility: evidence in, lane out ---------------------------------------


def test_stale_read_stops_before_sending_a_bridge_replacement(monkeypatch, tmp_path, bridge_env, no_reload):
    project = project_flp(monkeypatch, tmp_path, file_notes=1)
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, store = make_session(control=selected_channel_control(0), transport=spool, project=project)
    track = sdk.Track(sdk.FL(session), TARGET.channel, TARGET.pattern)
    old = track.notes()
    project_flp(monkeypatch, tmp_path, file_notes=2)
    with pytest.raises(WriteRejected, match="roll changed"):
        track.write(old, mode="replace")
    assert all(op == "ping" for op, _ in spool.sent)
    assert not store.writes
    assert len(track.notes()) == 2


@pytest.mark.parametrize(("mode", "before", "sent", "saved"), [
    ("replace", [], [64], []),
    ("replace", [60], [64], [60]),
    ("replace", [], [64, 64], [64]),
    ("merge", [60], [64], [64]),
    ("merge", [60], [64], [60, 63]),
    ("merge", [60], [60], [60]),
])
def test_saved_roll_must_contain_the_requested_edit(monkeypatch, tmp_path, bridge_env, no_reload,
                                                    mode, before, sent, saved):
    project = project_flp(monkeypatch, tmp_path)
    keys = list(before)

    def read(_):
        return fake_project(notes=[FlpNote(position=0, length=96, key=k, channel=0, velocity=100,
                                           pan=64, pattern=1) for k in keys])

    def save(_):
        keys[:] = saved
        rewrite(project)

    monkeypatch.setattr(flp, "read", read)
    control = selected_channel_control()
    control.handlers["ctl.save"] = save
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, store = make_session(control=control, transport=spool, project=project)
    with pytest.raises(WriteRejected) as refused:
        session.write_notes(TARGET, [Note(k, 0, 1) for k in sent], mode)
    assert not refused.value.retryable and "notes()" in refused.value.fix
    assert not store.writes and [n.key for n in session.read_notes(TARGET)] == saved
    assert [op for op, _ in spool.sent] == ["ping", "add_notes"] and not no_reload


@pytest.mark.parametrize(("position", "length"), [(1, 1), (0, 1), (1, 2)])
def test_merge_compares_ticks_but_allows_reordering_and_other_edits(
    monkeypatch, tmp_path, bridge_env, no_reload, position, length
):
    project = project_flp(monkeypatch, tmp_path)

    def hit(key, start, ticks):
        return FlpNote(position=start, length=ticks, key=key, channel=0, velocity=100, pan=64, pattern=1)

    rows = [hit(36, 0, 0)]  # FL's existing zero-length step
    monkeypatch.setattr(flp, "read", lambda _: fake_project(notes=rows))

    def save(_):
        rows[:0] = [hit(64, position, length), hit(67, 0, 12)]
        rewrite(project)

    control = selected_channel_control()
    control.handlers["ctl.save"] = save
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, store = make_session(control=control, transport=spool, project=project)
    sent = [Note(64, 0.5 / 96, 0)]  # Half a tick rounds up, zero length writes one tick.
    if (position, length) == (1, 1):
        assert session.write_notes(TARGET, sent, "merge").total == 3
    else:
        with pytest.raises(WriteRejected):
            session.write_notes(TARGET, sent, "merge")
        assert not store.writes


def test_fresh_heartbeat_and_matching_channel_routes_bridge(monkeypatch, tmp_path, bridge_env, no_reload):
    project = project_flp(monkeypatch, tmp_path, ppq=192, file_notes=1)
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    control = selected_channel_control()

    def save(_):
        project_flp(monkeypatch, tmp_path, ppq=192, file_notes=2)
        rewrite(project)

    control.handlers["ctl.save"] = save
    session, store = make_session(control=control, transport=spool, project=project)

    added = [Note(60, 0, 0.5)]
    result = session.write_notes(TARGET, added, "merge")

    assert routed(session) == "bridge"
    # Ping-gated first use, then the spooled command carries FL's live ppq (the
    # hello's), not the saved song's 192; the consumer never guesses.
    assert spool.sent == [
        ("ping", {}),
        ("add_notes", {"target": TARGET, "notes": added, "mode": "merge", "ppq": HELLO.ppq}),
    ]
    # A licensed FL saved, so the total is the saved file's readback, NEVER the echo (999).
    assert result.total == 2
    # Recorded against the spool command id, and FL was never reloaded (the
    # write landed live; a reload would destroy it).
    assert store.writes[0][3:] == ("merge", "bridge", 2)
    assert no_reload == []


@pytest.mark.parametrize("wrong", ["other-process", "other-load"])
def test_changed_bridge_cannot_retarget_a_session(bridge_env, wrong):
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    control = selected_channel_control()
    session, _ = make_session(control=control, transport=spool)
    if wrong == "other-load":
        session._require_write_host("write_notes")
        assert spool.project_epoch == BRIDGE_EPOCH
        bridge_env.write_text(bridge_env.read_text().replace(BRIDGE_EPOCH, "b" * 32))
    else:
        bridge_env.write_text(bridge_env.read_text().replace("pid=413", "pid=414"))
    with pytest.raises(errors.ToolError) as refused:
        session.write_notes(TARGET, NOTES, "merge")
    assert refused.value.category == ("operation_unsafe" if wrong == "other-load" else "note_plane_unavailable")
    assert spool.sent == [] and control.calls == []
    assert spool.project_epoch == BRIDGE_EPOCH


@pytest.mark.parametrize("lost", ["missing", "stale", "legacy", "two-instances"])
def test_bound_session_cannot_downgrade_to_controller_only(bridge_env, lost):
    control = selected_channel_control()
    session, _ = make_session(control=control)
    session._require_write_host("save_project")
    if lost == "missing":
        bridge_env.unlink()
    elif lost == "stale":
        write_heartbeat(bridge_env, unix_time=int(time.time()) - 600)
    elif lost == "legacy":
        bridge_env.write_text(bridge_env.read_text().replace(f"project_epoch={BRIDGE_EPOCH}", ""))
    else:
        bridge_env.write_text(bridge_env.read_text().replace("instances=1", "instances=2"))
    with pytest.raises(errors.ToolError) as refused:
        session.save_project()
    assert refused.value.category == "note_plane_unavailable"
    assert not control.calls and session.transport.project_epoch == BRIDGE_EPOCH


def test_write_binds_epoch_before_controller_confirmation(bridge_env):
    control = selected_channel_control()
    session, _ = make_session(control=control)

    def switch(_):
        assert session.transport.project_epoch == BRIDGE_EPOCH
        bridge_env.write_text(bridge_env.read_text().replace(BRIDGE_EPOCH, "b" * 32))
        return HELLO.model_dump(mode="json")

    control.handlers["ctl.hello"] = switch
    session._require_write_host("write_notes")
    assert session.transport.project_epoch == BRIDGE_EPOCH
    with pytest.raises(errors.ToolError, match="original project"):
        session._require_write_host("write_notes")


def test_ping_gates_only_the_first_use(monkeypatch, tmp_path, bridge_env, no_reload):
    project = project_flp(monkeypatch, tmp_path)
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, _ = make_session(control=selected_channel_control(0), transport=spool, project=project)

    session.write_notes(TARGET, NOTES, "merge")
    session.write_notes(TARGET, NOTES, "merge")

    assert [op for op, _ in spool.sent] == ["ping", "add_notes", "add_notes"]


def test_bridge_clear_spools_clear_notes(monkeypatch, tmp_path, bridge_env, no_reload):
    project = project_flp(monkeypatch, tmp_path, file_notes=1)
    spool = FakeSpool(
        responses={
            "ping": PING_OK,
            "clear_notes": SpoolResponse(id=0, ok=True, op="clear_notes", notes_written=0),
        }
    )
    control = selected_channel_control(0)
    control.handlers["patterns.patternMax"] = lambda args: 1
    session, store = make_session(control=control, transport=spool, project=project)

    (result,) = session.clear_pattern(TARGET.pattern)

    assert result.total == 0
    assert spool.sent == [("ping", {}), ("clear_notes", {"target": TARGET})]
    assert store.writes[0][2:] == ([], "replace", "bridge", 2)
    assert no_reload == []


def test_clear_refuses_a_positive_ack_when_the_saved_roll_still_has_notes(monkeypatch, tmp_path, bridge_env, no_reload):
    project = project_flp(monkeypatch, tmp_path, file_notes=1)
    control = fl_saves_to(selected_channel_control(0), project)
    spool = FakeSpool(responses={
        "ping": PING_OK,
        "clear_notes": SpoolResponse(id=0, ok=True, op="clear_notes", notes_written=0),
    })
    session, _ = make_session(control=control, transport=spool, project=project)
    with pytest.raises(WriteRejected, match="empty") as failure:
        session.write_notes(TARGET, [], "replace")
    assert not failure.value.retryable
    assert len(session.read_notes(TARGET)) == 1
    assert [op for op, _ in spool.sent] == ["ping", "clear_notes"]
    assert no_reload == []


def test_a_write_with_no_notes_clears_on_replace_and_touches_nothing_on_merge(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    """Track.write([], mode="replace") is how the SDK empties a track; the Bridge's add_notes
    takes at least one note, so it used to fail as an internal error (arena trace, 2026-12-04)."""
    project = project_flp(monkeypatch, tmp_path, file_notes=0)
    spool = FakeSpool(
        responses={
            "ping": PING_OK,
            "clear_notes": SpoolResponse(id=0, ok=True, op="clear_notes", notes_written=0),
        }
    )
    session, _ = make_session(control=selected_channel_control(0), transport=spool, project=project)

    assert session.write_notes(TARGET, [], "replace").total == 0
    assert session.write_notes(TARGET, [], "merge").total == 0

    assert spool.sent == [("ping", {}), ("clear_notes", {"target": TARGET})]


def assert_refused_without_writing(session: FLSession, spool: FakeSpool, writes: list, no_reload: list) -> None:
    """The Bridge is required for notes: with none live a write refuses plainly and
    touches nothing (it used to save FL's open song, rewrite the file, and relaunch FL)."""
    with pytest.raises(errors.ToolError) as excinfo:
        session.write_notes(TARGET, NOTES, "merge")
    assert excinfo.value.category == "note_plane_unavailable"
    assert "song prepared for you" in excinfo.value.message
    assert "FLMCP Agent song" in excinfo.value.fix
    assert excinfo.value.retryable is True
    assert spool.sent == [], "a dead bridge must never receive commands"
    assert writes == []
    assert no_reload == []


def test_stale_heartbeat_refuses_a_note_write(monkeypatch, tmp_path, bridge_env, no_reload):
    write_heartbeat(bridge_env, unix_time=int(time.time() - 3600))
    writes: list[bool] = []
    monkeypatch.setattr(flp, "write_notes", lambda *args, **kwargs: writes.append(True))
    spool = FakeSpool()
    session, _ = make_session(
        control=selected_channel_control(0), transport=spool, project=template_copy(tmp_path)
    )

    assert_refused_without_writing(session, spool, writes, no_reload)


def test_stale_heartbeat_refuses_a_session_write_before_the_bridge_timeout(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    """Session mode has no safe file fallback, so a stopped tick fails immediately."""
    write_heartbeat(bridge_env, unix_time=int(time.time() - 3600))
    # The bridge port file names a LIVE FL: the tick stopped while FL is up.
    (tmp_path / "bridge_udp.json").write_text(
        json.dumps({"proto": 2, "transport": 1, "port": 1, "token": "t", "pid": os.getpid()})
    )
    writes: list[bool] = []
    monkeypatch.setattr(flp, "write_notes", lambda *args, **kwargs: writes.append(True))
    spool = FakeSpool()
    session, _ = make_session(
        control=selected_channel_control(0),
        transport=spool,
        project=template_copy(tmp_path),
        session_spool_root=tmp_path,
    )

    with pytest.raises(errors.ToolError) as excinfo:
        session.write_notes(TARGET, NOTES, "merge")

    # The producer hears the diagnosis (a loaded bridge whose GUI-thread tick
    # stopped: locked Mac, modal dialog), never "requires reopening the file".
    assert excinfo.value.category == "note_plane_unavailable"
    assert "stopped responding" in excinfo.value.message
    assert "locked screen" in excinfo.value.fix
    assert excinfo.value.retryable is True
    assert spool.sent == []
    assert writes == []


def test_stale_heartbeat_with_fl_gone_is_not_blamed_on_the_gui_thread(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    """No live bridge pid: the stopped tick is FL being gone, not a stalled GUI
    thread, so the write hears the plain "prepared song is not open" refusal."""
    write_heartbeat(bridge_env, unix_time=int(time.time() - 3600))
    monkeypatch.setattr("fl_mcp.session.notes.pid_alive", lambda pid: False)
    writes: list[bool] = []
    monkeypatch.setattr(flp, "write_notes", lambda *args, **kwargs: writes.append(True))
    spool = FakeSpool()
    session, _ = make_session(
        control=selected_channel_control(0),
        transport=spool,
        project=template_copy(tmp_path),
        session_spool_root=tmp_path,
    )

    assert_refused_without_writing(session, spool, writes, no_reload)


@pytest.mark.parametrize("proto", [None, 1], ids=["missing", "mismatched"])
def test_unspoken_heartbeat_proto_refuses_a_note_write(monkeypatch, tmp_path, bridge_env, no_reload, proto):
    """A failed handshake is an update problem, not a reason to open another song."""
    write_heartbeat(bridge_env, proto=proto)
    writes: list[bool] = []
    monkeypatch.setattr(flp, "write_notes", lambda *args, **kwargs: writes.append(True))
    spool = FakeSpool()
    control = selected_channel_control(0)
    session, _ = make_session(control=control, transport=spool, project=template_copy(tmp_path))

    with pytest.raises(errors.ToolError) as refused:
        session.write_notes(TARGET, NOTES, "merge")
    assert refused.value.category == "note_plane_unavailable"
    assert "has not passed its check" in refused.value.message
    assert "update FL Studio Agent" in refused.value.fix
    assert refused.value.retryable is False
    assert control.frames == ["ctl.hello"]
    assert spool.sent == [] and writes == [] and no_reload == []


def test_a_target_selected_beside_another_channel_becomes_the_only_one(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    """The first selected channel matching the target does not prove it is the only one."""
    project = project_flp(monkeypatch, tmp_path)
    selected = [0, 5]
    control = FakeControl(hello=HELLO, handlers={
        "channels.selectedChannel": lambda args: selected[min(args[1], len(selected) - 1)],
        "select_channels": lambda args: selected.__setitem__(slice(None), args[0]),
    })
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, _ = make_session(control=control, transport=spool, project=project)

    session.write_notes(TARGET, NOTES, "merge")
    assert routed(session) == "bridge"
    assert selected == [0]


@pytest.mark.parametrize("notes", [NOTES, []])
def test_nothing_runs_between_the_confirmed_selection_and_the_write(
    monkeypatch, tmp_path, bridge_env, no_reload, notes
):
    """A click during any later step would send the edit to the clicked channel."""
    project = project_flp(monkeypatch, tmp_path)
    control = selected_channel_control(3)
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK, "clear_notes": BRIDGE_OK})
    before_send: list[list[str]] = []
    real_send = spool.send
    spool.send = lambda op, **args: (before_send.append([c for c, _ in control.calls]), real_send(op, **args))[1]
    session, _ = make_session(
        control=control, transport=spool, project=project, fl_license=FLLicense.TRIAL
    )

    session.write_notes(TARGET, notes, "replace")
    assert before_send[-1][-3:] == ["select_channels", "channels.selectedChannel", "channels.selectedChannel"]


def test_a_click_during_an_edit_nobody_can_read_back_is_reported(monkeypatch, tmp_path, bridge_env, no_reload):
    """A Trial cannot save, so the selection after the write is the only evidence of where it went."""
    project = project_flp(monkeypatch, tmp_path)
    control = selected_channel_control(0)
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    real_send = spool.send

    def click_then_send(op, **args):
        if op == "add_notes":
            control.handlers["select_channels"]([[5]])
        return real_send(op, **args)

    spool.send = click_then_send
    session, store = make_session(
        control=control, transport=spool, project=project, fl_license=FLLicense.TRIAL
    )

    with pytest.raises(errors.WriteRejected, match=r"Channel 5 was selected.*channel 0") as refusal:
        session.write_notes(TARGET, NOTES, "replace")
    assert refusal.value.retryable is False
    assert store.last_action() is None


def test_an_open_piano_roll_is_closed_before_the_bridge_writes(monkeypatch, tmp_path, bridge_env, no_reload):
    """Issue #290 (box, 2026-11-02): Bridge writes with FL's piano roll open froze FL during the
    next playback, 3 of 3 runs; closed during the writes, 0 of 4. The engine closes it first."""
    project = project_flp(monkeypatch, tmp_path)
    order: list[str] = []
    visible = {"piano roll": 1}

    def hide(args):
        assert args == [3]
        visible["piano roll"] = 0
        order.append("hide")

    control = FakeControl(
        hello=HELLO,
        handlers={
            "channels.selectedChannel": lambda args: 0,
            "select_channels": lambda args: None,
            "ui.getVisible": lambda args: visible["piano roll"] if args == [3] else 0,
            "ui.hideWindow": hide,
        },
    )
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    real_send = spool.send
    spool.send = lambda op, **args: (order.append(op), real_send(op, **args))[1]
    session, _ = make_session(control=control, transport=spool, project=project)

    session.write_notes(TARGET, NOTES, "merge")
    assert routed(session) == "bridge"
    assert order[-2:] == ["hide", "add_notes"]
    assert visible["piano roll"] == 0


def test_a_closed_piano_roll_is_left_alone_and_a_failed_close_still_writes(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    project = project_flp(monkeypatch, tmp_path)
    control = selected_channel_control(0)  # no ui handlers: the close attempt fails
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, _ = make_session(control=control, transport=spool, project=project)

    session.write_notes(TARGET, NOTES, "merge")
    assert routed(session) == "bridge"
    assert "ui.hideWindow" not in [op for op, _ in control.calls]
    assert [op for op, _ in spool.sent][-1] == "add_notes"


def test_mismatched_target_selects_and_verifies_before_bridge_write(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    """Q2 regression: select exactly the target, verify it, then write live."""
    project = project_flp(monkeypatch, tmp_path)
    selected = {"channel": 3}

    def select(args):
        assert args == [[0]]
        selected["channel"] = args[0][0]

    control = FakeControl(
        hello=HELLO,
        handlers={
            "channels.selectedChannel": lambda args: selected["channel"],
            "select_channels": select,
        },
    )
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, _ = make_session(control=control, transport=spool, project=project)

    session.write_notes(TARGET, NOTES, "merge")
    assert routed(session) == "bridge"
    assert [op for op, _ in control.calls].count("select_channels") == 1
    assert session.caps.bridge_channel == 0
    assert [op for op, _ in spool.sent] == ["ping", "add_notes"]


def test_channel_selection_readback_mismatch_refuses_before_bridge_command(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    """A failed selection readback is retryable and can never write the wrong roll."""
    project = project_flp(monkeypatch, tmp_path)
    control = FakeControl(
        hello=HELLO,
        handlers={
            "channels.selectedChannel": lambda args: 3,
            "select_channels": lambda args: None,
        },
    )
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, _ = make_session(control=control, transport=spool, project=project)

    with pytest.raises(errors.ToolError) as excinfo:
        session.write_notes(TARGET, NOTES, "merge")

    assert excinfo.value.category == "fl_api_error"
    assert excinfo.value.retryable is True
    assert "channel 3" in excinfo.value.message
    assert spool.sent == [("ping", {})]


def test_wire_down_cannot_authorize_a_project_write(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    """R2 §3.2: the bridge cannot see its own channel (heartbeat chan=-1) and
    with the wire down nobody can - correctness beats liveness."""
    monkeypatch.setattr(flp, "write_notes", lambda *a, **kw: pytest.fail("touched the song"))
    spool = FakeSpool(responses={"ping": PING_OK})
    session, _ = make_session(control=None, transport=spool, project=template_copy(tmp_path))

    with pytest.raises(errors.ToolError) as refusal:
        session.write_notes(TARGET, NOTES, "merge")
    assert refusal.value.category == "control_plane_unavailable"
    assert spool.sent == no_reload == []


@pytest.mark.parametrize("version", [(26, 1, 6, 5639), (26, 2, 3, 5893), (99, 0, 0, 1)])
def test_another_selected_channel_never_costs_a_reload(monkeypatch, tmp_path, bridge_env, no_reload, version):
    """On any version, FL selects the target's channel and confirms it, then the Bridge writes."""
    project = project_flp(monkeypatch, tmp_path)
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    selected = {"channel": 3}
    session, _ = make_session(
        control=FakeControl(
            hello=HELLO.model_copy(update={"fl_version": version}),
            handlers={
                "channels.selectedChannel": lambda args: selected["channel"],
                "select_channels": lambda args: selected.update(channel=args[0][0]),
            },
        ),
        transport=spool,
        project=project,
    )

    session.write_notes(TARGET, NOTES, "merge")
    assert routed(session) == "bridge"
    assert selected == {"channel": TARGET.channel}
    assert no_reload == []


# -- the breaker at the session seam ------------------------------------------


def test_prewarm_closes_the_breaker_before_the_first_bridge_write(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    project = project_flp(monkeypatch, tmp_path)
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    control = selected_channel_control(0)
    session, _ = make_session(control=control, transport=spool, project=project)

    session.prewarm()
    assert control.frames == []  # prewarm only needs the Bridge, never the MIDI ports

    assert session.breaker.closed is True
    session.write_notes(TARGET, NOTES, "merge")
    assert routed(session) == "bridge"
    assert [op for op, _ in spool.sent] == ["ping", "add_notes"]


def test_failed_prewarm_keeps_the_first_write_on_the_file_lane(monkeypatch, tmp_path, bridge_env, no_reload):
    monkeypatch.setattr(flp, "write_notes", lambda path, notes, *, pattern, channel, mode: list(notes))
    spool = FakeSpool()  # no ping response: the bridge cannot prove its pumps run
    session, _ = make_session(
        control=selected_channel_control(0), transport=spool, project=template_copy(tmp_path)
    )

    session.prewarm()

    assert session.breaker.closed is False
    session.write_notes(TARGET, NOTES, "merge")
    assert routed(session) == "project-write"
    assert [op for op, _ in spool.sent] == ["ping", "ping"]


def test_failed_ping_falls_back_to_file_for_that_call(monkeypatch, tmp_path, bridge_env, no_reload):
    """R4 B2-7's failure mode: a wedged GUI thread keeps writing heartbeats
    while pumps never run. The ping gate catches it and the call lands on the
    file lane instead of burning the command timeout."""
    monkeypatch.setattr(flp, "write_notes", lambda path, notes, *, pattern, channel, mode: list(notes))
    spool = FakeSpool()  # no scripted ping response: the round trip times out
    session, store = make_session(
        control=selected_channel_control(0), transport=spool, project=template_copy(tmp_path)
    )

    session.write_notes(TARGET, NOTES, "merge")

    assert [op for op, _ in spool.sent] == ["ping"]
    assert store.writes[0][3:] == ("merge", "project-write", 0)
    assert session.breaker.closed is False


def test_bridge_refusal_raises_and_records_nothing(monkeypatch, tmp_path, bridge_env, no_reload, caplog):
    project = project_flp(monkeypatch, tmp_path)
    spool = FakeSpool(
        responses={
            "ping": PING_OK,
            "add_notes": SpoolResponse(id=0, ok=False, op="add_notes", err="no plugin host"),
        }
    )
    session, store = make_session(control=selected_channel_control(0), transport=spool, project=project)

    with caplog.at_level("WARNING"), pytest.raises(WriteRejected, match="refused the note edit"):
        session.write_notes(TARGET, NOTES, "merge")
    assert any("no plugin host" in r.message for r in caplog.records), "the Bridge's reason is logged"
    assert store.writes == []
    assert no_reload == []
    assert session.breaker.closed is False, "a refusal re-arms the ping gate"


def test_bridge_timeout_propagates_and_soft_fails_while_fl_lives(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    project = project_flp(monkeypatch, tmp_path)
    monkeypatch.setattr(notes_mod, "fl_process_running", lambda: True)
    spool = FakeSpool(responses={"ping": PING_OK})  # no add_notes response
    session, store = make_session(control=selected_channel_control(0), transport=spool, project=project)

    with pytest.raises(errors.ToolError) as excinfo:
        session.write_notes(TARGET, NOTES, "merge")
    assert excinfo.value.category == "note_plane_unavailable"
    assert store.writes == []
    assert session.breaker.closed is False
    assert session.breaker.last_hard_fingerprint is None


def test_bridge_timeout_with_fl_dead_is_a_hard_failure(monkeypatch, tmp_path, bridge_env, no_reload):
    """An unacked command with FL gone: the command may have been the trigger,
    so the breaker opens outright and remembers the fingerprint."""
    project = project_flp(monkeypatch, tmp_path)
    monkeypatch.setattr(notes_mod, "fl_process_running", lambda: False)
    spool = FakeSpool(responses={"ping": PING_OK})
    session, _ = make_session(control=selected_channel_control(0), transport=spool, project=project)

    with pytest.raises(errors.ToolError):
        session.write_notes(TARGET, NOTES, "merge")
    assert session.breaker.closed is False
    assert "unacked" in session.breaker.last_hard_fingerprint


def test_failed_saved_readback_leaves_the_acknowledgement_as_confirmation(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    """A torn project file: FL's acknowledgement still confirms a replace;
    a merge onto a baseline nobody can read has no knowable total."""
    def torn(pattern, channel=None):
        raise flp.FlpError("torn header")

    monkeypatch.setattr(
        flp,
        "read",
        lambda path: SimpleNamespace(ppq=96, channels=(), notes=(), notes_in=torn),
    )
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    project = tmp_path / "agent.flp"
    project.write_bytes(b"FLhd")
    control = fl_saves_to(selected_channel_control(0), project)
    session, store = make_session(control=control, transport=spool, project=project)

    other = Target(pattern=2, channel=0)
    assert session.write_notes(other, NOTES, "merge").total is None
    assert store.writes == [], "an unknowable state is never recorded as truth"
    assert session.write_notes(TARGET, NOTES, "replace").total == 1
    assert session.read_notes(TARGET) == NOTES


def test_trial_bridge_write_is_confirmed_by_the_acknowledgement(monkeypatch, tmp_path, bridge_env, no_reload):
    """Live runs bdea5e90/b5343990: a trial FL cannot save, and every write
    came back "unconfirmed" while reads showed the stale file. The ack is the
    confirmation: the write is definitive, recorded, and read back at once."""
    project = project_flp(monkeypatch, tmp_path, file_notes=1)
    saves: list[bool] = []
    monkeypatch.setattr(notes_mod.controls, "save_project", lambda session: saves.append(True))
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, _ = make_session(
        control=selected_channel_control(0), transport=spool, project=project, fl_license=FLLicense.TRIAL
    )

    merged = session.write_notes(TARGET, [Note(key=64, start=1, length=1)], "merge")

    assert merged.total == 2, "the file's one note plus the merged one"
    assert [n.key for n in session.read_notes(TARGET)] == [60, 64]
    replaced = session.write_notes(TARGET, NOTES, "replace")
    assert (replaced.wrote, replaced.total) == (1, 1)
    assert session.read_notes(TARGET) == NOTES
    assert saves == [], "a trial FL is never asked to save"


def test_a_save_after_the_write_supersedes_the_record(monkeypatch, tmp_path, bridge_env, no_reload):
    """A person's Cmd+S (or any save of FL's live state) postdates the record:
    the saved project then holds what FL has, their edits included."""
    project = project_flp(monkeypatch, tmp_path, file_notes=1)
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, _ = make_session(
        control=selected_channel_control(0), transport=spool, project=project, fl_license=FLLicense.TRIAL
    )
    three = [Note(key=60 + i, start=i, length=1) for i in range(3)]

    session.write_notes(TARGET, three, "replace")
    assert session.read_notes(TARGET) == three, "the record is newer than the loaded project"

    later = time.time() + 5
    os.utime(project, (later, later))
    assert len(session.read_notes(TARGET)) == 1, "the newer save wins"


@pytest.mark.parametrize("clock_skew", [0, 3600])
def test_live_write_expires_on_same_time_file_replacement(
    monkeypatch, tmp_path, bridge_env, no_reload, clock_skew,
):
    project = project_flp(monkeypatch, tmp_path, file_notes=1)
    stamp = int(time.time()) + clock_skew
    os.utime(project, (stamp, stamp))
    session, _ = make_session(
        control=selected_channel_control(0), project=project, fl_license=FLLicense.TRIAL,
        transport=FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK}),
    )
    live = [Note(key=72, start=0, length=1)]
    session.write_notes(TARGET, live, "replace")
    assert session.read_notes(TARGET) == live
    assert session.all_notes()[(1, 0)] == live
    replacement = tmp_path / "next.flp"
    shutil.copy2(project, replacement)
    replacement.replace(project)
    assert session.read_notes(TARGET)[0].key == 60
    assert session.all_notes()[(1, 0)][0].key == 60


def test_bridge_writes_without_a_project_file_count_from_this_sessions_writes(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    """No .flp to read (create_session leaves project None): Bridge writes
    still land, a replace is fully known, and later reads count from it."""
    monkeypatch.setattr(flp, "read", lambda *_args: pytest.fail("no project must be opened"))
    snapshot = {"tempo": 100000, "ppq": 96, "playing": False, "current_pattern": 1, "mixer": [],
                "channels": [{"idx": 0, "name": "Kick", "vol": 0.78, "pan": 0.0, "muted": False, "target_mixer_track": 1}]}
    control = FakeControl(
        hello=HELLO, handlers={"channels.selectedChannel": lambda args: 0, "select_channels": lambda args: None, "state.snapshot": lambda args: snapshot}
    )
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, _ = make_session(control=control, transport=spool, project=None)

    first = session.write_notes(TARGET, NOTES, "replace")
    second = session.write_notes(TARGET, [Note(key=64, start=1, length=1)], "merge")

    assert [first.total, second.total] == [1, 2]
    assert second.track == "Kick"
    assert [n.key for n in session.read_notes(TARGET)] == [60, 64]
    assert session.write_notes(Target(pattern=2, channel=0), NOTES, "merge").total is None


def test_bridge_rewrite_saves_live_readback_for_replace_and_merge(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    """Regression: existing live notes must not leak into a stale result.

    The fake bridge response deliberately lies about its count. Each save
    exposes FL's post-write state: replace removes the legacy note, then merge
    retains the replacement and adds its note.
    """
    existing = FlpNote(position=0, length=96, key=48, channel=0, velocity=100, pan=64, pattern=1)
    replaced = FlpNote(position=0, length=96, key=60, channel=0, velocity=100, pan=64, pattern=1)
    merged = FlpNote(position=96, length=96, key=64, channel=0, velocity=100, pan=64, pattern=1)
    post_save = [[existing], [replaced], [replaced, merged]]
    saves: list[int] = []
    monkeypatch.setattr(flp, "read", lambda path: fake_project(ppq=96, notes=post_save[len(saves)]))
    monkeypatch.setattr(
        notes_mod.controls, "save_project", lambda session: (saves.append(1), rewrite(session.project))
    )
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, _ = make_session(
        control=selected_channel_control(0), transport=spool, project=tmp_path / "agent.flp"
    )
    assert session.project is not None
    session.project.write_bytes(b"FLhd")
    session.observer._baseline = {
        (1, 0): [Note(key=existing.key, start=0, length=1, velocity=existing.velocity / 127, pan=0.5)]
    }
    session.observer._baseline_revision = notes_mod.project_revision(session)

    replaced_result = session.write_notes(TARGET, [Note(key=60, start=0, length=1)], "replace")
    merged_result = session.write_notes(TARGET, [Note(key=64, start=1, length=1)], "merge")

    assert [replaced_result.total, merged_result.total] == [1, 2]
    assert saves == [1, 1]
    assert session.observer._baseline[(1, 0)] == [
        Note(key=60, start=0, length=1, velocity=100 / 127, pan=0.5),
        Note(key=64, start=1, length=1, velocity=100 / 127, pan=0.5),
    ]


def test_bridge_waits_for_fl_to_replace_the_file_before_recording_the_edit(
    monkeypatch, tmp_path, bridge_env, no_reload
):
    """FL acknowledges save before replacing the file. Its rounded velocity is the baseline."""
    project = tmp_path / "agent.flp"
    project.write_bytes(b"old")
    saved = FlpNote(position=0, length=96, key=60, channel=0, velocity=63, pan=64, pattern=1)

    def read(path):
        state = path.read_bytes()
        if state == b"partial":
            raise flp.FlpError("incomplete save")
        return fake_project(notes=[saved] if state == b"complete" else [])

    monkeypatch.setattr(flp, "read", read)
    control = selected_channel_control(0)
    stages = iter([None, b"partial", b"complete"])

    def advance(seconds):
        if not any(op == "ctl.save" for op, _ in control.calls):
            return
        state = next(stages)
        if state is None:
            project.unlink()
        else:
            project.write_bytes(state)
            rewrite(project)

    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, _ = make_session(control=control, transport=spool, project=project, sleep=advance)
    session.write_notes(TARGET, [Note(60, 0, 1, 0.49)], "replace")
    assert session.read_notes(TARGET)[0].velocity == 63 / 127
    session.observer.guard_write(TARGET)
    assert [op for op, _ in control.calls].count("ctl.save") == 1

    # Same tick on Windows. A size change alone must still trigger a poll.
    previous = project.stat().st_mtime_ns
    project.write_bytes(b"user cleared the roll")
    os.utime(project, ns=(previous, previous))
    with pytest.raises(UserEditing):
        session.observer.guard_write(TARGET)


class SongSpool(FakeSpool):
    """The Bridge on one open song: its live notes, the notes last saved, and FL's undo steps."""

    def __init__(self) -> None:
        super().__init__(responses={"ping": PING_OK, "add_notes": BRIDGE_OK, "clear_notes": BRIDGE_OK})
        self.live = [FlpNote(position=0, length=96, key=60, channel=0, velocity=100, pan=64, pattern=1)]
        self.saved = list(self.live)
        self.steps: list[list[FlpNote]] = []

    def send(self, op, **args):
        if op != "ping":
            self.steps.append(list(self.live))
            kept = [n for n in self.live if (n.pattern, n.channel) != (args["target"].pattern, args["target"].channel)]
            self.live = (self.live if args.get("mode") == "merge" else kept) + [
                FlpNote(position=int(n.start * 96), length=int(n.length * 96), key=n.key, channel=args["target"].channel,
                        velocity=round(n.velocity * 127), pan=64, pattern=args["target"].pattern)
                for n in args.get("notes", ())
            ]
        return super().send(op, **args)


def song_session(monkeypatch, tmp_path, fl_license: FLLicense, **session_args):
    project = tmp_path / "agent.flp"
    project.write_bytes(b"FLhd")
    song = SongSpool()
    monkeypatch.setattr(flp, "read", lambda path: fake_project(notes=song.saved))

    def save(_):
        song.saved = list(song.live)
        rewrite(project)

    control = selected_channel_control(0)
    control.handlers |= {
        "ctl.save": save,
        "state.undo_probe": lambda args: {"history_pos": len(song.steps), "history_last": 0},
        "general.undoUp": lambda args: setattr(song, "live", song.steps.pop()),
    }
    session, _ = make_session(control=control, transport=song, project=project, fl_license=fl_license, **session_args)
    return session, song, control


@pytest.mark.parametrize("fl_license", [FLLicense.LICENSED, FLLicense.TRIAL])
def test_after_undo_the_notes_read_as_they_were(monkeypatch, tmp_path, bridge_env, no_reload, fl_license):
    """A licensed FL saves with every edit, so after an undo the song file still held the undone notes."""
    session, song, _ = song_session(monkeypatch, tmp_path, fl_license)
    second = Target(pattern=2, channel=0)
    before, mark = session.all_notes(), session.undo_mark()
    session.write_notes(TARGET, [], "replace")
    session.write_notes(second, NOTES, "replace")

    assert session.undo(mark) == 2

    assert session.all_notes() == before
    assert session.read_notes(TARGET) == before[(1, 0)] and session.read_notes(second) == []
    assert song.saved == song.live, "the song on disk no longer holds the undone edits"
    assert session.write_notes(TARGET, NOTES, "replace").total == 1, "fl's own undo is not a producer's edit"


def test_undoing_an_edit_that_was_never_saved_does_not_save(monkeypatch, tmp_path, bridge_env, no_reload):
    """A song the producer has not saved is not saved by an undo either."""
    session, _, control = song_session(monkeypatch, tmp_path, FLLicense.LICENSED)
    with session._write_guard("write_notes"):
        session.transport.send("add_notes", target=TARGET, notes=NOTES, mode="merge")
    assert session.undo() == 1
    assert "ctl.save" not in [op for op, _ in control.calls]


def test_undoing_a_level_does_not_save_the_song(monkeypatch, tmp_path, bridge_env, no_reload):
    """The producer saved between the level change and its undo; the notes in the file are still right."""
    session, song, control = song_session(monkeypatch, tmp_path, FLLicense.LICENSED)
    control.handlers["channels.setChannelVolume"] = lambda args: song.steps.append(list(song.live))
    session.write_notes(TARGET, NOTES, "replace")
    before = session.read_notes(TARGET)
    with session._write_guard("set_channel_levels"):
        session._history.take_back("channels.setChannelVolume", [0, 0.8, 0])
        session.link.command("channels.setChannelVolume", [0, 0.5, 0])
        rewrite(session.project)
    control.calls.clear()
    assert session.undo() == 1
    assert "ctl.save" not in [op for op, _ in control.calls]
    assert session.read_notes(TARGET) == before


def test_undo_says_so_when_fl_does_not_save_the_song_again(monkeypatch, tmp_path, bridge_env, no_reload):
    session, song, control = song_session(monkeypatch, tmp_path, FLLicense.LICENSED)
    session.write_notes(TARGET, NOTES, "replace")
    session.write_notes(TARGET, [], "replace")
    save = control.handlers["ctl.save"]
    control.handlers["ctl.save"] = lambda args: None
    with pytest.raises(errors.ToolError, match="undone in FL Studio") as failure:
        session.undo()
    assert not failure.value.retryable
    control.handlers["ctl.save"] = save
    session.save_project()
    assert session.read_notes(TARGET)[0].key == NOTES[0].key
    assert session.undo() == 1, "the earlier edit can still be taken back"


def test_a_save_that_left_the_song_file_as_it_was_is_no_readback(monkeypatch, tmp_path, bridge_env, no_reload):
    """Seen live after #306: a real replace read "(0)" in its action sentence. FL
    acknowledged ctl.save without rewriting the session's project (another song open,
    or the file not written yet), and that file's notes from before the write (none on
    this channel) were taken as FL's state. A save that leaves the file as it was is no
    readback: FL's acknowledgement confirms the write, as on a trial FL."""
    project = project_flp(monkeypatch, tmp_path, file_notes=0)
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    control = selected_channel_control(0)  # acknowledges ctl.save and leaves the file alone
    session, _ = make_session(control=control, transport=spool, project=project)
    three = [Note(key=60 + i, start=i, length=1) for i in range(3)]

    result = session.write_notes(TARGET, three, "replace")

    assert "ctl.save" in [op for op, _ in control.calls], "FL was asked to save"
    assert (result.wrote, result.total) == (3, 3)
    assert session.read_notes(TARGET) == three
    actions = ActionLog()
    actions.called("write_notes", {"target": TARGET}, result)
    assert actions.sentences() == [f"Replaced the notes on {result.track} (3 notes)"]


def test_ppq_stamp_is_the_live_one_even_when_the_file_is_unreadable(monkeypatch, tmp_path, bridge_env, no_reload):
    def unreadable(path):
        raise flp.FlpError("torn header")

    monkeypatch.setattr(flp, "read", unreadable)
    spool = FakeSpool(responses={"ping": PING_OK, "add_notes": BRIDGE_OK})
    session, _ = make_session(
        control=selected_channel_control(0), transport=spool, project=template_copy(tmp_path)
    )

    session.write_notes(TARGET, NOTES, "merge")

    assert spool.sent[-1][1]["ppq"] == HELLO.ppq


# -- the heartbeat parser fails closed ----------------------------------------


def test_heartbeat_missing_file_fails_closed():
    hb = read_heartbeat(Path("/nonexistent/heartbeat.txt"))
    assert hb.age == math.inf and hb.at is None and hb.proto is None


def test_heartbeat_garbage_fails_closed(tmp_path):
    junk = tmp_path / "hb.txt"
    junk.write_text("unix_time=not-a-number\nproto=soon\nnoise\n", encoding="utf-8")
    hb = read_heartbeat(junk)
    assert hb.age == math.inf and hb.proto is None


@pytest.mark.parametrize("stamp", [b"-1", b"99999999", b"7" * 400, b"\xff"])
def test_corrupt_heartbeat_cannot_stay_live_forever(tmp_path, stamp):
    path = tmp_path / "hb.txt"
    path.write_bytes(b"proto=2\nabi=ok\nrender_rate=1\nunix_time=" + stamp + b"\n")
    hb = read_heartbeat(path, clock=lambda: 100.0)
    assert hb.age == math.inf and hb.at is None


def test_heartbeat_minus_one_context_means_unknown(tmp_path):
    """L4's contract: chan=-1 ALWAYS (no FL getter exists), pat=-1 until the
    bridge's first live write. -1 maps to None, never to a real coordinate."""
    hb_file = tmp_path / "hb.txt"
    write_heartbeat(hb_file)
    hb = read_heartbeat(hb_file)
    assert hb.proto == 2 and hb.pattern is None and hb.channel is None
    hb_file.write_text("unix_time=5\nproto=2\npat=7\nchan=0\n", encoding="utf-8")
    hb = read_heartbeat(hb_file)
    assert hb.pattern == 7 and hb.channel == 0


# -- BridgeBreaker unit tests (docs/27 §3) ------------------------------------


class ScriptedPing:
    def __init__(self, *results: bool) -> None:
        self.results = list(results)
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        return self.results.pop(0)


def test_breaker_first_use_is_ping_gated():
    ping = ScriptedPing(True)
    breaker = BridgeBreaker(ping)
    assert breaker.closed is False, "half_open until a ping proves the pumps run"
    assert breaker.admit(None) is True
    assert breaker.closed is True
    assert ping.calls == 1
    assert breaker.admit(None) is True, "closed trusts the heartbeat, no re-ping"
    assert ping.calls == 1


def test_breaker_soft_failure_re_arms_the_ping_gate():
    ping = ScriptedPing(True, True)
    breaker = BridgeBreaker(ping)
    breaker.admit(None)
    breaker.record_soft_failure()  # a timeout mid-command
    assert breaker.closed is False
    assert breaker.admit(None) is True, "one ping round trip re-closes"
    assert ping.calls == 2


def test_breaker_opens_after_three_soft_failures_and_reprobes_rate_limited():
    clock = [1000.0]
    ping = ScriptedPing(False, False, False, True)
    breaker = BridgeBreaker(ping, clock=lambda: clock[0])
    for _ in range(3):
        assert breaker.admit(heartbeat_at=2000.0) is False
    assert ping.calls == 3, "three failed probes open the breaker"
    # Open: a newer heartbeat alone is not enough inside the probe interval -
    # a wedged bridge keeps ticking heartbeats (R4 B2-7).
    assert breaker.admit(heartbeat_at=2000.0) is False
    assert ping.calls == 3
    clock[0] += REOPEN_PROBE_MIN_INTERVAL_SECONDS + 1
    assert breaker.admit(heartbeat_at=2000.0) is True
    assert ping.calls == 4 and breaker.closed is True


def test_breaker_open_needs_a_heartbeat_newer_than_the_failure():
    clock = [1000.0]
    breaker = BridgeBreaker(ScriptedPing(True), clock=lambda: clock[0])
    breaker.record_success()
    breaker.record_hard_failure("add_notes command 7 unacked; FL not running")
    assert breaker.closed is False
    clock[0] += REOPEN_PROBE_MIN_INTERVAL_SECONDS + 1
    assert breaker.admit(heartbeat_at=999.0) is False, "evidence predates the failure"
    assert breaker.admit(heartbeat_at=None) is False
    assert breaker.admit(heartbeat_at=1001.0) is True, "a NEW heartbeat re-arms the probe"
    assert breaker.last_hard_fingerprint == "add_notes command 7 unacked; FL not running"


# -- routing notes through core.router.route with the REAL lanes' can_serve --


def caps(**overrides) -> Capabilities:
    base = {
        "bridge_live": True,
        "bridge_channel": 0,
        "bridge_heartbeat_at": 12345.0,
    }
    base.update(overrides)
    return Capabilities(**base)


def pick(capabilities: Capabilities, breaker: BridgeBreaker) -> str:
    """route() over the real lanes' pure can_serve predicates (no session:
    can_serve never touches it); returns the chosen lane's name."""
    op = ops_notes.WRITE.at(Target(pattern=1, channel=0))
    lanes = [BridgeLane(None), FileLane(None)]  # type: ignore[arg-type]
    return route(op, capabilities, lanes, breaker).name


def test_pick_routes_bridge_only_on_full_evidence():
    breaker = BridgeBreaker(ScriptedPing(True, True))
    assert pick(caps(), breaker) == "bridge"
    assert pick(caps(bridge_channel=3), breaker) == "bridge"

    assert pick(caps(bridge_live=False), breaker) == "project-write"
    assert pick(caps(bridge_channel=None), breaker) == "project-write"


def test_pick_never_pings_when_cheaper_evidence_already_fails():
    ping = ScriptedPing()  # any call would raise IndexError
    breaker = BridgeBreaker(ping)
    assert pick(caps(bridge_live=False), breaker) == "project-write"
    assert pick(caps(bridge_channel=None), breaker) == "project-write"
    assert ping.calls == 0
