"""The gates split the whole suite with --shard, so a shard refuses to run part of it."""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


def collect(*args):
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--collect-only", "--shard", "1/9", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "selection",
    [
        ("-m", "not e2e"),
        ("-k", "transport"),
        ("--ignore=tests/e2e",),
        ("--deselect=tests/e2e",),
        ("tests/test_transport.py",),
        ("--ignore-glob=tests/e2e/*",),
    ],
)
def test_a_shard_refuses_a_test_selection(selection):
    result = collect(*selection)
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "--shard runs the whole suite" in result.stderr


def test_a_shard_collects_the_e2e_folder():
    result = collect()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "tests/e2e/" in result.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="The local gate runs in Bash on POSIX")
@pytest.mark.parametrize("fault", ["none", "missing", "empty", "pytest", "ruff", "zero"])
def test_local_check_requires_every_shard_and_ruff(tmp_path, monkeypatch, fault):
    # Exercise the gate without starting another suite inside it.
    for name, body in {
        "uv": """
        case "$*" in
            *"--shard 1/2 "*) echo "3 passed, 1 skipped, 4 deselected in 0.2s" ;;
            *"--shard 2/2 "*) [ "$FAULT" != missing ] || exit 0
                if [ "$FAULT" = empty ]; then echo "0 passed, 4 deselected in 0.1s"; exit 0; fi
                echo "4 passed, 4 deselected in 0.1s"
                [ "$FAULT" != pytest ] ;;
            *) exit 10 ;;
        esac""",
        "uvx": 'test "$*" = "ruff check .." && test "$FAULT" != ruff',
    }.items():
        tool = tmp_path / name
        tool.write_text("#!/bin/sh\n" + body + "\n")
        tool.chmod(0o755)
    monkeypatch.setenv("FAULT", fault)
    monkeypatch.setenv("SHARDS", "0" if fault == "zero" else "2")
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    result = subprocess.run(
        ["bash", "../scripts/check.sh"], cwd=ROOT, capture_output=True, text=True, timeout=10
    )
    assert (result.returncode == 0) == (fault == "none"), result
    if fault == "none":
        assert "pytest: 7 passed, 1 skipped" in result.stdout
    if fault == "missing":
        assert "Shard 2/2 did not finish" in result.stderr
