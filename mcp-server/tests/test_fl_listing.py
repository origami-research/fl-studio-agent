"""A process listing that cannot be read is never read as "FL Studio is not running" (issue 477)."""

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fl_mcp.errors import ToolError
from fl_mcp.fl import process


def cannot_be_read():
    with pytest.raises(process.ProcessListUnreadable, match="unknown whether FL Studio is open") as failure:
        process.fl_pids()
    # Setup reports it as a failed step; a session reports it as a tool error.
    assert isinstance(failure.value, OSError) and isinstance(failure.value, ToolError)
    assert process.known_fl_pids() is None


def pgrep(monkeypatch, answer):
    monkeypatch.setattr(process.sys, "platform", "darwin")
    monkeypatch.setattr(process, "fl_executable_name", lambda: "FL Studio")

    def run(args, **kwargs):
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(args, *answer)

    monkeypatch.setattr(process.subprocess, "run", run)


@pytest.mark.parametrize(("answer", "pids"), [((0, "17\n18\n", ""), [17, 18]), ((1, "", ""), [])])
def test_pgrep_answers_on_the_exit_codes_that_mean_it_read_the_list(monkeypatch, answer, pids):
    pgrep(monkeypatch, answer)
    assert process.fl_pids() == pids


@pytest.mark.parametrize("answer", [
    (2, "", "bad usage"), subprocess.TimeoutExpired("pgrep", 2), FileNotFoundError("pgrep"),
], ids=["failed", "too-slow", "missing"])
def test_a_pgrep_that_cannot_be_read_raises(monkeypatch, answer):
    pgrep(monkeypatch, answer)
    cannot_be_read()


class Kernel32:
    """The four Toolhelp calls over a list of image names; ``error`` ends the walk."""

    def __init__(self, names, *, handle=7, error=18):
        self.left, self.handle, self.error, self.last, self.closed = list(names), handle, error, 0, False
        invalid = ctypes.c_void_p(-1).value

        def snapshot(flags, pid):
            if self.handle == invalid:
                self.last = 5
            return self.handle

        def step(handle, pointer):
            entry = pointer._obj
            if not self.left:
                self.last = self.error
                return False
            entry.th32ProcessID, entry.szExeFile = self.left.pop(0)
            return True

        def close(handle):
            self.closed = True

        self.CreateToolhelp32Snapshot, self.CloseHandle = snapshot, close
        self.Process32FirstW = step
        self.Process32NextW = lambda handle, pointer: step(handle, pointer)


def windows(monkeypatch, kernel32):
    monkeypatch.setattr(process.sys, "platform", "win32")
    monkeypatch.setattr(process, "fl_executable_name", lambda: "FL64.exe")
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: kernel32, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: kernel32.last, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda code: OSError(f"Windows error {code}"), raising=False)


def test_windows_takes_exact_image_names_from_the_whole_list(monkeypatch):
    kernel32 = Kernel32([(4, "System"), (12, "fl64.EXE"), (13, "FL64.exe.bak"), (14, "FL64.exe")])
    windows(monkeypatch, kernel32)
    assert process.fl_pids() == [12, 14]
    assert kernel32.closed


@pytest.mark.parametrize("kernel32", [
    Kernel32([], handle=ctypes.c_void_p(-1).value), Kernel32([]), Kernel32([(12, "FL64.exe")], error=5),
], ids=["no-snapshot", "no-first-entry", "stopped-part-way"])
def test_a_windows_list_that_cannot_be_read_raises(monkeypatch, kernel32):
    windows(monkeypatch, kernel32)
    with pytest.raises(process.ProcessListUnreadable):
        process.fl_pids()


@pytest.mark.skipif(sys.platform != "win32", reason="asks the real Windows")
def test_the_real_windows_list_holds_this_process(monkeypatch):
    monkeypatch.setattr(process, "fl_executable_name", lambda: Path(sys._base_executable).name)
    assert os.getpid() in process.fl_pids()


def test_a_process_is_never_said_to_have_started_later_than_it_did():
    before = time.time()
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as child:
        after = time.time()
        assert before - 3 <= process.process_started(child.pid) <= after
        child.stdin.write(b"\n")
    assert process.process_started(child.pid) is None


@pytest.mark.parametrize(("shown", "ran"), [
    ("00:07", 7), ("02:03", 123), (" 01:02:03\n", 3723), ("2-01:02:03", 176523), ("", None), ("ELAPSED", None)])
def test_the_time_ps_shows_is_read_whole(monkeypatch, shown, ran):
    pgrep(monkeypatch, (0, shown, ""))
    monkeypatch.setattr(process.time, "time", lambda: 1_000_000.0)
    assert process.process_started(5) == (None if ran is None else 1_000_000 - ran - 1)
