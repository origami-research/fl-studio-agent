"""Reads: snapshot (one backend per call) and the doctor report."""

from __future__ import annotations

import re
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import pytest
from session_fakes import (
    BRIDGE_EPOCH,
    HELLO,
    FakeControl,
    bridge_identity,
    mailbox,
    make_session,
    snapshot_answer,
    unproved,
)

from fl_mcp import __version__, errors, flp, profile
from fl_mcp.contract import FLLicense
from fl_mcp.core.carriers import spool as spool_mod
from fl_mcp.core.carriers.broker_client import BrokerControl
from fl_mcp.core.carriers.wire import ControlUnavailable
from fl_mcp.schemas import BRIDGE_PROTO, SCHEMA_VERSION, BridgeInstall, PlaneStatus
from fl_mcp.session import link as link_mod
from fl_mcp.session import state as state_mod
from fl_mcp.session.link import ControlLink
from fl_mcp.template import template_path

pytestmark = pytest.mark.usefixtures("known_install")


@pytest.fixture(autouse=True)
def bridge_installed(monkeypatch, tmp_path):
    """The doctor reads FL's plugin folder; this machine's must not decide these tests."""
    monkeypatch.setattr(profile.flpaths, "fl_apps", lambda: [tmp_path / "FL.app"])
    monkeypatch.setattr(profile, "inspect_host", lambda app: profile.Host(app, profile.read_installation()))
    monkeypatch.setattr(state_mod, "_bridge_install", lambda host: BridgeInstall(installed=True, path="FL MCP Bridge"))

# --- snapshot ----------------------------------------------------------------


@pytest.mark.parametrize("control", [None, FakeControl(hello=None)])
def test_snapshot_never_reads_the_saved_song(monkeypatch, tmp_path, control):
    """The audit of 0.1.14: with FL not answering (paused, a dialog open) the snapshot read
    the saved song, which a trial FL never saves, and presented the starting project as
    FL's state. The snapshot is FL's answer or an error saying FL did not answer."""
    monkeypatch.setattr(flp, "read", lambda path: pytest.fail("the snapshot must not read the saved song"))
    project = tmp_path / "agent.flp"
    project.write_bytes(template_path().read_bytes())
    session, _ = make_session(control=control, project=project)

    with pytest.raises(errors.ToolError) as excinfo:
        session.snapshot()
    assert excinfo.value.category == "control_plane_unavailable"
    assert excinfo.value.message == "FL Studio did not answer in time."
    assert errors.WAKE_CONTROLLER in excinfo.value.fix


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
    assert excinfo.value.retryable is False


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
    def missing():
        raise ControlUnavailable("loopMIDI port 'FLMCP Req' is missing.")

    session, _ = make_session()
    session.link = ControlLink(missing, unproved)

    report = session.doctor()

    assert report.status == "not_ready"
    assert report.control_plane.connected is False
    assert "loopMIDI port 'FLMCP Req' is missing" in report.control_plane.detail and report.control_plane.fix
    assert report.control_plane.fault == "midi_unavailable"
    assert report.note_plane.connected is False
    assert report.note_plane.fix
    assert report.project_file.connected is False
    assert "has not said which song file is open" in report.project_file.detail and report.project_file.fix


def _ready_bridge(tmp_path, monkeypatch, *, installed_for=None):
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == HELLO.fl_pid)
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(state_mod, "_bridge_install", lambda host: BridgeInstall(
        installed=True, path="FL MCP Bridge", installed_for=installed_for,
    ))
    (mailbox(tmp_path) / "bridge_heartbeat.txt").write_text(
        bridge_identity() + f"unix_time=100\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\n"
    )
    (tmp_path / "song.flp").write_bytes(template_path().read_bytes())


def _installation(version, build):
    return profile.Installation(version, build, "arm64", engine_sha256="0" * 64, launcher_sha256=None)


