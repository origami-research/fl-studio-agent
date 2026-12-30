"""The release publishes only the Bridge files that were tested. Offline: publishes nothing."""
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.oss import check_release  # noqa: E402

COMMIT = "1" * 40
MAC, WINDOWS = "fl-mcp-bridge-macos-universal.dylib", "fl-mcp-bridge-windows-x64.dll"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def released(monkeypatch, **replaced):
    """Public downloads whose SHA256SUMS agrees with whatever they hold."""
    assets = {name: name.encode() for name in check_release.ASSETS} | {"SOURCE_COMMIT": f"{COMMIT}\n".encode()}
    assets |= replaced
    assets["SHA256SUMS"] = "".join(f"{digest(assets[n])}  {n}\n" for n in check_release.ASSETS).encode()
    monkeypatch.setattr(subprocess, "check_output", lambda args: assets[args[-1].rsplit("/", 1)[1]])


def check():
    check_release.check_release("v1.2.3", COMMIT, digest(WINDOWS.encode()), digest(MAC.encode()))


def test_the_tested_downloads_pass(monkeypatch):
    released(monkeypatch)
    check()


@pytest.mark.parametrize(("name", "system"), [(MAC, "Mac"), (WINDOWS, "Windows")])
def test_another_bridge_is_refused_though_sha256sums_agrees(monkeypatch, name, system):
    released(monkeypatch, **{name: b"untested"})
    with pytest.raises(SystemExit, match=f"another {system} Bridge than the one tested"):
        check()


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("shasum") is None, reason="the publisher runs on macOS")
def test_the_publisher_takes_only_the_tested_mac_bridge():
    """The offline rehearsal runs the real publisher; its cases live there."""
    result = subprocess.run(["bash", str(ROOT / "scripts/oss/test-publish.sh")], capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    passed = {line.removeprefix("passed ") for line in result.stdout.splitlines()}
    assert {"fresh", "no-mac-bridge", "no-mac-file", "swapped-mac", "other-build", "check-fails", "check-cannot-run",
            "check-other-file", "resume-swapped-mac", "resume-check-fails", "released-other-mac",
            "released-other-bridge", "complete", "signed-unpinned", "signed-other-build", "signed-mutated",
            "signed-swapped", "signed-resume"} <= passed
