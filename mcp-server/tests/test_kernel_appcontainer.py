"""The Windows boundary: the run kernel in a real AppContainer (docs/38).

These start real AppContainer kernels, so they run where asked: CI's windows-sandbox
job sets FLMCP_SANDBOX_TESTS=1 on a Windows runner (after the box contract's firewall
rule for the metadata address) and fails if any is skipped. The orchestration itself
is tested everywhere with fakes in test_kernel_windows.py.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from sdk_fakes import started_ahead

from fl_mcp.kernel.host import KernelHost
from fl_mcp.kernel.launch import Workspace
from fl_mcp.kernel.windows import AppContainerLauncher, CtypesWin32, icacls_path

_on_windows = pytest.mark.platform("win32")
_asked = pytest.mark.skipif(
    os.environ.get("FLMCP_SANDBOX_TESTS") != "1", reason="real AppContainer runs; set FLMCP_SANDBOX_TESTS=1"
)


def sandbox(test):
    return _asked(_on_windows(test))


@pytest.fixture
def host(tmp_path) -> Iterator[KernelHost]:
    workspace = Workspace.create(tmp_path / "kernel")
    launcher = AppContainerLauncher(CtypesWin32(icacls_path(os.environ)), stock=())
    kernel = started_ahead(KernelHost(None, workspace, launcher, os.environ, run_budget=120.0), seconds=300.0)
    yield kernel
    kernel.close()


@sandbox
def test_the_kernel_boots_confined_and_cannot_write_outside_its_workspace(host, tmp_path):
    """Booting at all means the boundary probe passed (canary, home, metadata, loopback)."""
    # These extensions all failed to initialize on a noninteractive Windows
    # worker. Boot alone could miss the regression after a lazy import.
    modules = host.run("import _ctypes, _hashlib, _ssl, cryptography.exceptions")
    assert modules.outcome == "ok", modules.traceback
    outside = tmp_path / "outside.txt"
    result = host.run(f"open({str(outside)!r}, 'w')")
    assert result.outcome == "error" and "PermissionError" in (result.traceback or "")
    assert not outside.exists()


@sandbox
def test_devnull_works_in_the_container_though_the_null_device_does_not(host):
    """The arena lockdown check, 2026-11-06: subprocess.DEVNULL raised PermissionError in run.
    os.devnull and DEVNULL are workspace stand-ins (kernel/null_device.py) in the kernel
    and in every Python it starts; NUL itself stays denied."""
    result = host.run(
        "import os, subprocess, sys\n"
        "subprocess.run([sys.executable, '-c', 'print(1)'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)\n"
        "inner = subprocess.run([sys.executable, '-c', 'import subprocess, sys; subprocess.run([sys.executable, \"-V\"], "
        "stdout=subprocess.DEVNULL, check=True); print(repr(sys.stdin.read()))'], stdin=subprocess.DEVNULL, "
        "capture_output=True, text=True)\n"
        "inner = inner.stdout.strip() if inner.returncode == 0 else inner.stderr[:300] + ' ... ' + inner.stderr[-200:]\n"
        "with open(os.devnull, 'w') as sink:\n"
        "    sink.write('discarded')\n"
        "left = [name for name in os.listdir(os.environ['TMP']) if name.startswith('devnull-')]\n"
        "try:\n"
        "    open('NUL', 'w')\n"
        "    device = 'opened'\n"
        "except PermissionError:\n"
        "    device = 'denied'\n"
        "shell = subprocess.run('echo hi > NUL', shell=True, capture_output=True, text=True).returncode\n"
        "inner, left, device, shell != 0"
    )
    assert result.outcome == "ok", result.traceback
    # The child read end of file from DEVNULL, a Python it started used DEVNULL too, no
    # stand-in file outlived its process, and NUL itself (cmd's > NUL) is still refused.
    assert result.result == repr(("''", [], "denied", True))


@sandbox
def test_cc0_pack_files_with_protected_acls_are_readable_and_read_only_in_the_container(tmp_path):
    """A CC0 pack file swapped in under sounds/CC0 with protected inheritance (while sounds
    itself already grants the container) still gets an explicit RX grant and stays read-only."""
    import subprocess

    icacls = icacls_path(os.environ)
    api = CtypesWin32(icacls)
    sid = api.appcontainer_sid("FLMCP.Kernel")
    sounds = tmp_path / "sounds"
    wav = sounds / "CC0" / "VCSL" / "Hand Percussion" / "Vibraslap.wav"
    wav.parent.mkdir(parents=True)
    wav.write_bytes(b"RIFF\x04\x00\x00\x00WAVE")
    # Grant the top sounds folder first, then break inheritance on CC0 and strip container grants
    # so only a file-level recursive check notices Vibraslap.wav is unreadable.
    api.grant(sounds, sid, "(OI)(CI)RX")
    subprocess.run([str(icacls), str(sounds / "CC0"), "/inheritance:d", "/Q"], check=True, capture_output=True)
    subprocess.run(
        [str(icacls), str(sounds / "CC0"), "/remove:g", f"*{sid}", "*S-1-15-2-1", "/T", "/C", "/Q"],
        check=True,
        capture_output=True,
    )
    assert api.readable(sounds, sid) and not api.readable(wav, sid)

    workspace = Workspace.create(tmp_path / "kernel-cc0")
    launcher = AppContainerLauncher(api, stock=(sounds,))
    kernel = started_ahead(KernelHost(None, workspace, launcher, os.environ, run_budget=120.0), seconds=300.0)
    try:
        read_res = kernel.run(f"open({str(wav)!r}, 'rb').read(4)")
        assert read_res.outcome == "ok", read_res.traceback
        assert read_res.result == repr(b"RIFF")
        write_res = kernel.run(f"open({str(wav)!r}, 'wb')")
        assert write_res.outcome == "error" and "PermissionError" in (write_res.traceback or "")
    finally:
        kernel.close()
