"""Reads: snapshot (one backend per call) and the doctor report."""

from __future__ import annotations

from pathlib import Path

import pytest
from session_fakes import HELLO, TARGET, FakeControl, make_session, snapshot_answer

from fl_mcp import errors, flp, sdk
from fl_mcp.controller_version import CONTROLLER_PROTOCOL_VERSION
from fl_mcp.core.carriers.broker_client import BrokerControl
from fl_mcp.schemas import BridgeInstall
from fl_mcp.session import state as state_mod


@pytest.fixture(autouse=True)
def bridge_installed(monkeypatch, tmp_path):
    """The doctor reads FL's plugin folder; this machine's must not decide these tests."""
    monkeypatch.setattr(state_mod, "_bridge_install", lambda: BridgeInstall(installed=True, path="FL MCP Bridge"))
    # Likewise the spool roots: a machine with FL installed has a live spool
    # there, which must not decide doctor tests that script their own roots.
    monkeypatch.setattr(state_mod, "spool_roots", lambda: [tmp_path])

# --- snapshot ----------------------------------------------------------------


@pytest.mark.parametrize("control", [None, FakeControl(hello=None)])
def test_snapshot_never_reads_the_saved_song(monkeypatch, tmp_path, control):
    """The audit of 0.1.14: with FL not answering (paused, a dialog open) the snapshot read
    the saved song, which a trial FL never saves, and presented the starting project as
    FL's state. The snapshot is FL's answer or an error saying FL did not answer."""
    monkeypatch.setattr(flp, "read", lambda path: pytest.fail("the snapshot must not read the saved song"))
    project = tmp_path / "agent.flp"
    project.write_bytes(b"FLhd")
    session, _ = make_session(control=control, project=project)

    with pytest.raises(errors.ToolError) as excinfo:
        session.snapshot()
    assert excinfo.value.category == "control_plane_unavailable"
    assert excinfo.value.message == "FL Studio did not answer in time."
    assert "close any dialog in FL" in excinfo.value.fix


SNAPSHOT_PAYLOAD = {
    "ppq": 96,
    "tempo": 128000,  # getCurrentTempo: BPM x 1000
    "playing": True,
    "song_pos": 0.0,
    "current_pattern": 3,
    "pattern_count": 4,
    "channels": [
        {"idx": 0, "name": "Kick", "muted": False, "vol": 0.78, "pan": 0.0, "target_mixer_track": 1}
    ],
    "mixer": [
        {"idx": 0, "name": "Master", "vol": 0.8, "pan": 0.0, "muted": False, "solo": False},
        {"idx": 1, "name": "Kick bus", "vol": 0.7, "pan": -0.1, "muted": True, "solo": False},
    ],
}


def test_snapshot_live_uses_one_composite_round_trip(monkeypatch):
    """Addendum A5: state.snapshot works in v2 (Lane W fixed chunk routing);
    the session must NOT read the file when the live plane answers."""
    monkeypatch.setattr(flp, "read", lambda path: pytest.fail("live snapshot must not touch the file"))
    control = FakeControl(hello=HELLO, handlers={"state.snapshot": lambda args: SNAPSHOT_PAYLOAD})
    session, _ = make_session(control=control, project=Path("/tmp/agent.flp"))

    state = session.snapshot()

    # the liveness ping precedes it (sticky-hello confirmation, A12)
    assert [c for c in control.calls if c[0] != "ping"] == [("state.snapshot", [])], (
        "exactly one composite round trip"
    )
    assert state.tempo_bpm == 128.0
    assert state.ppq == 96
    assert state.playing is True
    assert state.current_pattern == 3
    assert [c.name for c in state.channels] == ["Kick"]
    assert [t.name for t in state.mixer] == ["Master", "Kick bus"]
    assert state.mixer[1].muted is True


def test_snapshot_live_malformed_payload_is_a_typed_error():
    control = FakeControl(hello=HELLO, handlers={"state.snapshot": lambda args: {"ppq": 96}})
    session, _ = make_session(control=control)

    with pytest.raises(errors.ToolError) as excinfo:
        session.snapshot()
    assert excinfo.value.category == "fl_api_error"
    assert "malformed" in excinfo.value.message


def test_snapshot_without_live_or_project_is_an_explicit_setup_error():
    session, _ = make_session()

    with pytest.raises(errors.ToolError) as excinfo:
        session.snapshot()

    assert excinfo.value.category == "control_plane_unavailable"
    assert excinfo.value.retryable is True


# --- channel names -------------------------------------------------------------