@pytest.mark.parametrize("installed", [None, _installation("26.1.5", 5384)])
def test_doctor_is_ready_on_any_running_version(tmp_path, monkeypatch, installed):
    """The running FL answers for itself, whatever is on disk or recorded beside the Bridge."""
    _ready_bridge(tmp_path, monkeypatch, installed_for="FL 26.1.5 build 5384 (arm64)")
    monkeypatch.setattr(profile, "read_installation", lambda: installed)
    control = FakeControl(hello=HELLO.model_copy(update={"fl_version": (99, 0, 0, 1)}))
    session, _ = make_session(control=control, project=tmp_path / "song.flp", clock=lambda: 101)
    report = state_mod.doctor(session, clock=lambda: 101)
    assert report.status == "ok" and report.project_session
    assert report.fl_build_supported is True and report.fl_build == 1
    assert report.note_plane.fault is None
    assert report.bridge.installed_for == "FL 26.1.5 build 5384 (arm64)"

    # The same session never accepts another version in the middle of it.
    control.hello = control.hello.model_copy(update={"fl_version": (99, 0, 0, 2)})
    changed = state_mod.doctor(session, clock=lambda: 101)
    assert changed.status == "not_ready" and not changed.project_session
    assert not changed.control_plane.connected
    assert "could not be verified" in changed.control_plane.detail


@pytest.mark.parametrize("installed", [None, _installation("99.0.0", 7)])
def test_doctor_with_fl_closed_refuses_only_when_no_fl_can_be_read(tmp_path, monkeypatch, installed):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(profile, "read_installation", lambda: installed)
    session, _ = make_session()
    report = session.doctor()
    assert report.status == "not_ready"
    assert report.fl_build_supported is (installed is not None)
    assert report.fl_build == (None if installed is None else 7)
    assert not report.note_plane.connected
    assert ("No FL Studio could be read" in report.note_plane.detail) is (installed is None)


def test_doctor_does_not_request_an_unpublished_library(monkeypatch):
    class Published:
        @staticmethod
        def find_spec(name):
            assert name == "onnxruntime"
            return None

    monkeypatch.setattr(state_mod, "PathFinder", Published)
    monkeypatch.setattr(state_mod, "_sound_search", lambda: pytest.fail("requested sound model"))
    monkeypatch.setattr(state_mod, "_stem_split", lambda: pytest.fail("requested stem model"))
    session, _ = make_session()
    report = session.doctor()
    assert report.sound_search == "by name only: onnxruntime is not ready"
    assert report.stem_split == "unavailable: onnxruntime is not ready"


def test_doctor_readiness_for_every_probe_outcome(monkeypatch, tmp_path):
    """Exhaust the finite decision table against doctor(), including both PID probe failures.
    The song's file never decides it: a song nobody has saved can still be edited and heard."""
    session, _ = make_session()

    def probe(value):
        if value == "error":
            raise ValueError("probe failed")
        return value

    monkeypatch.setattr(state_mod, "_sound_search", lambda: "ready")
    monkeypatch.setattr(state_mod, "_stem_split", lambda: "ready")
    monkeypatch.setattr(
        state_mod, "bridge_report", lambda *_, **__: SimpleNamespace(pid=probe("error" if pid == "unreadable" else 123)),
    )
    monkeypatch.setattr(state_mod, "pid_alive", lambda _: probe(pid))
    monkeypatch.setattr(state_mod, "_control_plane_status", lambda *_: PlaneStatus(connected=probe(control)))
    monkeypatch.setattr(state_mod, "_note_plane_status", lambda *_, **__: PlaneStatus(connected=probe(notes), fl_pid=123))
    monkeypatch.setattr(session.link, "project_session", lambda *_: "a" * 64)
    monkeypatch.setattr(state_mod, "_project_file_status", lambda _: PlaneStatus(connected=probe(project)))
    monkeypatch.setattr(profile, "read_installation", lambda: installed)
    outcomes = (True, False, "error")
    builds = (_installation("99.0.0", 1), None)
    cases = product(outcomes, outcomes, outcomes, (*outcomes, None, "unreadable"), builds)
    for case in cases:
        control, notes, project, pid, installed = case
        session.session_spool_root = None if pid is None else tmp_path
        report = session.doctor()
        supported = installed is not None
        bridge_ok = notes is True and supported
        ready = control is True and pid in (True, None) and bridge_ok
        assert report.fl_build_supported is supported, case
        assert report.note_plane.connected is bridge_ok, case
        assert report.status == ("ok" if ready else "not_ready"), case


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
    assert "control link exploded" in report.control_plane.fix and report.control_plane.fault == "probe_failed"
    assert report.project_file.connected is False
    assert "missing.flp" in report.project_file.detail
    assert report.editor.state == "unknown"


