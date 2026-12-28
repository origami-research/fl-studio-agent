"""The one place a live test starts or closes FL Studio.

Closing FL is a SIGKILL that discards unsaved work, so a test signals only the
process it started. Each one leads its own process group: the group holds that
FL, and whatever it re-spawns while booting, and nothing else.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time

import pytest

from fl_mcp.fl.process import fl_executable, fl_pids

CLOSE_TIMEOUT_SECONDS = 20.0


def require_no_fl() -> None:
    """Stop the test, touching nothing, when an FL Studio is already running."""
    if pids := fl_pids():
        pytest.fail(
            f"FL Studio is already running (process {', '.join(map(str, pids))}). "
            "The test left it alone. Save your work, close FL Studio, then run the live tests again."
        )


class OwnedFL:
    """An FL Studio this test started."""

    def __init__(self, *args: str) -> None:
        require_no_fl()
        self.process = subprocess.Popen(
            [str(fl_executable()), *args],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._closed = False

    def running(self) -> bool:
        if self._closed:
            return False
        self.process.poll()  # reap our exited child, or its group never empties
        try:
            os.killpg(self.process.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:  # macOS: only unreaped members are left
            return True
        return True

    def close(self) -> None:
        if self.running():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.process.pid, signal.SIGKILL)
            deadline = time.monotonic() + CLOSE_TIMEOUT_SECONDS
            while self.running():
                if time.monotonic() > deadline:
                    pytest.fail(f"FL Studio (process group {self.process.pid}) is still running")
                time.sleep(0.1)
        self._closed = True  # the number can be reused; never signal it again
