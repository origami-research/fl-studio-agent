from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest
from session_fakes import HELLO, FakeControl, FakePlatform, bridge_identity, mailbox

from fl_mcp import dev_session, errors, flp
from fl_mcp.core.carriers.udp import BridgeEndpoint
from fl_mcp.fl import process
from fl_mcp.schemas import BRIDGE_PROTO
from fl_mcp.session import create_session, link, state
from fl_mcp.template import template_path


def test_default_project_is_a_disposable_bridge_template():
    project, copied = dev_session._project(None)
    assert copied == project
    assert project.name == "session-template.flp"
    template = template_path()
    assert project.read_bytes() == template.read_bytes()
    assert flp.read(project).playlist == (
        flp.FlpPlaylistItem(
            position=0, length=16 * 48, track=1, pattern=1, channel=None, arrangement=0
        ),
    )
    shutil.rmtree(project.parent)


def test_no_repl_launches_waits_and_tears_down_owned_fl(monkeypatch, tmp_path):
    monkeypatch.setattr(dev_session, "sys", SimpleNamespace(platform="darwin"))
    spool = tmp_path / "spool"
    project = tmp_path / "song.flp"
    calls: list[object] = []
    endpoint = BridgeEndpoint(proto=2, port=9000, token="a" * 32, pid=4242)

    monkeypatch.setattr(
        dev_session, "launch_fl", lambda path, *, spool_root: calls.append((path, spool_root))
    )
    monkeypatch.setattr(dev_session, "_wait_for_bridge", lambda root: endpoint)
    monkeypatch.setattr(dev_session, "_wait_for_hello", lambda root: calls.append("hello"))
    monkeypatch.setattr(dev_session.sdk, "connect", lambda: calls.append("connect"))
    monkeypatch.setattr(dev_session, "fl_kill_pid", lambda pid: calls.append(("kill", pid)))

    assert dev_session.main(["--project", str(project), "--spool", str(spool), "--no-repl"]) == 0
    assert calls == [(project.resolve(), spool.resolve()), "hello", "connect", ("kill", 4242)]
    assert not (spool / dev_session.MARKER_FILE).exists()