def test_doctor_all_connected(tmp_path, monkeypatch):
    project = tmp_path / "agent.flp"
    project.write_bytes(template_path().read_bytes())
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: False)

    session, _ = make_session(control=FakeControl(hello=HELLO, dropped=3), project=project)
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    assert session.doctor().status == "not_ready"  # MIDI alone is insufficient, even with a saved project.
    (mailbox(tmp_path) / "bridge_heartbeat.txt").write_text(
        bridge_identity() + f"unix_time=100\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\n"
    )
    session.control.report()
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == 413)
    report = state_mod.doctor(session, clock=lambda: 101.0)

    assert report.status == "ok"
    assert report.control_plane.connected is True
    assert "dropped_frames=3" in report.control_plane.detail
    assert report.note_plane.connected is True
    assert report.project_file.detail == str(project)


@pytest.mark.parametrize("owner", ["live", "dead", "missing"])
@pytest.mark.parametrize(
    "abi,rate,proto",
    [
        ("ok", 1, BRIDGE_PROTO),
        ("ok", 0, BRIDGE_PROTO),
        ("ok", 1, BRIDGE_PROTO + 1),
        ("mismatch", 1, BRIDGE_PROTO),
        ("unknown", 1, BRIDGE_PROTO),
        ("probing", 0, BRIDGE_PROTO),
        ("probing", 0, BRIDGE_PROTO + 1),
    ],
)
def test_fresh_bridge_heartbeat_checks_owner_abi_and_audio(tmp_path, monkeypatch, owner, abi, rate, proto):
    """A recent timestamp cannot override direct evidence that the Bridge cannot answer."""
    heartbeat = mailbox(tmp_path, 123) / "bridge_heartbeat.txt"
    heartbeat.write_text(
        bridge_identity(123) + f"unix_time=100\nproto={proto}\nabi={abi}\nrender_rate={rate}\n", encoding="utf-8",
    )
    if owner != "missing":
        (mailbox(tmp_path, 123) / "bridge_udp.json").write_text('{"pid": 123}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == 123 and owner != "dead")
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)

    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [123])
    session, _ = make_session()
    status = state_mod.doctor(session, clock=lambda: 105.0).note_plane
    assert status.connected is (owner != "dead" and abi == "ok" and rate > 0 and proto == BRIDGE_PROTO)
    if not status.connected:
        assert status.fix
    if owner != "dead" and (abi in {"mismatch", "unknown"} or proto != BRIDGE_PROTO):
        assert ("ABI" if proto == BRIDGE_PROTO else "different releases") in status.detail
    if owner != "dead" and abi == "probing" and proto == BRIDGE_PROTO:
        assert "starting" in status.detail
    if owner != "dead" and abi == "ok" and rate == 0:
        assert "audio" in status.detail


