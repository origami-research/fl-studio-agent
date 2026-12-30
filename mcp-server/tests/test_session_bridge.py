"""Notes are written through the native Bridge, behind a circuit breaker.

Each write needs evidence: a fresh proto-matched heartbeat, a ping-gated breaker, and
FL confirmed on the target (the bridge cannot see its own channel - heartbeat chan= is
always -1, VERDICT Q2). Without it the write is refused, and the song's file and FL's
process are left alone. Receipts never trust the bridge's echo.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from session_fakes import (
    BRIDGE_EPOCH,
    FIVE_CHANNEL_PROJECT,
    HELLO,
    NOTES,
    NOW,
    TARGET,
    FakeControl,
    FakeSpool,
    bridge_identity,
    bridge_ticks,
    mailbox,
    make_session,
    next_run,
    only_waits_pass_time,
    score_notes,
    song_note,
)

from fl_mcp import errors, flp, sdk
from fl_mcp.actions import ActionLog
from fl_mcp.contract import FLLicense
from fl_mcp.core.carriers import CarrierUnavailable
from fl_mcp.core.carriers import spool as spool_mod
from fl_mcp.schemas import BRIDGE_PROTO, ControlResponse, Note, SpoolResponse, Target
from fl_mcp.session import FLSession, WriteRejected, edits
from fl_mcp.session import notes as notes_mod
from fl_mcp.session.detect import (
    BRIDGE_HEARTBEAT_FILE,
    REOPEN_PROBE_MIN_INTERVAL_SECONDS,
    BridgeBreaker,
    read_heartbeat,
)

pytestmark = pytest.mark.usefixtures("known_install")

PING_OK = SpoolResponse(id=0, ok=True, op="ping")
BRIDGE_OK = SpoolResponse(id=0, ok=True, op="add_notes", notes_written=999)  # 999: a lying echo
WRITES_OK = {"ping": PING_OK, "add_notes": BRIDGE_OK, "load_in_channel": SpoolResponse(id=0, ok=True, op="load_in_channel")}


def write_heartbeat(path: Path, *, unix_time: int | None = None, proto: int | None = BRIDGE_PROTO, abi: str | None = "ok") -> None:
    """A heartbeat as the bridge writes it (docs/27 §6)."""
    lines = ["tick=12", "applied=0", bridge_identity().rstrip(), "backend=bridge"]
    lines.append(f"unix_time={int(NOW) if unix_time is None else unix_time}")
    if proto is not None:
        lines.append(f"proto={proto}")
    if abi is not None:
        lines.append(f"abi={abi}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def template_copy(tmp_path: Path) -> Path:
    """A real copy of the session template."""
    path = tmp_path / "agent.flp"
    shutil.copyfile(FIVE_CHANNEL_PROJECT, path)
    return path


@pytest.fixture()
def bridge_env(tmp_path, monkeypatch):
    """Spool rooted at tmp_path, heartbeat fresh + proto-matched; tests
    degrade it."""
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    heartbeat = mailbox(tmp_path) / BRIDGE_HEARTBEAT_FILE
    write_heartbeat(heartbeat)
    return heartbeat


ON_PATTERN_1 = {"patterns.jumpToPattern": lambda args: None, "patterns.patternNumber": lambda args: 1}


def selected_channel_control(channel: int = 0, remembered: dict[int, int] | None = None) -> FakeControl:
    """FL's own selection: one channel, and the one each pattern brings back when FL switches to it (live)."""
    remembered = remembered or {}
    selected = {"channel": channel, "pattern": 1}

    def jump(args):
        selected.update(pattern=args[0], channel=remembered.get(args[0], selected["channel"]))

    def select(args):
        selected.update(channel=args[0])
        selected.pop("beside", None)

    control = FakeControl(hello=HELLO, handlers={
        "channels.selectedChannel": lambda args: selected.get("beside", selected["channel"]) if args[1] else selected["channel"],
        "channels.selectOneChannel": select,
        "patterns.jumpToPattern": jump,
        "patterns.patternNumber": lambda args: selected["pattern"],
    })
    control.selected = selected
    return control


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

    return SimpleNamespace(ppq=ppq, notes=rows, channels=channels, notes_in=notes_in, trial_saved=False)


def project_flp(monkeypatch, tmp_path, *, ppq=192, file_notes=2):
    """The flp seams a note write touches: ppq for the stamp, notes_at for the readback."""
    notes = [
        song_note(60, channel=TARGET.channel, pattern=TARGET.pattern, ppq=ppq)
        for _ in range(file_notes)
    ]
    monkeypatch.setattr(flp, "read", lambda path: fake_project(ppq=ppq, notes=notes))

    project = tmp_path / "agent.flp"
    project.write_bytes(b"FLhd")
    return project


# -- a write reaches FL only on its target --------------------------------------


def test_stale_read_stops_before_sending_a_bridge_replacement(monkeypatch, tmp_path, bridge_env):
    project = project_flp(monkeypatch, tmp_path, file_notes=1)
    spool = FakeSpool(responses=WRITES_OK)
    session, store = make_session(control=selected_channel_control(0), transport=spool, project=project)
    track = sdk.Track(sdk.FL(session), TARGET.channel, TARGET.pattern)
    old = track.notes()
    session.link.control.saved(lambda: project_flp(monkeypatch, tmp_path, file_notes=2))  # by the user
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
def test_saved_roll_must_contain_the_requested_edit(monkeypatch, tmp_path, bridge_env,
                                                    mode, before, sent, saved):
    project = project_flp(monkeypatch, tmp_path)
    keys = list(before)

    def read(_):
        return fake_project(notes=[song_note(k) for k in keys])

    def save(_):
        keys[:] = saved
        rewrite(project)

    monkeypatch.setattr(flp, "read", read)
    control = selected_channel_control()
    control.handlers["ctl.save"] = save
    spool = FakeSpool(responses=WRITES_OK)
    session, store = make_session(control=control, transport=spool, project=project)
    with pytest.raises(WriteRejected) as refused:
        session.write_notes(TARGET, [Note(k, 0, 1) for k in sent], mode)
    assert not refused.value.retryable and "notes()" in refused.value.fix
    assert not store.writes and [n.key for n in session.read_notes(TARGET)] == saved
    assert [op for op, _ in spool.sent] == ["ping", "load_in_channel" if mode == "replace" else "add_notes"]


@pytest.mark.parametrize(("position", "length"), [(1, 1), (0, 1), (1, 2)])
def test_merge_compares_ticks_but_allows_reordering_and_other_edits(
    monkeypatch, tmp_path, bridge_env, position, length
):
    project = project_flp(monkeypatch, tmp_path)

    def hit(key, start, ticks):
        return song_note(key, start, ticks)

    rows = [hit(36, 0, 0)]  # FL's existing zero-length step
    monkeypatch.setattr(flp, "read", lambda _: fake_project(notes=rows))

    def save(_):
        rows[:0] = [hit(64, position, length), hit(67, 0, 12)]
        rewrite(project)

    control = selected_channel_control()
    control.handlers["ctl.save"] = save
    spool = FakeSpool(responses=WRITES_OK)
    session, store = make_session(control=control, transport=spool, project=project)
    sent = [Note(64, 0.5 / 96, 0)]  # Half a tick rounds up, zero length writes one tick.
    if (position, length) == (1, 1):
        assert session.write_notes(TARGET, sent, "merge").total == 3
    else:
        with pytest.raises(WriteRejected):
            session.write_notes(TARGET, sent, "merge")
        assert not store.writes


