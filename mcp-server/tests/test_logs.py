"""The engine's log file: what is left on the computer after something failed."""

from __future__ import annotations

import logging
import os
import time

import pytest

from fl_mcp import __version__, logs, server
from fl_mcp.core.carriers import control_broker
from fl_mcp.core.carriers.wire import ControlUnavailable
from fl_mcp.errors import ToolError


@pytest.fixture(autouse=True)
def _own_root_logger():
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(logs, "log_dir", lambda: tmp_path / "logs")
    return tmp_path / "logs"


def _only_log(folder, process: str) -> str:
    (path,) = folder.glob(f"{process}-*.log")
    return path.read_text(encoding="utf-8")


def test_a_server_that_cannot_run_leaves_the_reason_on_disk(folder, monkeypatch, capsys):
    """The client only shows that the server closed."""

    def refuse(self):
        raise RuntimeError("no MIDI here")

    monkeypatch.setattr(server.MCPServer, "run", refuse)
    with pytest.raises(SystemExit) as exited:
        server.main([])
    assert exited.value.code == 1
    text = _only_log(folder, "server")
    assert f"fl-studio-agent {__version__} server" in text
    assert "RuntimeError: no MIDI here" in text
    assert "Traceback" in text
    assert capsys.readouterr().out == ""  # the JSON-RPC wire


def test_a_refused_run_is_logged_with_its_reason(folder):
    logs.configure("server")

    @server._tool_boundary
    def run():
        raise ToolError("kernel_unavailable", "the kernel did not start in time", "Try again.")

    assert run().is_error
    assert "run refused: kernel_unavailable: the kernel did not start in time" in _only_log(folder, "server")


def test_a_broker_that_cannot_open_the_wire_leaves_the_reason_on_disk(folder, monkeypatch):
    """The server starts it with no stderr, so the file is its only record."""

    class NoWire:
        def bind(self):
            raise ControlUnavailable("the FL MCP port is missing")

    monkeypatch.setattr(control_broker, "ControlBroker", NoWire)
    with pytest.raises(SystemExit):
        control_broker.main()
    assert "the FL MCP port is missing" in _only_log(folder, "broker")


def test_old_logs_are_removed_and_recent_ones_kept(folder):
    folder.mkdir()
    now = time.time()
    idle = f"server-20260101-000000-{os.getppid()}.log"  # still running, with nothing to say
    for name, days in ((idle, 99), ("old.log", logs.KEEP_DAYS + 1), ("recent.log", logs.KEEP_DAYS - 1), ("old.txt", 99)):
        (folder / name).write_text("x")
        os.utime(folder / name, (now - days * 86400,) * 2)
    logs.configure("server")
    kept = {path.name for path in folder.iterdir()}
    assert "old.log" not in kept
    assert {idle, "recent.log", "old.txt"} < kept
    assert len(kept) == 4


def test_a_folder_that_cannot_be_written_does_not_stop_the_engine(folder, capsys):
    folder.write_text("a file where the folder should be")
    logs.configure("server")
    assert "this log is not kept in a file" in capsys.readouterr().err