def test_doctor_uses_the_freshest_spool_for_bridge_health(tmp_path, monkeypatch):
    other = tmp_path / "other"
    (mailbox(other, 123) / "bridge_heartbeat.txt").write_text(bridge_identity(123) + f"unix_time=105\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\n")
    (mailbox(tmp_path, 123) / "bridge_heartbeat.txt").write_text(f"unix_time=100\nproto={BRIDGE_PROTO}\nabi=mismatch\npid=123\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == 123)
    for roots in ([tmp_path, other], [other, tmp_path]):
        monkeypatch.setattr(spool_mod, "spool_roots", lambda roots=roots: roots)
        status = state_mod._note_plane_status(123, bridge_installed=True, clock=lambda: 106.0)
        assert status.connected and status.detail == f"spool at {other / '123'}"


@pytest.mark.parametrize("abi,proto", [("mismatch", BRIDGE_PROTO), ("ok", BRIDGE_PROTO + 1)])
def test_stale_incompatible_heartbeat_is_not_a_stalled_gui(tmp_path, monkeypatch, abi, proto):
    """A failed constructor handshake can publish only the first heartbeat."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)
    (mailbox(tmp_path, 123) / "bridge_heartbeat.txt").write_text(f"pid=123\nunix_time=100\nproto={proto}\nabi={abi}\n")
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == 123)
    status = state_mod._note_plane_status(123, bridge_installed=True, clock=lambda: 111.0)
    assert not status.connected
    assert status.fault == "bridge_abi"
    assert ("different releases" if proto != BRIDGE_PROTO else "handshake failed") in status.detail
    assert ("fl-mcp-install" in status.fix) is (proto != BRIDGE_PROTO)
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: False)
    status = state_mod._note_plane_status(123, bridge_installed=True, clock=lambda: 111.0)
    assert status.detail == state_mod.NO_BRIDGE_DETAIL


def test_note_plane_reports_a_live_bridge_with_a_stale_heartbeat(tmp_path, monkeypatch):
    """A loaded bridge without GUI ticks must not consume a producer's timeout."""
    heartbeat = mailbox(tmp_path, 123) / "bridge_heartbeat.txt"
    heartbeat.write_text(f"pid=123\nunix_time=100\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == 123)

    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [123])
    session, _ = make_session()
    report = state_mod.doctor(session, clock=lambda: 111.0)
    status = report.note_plane

    assert status.connected is False
    assert report.status == "not_ready"
    assert status.fault == "bridge_stalled"
    assert status.detail == "The FL MCP Bridge is loaded but has not ticked for 11 s: FL's GUI thread is not pumping."
    assert status.fix == (
        "The FL MCP Bridge is loaded but has not ticked for 11 s: FL's GUI thread is not pumping. "
        "On macOS this happens while the screen is locked; unlock the Mac, or bring FL out of a modal dialog."
    )


def test_fl_open_without_a_live_bridge_asks_for_no_manual_step(tmp_path, monkeypatch):
    """A new user opened FL as the README said; FL showed its default song, which has no
    Bridge, and the doctor still reported "ok" (2026-10-26 box run). Writes and render
    need the Bridge, so FL running with none live is not ready, with the fix."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: False)
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)

    def mixer(*_):
        return [{"idx": 0, "effects": []}]  # FL answers, and its song holds no Bridge
    session, _ = make_session(control=FakeControl(hello=HELLO, handlers={"state.mixer": mixer}))
    report = state_mod.doctor(session, clock=lambda: 111.0)

    assert report.status == "not_ready"
    assert report.note_plane.connected is False
    assert report.note_plane.detail == state_mod.NO_BRIDGE_DETAIL
    assert report.note_plane.fault == "bridge_unloaded"
    assert "Nothing to do by hand" in report.note_plane.fix
    assert "Agent.flp" not in report.note_plane.fix

    monkeypatch.setattr(state_mod, "fl_process_running", lambda: False)  # FL closed: installed is not live
    assert state_mod.doctor(session, clock=lambda: 111.0).note_plane.connected is False


def test_a_missing_bridge_is_not_ready_with_the_install_command(tmp_path, monkeypatch):
    """The Bridge is required: with none installed the doctor is not ready whether or
    not FL is open, and says to run fl-mcp-install (opening the agent project would not help)."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(
        state_mod, "_bridge_install", lambda host: BridgeInstall(installed=False, path="FL MCP Bridge")
    )
    session, _ = make_session()

    for fl_open in (True, False):
        monkeypatch.setattr(state_mod, "fl_process_running", lambda fl_open=fl_open: fl_open)
        report = state_mod.doctor(session, clock=lambda: 111.0)
        assert report.status == "not_ready"
        assert report.note_plane.connected is False
        assert report.note_plane.detail == state_mod.NOT_INSTALLED_DETAIL
        assert f"--from fl-studio-agent=={__version__} fl-mcp-install`" in report.note_plane.fix
        assert report.bridge.installed is False

    # A ticking Bridge proves it is installed, whatever the plugin-folder probe says.
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == 1)
    (mailbox(tmp_path, 1) / "bridge_heartbeat.txt").write_text(
        bridge_identity(1) + f"tick=1\nunix_time=110\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\n", encoding="utf-8"
    )
    session.control.pid = 1
    assert state_mod.doctor(session, clock=lambda: 111.0).note_plane.connected is True