def test_fresh_heartbeat_and_matching_channel_writes_live(monkeypatch, tmp_path, bridge_env):
    project = project_flp(monkeypatch, tmp_path, ppq=192, file_notes=1)
    spool = FakeSpool(responses=WRITES_OK)
    control = selected_channel_control()

    def save(_):
        project_flp(monkeypatch, tmp_path, ppq=192, file_notes=2)
        rewrite(project)

    control.handlers["ctl.save"] = save
    session, store = make_session(control=control, transport=spool, project=project)

    added = [Note(60, 0, 0.5)]
    result = session.write_notes(TARGET, added, "merge")

    # Ping-gated first use, then the spooled command carries FL's live ppq (the
    # hello's), not the saved song's 192; the consumer never guesses.
    assert spool.sent == [
        ("ping", {}),
        ("add_notes", {"target": TARGET, "notes": added, "ppq": HELLO.ppq}),
    ]
    # A licensed FL saved, so the total is the saved file's readback, NEVER the echo (999).
    assert result.total == 2
    # Recorded against the spool command id.
    assert store.writes[0][3:] == ("merge", "bridge", spool.ids[-1])


@pytest.mark.parametrize("wrong", ["other-process", "other-load"])
def test_changed_bridge_cannot_retarget_a_session(bridge_env, wrong):
    spool = FakeSpool(responses=WRITES_OK)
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
    assert spool.project_epoch == (BRIDGE_EPOCH if wrong == "other-load" else None)  # or nothing was ever bound


@pytest.mark.parametrize("lost", ["missing", "stale", "legacy", "two-instances"])
def test_bound_session_cannot_downgrade_to_controller_only(bridge_env, lost):
    control = selected_channel_control()
    session, _ = make_session(control=control)
    session._require_write_host("save_project")
    if lost == "missing":
        bridge_env.unlink()
    elif lost == "stale":
        write_heartbeat(bridge_env, unix_time=int(NOW) - 600)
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
    # The edit under way, then the next one of the same run.
    for refusal in ("opened another song", "original project"):
        with pytest.raises(errors.ToolError, match=refusal):
            session._require_write_host("write_notes")
        assert session.transport.project_epoch == BRIDGE_EPOCH, "never bound to the song opened meanwhile"


def test_ping_gates_only_the_first_use(monkeypatch, tmp_path, bridge_env):
    project = project_flp(monkeypatch, tmp_path, ppq=96, file_notes=0)
    spool = FakeSpool(responses=WRITES_OK)
    control = selected_channel_control(0)

    def save(_):
        added = [op for op, _ in spool.sent].count("add_notes") * len(NOTES)
        rewrite(project_flp(monkeypatch, tmp_path, ppq=96, file_notes=added))

    control.handlers["ctl.save"] = save
    session, _ = make_session(control=control, transport=spool, project=project)

    session.write_notes(TARGET, NOTES, "merge")
    session.write_notes(TARGET, NOTES, "merge")

    assert [op for op, _ in spool.sent] == ["ping", "add_notes", "add_notes"]


def score_spool() -> FakeSpool:
    """Records the notes of each score sent, which is deleted once the Bridge answers."""
    spool = FakeSpool(responses=WRITES_OK)
    take = spool.take
    spool.take = lambda op, **args: take(
        op, **({"score": score_notes(args["path"])} if op == "load_in_channel" else args))
    return spool


def test_clearing_a_pattern_sends_an_empty_score(monkeypatch, tmp_path, bridge_env):
    project = project_flp(monkeypatch, tmp_path, file_notes=1)
    spool = score_spool()
    control = selected_channel_control(0)
    control.handlers["patterns.patternMax"] = lambda args: 1
    session, store = make_session(control=control, transport=spool, project=project)

    (result,) = session.clear_pattern(TARGET.pattern)

    assert result.total == 0
    assert spool.sent == [("ping", {}), ("load_in_channel", {"score": []})]
    assert store.writes[0][2:] == ([], "replace", "bridge", spool.ids[-1])


def test_clear_refuses_a_positive_ack_when_the_saved_roll_still_has_notes(monkeypatch, tmp_path, bridge_env):
    project = project_flp(monkeypatch, tmp_path, file_notes=1)
    control = fl_saves_to(selected_channel_control(0), project)
    spool = FakeSpool(responses=WRITES_OK)
    session, _ = make_session(control=control, transport=spool, project=project)
    with pytest.raises(WriteRejected, match="empty") as failure:
        session.write_notes(TARGET, [], "replace")
    assert not failure.value.retryable
    assert len(session.read_notes(TARGET)) == 1
    assert [op for op, _ in spool.sent] == ["ping", "load_in_channel"]


def test_a_write_with_no_notes_clears_on_replace_and_touches_nothing_on_merge(
    monkeypatch, tmp_path, bridge_env
):
    """Track.write([], mode="replace") is how the SDK empties a track."""
    project = project_flp(monkeypatch, tmp_path, file_notes=0)
    spool = score_spool()
    control = fl_saves_to(selected_channel_control(0), project)
    session, _ = make_session(control=control, transport=spool, project=project)

    assert session.write_notes(TARGET, [], "replace").total == 0
    assert session.write_notes(TARGET, [], "merge").total == 0

    assert spool.sent == [("ping", {}), ("load_in_channel", {"score": []})]


def assert_refused_without_writing(session: FLSession, spool: FakeSpool) -> None:
    """Without a live Bridge a write refuses plainly and touches nothing."""
    song = session.project.read_bytes()
    with pytest.raises(errors.ToolError) as excinfo:
        session.write_notes(TARGET, NOTES, "merge")
    assert excinfo.value.category == "note_plane_unavailable"
    assert "FL Studio is not ready yet" in excinfo.value.message
    assert "close any window FL Studio is showing" in excinfo.value.fix
    assert excinfo.value.retryable is True
    assert spool.sent == [], "a dead bridge must never receive commands"
    assert session.project.read_bytes() == song


def test_stale_heartbeat_refuses_a_note_write(monkeypatch, tmp_path, bridge_env):
    write_heartbeat(bridge_env, unix_time=int(NOW - 3600))
    spool = FakeSpool()
    session, _ = make_session(
        control=selected_channel_control(0), transport=spool, project=template_copy(tmp_path)
    )

    assert_refused_without_writing(session, spool)