def test_exec_prints_trailing_result_and_restores_environment(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(dev_session, "sys", SimpleNamespace(platform="darwin"))
    spool = tmp_path / "spool"
    project = tmp_path / "song.flp"
    endpoint = BridgeEndpoint(proto=2, port=9000, token="a" * 32, pid=7)
    monkeypatch.delenv(dev_session.ENV_AGENT_PROJECT, raising=False)
    monkeypatch.delenv(dev_session.ENV_SPOOL_ROOT, raising=False)
    monkeypatch.setattr(dev_session, "launch_fl", lambda *args, **kwargs: None)
    monkeypatch.setattr(dev_session, "_wait_for_bridge", lambda root: endpoint)
    monkeypatch.setattr(dev_session, "_wait_for_hello", lambda root: None)
    monkeypatch.setattr(dev_session.sdk, "connect", lambda: object())
    monkeypatch.setattr(dev_session, "fl_kill_pid", lambda pid: None)

    assert dev_session.main(["--project", str(project), "--spool", str(spool), "--exec", "1 + 2"]) == 0
    assert capsys.readouterr().out == "3\n"
    assert dev_session.ENV_AGENT_PROJECT not in dev_session.os.environ
    assert dev_session.ENV_SPOOL_ROOT not in dev_session.os.environ


def test_teardown_requires_its_own_marker(monkeypatch, tmp_path):
    marker = tmp_path / dev_session.MARKER_FILE
    marker.write_text(json.dumps({"token": "other"}))
    killed: list[int] = []
    monkeypatch.setattr(dev_session, "fl_kill_pid", killed.append)

    dev_session._teardown(marker, "ours", 99)

    assert killed == []
    assert marker.exists()


@pytest.fixture
def windows(monkeypatch, tmp_path):
    """Use the real launch, session, Doctor and SDK paths with no FL process or MIDI ports."""
    now = int(time.time())
    pid = HELLO.fl_pid
    spool = tmp_path.resolve() / "spool"
    marker = spool / dev_session.MARKER_FILE
    beat = bridge_identity() + f"unix_time={now}\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\nsaves=1 0\n"
    # Even the same PID and current timestamp in the chosen directory are not proof.
    old = mailbox(spool) / "bridge_heartbeat.txt"
    old.write_text(beat)
    marker.write_text("another session")
    w = SimpleNamespace(
        pids=[], exited=False, beat=beat, now=now, control=FakeControl(hello=HELLO),
        root=None, project=None, cleanup=[], args=["--spool", str(spool)],
    )

    def launch(argv, *, env, **kwargs):
        w.project = Path(env[dev_session.ENV_AGENT_PROJECT])
        w.root = Path(env[dev_session.ENV_SPOOL_ROOT])
        assert argv == ["FL64.exe", str(w.project)] and w.project.is_file()
        assert w.root.parent == spool and not list(w.root.iterdir())
        w.pids.append(pid)
        if w.beat:
            (mailbox(w.root) / "bridge_heartbeat.txt").write_text(w.beat)
        return SimpleNamespace(
            pid=pid, poll=lambda: 0 if w.exited else None,
            terminate=lambda: w.cleanup.append("terminate"), wait=lambda timeout: w.cleanup.append("wait"),
        )

    def session(*, prewarm):
        assert not prewarm
        assert os.environ[dev_session.ENV_SPOOL_ROOT] == str(w.root)
        assert os.environ[dev_session.ENV_AGENT_PROJECT] == str(w.project)
        w.session = create_session(platform=FakePlatform(w.control), prewarm=False, plugin_param_models=())
        return w.session

    def forbidden(*args):
        pytest.fail("Windows must never discover a UDP port or kill by PID")

    for module in (dev_session, process):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(process, "subprocess", SimpleNamespace(Popen=launch, DEVNULL=subprocess.DEVNULL))
    monkeypatch.setattr(process, "fl_executable", lambda: Path("FL64.exe"))
    monkeypatch.setattr(process, "_windows_pids", lambda: w.pids)
    monkeypatch.setattr(dev_session, "time", SimpleNamespace(
        time=lambda: now, monotonic=count(step=40).__next__, sleep=lambda seconds: None,
    ))
    monkeypatch.setattr(dev_session, "create_session", session)
    monkeypatch.setattr(dev_session, "discover", forbidden)
    monkeypatch.setattr(dev_session, "fl_kill_pid", forbidden)
    monkeypatch.setattr(state, "_doctor_host", lambda pid: (None, False))
    monkeypatch.setattr(state, "pid_alive", lambda pid: pid in w.pids)
    monkeypatch.setattr(link, "known_fl_pids", lambda: w.pids)
    monkeypatch.setenv(dev_session.ENV_SPOOL_ROOT, str(spool))
    monkeypatch.setenv(dev_session.ENV_AGENT_PROJECT, "old")
    yield w
    assert os.environ[dev_session.ENV_SPOOL_ROOT] == str(spool)
    assert os.environ[dev_session.ENV_AGENT_PROJECT] == "old"
    assert old.read_text() == beat and marker.read_text() == "another session"
    if w.root:
        assert not w.root.exists() and not w.project.exists()
        assert w.cleanup == ([] if w.exited else ["terminate", "wait"])


def test_windows_exec_uses_the_proved_session(windows, capsys):
    assert dev_session.main([*windows.args, "--exec", "print(id(fl._session))"]) == 0
    assert capsys.readouterr().out == f"{id(windows.session)}\n"
    assert "ctl.hello" in windows.control.frames and windows.control.closed
    assert windows.session.transport.project_epoch == "a" * 32


def test_windows_refuses_existing_fl_before_spawn(windows):
    windows.pids.append(7)
    with pytest.raises(OSError, match="Close FL Studio"):
        dev_session.main([*windows.args, "--no-repl"])
    assert windows.root is None and not windows.cleanup


@pytest.mark.parametrize("case", ["missing", "predates", "wrong_pid", "incompatible", "duplicate", "exited"])
def test_windows_no_controller_probe_without_own_live_bridge(windows, case):
    if case == "missing":
        windows.beat = None
    elif case == "predates":
        windows.beat = windows.beat.replace(str(windows.now), str(windows.now - 1))
    elif case == "wrong_pid":
        windows.beat = windows.beat.replace("pid=413", "pid=7")
    elif case == "incompatible":
        windows.beat = windows.beat.replace("abi=ok", "abi=mismatch")
    elif case == "duplicate":
        windows.beat = windows.beat.replace("instances=1", "instances=2")
    else:
        windows.exited = True  # A new FL with the very same PID must survive.
    with pytest.raises(OSError):
        dev_session.main([*windows.args, "--no-repl"])
    assert windows.root and not windows.control.frames


@pytest.mark.parametrize("change", [{"fl_pid": 7}, {"script_build": "old"}])
def test_windows_refuses_another_or_stale_controller(windows, change):
    windows.control.hello = HELLO.model_copy(update=change)
    with pytest.raises(OSError):
        dev_session.main([*windows.args, "--no-repl"])
    assert windows.control.closed


def test_windows_cached_hello_without_a_live_reply_is_not_proof(windows, monkeypatch):
    def busy(op, *, timeout, **kwargs):
        assert op == "ctl.hello"
        raise errors.control_plane_busy(op, timeout)

    monkeypatch.setattr(windows.control, "send_request", busy)
    with pytest.raises(TimeoutError, match="not ready"):
        dev_session.main([*windows.args, "--no-repl"])
    assert windows.control.closed


def test_windows_waits_for_a_new_heartbeat(windows, monkeypatch):
    beat, windows.beat = windows.beat, None

    def tick(seconds):
        assert not windows.control.frames
        (mailbox(windows.root) / "bridge_heartbeat.txt").write_text(beat)

    monkeypatch.setattr(dev_session.time, "sleep", tick)
    assert dev_session.main([*windows.args, "--no-repl"]) == 0
    assert "ctl.hello" in windows.control.frames


@pytest.mark.parametrize("change", ["exited", "another_process", "another_song"])
def test_windows_rechecks_ownership_after_controller_reply(windows, change, monkeypatch):
    send = windows.control.send_request

    def reply(*args, **kwargs):
        response = send(*args, **kwargs)
        if change == "exited":
            windows.exited = True
        elif change == "another_process":
            windows.pids.append(7)
        else:
            path = mailbox(windows.root) / "bridge_heartbeat.txt"
            path.write_text(windows.beat.replace("a" * 32, "b" * 32))
        return response

    monkeypatch.setattr(windows.control, "send_request", reply)
    with pytest.raises(OSError, match=r"only open instance|changed during"):
        dev_session.main([*windows.args, "--no-repl"])
    assert windows.control.closed


def test_windows_cleanup_after_cell_failure(windows):
    with pytest.raises(RuntimeError, match="cell failed"):
        dev_session.main([*windows.args, "--exec", "raise ValueError('cell failed')"])
    assert windows.control.closed
