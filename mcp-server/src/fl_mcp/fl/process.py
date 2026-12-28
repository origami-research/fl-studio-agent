"""FL process detection and teardown - THE canonical implementation.

Every "is FL running / stop FL" question is answered here, so the answer
cannot drift between subtly different pgrep invocations again (r4 B2-4:
``pgrep -fi "FL Studio"`` and ``pgrep -x OsxFL`` disagreed, and the ``-f``
substring match fires on any command line that merely mentions FL). The
executable name is derived from the app bundle's Info.plist, never assumed,
so a renamed binary in a future FL version is handled without a code change.
"""

from __future__ import annotations

import contextlib
import logging
import os
import plistlib
import re
import signal
import subprocess
import sys
import threading
import time
from functools import cache
from pathlib import Path
from xml.parsers.expat import ExpatError

from fl_mcp.contract import ENV_AGENT_PROJECT, ENV_SPOOL_ROOT
from fl_mcp.core.heartbeat import BRIDGE_HEARTBEAT_FILE, BRIDGE_HEARTBEAT_FRESH_SECONDS, read_heartbeat
from fl_mcp.errors import ToolError

from .paths import app_data_root, fl_app, standard_fl_apps

log = logging.getLogger(__name__)

# Warned fallback only (docs/29 §6): used when the bundle's Info.plist cannot
# be read, which on a machine without FL just makes the pgrep find nothing.
_FALLBACK_EXECUTABLE = "OsxFL"
_WINDOWS_EXECUTABLE = "FL64.exe"
FL_BOOT_TIMEOUT_SECONDS = 45.0
_launch_lock = threading.Lock()


@contextlib.contextmanager
def fl_launch_lock() -> object:
    """Serialize FL boots across this machine.

    macOS uses an advisory file lock; the in-process lock makes the same
    invariant hold for concurrent callers before they become separate engine
    processes. Windows deliberately remains a no-file-lock platform seam.
    """
    with _launch_lock:
        lock_file = None
        try:
            if sys.platform == "darwin":
                import fcntl

                path = app_data_root() / "fl-launch.lock"
                path.parent.mkdir(parents=True, exist_ok=True)
                lock_file = path.open("a+")
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    log.info("waiting for machine-wide FL launch lock")
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                log.info("acquired machine-wide FL launch lock")
            yield
        finally:
            if lock_file is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                lock_file.close()