def test_stale_heartbeat_refuses_a_session_write_before_the_bridge_timeout(
    monkeypatch, tmp_path, bridge_env
):
    """A stopped tick fails immediately, before any command waits for an answer."""
    write_heartbeat(bridge_env, unix_time=int(NOW - 3600))
    # The stopped heartbeat names a LIVE FL: the tick stopped while FL is up.
    live = mailbox(tmp_path, os.getpid()) / BRIDGE_HEARTBEAT_FILE
    live.write_text(bridge_env.read_text().replace("pid=413", f"pid={os.getpid()}"))
    spool = FakeSpool()
    control = selected_channel_control(0)
    control.pid = os.getpid()
    control.hello = control.hello.model_copy(update={"fl_pid": os.getpid()})
    session, _ = make_session(
        control=control,
        transport=spool,
        project=template_copy(tmp_path),
        session_spool_root=tmp_path,
    )

    with pytest.raises(errors.ToolError) as excinfo:
        session.write_notes(TARGET, NOTES, "merge")

    # The producer hears the diagnosis (a loaded bridge whose GUI-thread tick
    # stopped: locked Mac, modal dialog), never only "not ready".
    assert excinfo.value.category == "note_plane_unavailable"
    assert "stopped responding" in excinfo.value.message
    assert "locked screen" in excinfo.value.fix
    assert excinfo.value.retryable is True
    assert spool.sent == []
    assert session.project.read_bytes() == FIVE_CHANNEL_PROJECT.read_bytes()


def test_stale_heartbeat_with_fl_gone_is_not_blamed_on_the_gui_thread(
    monkeypatch, tmp_path, bridge_env
):
    """No live bridge pid: the stopped tick is FL being gone, not a stalled GUI
    thread, so the write hears the plain "prepared song is not open" refusal."""
    write_heartbeat(bridge_env, unix_time=int(NOW - 3600))
    monkeypatch.setattr("fl_mcp.session.notes.pid_alive", lambda pid: False)
    spool = FakeSpool()
    session, _ = make_session(
        control=selected_channel_control(0),
        transport=spool,
        project=template_copy(tmp_path),
        session_spool_root=tmp_path,
    )

    assert_refused_without_writing(session, spool)


@pytest.mark.parametrize("proto", [None, 1], ids=["missing", "mismatched"])
def test_unspoken_heartbeat_proto_refuses_a_note_write(monkeypatch, tmp_path, bridge_env, proto):
    """A failed handshake is an update problem, not a reason to open another song."""
    write_heartbeat(bridge_env, proto=proto)
    spool = FakeSpool()
    control = selected_channel_control(0)
    session, _ = make_session(control=control, transport=spool, project=template_copy(tmp_path))

    with pytest.raises(errors.ToolError) as refused:
        session.write_notes(TARGET, NOTES, "merge")
    assert refused.value.category == "note_plane_unavailable"
    assert ("has not passed its check" if proto is None else "different releases") in refused.value.message
    assert ("update FL Studio Agent" if proto is None else "fl-mcp-install") in refused.value.fix
    assert refused.value.retryable is False
    assert [op for op in control.frames if op != "state.undo_probe"] == ["ctl.hello"]
    assert spool.sent == []


def test_a_target_selected_beside_another_channel_becomes_the_only_one(
    monkeypatch, tmp_path, bridge_env
):
    """The first selected channel matching the target does not prove it is the only one."""
    project = project_flp(monkeypatch, tmp_path)
    selected = [0, 5]
    control = FakeControl(hello=HELLO, handlers={
        "channels.selectedChannel": lambda args: selected[min(args[1], len(selected) - 1)],
        "channels.selectOneChannel": lambda args: selected.__setitem__(slice(None), args[:1]),
        **ON_PATTERN_1,
    })
    spool = FakeSpool(responses=WRITES_OK)
    session, _ = make_session(control=control, transport=spool, project=project)

    session.write_notes(TARGET, NOTES, "merge")
    assert selected == [0]


@pytest.mark.parametrize("notes", [NOTES, []])
def test_nothing_runs_between_the_confirmed_selection_and_the_write(
    monkeypatch, tmp_path, bridge_env, notes
):
    """All of it is one call to FL's controller script, so no click comes between them."""
    project = project_flp(monkeypatch, tmp_path)
    control = selected_channel_control(3)
    spool = FakeSpool(responses=WRITES_OK)
    before_send: list[list[str]] = []
    real_take = spool.take
    spool.take = lambda op, **args: (before_send.append([c for c, _ in control.calls]), real_take(op, **args))[1]
    session, _ = make_session(
        control=control, transport=spool, project=project, fl_license=FLLicense.TRIAL
    )

    session.write_notes(TARGET, notes, "replace")
    assert before_send[-1][-6:] == [
        "ctl.edit",
        "patterns.jumpToPattern", "channels.selectOneChannel",
        "patterns.patternNumber", "channels.selectedChannel", "channels.selectedChannel",
    ]


@pytest.mark.parametrize("notes", [NOTES, []])
def test_a_pattern_that_remembers_another_channel_is_still_edited_on_the_target(
    monkeypatch, tmp_path, bridge_env, notes
):
    """Live, FL 26.1.5: switching to a pattern selects the channel stored with it, and the
    notes went there. The edit happens with FL on the target's pattern and channel."""
    project = project_flp(monkeypatch, tmp_path)
    control = selected_channel_control(3, remembered={1: 2, 4: 3})
    control.selected["pattern"] = 4
    spool = FakeSpool(responses=WRITES_OK)
    landed = []
    real_take = spool.take
    spool.take = lambda op, **args: (landed.append((op, dict(control.selected))), real_take(op, **args))[1]
    session, _ = make_session(control=control, transport=spool, project=project)

    session.write_notes(TARGET, notes, "replace")
    assert landed[-1] == ("load_in_channel", {"channel": 0, "pattern": 1})


def test_a_pattern_fl_does_not_switch_to_is_never_written(monkeypatch, tmp_path, bridge_env):
    project = project_flp(monkeypatch, tmp_path)
    control = selected_channel_control(0)
    control.handlers["patterns.patternNumber"] = lambda args: 7
    spool = FakeSpool(responses=WRITES_OK)
    session, _ = make_session(control=control, transport=spool, project=project)

    with pytest.raises(errors.ToolError, match=r"No notes were written to pattern 1.*stayed on pattern 7"):
        session.write_notes(TARGET, NOTES, "merge")
    assert [op for op, _ in spool.sent] == ["ping"]


@pytest.mark.parametrize("answer", [True, 1.0, "1", None])
def test_a_selected_channel_that_is_not_a_channel_number_stops_the_write(monkeypatch, tmp_path, bridge_env, answer):
    """``True`` and ``1.0`` equal channel 1 in Python; they are not FL naming channel 1."""
    session, song, control = song_session(monkeypatch, tmp_path, FLLicense.TRIAL)
    control.handlers["channels.selectedChannel"] = lambda _: answer

    with pytest.raises(errors.ToolError, match=r"No notes were written to pattern 1, channel 1.*selected channels"):
        session.write_notes(Target(channel=1, pattern=1), NOTES, "merge")
    assert [op for op, _ in control.calls].count("channels.selectOneChannel") == 1
    assert [op for op, _ in song.sent if op != "ping"] == []