@pytest.mark.parametrize("state", [
    "ok", "new-song", "stale-controller", "trial", "configured-trial", "changed-version", "ambiguous",
    "missing-instances", "two-bridges", "different-pid", "stale-heartbeat", "dead",
])
def test_project_session_requires_one_live_matching_load(tmp_path, monkeypatch, state):
    """File selection can follow doctor; stale evidence must never restore it."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: state != "dead")
    pid = 414 if state == "different-pid" else 413
    instances = {"missing-instances": "", "two-bridges": "instances=2"}.get(state, "instances=1")
    (mailbox(tmp_path) / "bridge_heartbeat.txt").write_text(
        f"pid={pid}\n{instances}\nproject_epoch={BRIDGE_EPOCH}\n"
        f"unix_time=100\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\n",
        encoding="utf-8",
    )
    control = FakeControl(hello=HELLO)
    session, _ = make_session(
        control=control, fl_license=FLLicense.TRIAL if state == "configured-trial" else FLLicense.LICENSED,
    )

    def report():
        return state_mod.doctor(session, clock=lambda: 500 if state == "stale-heartbeat" else 101)

    first = report()
    assert not first.project_file.connected
    if state == "ok":
        assert first.project_session is not None
        assert report().project_session == first.project_session
        return
    if state == "new-song":
        assert first.project_session is not None
        control.hello = HELLO.model_copy(update={"controller_id": "1" * 31 + "2"})
        fresh, _ = make_session(control=control)
        other = state_mod.doctor(fresh, clock=lambda: 101).project_session
        assert other is not None and other != first.project_session
    elif state == "trial":
        control.hello = HELLO.model_copy(update={"fl_ver": "Trial v26.1.5 [build 5384]"})
    elif state == "ambiguous":
        monkeypatch.setattr(control, "target_pid", lambda: None)
    elif state == "changed-version":
        control.hello = HELLO.model_copy(update={"fl_version": (26, 1, 5, 5385)})
    elif state == "stale-controller":
        control.hello = HELLO.model_copy(update={"script_ver": "0.2.12", "script_build": None})
    assert report().project_session is None


@pytest.mark.parametrize("epoch_line", [
    "", "project_epoch=", "project_epoch=bad", "project_epoch=" + "F" * 32,
    "project_epoch=" + BRIDGE_EPOCH + "\nproject_epoch=" + "b" * 32,
])
def test_missing_or_malformed_project_epoch_never_proves_ready(tmp_path, monkeypatch, epoch_line):
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == HELLO.fl_pid)
    (mailbox(tmp_path) / "bridge_heartbeat.txt").write_text(
        f"pid=413\ninstances=1\n{epoch_line}\nunix_time=100\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\n"
    )
    project = tmp_path / "song.flp"
    project.write_bytes(template_path().read_bytes())
    session, _ = make_session(control=FakeControl(hello=HELLO), project=project, clock=lambda: 101)
    report = session.doctor()
    assert report.status == "not_ready" and report.project_session is None
    assert report.note_plane.fix and not report.note_plane.connected
    assert session.transport.project_epoch is None


def test_same_controller_new_bridge_epoch_requires_a_new_session(tmp_path, monkeypatch):
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == HELLO.fl_pid)
    heartbeat = mailbox(tmp_path) / "bridge_heartbeat.txt"
    running = f"unix_time=100\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\n"

    def new_session():
        return make_session(control=FakeControl(hello=HELLO), clock=lambda: 101)[0]

    heartbeat.write_text(bridge_identity() + running)
    held = new_session()
    original = held.doctor().project_session
    assert original is not None and new_session().doctor().project_session == original
    heartbeat.write_text(bridge_identity(epoch="b" * 32) + running)
    stale = held.doctor()
    assert stale.status == "not_ready" and stale.project_session is None and not stale.note_plane.connected
    assert held.transport.project_epoch == BRIDGE_EPOCH
    replacement = new_session().doctor().project_session
    assert replacement is not None and replacement != original


def test_a_ticking_bridge_outside_a_session_is_connected(tmp_path, monkeypatch):
    """A user's own FL writes only the heartbeat (no bridge_udp.json); its fresh tick
    is what proves the agent project is open (box run, 2026-10-26)."""
    (mailbox(tmp_path, 1456) / "bridge_heartbeat.txt").write_text(
        bridge_identity(1456) + f"tick=474\nunix_time=100\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\n", encoding="utf-8"
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == 1456)
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)

    def mixer(*_):
        return [{"idx": 0, "effects": []}]  # FL answers, and its song holds no Bridge
    control = FakeControl(hello=HELLO.model_copy(update={"fl_pid": 1456}), handlers={"state.mixer": mixer})
    control.pid = 1456
    session, _ = make_session(control=control)
    assert state_mod.doctor(session, clock=lambda: 102.0).note_plane.connected is True
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: False)
    assert state_mod.doctor(session, clock=lambda: 200.0).note_plane.detail == state_mod.NO_BRIDGE_DETAIL


@pytest.mark.parametrize("heartbeat", [None, "", "tick=1", "render_rate=1"])
def test_pid_and_install_do_not_make_incomplete_heartbeats_live(tmp_path, monkeypatch, heartbeat):
    (tmp_path / "bridge_udp.json").write_text('{"pid": 123}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == 123)

    if heartbeat is not None:
        (mailbox(tmp_path) / "bridge_heartbeat.txt").write_text("unix_time=110\n" + heartbeat)
    session, _ = make_session()
    assert state_mod.doctor(session, clock=lambda: 111.0).note_plane.connected is False


@pytest.mark.parametrize("rate", ["", "render_rate=bad"])
def test_missing_render_rate_does_not_diagnose_a_stopped_device(tmp_path, monkeypatch, rate):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid == 123)
    (mailbox(tmp_path, 123) / "bridge_heartbeat.txt").write_text(
        f"pid=123\nunix_time=100\nproto={BRIDGE_PROTO}\nabi=ok\n{rate}"
    )
    status = state_mod._note_plane_status(123, bridge_installed=True, clock=lambda: 105.0)
    assert not status.connected
    assert "did not report" in status.detail
    assert "Bridge" in status.fix


def test_doctor_reports_a_stale_controller(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    stale_hello = HELLO.model_copy(update={"script_ver": "0.0.0", "script_build": None})
    project = tmp_path / "song.flp"
    project.write_bytes(template_path().read_bytes())
    monkeypatch.setattr(state_mod, "_note_plane_status", lambda *_, **__: PlaneStatus(connected=True))
    session, _ = make_session(control=FakeControl(hello=stale_hello), project=project)

    report = session.doctor()

    assert report.note_plane.connected and not report.project_file.connected  # FL was asked nothing
    assert report.status == "not_ready"
    assert report.control_plane.connected is False
    assert errors.STALE_CONTROLLER in report.control_plane.detail
    assert report.control_plane.fault == "controller_stale"
    assert report.control_plane.fix == errors.RESTART_FL
    assert "fl-mcp-install" in errors.RESTART_FL and "restart FL Studio" in errors.RESTART_FL


@pytest.mark.parametrize(("failure", "fault", "reason"), [
    ("reopen", "midi_unavailable", "port is missing"),
    ("held", "controller_starting", "stayed busy"),
    ("stale", "controller_stale", errors.STALE_CONTROLLER),
])
def test_doctor_reports_the_failed_handshake_step(monkeypatch, failure, fault, reason):
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(state_mod, "fl_pids", lambda: [HELLO.fl_pid])
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [HELLO.fl_pid])
    control = FakeControl()
    session, store = make_session(control=control)

    def missing():
        raise ControlUnavailable("port is missing")

    def held(timeout):
        raise errors.control_plane_busy("ctl.hello", timeout)

    if failure == "reopen":
        session.link._control_factory = missing
    elif failure == "held":
        control.await_hello = held
    else:
        control.hello = HELLO
        session.link.confirm_host()
        control.hello = HELLO.model_copy(update={"script_build": None})
    plane = state_mod._control_plane_status(session, {"fl_pid": HELLO.fl_pid, "fl_pid_alive": True}, None)
    assert not plane.connected and plane.fault == fault
    assert reason in plane.detail and plane.fix
    assert set(control.frames) <= {"ctl.hello"} and not store.writes
    if failure == "held":
        del control.await_hello
    control.hello = HELLO
    session.link._control_factory = lambda: FakeControl(hello=HELLO)
    assert session.link.confirm_host().controller_id == HELLO.controller_id


def test_doctor_dropped_frames_without_hello_points_at_the_codec(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    session, _ = make_session(control=FakeControl(hello=None, dropped=17))

    report = session.doctor()

    assert report.control_plane.connected is False
    assert "17" in report.control_plane.detail and report.control_plane.fault == "controller_stale"
    assert "codec" in report.control_plane.detail or "codec" in report.control_plane.fix


def test_doctor_session_mode_silent_hello_is_not_a_codec_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    control = BrokerControl(tmp_path / "session")
    session, _ = make_session(control=control)  # type: ignore[arg-type]

    report = session.doctor()

    assert report.control_plane.connected is False
    assert "codec" not in report.control_plane.detail.lower()


def test_doctor_reports_a_dead_session_bridge_pid(tmp_path, monkeypatch):
    """The heartbeat is evidence, not a cached control-carrier PID."""
    from fl_mcp.session import state as state_mod

    session, _ = make_session()
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    session.link._target_pid = 4321  # bound to that FL before it exited
    (mailbox(tmp_path, 4321) / "bridge_heartbeat.txt").write_text("pid=4321\nunix_time=100\n")
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: False)

    report = session.doctor()

    assert report.control_plane.fl_pid == 4321
    assert report.control_plane.fl_pid_alive is False
    assert report.status != "ok", "a dead FL pid must never report an ok session"

@pytest.mark.parametrize(("owner", "connected", "pid"), [(None, True, 413), (413, True, 413), (414, False, 414)])
def test_doctor_names_the_fl_that_answered_in_a_song_without_a_bridge(tmp_path, monkeypatch, owner, connected, pid):
    """An empty song has no Bridge PID, so the controller's reply is the only identity. A
    session whose Bridge belongs to another FL, even a live one, is never connected."""
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: pid in (413, 414))
    control = FakeControl(hello=HELLO)
    session, _ = make_session(control=control)
    if owner is not None:  # the one FL open, and its Bridge's report
        control.pid = owner
        (mailbox(tmp_path, owner) / "bridge_heartbeat.txt").write_text(f"pid={owner}\nunix_time=100\n")

    report = session.doctor()

    control = report.control_plane
    assert (control.connected, control.fl_pid, control.fl_pid_alive) == (connected, pid, True)
    assert control.fault == (None if connected else "another_fl")
    assert report.note_plane.connected is False
    assert report.status == "not_ready"
    assert report.project_session is None


@pytest.mark.parametrize(("ready", "open_for", "first", "last"), [
    (True, 180, "Stop and tell the user", "opens the song again"),
    (True, 30, "still starting, wait", "restart FL"),
    (True, None, "still starting, wait", "restart FL"),
    (None, 180, "Stop and tell the user", "quit FL and run fl-mcp-install"),
    (False, 180, "Close any dialog", "quit FL and run fl-mcp-install"),
    (False, None, "Close any dialog", "quit FL and run fl-mcp-install"),
])
def test_doctor_silent_controller_fix_fits_what_is_known(tmp_path, monkeypatch, ready, open_for, first, last):
    """Issue #508: with FL's MIDI settings as setup left them, running setup again repairs nothing. It is named
    when they differ, or could not be read."""
    from fl_mcp.session import link as link_mod

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(state_mod, "fl_pids", lambda: [413])
    for module in (state_mod, link_mod):
        monkeypatch.setattr(module, "known_fl_pids", lambda: [413])
    monkeypatch.setattr(link_mod, "process_started", lambda pid: None if open_for is None else 1000.0 - open_for)
    monkeypatch.setattr(link_mod, "RECYCLE_HELLO_WAIT_SECONDS", 120.0)
    monkeypatch.setattr(state_mod.device_plan, "midi_ready", lambda major: ready)
    host = SimpleNamespace(installation=SimpleNamespace(major=26))
    silent = FakeControl(hello=None)
    session, store = make_session(control=silent)
    session.link._wall = lambda: 1000.0
    monkeypatch.setattr(session.link, "hello", lambda **_: None)

    plane = state_mod._control_plane_status(session, {"fl_pid": 413, "fl_pid_alive": True}, host)

    assert (plane.connected, plane.fault) == (False, "controller_silent")
    assert "dialog" in plane.fix and plane.fix.index(first) < plane.fix.index(last)
    assert ("fl-mcp-install" in plane.fix) == (ready is not True)
    assert (f"open for {open_for} s" in plane.detail) == (open_for is not None)
    assert not silent.frames and not store.writes
    if ready is False:
        # Without a hello, even a session expecting licensed FL may be talking to a trial.
        assert "trial cannot open a song it saved" in plane.fix
        assert "until FL is unlocked" in plane.fix
        assert plane.fix.index("trial") < plane.fix.index("loses unsaved changes") < plane.fix.index("save the song")
        assert plane.fix.index("the user decides") < plane.fix.index("quit FL")
        assert "Refresh device list" not in plane.fix


@pytest.mark.parametrize(("running", "announced", "fault"), [
    ([], False, "fl_closed"), ([413], False, "controller_silent"),
    ([413], True, "controller_starting"), ([413, 414], False, "another_fl"),
])
def test_doctor_names_why_no_controller_answers(tmp_path, monkeypatch, running, announced, fault):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: bool(running))
    monkeypatch.setattr(state_mod, "fl_pids", lambda: running)
    monkeypatch.setattr(state_mod, "known_fl_pids", lambda: running)
    session, _ = make_session(control=FakeControl(hello=None))
    monkeypatch.setattr(session.link, "controlled_pid", lambda: None)
    monkeypatch.setattr(session.link, "hello", lambda **_: None)
    if announced:
        monkeypatch.setattr(session.link, "diagnostics", lambda: [{"phase": "settle", "result": "timeout"}])

    report = session.doctor()
    control = report.control_plane

    assert not control.connected and control.fault == fault and control.fix
    if fault == "another_fl":
        assert report.fl_build_supported, "two FL Studios open is not a missing FL Studio"


@pytest.mark.parametrize("bridge,server", [("kMutationProto", BRIDGE_PROTO), ("kProtoVersion", SCHEMA_VERSION)])
def test_the_bridge_and_the_server_name_the_same_protocol(bridge, server):
    header = Path(__file__).resolve().parents[2] / "native" / "bridge" / "src" / "bridge_core.h"
    assert re.findall(rf"^constexpr int {bridge} = (\d+);", header.read_text(encoding="utf-8"), re.M) == [str(server)]