def pid_alive(pid: int | None) -> bool:
    """Whether a concrete process PID is still alive, without naming its image."""
    if pid is None or pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok and exit_code.value == 259)  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_started(pid: int) -> float | None:
    """When a running process started, in unix time and never later than it did. None when that cannot be told."""
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel32.OpenProcess(0x1000, False, pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            started, *rest = [ctypes.c_uint64() for _ in range(4)]
            if not kernel32.GetProcessTimes(handle, ctypes.byref(started), *map(ctypes.byref, rest)):
                return None
            return started.value / 10_000_000 - 11_644_473_600  # 100 ns steps since the year 1601
        finally:
            kernel32.CloseHandle(handle)
    now = time.time()
    try:
        shown = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return None
    ran = re.fullmatch(r"(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)", shown.stdout.strip())  # [[days-]hours:]minutes:seconds
    if ran is None:
        return None
    days, hours, minutes, seconds = (int(part or 0) for part in ran.groups())
    return now - (((days * 24 + hours) * 60 + minutes) * 60 + seconds) - 1  # ps drops the part of a second


def bridged_pids(spool_root: Path) -> list[int]:
    """The running processes whose Bridge is reporting from its mailbox under ``spool_root``.
    A folder an exited FL left behind has a stale report, even if its process id is in use again."""
    if not spool_root.is_dir():
        return []
    reporting = []
    for folder in spool_root.iterdir():
        if folder.name.isdigit():
            report = read_heartbeat(folder / BRIDGE_HEARTBEAT_FILE)
            if report.pid == int(folder.name) and report.age <= BRIDGE_HEARTBEAT_FRESH_SECONDS and pid_alive(report.pid):
                reporting.append(report.pid)
    return reporting


def wait_for_bridge_pid(spool_root: Path, killed_pid: int | None, deadline: float) -> int | None:
    """Wait for this session's live Bridge owner, replacing ``killed_pid`` if set."""
    while time.monotonic() < deadline:
        pids = [pid for pid in bridged_pids(spool_root) if pid != killed_pid]
        if len(pids) == 1:
            return pids[0]
        time.sleep(0.1)
    return None


@cache
def fl_executable_name() -> str:
    """CFBundleExecutable from ``fl_app()``'s Info.plist (r4 B2-4)."""
    if sys.platform == "win32":
        return fl_app().name or _WINDOWS_EXECUTABLE
    return _mac_executable_name(fl_app())


def _mac_executable_name(app: Path) -> str:
    plist = app / "Contents" / "Info.plist"
    try:
        with plist.open("rb") as f:
            info = plistlib.load(f)
            name = info.get("CFBundleExecutable") if isinstance(info, dict) else None
    except (OSError, ValueError, IndexError, plistlib.InvalidFileException, ExpatError):
        name = None
    if not isinstance(name, str) or not name:
        log.warning(
            "cannot read CFBundleExecutable from %s; falling back to %r",
            plist,
            _FALLBACK_EXECUTABLE,
        )
        return _FALLBACK_EXECUTABLE
    return str(name)


class ProcessListUnreadable(ToolError, OSError):
    """The running programs could not be listed: nobody knows whether FL Studio is open.

    An OSError as well, so setup reports it as the failed step it is."""

    def __init__(self, reason: object) -> None:
        super().__init__(
            "internal_error",
            f"Could not list the running programs, so it is unknown whether FL Studio is open: {reason}.",
            "Try again when the computer is less busy. If this stays, restart the computer.",
        )


def fl_pids() -> list[int]:
    """PIDs of running FL processes, by exact executable name.

    An empty list means the listing was read and FL is not in it; a listing that
    cannot be read raises. There is no FL to find on other platforms.
    """
    if sys.platform == "win32":
        return _windows_pids()
    if sys.platform != "darwin":
        return []
    # Every version can rewrite the shared preferences, even when setup is pinned.
    apps = standard_fl_apps()
    if override := os.environ.get("FL_APP"):
        apps.append(Path(override))
    names = {_mac_executable_name(app) for app in dict.fromkeys(apps)} or {fl_executable_name()}
    return sorted({pid for name in sorted(names) for pid in _mac_pids(name)})


def _mac_pids(name: str) -> list[int]:
    try:
        result = subprocess.run(
            ["pgrep", "-x", re.escape(name)], capture_output=True, text=True, errors="replace", timeout=2
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProcessListUnreadable(exc) from exc
    # pgrep: 0 found some, 1 found none, anything else is a failure.
    if result.returncode not in (0, 1):
        said = " ".join(result.stderr.split())[:200]
        raise ProcessListUnreadable(f"pgrep exited {result.returncode} {said}".strip())
    return [int(line) for line in result.stdout.split() if line.isdigit()]


def known_fl_pids() -> list[int] | None:
    """fl_pids() for advice that has a safe answer without it: None is "could not tell"."""
    try:
        return fl_pids()
    except ProcessListUnreadable as exc:
        log.warning("%s", exc.message)
        return None


def _windows_pids() -> list[int]:
    """Read from a snapshot of every process on the computer (Toolhelp), taken in this process:
    no program to start, so a busy computer or a stopped WMI service changes nothing."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):  # PROCESSENTRY32W
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for step in (kernel32.Process32FirstW, kernel32.Process32NextW):
        step.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
        step.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    def unreadable() -> ProcessListUnreadable:
        return ProcessListUnreadable(ctypes.WinError(ctypes.get_last_error()))

    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snapshot == ctypes.c_void_p(-1).value:  # INVALID_HANDLE_VALUE
        raise unreadable()
    try:
        entry = Entry(dwSize=ctypes.sizeof(Entry))
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            raise unreadable()
        name, pids = fl_executable_name().casefold(), []
        while True:
            if entry.szExeFile.casefold() == name:
                pids.append(entry.th32ProcessID)
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES: the list was read to its end
            raise unreadable()
        return pids
    finally:
        kernel32.CloseHandle(snapshot)


def fl_process_running() -> bool:
    """Whether FL Studio is running; raises when that cannot be told."""
    return bool(fl_pids())


def fl_kill_pid(pid: int) -> bool:
    """Kill the one FL process the caller owns, returning whether it was still running."""
    if pid == os.getpid() or pid not in fl_pids():
        return False
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"], timeout=5)
        except (OSError, subprocess.SubprocessError):
            return False
        return True
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def fl_executable() -> Path:
    """The FL executable, not its macOS application bundle."""
    app = fl_app()
    if sys.platform == "win32":
        return app
    return app / "Contents" / "MacOS" / fl_executable_name()


def running_fl_app(pid: int) -> Path:
    """The FL Studio that ``pid`` runs, in fl_app()'s form: several versions can be installed."""
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel32.OpenProcess(0x1000, False, pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            size = ctypes.c_uint32(len(buffer))
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            return Path(buffer.value)
        finally:
            kernel32.CloseHandle(handle)
    shown = subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, timeout=2, check=True)
    return Path(shown.stdout.strip()).parents[2]


def open_in_fl(app: Path, path: Path) -> None:
    """Hand ``path`` to the FL already running from ``app``, without bringing it to the front."""
    command = [str(app), str(path)] if sys.platform == "win32" else ["open", "-g", "-a", str(app), str(path)]
    subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
    )


def launch_fl(
    project: Path,
    *,
    spool_root: Path | None = None,
    killed_pid: int | None = None,
    deadline: float | None = None,
) -> int | None:
    """Spawn FL's executable for ``project`` and return its Bridge owner PID.

    ``spool_root`` is passed only to the child process, so concurrent sessions
    never mutate the server's ambient environment to select their mailbox.
    The child PID is intentionally not returned: FL re-execs while booting, so
    the Bridge heartbeat is the authoritative process identity.
    """
    with fl_launch_lock():
        env = os.environ.copy()
        env[ENV_AGENT_PROJECT] = str(project)
        if spool_root is not None:
            env[ENV_SPOOL_ROOT] = str(spool_root)
        if sys.platform not in {"darwin", "win32"}:
            raise OSError(f"FL launch is unsupported on {sys.platform}")
        subprocess.Popen(
            [str(fl_executable()), str(project)],
            env=env,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if spool_root is None:
            return None
        pid = wait_for_bridge_pid(
            spool_root,
            killed_pid,
            deadline if deadline is not None else time.monotonic() + FL_BOOT_TIMEOUT_SECONDS,
        )
        if pid is None:
            raise OSError("this session's Bridge did not report a fresh live PID")
        return pid