CLICKED = [
    ({"channel": 5}, r"FL Studio selected channels \[5\]"),
    ({"channel": -1}, r"FL Studio selected channels \[-1\]"),  # none
    ({"beside": 5}, r"FL Studio selected channels \[0, 5\]"),  # a second channel, which a score goes into as well
    ({"pattern": 6}, "FL Studio stayed on pattern 6"),
    ({"channel": None}, "FL Studio answered"),
]


def as_fl_selects(control: FakeControl, act) -> None:
    """Run ``act`` in FL once, after it selected the target and before the controller script checks that."""
    select, waiting = control.handlers["channels.selectOneChannel"], [act]

    def selecting(args):
        select(args)
        if waiting:
            waiting.pop()()

    control.handlers["channels.selectOneChannel"] = selecting


def click(control: FakeControl, clicked: dict) -> None:
    """The user clicks in FL. A channel of None: FL stops saying what is selected."""
    control.selected.update(clicked)
    if clicked.get("channel", 0) is None:
        del control.handlers["channels.selectedChannel"]


@pytest.mark.parametrize("selected_after", [{"channel": 5}, {"beside": 5}], ids=["another channel", "a second channel"])
@pytest.mark.parametrize("when", ["before the check", "after the load"])
def test_a_note_drawn_by_hand_stays_wherever_the_click_before_it_falls(
    monkeypatch, tmp_path, bridge_env, selected_after, when
):
    session, song, control = song_session(monkeypatch, tmp_path, FLLicense.TRIAL)
    monkeypatch.setattr(edits, "known_fl_pids", lambda: [HELLO.fl_pid])  # FL is open, so a refusal is not its end

    def click_and_draw() -> None:
        click(control, selected_after)
        song.by_hand(70)

    if when == "before the check":
        as_fl_selects(control, click_and_draw)
        with pytest.raises(errors.ToolError, match="No notes were written") as refusal:
            session.write_notes(TARGET, NOTES, "replace")
        assert refusal.value.retryable is False
        assert [op for op, _ in song.sent] == ["ping"]
    else:
        send = song.take

        def loaded(op, **args):
            send(op, **args)
            if op == "load_in_channel":
                click_and_draw()

        song.take = loaded
        session.write_notes(TARGET, NOTES, "replace")

    next_run(session)
    drawn, asked = list(song.live), [op for op, _ in song.sent if op != "ping"]
    with pytest.raises(errors.ToolError, match="trial cannot save"):  # nor does the next one delete it
        session.write_notes(TARGET, NOTES, "replace")
    assert song.live == drawn and [n.key for n in song.live] == [60, 70], "the target's note and the user's both stay"
    assert [op for op, _ in song.sent if op != "ping"] == asked


@pytest.mark.parametrize("clicked, moved", CLICKED)
@pytest.mark.parametrize("mode", ["replace", "merge"])
@pytest.mark.parametrize("fl_license", [FLLicense.LICENSED, FLLicense.TRIAL])
def test_an_edit_that_would_land_elsewhere_never_runs(
    monkeypatch, tmp_path, bridge_env, clicked, moved, mode, fl_license
):
    session, song, control = song_session(monkeypatch, tmp_path, fl_license)
    before = session.all_notes()
    as_fl_selects(control, lambda: click(control, clicked))

    with pytest.raises(errors.WriteRejected, match=f"No notes were written to pattern 1, channel 0.*{moved}") as refusal:
        session.write_notes(TARGET, NOTES, mode)

    assert not refusal.value.retryable and refusal.value.fix.startswith(errors.STOP)
    assert [op for op, _ in song.sent] == ["ping"] and song.steps == []
    assert session.all_notes() == before == {(1, 0): [flp.tool_note(n.record) for n in song.live]}


def test_an_open_piano_roll_is_closed_before_the_bridge_writes(monkeypatch, tmp_path, bridge_env):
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
            "channels.selectOneChannel": lambda args: None,
            "ui.getVisible": lambda args: visible["piano roll"] if args == [3] else 0,
            "ui.hideWindow": hide,
            **ON_PATTERN_1,
        },
    )
    spool = FakeSpool(responses=WRITES_OK)
    real_take = spool.take
    spool.take = lambda op, **args: (order.append(op), real_take(op, **args))[1]
    session, _ = make_session(control=control, transport=spool, project=project)

    session.write_notes(TARGET, NOTES, "merge")
    assert order[-2:] == ["hide", "add_notes"]
    assert visible["piano roll"] == 0


def test_a_closed_piano_roll_is_left_alone_and_a_failed_close_still_writes(
    monkeypatch, tmp_path, bridge_env
):
    project = project_flp(monkeypatch, tmp_path)
    control = selected_channel_control(0)  # no ui handlers: the close attempt fails
    spool = FakeSpool(responses=WRITES_OK)
    session, _ = make_session(control=control, transport=spool, project=project)

    session.write_notes(TARGET, NOTES, "merge")
    assert "ui.hideWindow" not in [op for op, _ in control.calls]
    assert [op for op, _ in spool.sent][-1] == "add_notes"


@pytest.mark.parametrize("fault, again", [("never sent", True), ("FL busy", True), ("refused", False), ("lost", False)])
def test_only_an_edit_fl_certainly_did_not_get_is_offered_again(monkeypatch, tmp_path, bridge_env, fault, again):
    """ENGINE-MODEL-EVIDENCE: a refusal or a lost answer stops the edit, however little it seems to have done."""
    control = selected_channel_control(0)
    refused = SpoolResponse(id=0, ok=False, op="add_notes", err="no piano roll")
    spool = FakeSpool(responses={**WRITES_OK, **({"add_notes": refused} if fault == "refused" else {})})
    session, _ = make_session(control=control, transport=spool, project=project_flp(monkeypatch, tmp_path))
    if fault == "never sent":
        def unsendable(command):
            raise CarrierUnavailable("no settings folder")

        spool.offer = unsendable
    elif fault == "FL busy":
        control.handlers["ctl.edit"] = lambda args: ControlResponse(
            id=1, ok=False, err="RuntimeError: Operation unsafe at current time"
        )
    elif fault == "lost":
        def lost(args):
            control._script("ctl.edit", args)
            raise errors.control_outcome_unknown()

        control.handlers["ctl.edit"] = lost

    with pytest.raises(errors.ToolError) as failure:
        session.write_notes(TARGET, NOTES, "merge")

    assert failure.value.retryable is again
    assert (errors.STOP in failure.value.fix) is not again
    sent = [op for op, _ in spool.sent if op != "ping"]
    assert sent == ([] if again else ["add_notes"]), "and what FL got, it got once"