def saved_song(monkeypatch, *names: str) -> None:
    channels = tuple(
        flp.FlpChannel(index=i, name=name, volume=10000, pan=6400, pitch_semitones=0) for i, name in enumerate(names)
    )
    monkeypatch.setattr(flp, "read", lambda path: flp.FlpProject(ppq=96, tempo=120.0, channels=channels, notes=()))


def test_channel_names_are_fls_live_names_while_fl_is_connected(monkeypatch, tmp_path):
    """FL renames channels itself (a loaded sample or preset, a preset step) and the
    saved song keeps the old names, so every channel lookup reads FL's names."""
    project = tmp_path / "agent.flp"
    project.write_bytes(b"")
    saved_song(monkeypatch, "808 Kick", "808 Clap")
    control = FakeControl(
        hello=HELLO, handlers={"state.snapshot": lambda args: snapshot_answer(["808 Kick", "808 Cowbell"])}
    )
    session, _ = make_session(control=control, project=project)

    assert [(c.index, c.name) for c in session.channel_names()] == [(0, "808 Kick"), (1, "808 Cowbell")]


def test_channel_names_never_come_from_the_saved_song(monkeypatch, tmp_path):
    project = tmp_path / "agent.flp"
    project.write_bytes(b"")
    saved_song(monkeypatch, "808 Kick", "")
    session, _ = make_session(project=project)

    with pytest.raises(errors.ToolError) as excinfo:
        session.channel_names()
    assert excinfo.value.category == "control_plane_unavailable"


def test_a_channel_fl_never_named_reads_channel_and_its_index():
    control = FakeControl(hello=HELLO, handlers={"state.snapshot": lambda args: snapshot_answer(["808 Kick", ""])})
    session, _ = make_session(control=control)

    assert [c.name for c in session.channel_names()] == ["808 Kick", "Channel 1"]


# --- doctor ------------------------------------------------------------------


def test_doctor_not_ready_names_a_fix_per_plane(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    session, _ = make_session()

    report = session.doctor()

    assert report.status == "not_ready"
    assert report.control_plane.connected is False
    assert "python-rtmidi" in report.control_plane.fix
    assert report.note_plane.connected is False
    assert report.note_plane.fix
    assert report.project_file.connected is False
    assert "make_agent_project" in report.project_file.fix


def test_attach_project_switches_the_note_source(tmp_path, monkeypatch):
    """Reads describe the project captured at connect time; attaching another
    song repoints them and drops this session's overlay for the old one."""
    from types import SimpleNamespace

    from fl_mcp.schemas import Note

    def fake(key):
        note = SimpleNamespace(key=key, position=0, length=96, velocity=127, pan=64)
        return SimpleNamespace(ppq=96, channels=(), notes=(), notes_in=lambda pattern, channel=None: [note])

    old, new = tmp_path / "old.flp", tmp_path / "new.flp"
    old.write_bytes(b"FLhd")
    new.write_bytes(b"FLhd")
    by_path = {str(old): fake(60), str(new): fake(72)}
    monkeypatch.setattr(flp, "read", lambda path: by_path[str(path)])
    session, store = make_session(project=old)

    assert [n.key for n in session.read_notes(TARGET)] == [60]
    store.record_write(TARGET, [], [Note(key=99, start=0, length=1)], "replace", "bridge", 1)
    assert [n.key for n in session.read_notes(TARGET)] == [99]

    assert sdk.FL(session).attach_project(new) == new
    assert session.project == new
    assert [n.key for n in session.read_notes(TARGET)] == [72], "overlay cleared, new file read"

    with pytest.raises(errors.ToolError):
        session.attach_project(tmp_path / "missing.flp")
    assert session.project == new, "a rejected attach leaves the session unchanged"


def test_doctor_names_an_unknown_fl_build_and_capture_command(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        state_mod,
        "profile_gate",
        lambda: (False, "unsupported FL 99.0.0 build 1 (arm64); capture a profile with `python -m fl_re.discover`"),
    )
    report = make_session()[0].doctor()
    assert report.status == "not_ready"
    assert report.note_plane.detail.startswith("unsupported FL 99.0.0")
    assert "python -m fl_re.discover" in report.note_plane.fix


def test_doctor_reports_probe_failures_instead_of_raising(tmp_path):
    """Doctor remains usable when the control wire and project file are both broken."""

    class ExplodingControl:
        @property
        def dropped_frames(self):
            raise RuntimeError("control link exploded")

        def await_hello(self, timeout=5.0):
            raise RuntimeError("control link exploded")

        def send_request(self, *args, **kwargs):
            raise RuntimeError("control link exploded")

        def close(self):
            raise RuntimeError("control link exploded")

    session, _ = make_session(control=ExplodingControl(), project=tmp_path / "missing.flp")  # type: ignore[arg-type]

    report = session.doctor()

    assert report.status == "not_ready"
    assert report.control_plane.connected is False
    assert "control link exploded" in report.control_plane.fix
    assert report.project_file.connected is False
    assert "does not exist" in report.project_file.detail


def test_doctor_all_connected(tmp_path, monkeypatch):
    settings = tmp_path / "Documents" / "Image-Line" / "FL Studio" / "Settings"
    scripts = settings / "Piano roll scripts"
    scripts.mkdir(parents=True)
    (scripts / "MCP Write Notes.pyscript").write_text("# installed", encoding="utf-8")
    project = tmp_path / "agent.flp"
    project.write_bytes(b"FLhd")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: False)

    session, _ = make_session(control=FakeControl(hello=HELLO, dropped=3), project=project)
    report = session.doctor()

    assert report.status == "ok"
    assert report.control_plane.connected is True
    assert "dropped_frames=3" in report.control_plane.detail
    assert report.note_plane.connected is True
    assert report.project_file.detail == str(project)


