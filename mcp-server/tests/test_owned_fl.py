"""The live tests close only the FL Studio they started (#488).

Plain process logic with real child processes standing in for FL. No FL runs
here, so this says nothing about how FL itself behaves.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest
from e2e import fl_host, owned_fl

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the live tests use POSIX process groups")

IDLE = "import time; time.sleep(60)"


@pytest.fixture()
def bystander():
    """A process no test started through OwnedFL: somebody's own FL."""
    process = subprocess.Popen([sys.executable, "-c", IDLE], start_new_session=True)
    yield process
    process.kill()
    process.wait()


def test_a_running_fl_stops_the_test_and_is_never_signalled(monkeypatch, bystander):
    signalled = []
    monkeypatch.setattr(owned_fl, "fl_pids", lambda: [bystander.pid])
    monkeypatch.setattr(owned_fl.os, "kill", lambda *a: signalled.append(a))
    monkeypatch.setattr(owned_fl.os, "killpg", lambda *a: signalled.append(a))
    monkeypatch.setattr(fl_host.wire, "MidiControl", lambda: pytest.fail("ports opened beside a running FL"))

    for start in (owned_fl.OwnedFL, fl_host.FLHost):
        with pytest.raises(pytest.fail.Exception, match=f"already running .process {bystander.pid}"):
            start()

    assert signalled == []
    assert bystander.poll() is None


@pytest.mark.parametrize(
    "stand_in",
    [
        IDLE,
        # FL can re-spawn itself while booting: the first process exits, its successor stays.
        f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {IDLE!r}])",
    ],
    ids=["one-process", "re-spawned"],
)
def test_close_ends_what_the_test_started_and_nothing_else(monkeypatch, bystander, stand_in):
    monkeypatch.setattr(owned_fl, "fl_pids", list)
    monkeypatch.setattr(owned_fl, "fl_executable", lambda: sys.executable)
    fl = owned_fl.OwnedFL("-c", stand_in)
    if stand_in != IDLE:
        assert fl.process.wait(timeout=30) == 0
    assert fl.running()

    fl.close()

    deadline = time.monotonic() + 10
    with pytest.raises(ProcessLookupError):
        while time.monotonic() < deadline:
            os.killpg(fl.process.pid, 0)
            time.sleep(0.05)
    assert bystander.poll() is None