def test_mismatched_target_selects_and_verifies_before_bridge_write(
    monkeypatch, tmp_path, bridge_env
):
    """Q2 regression: select exactly the target, verify it, then write live."""
    project = project_flp(monkeypatch, tmp_path)
    selected = {"channel": 3}

    def select(args):
        assert args == [0, 1]
        selected["channel"] = args[0]

    control = FakeControl(
        hello=HELLO,
        handlers={
            "channels.selectedChannel": lambda args: selected["channel"],
            "channels.selectOneChannel": select,
            **ON_PATTERN_1,
        },
    )
    spool = FakeSpool(responses=WRITES_OK)
    session, _ = make_session(control=control, transport=spool, project=project)

    session.write_notes(TARGET, NOTES, "merge")
    assert [op for op, _ in control.calls].count("channels.selectOneChannel") == 1
    assert selected == {"channel": 0}
    assert [op for op, _ in spool.sent] == ["ping", "add_notes"]


def test_channel_selection_readback_mismatch_refuses_before_bridge_command(
    monkeypatch, tmp_path, bridge_env
):
    """FL kept another channel selected: that is a refusal, and it can never write the wrong roll."""
    project = project_flp(monkeypatch, tmp_path)
    control = FakeControl(
        hello=HELLO,
        handlers={
            "channels.selectedChannel": lambda args: 3,
            "channels.selectOneChannel": lambda args: None,
            **ON_PATTERN_1,
        },
    )
    spool = FakeSpool(responses=WRITES_OK)
    session, _ = make_session(control=control, transport=spool, project=project)

    with pytest.raises(WriteRejected, match=r"No notes were written.*selected channels \[3\]") as excinfo:
        session.write_notes(TARGET, NOTES, "merge")

    assert not excinfo.value.retryable and excinfo.value.fix.startswith(errors.STOP)
    assert spool.sent == [("ping", {})]


def test_wire_down_cannot_authorize_a_note_write(
    monkeypatch, tmp_path, bridge_env
):
    """R2 §3.2: the bridge cannot see its own channel and
    with the wire down nobody can - correctness beats liveness."""
    spool = FakeSpool(responses={"ping": PING_OK})
    session, _ = make_session(control=None, transport=spool, project=template_copy(tmp_path))

    with pytest.raises(errors.ToolError) as refusal:
        session.write_notes(TARGET, NOTES, "merge")
    assert refusal.value.category == "control_plane_unavailable"
    assert spool.sent == []
    assert session.project.read_bytes() == FIVE_CHANNEL_PROJECT.read_bytes()


@pytest.mark.parametrize("version", [(26, 1, 6, 5639), (26, 2, 3, 5893), (99, 0, 0, 1)])
def test_another_selected_channel_is_switched_to_the_target(monkeypatch, tmp_path, bridge_env, version):
    """On any version, FL selects the target's channel and confirms it, then the Bridge writes."""
    project = project_flp(monkeypatch, tmp_path)
    spool = FakeSpool(responses=WRITES_OK)
    selected = {"channel": 3}
    session, _ = make_session(
        control=FakeControl(
            hello=HELLO.model_copy(update={"fl_version": version}),
            handlers={
                "channels.selectedChannel": lambda args: selected["channel"],
                "channels.selectOneChannel": lambda args: selected.update(channel=args[0]),
                **ON_PATTERN_1,
            },
        ),
        transport=spool,
        project=project,
    )

    session.write_notes(TARGET, NOTES, "merge")
    assert selected == {"channel": TARGET.channel}


# -- the breaker at the session seam ------------------------------------------


def test_prewarm_closes_the_breaker_before_the_first_bridge_write(
    monkeypatch, tmp_path, bridge_env
):
    project = project_flp(monkeypatch, tmp_path)
    spool = FakeSpool(responses=WRITES_OK)
    control = selected_channel_control(0)
    session, _ = make_session(control=control, transport=spool, project=project)

    session.prewarm()
    assert control.frames == []  # prewarm only needs the Bridge, never the MIDI ports

    assert session.breaker.closed is True
    session.write_notes(TARGET, NOTES, "merge")
    assert [op for op, _ in spool.sent] == ["ping", "add_notes"]


def test_a_failed_prewarm_checks_the_bridge_again_on_the_first_write(monkeypatch, tmp_path, bridge_env):
    project = project_flp(monkeypatch, tmp_path)
    spool = FakeSpool()  # no ping response: the bridge cannot prove its pumps run
    session, _ = make_session(control=selected_channel_control(0), transport=spool, project=project)

    session.prewarm()
    assert session.breaker.closed is False

    spool.responses |= {"ping": PING_OK, "add_notes": BRIDGE_OK}
    session.write_notes(TARGET, NOTES, "merge")
    assert [op for op, _ in spool.sent] == ["ping", "ping", "add_notes"]


@pytest.mark.parametrize("notes", [NOTES, []], ids=["write", "clear"])
@pytest.mark.parametrize(("fault", "sent", "logged"), [
    ("no-bridge", [], None),
    # A wedged FL keeps writing heartbeats while its pumps never run (R4 B2-7).
    ("failed-check", ["ping"], "failed its check"),
    ("open-breaker", [], "failed its check"),
])
def test_a_bridge_that_cannot_take_notes_refuses_and_leaves_fl_alone(
    monkeypatch, tmp_path, bridge_env, caplog, fault, sent, logged, notes
):
    """The Bridge is the only note writer. When it cannot take the notes, the song's file is
    not rewritten, FL is not asked to save, and no process is signalled or started (#489)."""
    now = [float(int(NOW))]
    spool = FakeSpool()
    control = selected_channel_control(0)
    project = template_copy(tmp_path)
    session, store = make_session(control=control, transport=spool, project=project, clock=lambda: now[0])
    if fault == "no-bridge":
        bridge_env.unlink()
    elif fault == "open-breaker":
        session.confirm_song(BRIDGE_EPOCH, HELLO)  # an earlier edit already proved the song
        now[0] = read_heartbeat(bridge_env, clock=lambda: now[0]).at
        session.breaker.record_hard_failure("add_notes command 7 unacked; FL not running")
    processes: list[object] = []
    with monkeypatch.context() as spied, caplog.at_level("WARNING"), pytest.raises(errors.ToolError) as refused:
        spied.setattr(os, "kill", lambda pid, sig: processes.append((pid, sig)) if sig else None)
        spied.setattr(subprocess, "run", lambda *args, **kwargs: processes.append(args))
        spied.setattr(subprocess, "Popen", lambda *args, **kwargs: processes.append(args))
        session.write_notes(TARGET, notes, "replace")

    assert refused.value.category == "note_plane_unavailable"
    if fault == "no-bridge":  # in the mixer, and never heard from: only a restart of FL helps
        assert "not answering" in refused.value.message and "restart FL Studio" in refused.value.fix
    else:
        assert refused.value.retryable
        assert refused.value.message == "FL Studio is not ready yet, so these notes were not written."
        assert any(logged in r.message for r in caplog.records)
    assert [op for op, _ in spool.sent] == sent
    assert not {"ctl.save", "channels.selectOneChannel", "patterns.jumpToPattern"} & {op for op, _ in control.calls}
    assert project.read_bytes() == FIVE_CHANNEL_PROJECT.read_bytes()
    assert store.writes == [] and processes == []

    now[0] += 1  # the Bridge answers again, with a newer heartbeat
    write_heartbeat(bridge_env, unix_time=int(now[0]))
    control.report()
    spool.responses |= WRITES_OK
    assert session.write_notes(TARGET, notes, "replace").total == len(notes)


