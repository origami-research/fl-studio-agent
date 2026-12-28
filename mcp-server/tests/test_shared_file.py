"""The shared mailbox files: "nothing there" and "could not tell" are never the same answer."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from session_fakes import only_waits_pass_time

from fl_mcp.core import shared_file
from fl_mcp.errors import ToolError


def refuse(monkeypatch, name: str, times: int) -> None:
    """What Windows answers while another process has the file open."""
    real, left = getattr(Path, name), [times]

    def call(self, *args, **kwargs):
        if left[0]:
            left[0] -= 1
            raise PermissionError(13, "Permission denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, name, call)


@pytest.mark.parametrize("content", [b"{", b"[]", b"\xff"])
def test_only_a_missing_file_reads_as_nothing(tmp_path, content):
    path = tmp_path / "queue.json"
    assert shared_file.read_object(path) is None
    path.write_bytes(content)
    with pytest.raises(ToolError, match=r"queue\.json"):
        shared_file.read_object(path)


@pytest.mark.parametrize("name", ["read_text", "replace"])
def test_a_brief_refusal_is_retried_and_a_lasting_one_raises(tmp_path, monkeypatch, name):
    path = tmp_path / "queue.json"
    shared_file.write_object(path, {"ids": [1]})
    only_waits_pass_time(monkeypatch)

    def use():
        if name == "replace":
            shared_file.write_object(path, {"ids": [2]})
        return shared_file.read_object(path)

    refuse(monkeypatch, name, 3)
    assert use() is not None
    refuse(monkeypatch, name, 10**9)
    with pytest.raises(ToolError, match=r"queue\.json"):
        use()
    assert [p.name for p in tmp_path.iterdir()] == ["queue.json"], "no temporary file is left behind"


def test_the_lock_holds_across_processes(tmp_path):
    path = tmp_path / "count.json"
    add = (
        "import sys; from pathlib import Path; from fl_mcp.core import shared_file\n"
        "path = Path(sys.argv[1])\n"
        "for _ in range(50):\n"
        "    with shared_file.locked(path):\n"
        "        n = (shared_file.read_object(path) or {'n': 0})['n']\n"
        "        shared_file.write_object(path, {'n': n + 1})\n"
    )
    workers = [subprocess.Popen([sys.executable, "-c", add, str(path)]) for _ in range(4)]
    assert [w.wait(timeout=60) for w in workers] == [0] * 4
    assert shared_file.read_object(path) == {"n": 200}
