from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import pytest

from fl_mcp import dev_session, flp
from fl_mcp.core.carriers.udp import BridgeEndpoint
from fl_mcp.template import template_path


def test_default_project_is_a_disposable_bridge_template():
    project, copied = dev_session._project(None)
    assert copied == project
    assert project.name == "session-template.flp"
    template = template_path()
    assert project.read_bytes() == template.read_bytes()
    assert flp.read(project).playlist == (
        flp.FlpPlaylistItem(
            position=0, length=16 * 48, track=1, pattern=1, channel=None, arrangement=0
        ),
    )
    shutil.rmtree(project.parent)


@pytest.mark.parametrize(
    ("platform", "bridge_calls", "teardown_pid"),
    [("win32", [], 1234), ("darwin", ["bridge"], 4242)],
)
def test_no_repl_launches_waits_and_tears_down_owned_fl(
    monkeypatch, tmp_path, platform, bridge_calls, teardown_pid
):
    spool = tmp_path / "spool"
    project = tmp_path / "song.flp"
    calls: list[object] = []
    endpoint = BridgeEndpoint(proto=2, port=9000, token="a" * 32, pid=4242)

    def launch(path, *, spool_root):
        calls.append((path, spool_root))
        return 1234

    def wait_for_bridge(root):
        calls.append("bridge")
        return endpoint

    monkeypatch.setattr(dev_session, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(dev_session, "launch_fl", launch)
    monkeypatch.setattr(dev_session, "_wait_for_bridge", wait_for_bridge)
    monkeypatch.setattr(dev_session, "_wait_for_hello", lambda root: calls.append("hello"))
    monkeypatch.setattr(dev_session.sdk, "connect", lambda: calls.append("connect"))
    monkeypatch.setattr(dev_session, "fl_kill_pid", lambda pid: calls.append(("kill", pid)))

    assert dev_session.main(["--project", str(project), "--spool", str(spool), "--no-repl"]) == 0
    assert calls == [(project.resolve(), spool.resolve()), *bridge_calls, "hello", "connect", ("kill", teardown_pid)]
    assert not (spool / dev_session.MARKER_FILE).exists()


def test_exec_prints_trailing_result_and_restores_environment(monkeypatch, tmp_path, capsys):
    spool = tmp_path / "spool"
    project = tmp_path / "song.flp"
    endpoint = BridgeEndpoint(proto=2, port=9000, token="a" * 32, pid=7)
    monkeypatch.delenv(dev_session.ENV_PROJECT, raising=False)
    monkeypatch.delenv(dev_session.ENV_SPOOL, raising=False)
    monkeypatch.setattr(dev_session, "launch_fl", lambda *args, **kwargs: None)
    monkeypatch.setattr(dev_session, "_wait_for_bridge", lambda root: endpoint)
    monkeypatch.setattr(dev_session, "_wait_for_hello", lambda root: None)
    monkeypatch.setattr(dev_session.sdk, "connect", lambda: object())
    monkeypatch.setattr(dev_session, "fl_kill_pid", lambda pid: None)

    assert dev_session.main(["--project", str(project), "--spool", str(spool), "--exec", "1 + 2"]) == 0
    assert capsys.readouterr().out == "3\n"
    assert dev_session.ENV_PROJECT not in dev_session.os.environ
    assert dev_session.ENV_SPOOL not in dev_session.os.environ


def test_teardown_requires_its_own_marker(monkeypatch, tmp_path):
    marker = tmp_path / dev_session.MARKER_FILE
    marker.write_text(json.dumps({"token": "other"}))
    killed: list[int] = []
    monkeypatch.setattr(dev_session, "fl_kill_pid", killed.append)

    dev_session._teardown(marker, "ours", 99)

    assert killed == []
    assert marker.exists()
