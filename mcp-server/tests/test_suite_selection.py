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