def test_bridge_refusal_raises_and_records_nothing(monkeypatch, tmp_path, bridge_env, caplog):
    project = project_flp(monkeypatch, tmp_path)
    spool = FakeSpool(
        responses={
            "ping": PING_OK,
            "add_notes": SpoolResponse(id=0, ok=False, op="add_notes", err="no plugin host"),
        }
    )
    session, store = make_session(control=selected_channel_control(0), transport=spool, project=project)

    with caplog.at_level("WARNING"), pytest.raises(WriteRejected, match=r"No notes were written.*FL Studio refused it"):
        session.write_notes(TARGET, NOTES, "merge")
    assert any("no plugin host" in r.message for r in caplog.records), "the Bridge's reason is logged"
    assert store.writes == []
    assert session.breaker.closed is False, "a refusal re-arms the ping gate"


def test_bridge_timeout_propagates_and_soft_fails_while_fl_lives(
    monkeypatch, tmp_path, bridge_env
):
    project = project_flp(monkeypatch, tmp_path)
    monkeypatch.setattr(edits, "known_fl_pids", lambda: [413])
    spool = FakeSpool(responses={"ping": PING_OK})  # no add_notes response
    session, store = make_session(control=selected_channel_control(0), transport=spool, project=project)

    with pytest.raises(WriteRejected, match="The notes may have been written") as excinfo:
        session.write_notes(TARGET, NOTES, "merge")
    assert excinfo.value.retryable is False and "Do not repeat the edit" in excinfo.value.fix
    assert [op for op, _ in spool.sent].count("add_notes") == 1
    assert store.writes == []
    assert session.breaker.closed is False
    assert session.breaker.last_hard_fingerprint is None


def test_bridge_timeout_with_fl_dead_is_a_hard_failure(monkeypatch, tmp_path, bridge_env):
    """An unacked command with FL gone: the command may have been the trigger,
    so the breaker opens outright and remembers the fingerprint."""
    project = project_flp(monkeypatch, tmp_path)
    monkeypatch.setattr(edits, "known_fl_pids", lambda: [])
    spool = FakeSpool(responses={"ping": PING_OK})
    session, _ = make_session(control=selected_channel_control(0), transport=spool, project=project)

    with pytest.raises(errors.ToolError):
        session.write_notes(TARGET, NOTES, "merge")
    assert session.breaker.closed is False
    assert "failed; FL not running" in session.breaker.last_hard_fingerprint


def test_failed_saved_readback_leaves_the_acknowledgement_as_confirmation(
    monkeypatch, tmp_path, bridge_env
):
    """A torn project file: a merge onto notes nobody can read has no knowable total, a
    replacement of them is refused, and FL's acknowledgement confirms one of an empty pattern."""
    def torn(path):
        raise flp.FlpError("torn header")

    monkeypatch.setattr(flp, "read", torn)
    spool = FakeSpool(responses=WRITES_OK)
    project = tmp_path / "agent.flp"
    project.write_bytes(b"FLhd")
    control = fl_saves_to(selected_channel_control(0), project)
    session, store = make_session(control=control, transport=spool, project=project)

    other = Target(pattern=2, channel=0)
    assert session.write_notes(other, NOTES, "merge").total is None
    with pytest.raises(errors.NotePlaneUnavailable, match="could not be read"):
        session.write_notes(other, NOTES, "replace")
    assert store.writes == [], "an unknowable state is never recorded as truth"
    control.handlers["patterns.isPatternDefault"] = lambda args: True
    assert session.write_notes(TARGET, NOTES, "replace").total == 1
    assert session.read_notes(TARGET) == NOTES


def test_trial_bridge_write_is_confirmed_by_the_acknowledgement(monkeypatch, tmp_path, bridge_env):
    """Live runs bdea5e90/b5343990: a trial FL cannot save, and every write
    came back "unconfirmed" while reads showed the stale file. The ack is the
    confirmation: the write is definitive, recorded, and read back at once."""
    project = project_flp(monkeypatch, tmp_path, file_notes=1)
    saves: list[bool] = []
    monkeypatch.setattr(notes_mod.controls, "save_project", lambda session: saves.append(True))
    spool = FakeSpool(responses=WRITES_OK)
    session, _ = make_session(
        control=selected_channel_control(0), transport=spool, project=project, fl_license=FLLicense.TRIAL
    )

    merged = session.write_notes(TARGET, [Note(key=64, start=1, length=1)], "merge")

    assert merged.total == 2, "the file's one note plus the merged one"
    assert [n.key for n in session.read_notes(TARGET)] == [60, 64]
    assert saves == [], "a trial FL is never asked to save"


def test_a_save_after_the_write_supersedes_the_record(monkeypatch, tmp_path, bridge_env):
    """A person's Cmd+S (or any save of FL's live state) postdates the record:
    the saved project then holds what FL has, their edits included."""
    project = project_flp(monkeypatch, tmp_path, file_notes=1)
    spool = FakeSpool(responses=WRITES_OK)
    session, _ = make_session(
        control=selected_channel_control(0), transport=spool, project=project, fl_license=FLLicense.TRIAL
    )
    three = [Note(key=60 + i, start=i, length=1) for i in range(3)]

    session.write_notes(TARGET, three, "replace")
    assert session.read_notes(TARGET) == three, "the record is newer than the loaded project"

    later = time.time() + 5
    session.link.control.saved(lambda: os.utime(project, (later, later)))
    assert len(session.read_notes(TARGET)) == 1, "the newer save wins"


