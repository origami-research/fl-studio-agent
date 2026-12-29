"""fl-mcp-doctor is the box install's verification step: one JSON report on
stdout, exit 0 only when every plane is connected, and the session is closed
either way (it holds the MIDI ports FL's next client needs)."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest
from session_fakes import linked

from fl_mcp import __version__, doctor
from fl_mcp.schemas import BridgeInstall, DoctorReport, PlaneStatus


@pytest.mark.parametrize(("flag", "code", "text"), [
    ("--help", 0, "usage: fl-mcp-doctor"),
    ("--version", 0, f"fl-mcp-doctor {__version__}"),
    ("--hel", 2, "unrecognized arguments"),
])
def test_offline_cli_never_loads_the_session(flag, code, text):
    # Block the session boundary before importing the entry point. Even if argument
    # parsing regresses, this test cannot accidentally open the machine's MIDI ports.
    program = """
import sys
sys.modules["fl_mcp.session"] = None
from fl_mcp.doctor import main
raise SystemExit(main())
"""
    result = subprocess.run([sys.executable, "-c", program, flag], capture_output=True, text=True, timeout=15)
    assert result.returncode == code, result.stderr
    assert text in (result.stderr if code else result.stdout)


class _Session:
    def __init__(self, report: DoctorReport) -> None:
        self.report = report
        self.closed = False

    def doctor(self) -> DoctorReport:
        return self.report

    def close(self) -> None:
        self.closed = True


def _report(status: str) -> DoctorReport:
    plane = PlaneStatus(connected=status == "ok", detail="probe")
    bridge = BridgeInstall(installed=False, path='/FL/Plugins/Fruity/Effects/FL MCP Bridge')
    return DoctorReport(status=status, fl_build_supported=True, fl_build=5735, control_plane=plane, note_plane=plane, project_file=plane, bridge=bridge,
                        sound_search="by name only: the sound index is not installed",
                        stem_split="unavailable: the stem model is not installed",
                        logs="/app-data/logs")


@pytest.mark.parametrize(("status", "code"), [("ok", 0), ("not_ready", 1)])
def test_doctor_prints_the_report_and_exits_by_status(monkeypatch, capsys, status, code):
    session = _Session(_report(status))

    def start(*, prewarm):
        assert prewarm is False
        return session

    monkeypatch.setattr("fl_mcp.session.create_session", start)
    assert doctor.main([]) == code
    payload = json.loads(capsys.readouterr().out)
    assert payload["engine_version"] == __version__
    assert payload["fl_build_supported"] is True and payload["fl_build"] == 5735
    assert DoctorReport.model_validate(payload).status == status
    assert session.closed


@pytest.mark.parametrize(("first", "recheck", "exit_code"), [
    (True, "ok", 0), (True, "not_ready", 1), (False, "ok", 1), (False, "not_ready", 1),
])
def test_trace_preserves_first_outcome_and_never_prints_project_data(monkeypatch, capsys, first, recheck, exit_code):
    from session_fakes import HELLO, FakeControl

    from fl_mcp import errors

    calls = []

    def read(_):
        calls.append("tempo")
        if not first:
            raise errors.control_plane_unavailable("private-project.flp", 1)
        return 123456

    control = FakeControl(hello=HELLO, handlers={"mixer.getCurrentTempo": read})

    class TraceSession(_Session):
        link = linked(control, lambda: control)

        def tempo(self):
            return self.link.call("mixer.getCurrentTempo", ["private sample"])

        def doctor(self):
            calls.append("doctor")
            return super().doctor()

    session = TraceSession(_report(recheck))
    session.report.project_file.detail = "/Users/example/private-project.flp"
    session.report.project_session = "e" * 64

    def start(*, prewarm):
        assert prewarm is True
        return session

    monkeypatch.setattr("fl_mcp.session.create_session", start)
    assert doctor.main(["--trace"]) == exit_code
    assert session.closed and calls == ["tempo", "doctor"]
    raw = capsys.readouterr().out
    assert all(word not in raw for word in ("private", "Users", "123456", "e" * 64, "Plugins"))
    obj = json.loads(raw)
    assert obj["first_read"] == ("passed" if first else "failed")
    assert obj["recheck"] == recheck
    assert [(step["phase"], step["result"]) for step in obj["steps"]] == [
        ("attach", "reply"), ("verify", "reply"), ("request", "reply" if first else "unavailable")]
