"""Regression proofs for machine-wide FL boot serialization."""

from __future__ import annotations

import json
import os
import signal
import threading
from pathlib import Path

import pytest

from fl_mcp.fl import process


@pytest.fixture(autouse=True)
def _temporary_launch_lock_root(monkeypatch, tmp_path):
    """Lifecycle tests must never lock the user's real app-data directory."""
    monkeypatch.setattr(process, "app_data_root", lambda: tmp_path / "app-data")


def test_a_failed_launch_releases_the_lock_for_the_next_caller(monkeypatch, tmp_path):
    monkeypatch.setattr(process.sys, "platform", "darwin")
    executable = _fake_fl_executable(tmp_path)
    monkeypatch.setattr(process, "fl_app", lambda: executable.parents[2])
    monkeypatch.setattr(process, "fl_executable_name", lambda: executable.name)

    def refused(*args, **kwargs):
        raise OSError("launcher failed")

    monkeypatch.setattr(process.subprocess, "Popen", refused)
    failures: list[Exception] = []

    def launch() -> None:
        try:
            process.launch_fl(tmp_path / "a.flp", spool_root=tmp_path / "session")
        except Exception as exc:
            failures.append(exc)

    for _ in range(2):
        caller = threading.Thread(target=launch, daemon=True)
        caller.start()
        caller.join(5)
        assert not caller.is_alive(), "a launch error must release the lock for another caller"
    assert len(failures) == 2


def test_launch_spawns_the_executable_and_returns_its_bridge_pid(monkeypatch, tmp_path):
    """A launch owns a new FL process; its heartbeat supplies the real PID."""
    monkeypatch.setattr(process.sys, "platform", "darwin")
    executable = _fake_fl_executable(tmp_path)
    monkeypatch.setattr(process, "fl_app", lambda: executable.parents[2])
    monkeypatch.setattr(process, "fl_executable_name", lambda: executable.name)
    spool = tmp_path / "session"
    project = tmp_path / "song.flp"

    pid = process.launch_fl(project, spool_root=spool)

    try:
        recorded = json.loads((spool / "launch.json").read_text())
        assert pid == recorded["pid"]
        assert recorded == {
            "pid": pid,
            "project": str(project),
            "spool_root": str(spool),
            "agent_project": str(project),
        }
        assert os.getsid(pid) == pid
    finally:
        os.killpg(pid, signal.SIGKILL)


def test_two_session_launches_spawn_two_fl_processes(monkeypatch, tmp_path):
    """Direct executable launches cannot focus another session's FL instead."""
    monkeypatch.setattr(process.sys, "platform", "darwin")
    executable = _fake_fl_executable(tmp_path)
    monkeypatch.setattr(process, "fl_app", lambda: executable.parents[2])
    monkeypatch.setattr(process, "fl_executable_name", lambda: executable.name)
    first_spool, second_spool = tmp_path / "first", tmp_path / "second"

    first_pid = process.launch_fl(tmp_path / "first.flp", spool_root=first_spool)
    second_pid = process.launch_fl(tmp_path / "second.flp", spool_root=second_spool)

    try:
        assert first_pid != second_pid
        assert process.pid_alive(first_pid)
        assert process.pid_alive(second_pid)
    finally:
        os.killpg(first_pid, signal.SIGKILL)
        os.killpg(second_pid, signal.SIGKILL)


def _fake_fl_executable(tmp_path: Path) -> Path:
    """A tiny stand-in that reports the child environment through its heartbeat."""
    executable = tmp_path / "FL Studio.app" / "Contents" / "MacOS" / "OsxFL"
    executable.parent.mkdir(parents=True)
    executable.write_text(
        "#!/bin/sh\n"
        "mkdir -p \"$FLMCP_SPOOL_ROOT/$$\"\n"
        "printf 'pid=%s\\nunix_time=%s\\n' \"$$\" \"$(date +%s)\" > \"$FLMCP_SPOOL_ROOT/$$/bridge_heartbeat.txt\"\n"
        "printf '{\"pid\":%s,\"project\":\"%s\",\"spool_root\":\"%s\",\"agent_project\":\"%s\"}' "
        "\"$$\" \"$1\" \"$FLMCP_SPOOL_ROOT\" \"$FLMCP_AGENT_PROJECT\" > \"$FLMCP_SPOOL_ROOT/launch.json\"\n"
        "sleep 30\n"
    )
    executable.chmod(0o755)
    return executable