@pytest.mark.parametrize("clock_skew", [0, 3600])
def test_live_write_expires_on_same_time_file_replacement(
    monkeypatch, tmp_path, bridge_env, clock_skew,
):
    project = project_flp(monkeypatch, tmp_path, file_notes=1)
    stamp = int(NOW) + clock_skew
    os.utime(project, (stamp, stamp))
    session, _ = make_session(
        control=selected_channel_control(0), project=project, fl_license=FLLicense.TRIAL,
        transport=FakeSpool(responses=WRITES_OK),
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
    monkeypatch, tmp_path, bridge_env
):
    """No .flp to read (create_session leaves project None): Bridge writes
    still land, a replace is fully known, and later reads count from it."""
    monkeypatch.setattr(flp, "read", lambda *_args: pytest.fail("no project must be opened"))
    snapshot = {"tempo": 100000, "ppq": 96, "playing": False, "current_pattern": 1, "mixer": [],
                "channels": [{"idx": 0, "name": "Kick", "vol": 0.78, "pan": 0.0, "muted": False, "target_mixer_track": 1}]}
    control = selected_channel_control()
    control.handlers["state.snapshot"] = lambda args: snapshot
    control.handlers["patterns.isPatternDefault"] = lambda args: args == [1]  # pattern 2 already has something
    spool = FakeSpool(responses=WRITES_OK)
    session, _ = make_session(control=control, transport=spool, project=None)

    first = session.write_notes(TARGET, NOTES, "replace")
    second = session.write_notes(TARGET, [Note(key=64, start=1, length=1)], "merge")

    assert [first.total, second.total] == [1, 2]
    assert second.track == "Kick"
    assert [n.key for n in session.read_notes(TARGET)] == [60, 64]
    assert session.write_notes(Target(pattern=2, channel=0), NOTES, "merge").total is None


def test_bridge_rewrite_saves_live_readback_for_replace_and_merge(
    monkeypatch, tmp_path, bridge_env
):
    """Regression: existing live notes must not leak into a stale result.

    The fake bridge response deliberately lies about its count. Each save
    exposes FL's post-write state: replace removes the legacy note, then merge
    retains the replacement and adds its note.
    """
    existing, replaced, merged = song_note(48), song_note(60, velocity=102), song_note(64, 96)
    post_save = [[existing], [replaced], [replaced, merged]]
    saves: list[int] = []
    monkeypatch.setattr(flp, "read", lambda path: fake_project(ppq=96, notes=post_save[len(saves)]))
    monkeypatch.setattr(
        notes_mod.controls, "save_project",
        lambda session, delays: session.link.control.saved(lambda: (saves.append(1), rewrite(session.project))),
    )
    spool = FakeSpool(responses=WRITES_OK)
    (tmp_path / "agent.flp").write_bytes(b"FLhd")
    session, _ = make_session(
        control=selected_channel_control(0), transport=spool, project=tmp_path / "agent.flp"
    )

    replaced_result = session.write_notes(TARGET, [Note(key=60, start=0, length=1)], "replace")
    merged_result = session.write_notes(TARGET, [Note(key=64, start=1, length=1)], "merge")

    assert [replaced_result.total, merged_result.total] == [1, 2]
    assert saves == [1, 1]
    assert session.read_notes(TARGET) == [
        Note(key=60, start=0, length=1, velocity=102 / 127, pan=0.5),
        Note(key=64, start=1, length=1, velocity=100 / 127, pan=0.5),
    ]


def test_bridge_waits_for_fl_to_replace_the_file_before_recording_the_edit(
    monkeypatch, tmp_path, bridge_env
):
    """FL acknowledges save before replacing the file. Its rounded velocity is the baseline."""
    project = tmp_path / "agent.flp"
    project.write_bytes(b"old")
    saved = song_note(60, velocity=62)

    def read(path):
        state = path.read_bytes()
        if state == b"partial":
            raise flp.FlpError("incomplete save")
        return fake_project(notes=[saved] if state == b"complete" else [])

    monkeypatch.setattr(flp, "read", read)
    control = selected_channel_control(0)
    stages = iter([None, b"partial", b"complete"])

    def advance(seconds):
        bridge_ticks()
        if not any(op == "ctl.save" for op, _ in control.calls):
            return
        state = next(stages)
        if state is None:
            project.unlink()
        else:
            project.write_bytes(state)
            rewrite(project)
        if state == b"complete":
            control.saved(lambda: None)

    spool = FakeSpool(responses=WRITES_OK)
    session, _ = make_session(control=control, transport=spool, project=project, sleep=advance)
    session.write_notes(TARGET, [Note(60, 0, 1, 0.49)], "replace")
    assert session.read_notes(TARGET)[0].velocity == 62 / 127
    assert not session.note_writer.changed(TARGET)
    assert [op for op, _ in control.calls].count("ctl.save") == 1

    # Same tick on Windows. A size change alone must still show the user's edit.
    previous = project.stat().st_mtime_ns
    project.write_bytes(b"user cleared the roll")
    os.utime(project, ns=(previous, previous))
    control.saves += 1
    control.report()
    with pytest.raises(WriteRejected, match="changed"):
        session.write_notes(TARGET, NOTES, "replace")


class SongSpool(FakeSpool):
    """The Bridge on one open song: its live notes, the notes last saved, and FL's undo steps."""

    def __init__(self, selected: dict[str, int]) -> None:
        super().__init__(responses=WRITES_OK)
        self.selected = selected
        self.live = [song_note(60)]
        self.saved = list(self.live)
        self.steps: list[list[flp.SongNote]] = []
        self.edits = 0  # the changes of FL's undo history, as its controller counts them
        self.outside = 0  # those made by hand
        self.changed = 0  # FL's own flag: 1 once anything changed since its last save

    def by_hand(self, *keys: int) -> None:
        """The user draws notes in FL, or changes something else there: one undo step."""
        self.steps.append(self.live)
        self.live = [*self.live, *[song_note(key, 192, 48) for key in keys]]
        self.edits += 1
        self.outside += 1
        self.changed = 1

    def take(self, op, **args):
        if op != "ping":
            self.edits += 1
            self.changed = 1
            pattern, channels = self.selected["pattern"], [self.selected["channel"]]
            added = args.get("notes", ())
            if op == "load_in_channel":  # FL loads a score into every selected channel, a step for each (live)
                added = score_notes(args["path"])
                channels += [self.selected["beside"]] if "beside" in self.selected else []
            for channel in channels:
                self.steps.append(self.live)
                kept = [n for n in self.live if op != "load_in_channel" or (n.pattern, n.channel) != (pattern, channel)]
                self.live = kept + [
                    song_note(n.key, round(n.start * 96), round(n.length * 96), velocity=round(n.velocity * 127),
                              pattern=pattern, channel=channel)
                    for n in added
                ]
        super().take(op, **args)


def song_session(monkeypatch, tmp_path, fl_license: FLLicense, **session_args):
    project = tmp_path / "agent.flp"
    project.write_bytes(b"FLhd")
    control = selected_channel_control(0)
    song = SongSpool(control.selected)
    monkeypatch.setattr(flp, "read", lambda path: fake_project(notes=song.saved))

    def save(_):
        song.saved, song.changed = list(song.live), 0
        rewrite(project)

    control.handlers |= {
        "ctl.save": save,
        "state.undo_probe": lambda args: {
            "history_pos": len(song.steps), "history_last": 0, "edits": song.edits,
            "outside": song.outside, "clean": song.changed == 0,
        },
        "patterns.isPatternDefault": lambda args: not any(n.pattern == args[0] for n in song.live),
    }
    session, _ = make_session(control=control, transport=song, project=project, fl_license=fl_license, **session_args)
    return session, song, control