def _install_note_script(tmp_path: Path) -> None:
    scripts = tmp_path / "Documents" / "Image-Line" / "FL Studio" / "Settings" / "Piano roll scripts"
    scripts.mkdir(parents=True)
    (scripts / "MCP Write Notes.pyscript").write_text("# installed", encoding="utf-8")


def test_note_plane_is_connected_with_a_fresh_bridge_heartbeat(tmp_path, monkeypatch):
    """A live bridge's fresh tick proves its note lane can answer."""
    _install_note_script(tmp_path)
    heartbeat = tmp_path / "bridge_heartbeat.txt"
    heartbeat.write_text("unix_time=100\nproto=2\nabi=ok\nrender_rate=1\n", encoding="utf-8")
    (tmp_path / "bridge_udp.json").write_text('{"pid": 123}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(state_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == 123)

    session, _ = make_session()
    status = state_mod.doctor(session, clock=lambda: 105.0).note_plane

    assert status.connected is True


def test_note_plane_reports_a_live_bridge_with_a_stale_heartbeat(tmp_path, monkeypatch):
    """A loaded bridge without GUI ticks must not consume a producer's timeout."""
    _install_note_script(tmp_path)
    heartbeat = tmp_path / "bridge_heartbeat.txt"
    heartbeat.write_text("unix_time=100\nproto=2\nabi=ok\nrender_rate=1\n", encoding="utf-8")
    (tmp_path / "bridge_udp.json").write_text('{"pid": 123}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(state_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == 123)

    session, _ = make_session()
    report = state_mod.doctor(session, clock=lambda: 111.0)
    status = report.note_plane

    assert status.connected is False
    assert report.status == "not_ready"
    assert status.detail == "The FL MCP Bridge is loaded but has not ticked for 11 s: FL's GUI thread is not pumping."
    assert status.fix == (
        "The FL MCP Bridge is loaded but has not ticked for 11 s: FL's GUI thread is not pumping. "
        "On macOS this happens while the screen is locked; unlock the Mac, or bring FL out of a modal dialog."
    )


def test_fl_open_without_a_live_bridge_says_to_open_the_agent_project(tmp_path, monkeypatch):
    """A new user opened FL as the README said; FL showed its default song, which has no
    Bridge, and the doctor still reported "ok" (2026-10-26 box run). Writes and render
    need the Bridge, so FL running with none live is not ready, with the fix."""
    _install_note_script(tmp_path)
    (tmp_path / "bridge_udp.json").write_text('{"pid": 123}', encoding="utf-8")  # a closed FL's
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(state_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: False)
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)

    session, _ = make_session()
    report = state_mod.doctor(session, clock=lambda: 111.0)

    assert report.status == "not_ready"
    assert report.note_plane.connected is False
    assert report.note_plane.detail == state_mod.NO_BRIDGE_DETAIL
    assert "Open FLMCP Agent.flp" in report.note_plane.fix

    monkeypatch.setattr(state_mod, "fl_process_running", lambda: False)  # FL closed: the control plane says so
    assert state_mod.doctor(session, clock=lambda: 111.0).note_plane.connected is True


def test_a_missing_bridge_is_not_ready_with_the_install_command(tmp_path, monkeypatch):
    """The Bridge is required: with none installed the doctor is not ready whether or
    not FL is open, and says to run fl-mcp-install (opening the agent project would not help)."""
    _install_note_script(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(state_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "_bridge_install", lambda: BridgeInstall(installed=False, path="FL MCP Bridge"))
    session, _ = make_session()

    for fl_open in (True, False):
        monkeypatch.setattr(state_mod, "fl_process_running", lambda fl_open=fl_open: fl_open)
        report = state_mod.doctor(session, clock=lambda: 111.0)
        assert report.status == "not_ready"
        assert report.note_plane.connected is False
        assert report.note_plane.detail == state_mod.NOT_INSTALLED_DETAIL
        assert "fl-mcp-install" in report.note_plane.fix
        assert report.bridge.installed is False

    # A ticking Bridge proves it is installed, whatever the plugin-folder probe says.
    (tmp_path / "bridge_heartbeat.txt").write_text("tick=1\npid=1\nunix_time=110\n", encoding="utf-8")
    assert state_mod.doctor(session, clock=lambda: 111.0).note_plane.connected is True


def test_a_ticking_bridge_outside_a_session_is_connected(tmp_path, monkeypatch):
    """A user's own FL writes only the heartbeat (no bridge_udp.json); its fresh tick
    is what proves the agent project is open (box run, 2026-10-26)."""
    _install_note_script(tmp_path)
    (tmp_path / "bridge_heartbeat.txt").write_text("tick=474\npid=1456\nunix_time=100\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(state_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)

    session, _ = make_session()
    assert state_mod.doctor(session, clock=lambda: 102.0).note_plane.connected is True
    assert state_mod.doctor(session, clock=lambda: 200.0).note_plane.detail == state_mod.NO_BRIDGE_DETAIL


def test_note_plane_without_a_heartbeat_keeps_existing_script_behavior(tmp_path, monkeypatch):
    _install_note_script(tmp_path)
    (tmp_path / "bridge_udp.json").write_text('{"pid": 123}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(state_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == 123)
    # FL actually running on this machine must not flip the verdict to the
    # no-Bridge-ticking branch; this test scripts the pid-alive legacy path.
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: False)

    session, _ = make_session()
    assert state_mod.doctor(session, clock=lambda: 111.0).note_plane.connected is True


def test_doctor_reports_a_stale_controller(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    stale_hello = HELLO.model_copy(update={"script_ver": "0.0.0"})
    session, _ = make_session(control=FakeControl(hello=stale_hello))

    report = session.doctor()

    assert report.control_plane.connected is True
    assert CONTROLLER_PROTOCOL_VERSION in report.control_plane.detail
    assert report.control_plane.fix == (
        "installed controller is stale vs this server - run fl-mcp-install and restart FL"
    )


def test_doctor_dropped_frames_without_hello_points_at_the_codec(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    session, _ = make_session(control=FakeControl(hello=None, dropped=17))

    report = session.doctor()

    assert report.control_plane.connected is False
    assert "17" in report.control_plane.detail
    assert "codec" in report.control_plane.detail or "codec" in report.control_plane.fix


def test_doctor_session_mode_silent_hello_is_not_a_codec_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    control = BrokerControl(tmp_path / "session")
    session, _ = make_session(control=control)  # type: ignore[arg-type]

    report = session.doctor()

    assert report.control_plane.connected is False
    assert "codec" not in report.control_plane.detail.lower()


def test_doctor_reports_a_dead_session_bridge_pid(tmp_path, monkeypatch):
    """The port file is evidence, not a cached control-carrier PID."""
    from fl_mcp.session import state as state_mod

    session, _ = make_session()
    session.session_spool_root = tmp_path
    (tmp_path / "bridge_udp.json").write_text('{"pid": 4321}')
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: False)

    report = session.doctor()

    assert report.control_plane.fl_pid == 4321
    assert report.control_plane.fl_pid_alive is False
    assert report.status != "ok", "a dead FL pid must never report an ok session"

def test_doctor_silent_wire_fix_names_the_dialog_not_a_restart(tmp_path, monkeypatch):
    """Ports self-heal now (hot-plug, docs/21 A12), so 'restart FL' is no longer
    the advice - the remaining silent-wire causes are a blocking dialog or a
    missing controller assignment."""
    from fl_mcp.session import link as link_mod
    from fl_mcp.session import state as state_mod

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)
    # The probe recycles the silent wire (FL "running"); make_session's
    # factory hands back another silent fake, exactly like the old monolith.
    monkeypatch.setattr(link_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(link_mod, "RECYCLE_HELLO_WAIT_SECONDS", 0.0)
    session, _ = make_session(control=FakeControl(hello=None))

    report = session.doctor()

    assert report.control_plane.connected is False
    assert "dialog" in report.control_plane.fix.lower()
    assert "launch order does not matter" in report.control_plane.fix.lower()
