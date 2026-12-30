"""A process listing that cannot be read is never read as "FL Studio is not running" (issue 477)."""

import contextlib
import ctypes
import gc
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


ASKS_THE_SYSTEM = pytest.mark.skipif(sys.platform not in ("darwin", "win32"), reason="FL runs on macOS and Windows")


@contextlib.contextmanager
def child():
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as running:
        yield running


def end(running) -> None:
    running.communicate(b"\n")


@ASKS_THE_SYSTEM
def test_a_process_is_said_to_have_started_when_it_did():
    before = time.time()
    with child() as running:
        after = time.time()
        assert before - 0.05 <= process.process_started(running.pid) <= after + 0.05
        end(running)
        assert process.process_started(running.pid) is None


@ASKS_THE_SYSTEM
def test_one_opened_beside_a_process_is_told_from_one_opened_right_after_it():
    with child() as first:
        watch = process.ExitWatch(first.pid)
        with child() as beside:
            end(first)
            time.sleep(0.05)
            with child() as after:
                time.sleep(0.2)  # nobody asks at the moment of the exit
                assert process.process_started(beside.pid) < watch.by() < process.process_started(after.pid)
                assert watch.by() == watch.by()
                end(after)
            end(beside)


@ASKS_THE_SYSTEM
def test_a_process_that_had_exited_before_the_watch_has_exited_by_the_first_question():
    with child() as gone:
        end(gone)
    watch = process.ExitWatch(gone.pid)
    before = time.time()
    assert before <= watch.by() <= time.time()
    assert watch.by() == watch.by()


class Kernel32Times:
    """Windows' record of one process, which stays while a handle to it is open."""

    def __init__(self, *, opens=True, answers=True):
        self.exited, self.open = None, 0

        def open_process(access, inherit, pid):
            assert access == 0x1000
            self.open += opens
            return 7 if opens else None

        def exit_code(handle, pointer):
            pointer._obj.value = 259 if self.exited is None else 0
            return answers

        def times(handle, started, exited, *rest):
            started._obj.value = (1000 + 11_644_473_600) * 10_000_000
            exited._obj.value = int(((self.exited or 0) + 11_644_473_600) * 10_000_000)
            return answers

        def close(handle):
            self.open -= 1

        self.OpenProcess, self.GetExitCodeProcess, self.GetProcessTimes, self.CloseHandle = open_process, exit_code, times, close


def test_windows_says_when_a_process_started_and_exited(monkeypatch):
    kernel32 = Kernel32Times()
    windows(monkeypatch, kernel32)
    monkeypatch.setattr(process.time, "time", lambda: 9000.0)
    assert process.process_started(5) == 1000 and kernel32.open == 0
    watch = process.ExitWatch(5)
    kernel32.exited = 2000.5
    assert process.process_started(5) is None, "a handle keeps the record of a process that has exited"
    assert watch.by() == 2000.5 and kernel32.open == 1
    del watch
    gc.collect()
    assert kernel32.open == 0


@pytest.mark.parametrize("kernel32", [Kernel32Times(opens=False), Kernel32Times(answers=False)], ids=["no handle", "no times"])
def test_without_windows_answer_a_process_has_exited_by_the_first_question(monkeypatch, kernel32):
    windows(monkeypatch, kernel32)
    clock = iter([3000.0, 4000.0])
    monkeypatch.setattr(process.time, "time", lambda: next(clock))
    assert process.process_started(5) is None
    watch = process.ExitWatch(5)
    assert watch.by() == watch.by() == 3000.0