def test_a_save_that_left_the_song_file_as_it_was_is_no_readback(monkeypatch, tmp_path, bridge_env):
    """Seen live after #306: a real replace read "(0)" in its action sentence. FL
    acknowledged ctl.save without rewriting the session's project (another song open,
    or the file not written yet), and that file's notes from before the write (none on
    this channel) were taken as FL's state. A save that leaves the file as it was is no
    readback: FL's acknowledgement confirms the write, as on a trial FL."""
    project = project_flp(monkeypatch, tmp_path, file_notes=0)
    spool = FakeSpool(responses=WRITES_OK)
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


def test_ppq_stamp_is_the_live_one_even_when_the_file_is_unreadable(monkeypatch, tmp_path, bridge_env):
    def unreadable(path):
        raise flp.FlpError("torn header")

    monkeypatch.setattr(flp, "read", unreadable)
    spool = FakeSpool(responses=WRITES_OK)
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
    with pytest.raises(errors.ToolError, match=r"hb\.txt"):
        read_heartbeat(junk)


@pytest.mark.parametrize("stamp", [b"-1", b"99999999", b"7" * 400])
def test_corrupt_heartbeat_cannot_stay_live_forever(tmp_path, stamp):
    path = tmp_path / "hb.txt"
    path.write_bytes(b"proto=5\nabi=ok\nrender_rate=1\nunix_time=" + stamp + b"\n")
    hb = read_heartbeat(path, clock=lambda: 100.0)
    assert hb.age == math.inf and hb.at is None


@pytest.mark.parametrize(("refusals", "live"), [(0, True), (2, True), (10**6, False)])
def test_a_heartbeat_being_replaced_is_read_again(tmp_path, monkeypatch, refusals, live):
    path = tmp_path / "hb.txt"
    path.write_text("proto=5\nabi=ok\nunix_time=100\n", encoding="utf-8")
    left, read = [refusals], Path.read_text

    def windows_read(self, *args, **kwargs):
        if self == path and left[0]:
            left[0] -= 1
            raise PermissionError(13, "Permission denied")
        return read(self, *args, **kwargs)

    only_waits_pass_time(monkeypatch)
    monkeypatch.setattr(Path, "read_text", windows_read)
    if live:
        assert read_heartbeat(path, clock=lambda: 100.0).at == 100.0
    else:  # still there and still refused: never "no Bridge"
        with pytest.raises(errors.ToolError, match=r"hb\.txt"):
            read_heartbeat(path, clock=lambda: 100.0)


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


# -- the song's file and fl's writes count only while FL shows no change but fl's (#468) -----


def test_a_trial_neither_replaces_nor_clears_notes_drawn_since_the_song_opened(
    monkeypatch, tmp_path, bridge_env
):
    session, song, _ = song_session(monkeypatch, tmp_path, FLLicense.TRIAL)
    assert session.write_notes(TARGET, NOTES, "merge").total == 2
    song.by_hand(70)
    drawn = list(song.live)
    next_run(session)

    for refused in (
        lambda: session.read_notes(TARGET),
        lambda: session.scene_rolls([1]),  # what clearing a pattern starts from
    ):
        with pytest.raises(errors.NotePlaneUnavailable, match="changes since the song was opened or saved"):
            refused()
    with pytest.raises(errors.ToolError, match=r"trial cannot save.*Nothing was changed"):
        session.write_notes(TARGET, NOTES, "replace")
    assert song.live == drawn
    assert session.write_notes(TARGET, NOTES, "merge").total is None
    # A pattern nothing was ever put in has nothing of the user's to lose.
    assert session.write_notes(Target(pattern=2, channel=0), NOTES, "replace").total == 1


def test_a_read_never_saves_what_the_user_drew(monkeypatch, tmp_path, bridge_env):
    """ENGINE-SAVES: the user, or an fl.save() asked for, decides when drawn notes go into the file."""
    session, song, control = song_session(monkeypatch, tmp_path, FLLicense.LICENSED)
    song.by_hand(70)

    with pytest.raises(errors.NotePlaneUnavailable, match="cannot read") as refused:
        session.read_notes(TARGET)
    assert "fl.save()" in refused.value.fix
    assert "ctl.save" not in [op for op, _ in control.calls]
    session.save_project()
    assert 70 in [n.key for n in session.read_notes(TARGET)]


def test_a_run_of_fls_own_edits_keeps_the_notes_known(monkeypatch, tmp_path, bridge_env):
    session, _, _ = song_session(monkeypatch, tmp_path, FLLicense.TRIAL)
    session.write_notes(TARGET, NOTES, "replace")
    session.write_notes(TARGET, [Note(key=65, start=2, length=1)], "merge")
    assert len(session.read_notes(TARGET)) == 2


def test_a_note_drawn_while_fl_edits_is_not_taken_for_fls(monkeypatch, tmp_path, bridge_env):
    """FL changed twice during the call and fl edited once, so the other one is the user's."""
    session, song, _ = song_session(monkeypatch, tmp_path, FLLicense.TRIAL)
    send = song.take

    def send_then_draw(op, **args):
        sent = send(op, **args)
        song.by_hand(70) if op == "load_in_channel" else None
        return sent

    song.take = send_then_draw
    session.write_notes(TARGET, NOTES, "replace")
    song.take = send
    drawn = list(song.live)
    next_run(session)

    with pytest.raises(errors.NotePlaneUnavailable, match="changes since the song was opened or saved"):
        session.read_notes(TARGET)
    with pytest.raises(errors.ToolError, match="trial cannot save"):
        session.write_notes(TARGET, NOTES, "replace")
    assert song.live == drawn


def test_an_edit_made_after_an_undo_is_seen_though_fl_stands_where_it_stood(
    monkeypatch, tmp_path, bridge_env
):
    """FL's undo position after undo-then-edit repeats an earlier one; the controller's count does not (#482)."""
    session, song, _ = song_session(monkeypatch, tmp_path, FLLicense.TRIAL)
    session.write_notes(TARGET, NOTES, "replace")
    song.by_hand()  # a track deleted or moved: the position may repeat, the count moves

    with pytest.raises(errors.NotePlaneUnavailable):
        session.read_notes(TARGET)


def test_a_copy_of_a_pattern_nobody_can_read_is_unknown_not_empty(monkeypatch, tmp_path, bridge_env):
    """#470: FL copied the notes; the file cannot be read, so the copy must not read as empty."""
    session, song, _ = song_session(monkeypatch, tmp_path, FLLicense.TRIAL)
    session.read_notes(TARGET)

    def torn(path):
        raise flp.FlpError("torn")

    readable = flp.read
    monkeypatch.setattr(flp, "read", torn)
    with session._write_guard("new_pattern"):
        song.live += [song_note(60, pattern=2)]  # FL's copy
        session.copy_pattern_notes(1, 2)
    monkeypatch.setattr(flp, "read", readable)

    with pytest.raises(errors.NotePlaneUnavailable):
        session.read_notes(Target(pattern=2, channel=0))
