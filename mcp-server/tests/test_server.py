"""server.py tool tests against an injected fake session (G2 fast half).

The tools are exercised directly with a stub Context carrying the same
lifespan-context shape the real lifespan yields; no MIDI, no FL. The live
hello/tempo round trip is the manager-run half of the gate.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import pathlib
import shutil
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from mcp.client import Client
from mcp.types import CallToolResult
from session_fakes import (
    BRIDGE_EPOCH,
    FIVE_CHANNEL_PROJECT,
    HELLO,
    TEMPLATE_CHANNELS,
    FakeControl,
    live_untargeted_bridge,
    mailbox,
    make_session,
    report_song,
    rewrites,
    snapshot_answer,
)

from fl_mcp import __version__, errors, logs, server
from fl_mcp.contract import RunResult, build_version
from fl_mcp.core.carriers import spool as spool_mod
from fl_mcp.fl import paths as flpaths
from fl_mcp.kernel.host import ENV_RUN_BUDGET, RUN_BUDGET_SECONDS, KernelHost
from fl_mcp.kernel.launch import PosixLauncher, Workspace
from fl_mcp.platform import MacPlatform
from fl_mcp.schemas import ControlResponse, Target
from fl_mcp.session import state
from fl_mcp.session.editor import Editor

PROJECT_SESSION = "origamiresearch.co/project_session"
SAVED_SONG = "origamiresearch.co/saved_song"
HOLD = "origamiresearch.co/hold"
SONG_CHANGED = "origamiresearch.co/song_changed"


class _FakeSession:
    """Just the surface the lifespan and run touch."""

    def __init__(self) -> None:
        self.control = None
        self.platform = MacPlatform()
        self.audio_stream_started = False
        self.closed = False
        self.editor = Editor()
        self.sent = 0

    def song_at_request(self) -> None:
        """No FL is open."""

    def hand_back(self) -> None:
        """It was in control of none."""

    def start_audio_stream_lifecycle(self) -> None:
        self.audio_stream_started = True

    def close(self) -> None:
        self.closed = True


def _ctx(fl: Any = None, session: Any = None, kernel: Any = None) -> Any:
    """A stub Context: same lifespan-context shape the real lifespan yields."""
    session = _FakeSession() if session is None else session
    return SimpleNamespace(
        request_context=SimpleNamespace(
            params=None, session=SimpleNamespace(client_params=None),
            lifespan_context={"fl": fl, "session": session, "kernel": kernel},
        )
    )


def _desktop_session(tmp_path, monkeypatch, *, opened="song", chosen=False):
    """A session as Desktop holds one, its FL, and the key Desktop was given for the open song."""
    control = FakeControl(hello=HELLO, handlers={"state.snapshot": lambda _: snapshot_answer(TEMPLATE_CHANNELS)})
    stamp = live_untargeted_bridge(monkeypatch, tmp_path)
    report_song(opened)
    session, _ = make_session(control=control, clock=lambda: stamp)
    if chosen:
        session.host_file = control.song = Path(shutil.copyfile(FIVE_CHANNEL_PROJECT, tmp_path / "song.flp"))
        control.handlers["ctl.save"], control.changed = rewrites(control.song), True
        report_song(opened, file=control.song)  # FL opened it with its Bridge
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(state, "pid_alive", lambda pid: pid == HELLO.fl_pid)
    key = session.doctor().project_session
    assert key
    return session, control, key


def _desktop_asks(session, code, expected, mode, tmp_path, monkeypatch):
    """What Desktop gets for ``code`` with the key, from the server itself; no cell may run."""
    host = KernelHost(session, Workspace.create(tmp_path / "kernel"), PosixLauncher(), {})
    monkeypatch.setattr(host, "run", lambda _, **__: pytest.fail("it ran user code"))

    @asynccontextmanager
    async def lifespan(*args, **kwargs):
        yield {"kernel": host}

    monkeypatch.setattr(server, "lifespan", lifespan)

    async def ask():
        async with Client(server.create_server(), mode=mode) as client:
            return await client.call_tool("run", {"code": code}, meta={PROJECT_SESSION: expected, HOLD: "a message"})

    result = anyio.run(ask)
    host.close()
    return result.model_dump(mode="json", by_alias=True, exclude_none=True)


def _named_file(wire, song):
    """Desktop compares the file the reply names with the one it selected: exactly these fields and types."""
    named = wire["_meta"].pop(SAVED_SONG)
    size, modified = song.stat().st_size, song.stat().st_mtime_ns
    assert named == {"saved": True, "path": str(song), "size": size, "modified_ns": modified}
    assert [type(value) for value in named.values()] == [bool, str, int, int]
    assert Path(named["path"]).is_absolute()


def _refused(wire):
    assert wire["isError"] and not {PROJECT_SESSION, SAVED_SONG} & set(wire.get("_meta", {}))


def _other_load(control, tmp_path, case):
    """FL opens another song, or reloads the Bridge, or turns out to be the trial."""
    if case == "new-song":
        control.hello = HELLO.model_copy(update={"controller_id": "2" * 32})
    elif case == "bridge-reloaded":
        heartbeat = mailbox(tmp_path) / "bridge_heartbeat.txt"
        heartbeat.write_text(heartbeat.read_text().replace(BRIDGE_EPOCH, "b" * 32))
    elif case == "trial":
        control.hello = HELLO.model_copy(update={"fl_ver": "Trial v26.1.5 [build 5384]"})


@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("changed", [False, True, None])
def test_the_app_not_the_model_is_told_whether_the_song_changed(changed, mode, tmp_path, monkeypatch):
    """``run`` with no key, as the app sends each step of its model."""
    host = KernelHost(None, Workspace.create(tmp_path / "kernel"), PosixLauncher(), {})
    done = RunResult(outcome="ok", stdout="3", actions=[]).with_song_changed(changed)
    monkeypatch.setattr(host, "run", lambda _, **__: done)

    @asynccontextmanager
    async def lifespan(*args, **kwargs):
        yield {"kernel": host}

    monkeypatch.setattr(server, "lifespan", lifespan)

    async def ask():
        async with Client(server.create_server(), mode=mode) as client:
            return await client.call_tool("run", {"code": "1 + 2"})

    result = anyio.run(ask)
    host.close()
    wire = result.model_dump(mode="json", by_alias=True, exclude_none=True)
    told = {k: v for k, v in wire.get("_meta", {}).items() if k.startswith("origamiresearch.co/")}
    assert told == ({} if changed is None else {SONG_CHANGED: changed})
    assert "song_changed" not in json.dumps([wire["content"], wire["structuredContent"]])
    assert wire["structuredContent"]["stdout"] == "3" and not wire.get("isError")


@pytest.mark.usefixtures("known_install")
@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("case", [
    "never-saved", "stale", "new-song", "bridge-reloaded", "changed-during-save", "trial", "blank", "short",
    "missing-ack", "host-file",
    "host-file-linked",  # the host named its file through a link; FL's lists give the file itself
    "another-file",  # FL has a song open that is not the file the host opened and copied
    "same-name",  # Save As put the song in another folder: FL would write there, and names it as before
    "same-name-changed",  # and the user has changed it since
    "same-name-unseen",  # a save the Bridge saw no file of
    "open-before-fl-mcp",  # nothing shows which file it is
    "twin-opened",  # another file of the same name is open
    "file-changed",  # another program wrote the file FL has open
])
def test_desktop_checkpoint_receipt_is_trusted_and_local(mode, case, tmp_path, monkeypatch):
    """Even a cell redefining fl.save cannot forge an acknowledgement."""
    session, control, key = _desktop_session(
        tmp_path, monkeypatch, opened="other" if case == "another-file" else "song", chosen=case != "never-saved")
    if case == "host-file-linked":
        session.host_file = tmp_path / "linked.flp"
        session.host_file.symlink_to(control.song)
    _other_load(control, tmp_path, case)
    song, other = tmp_path / "song.flp", tmp_path / "elsewhere" / "song.flp"
    if case.startswith(("same-name", "twin")):
        session.live.look()
        other.parent.mkdir()
        shutil.copyfile(song, other)
        control.handlers["ctl.save"] = rewrites(other)
        control.saves = int(case.startswith("same-name"))
        report_song("song", (1, control.saves), None if case == "same-name-unseen" else other)
    if case == "open-before-fl-mcp":
        report_song("song")
    if case == "file-changed":
        rewrites(song)([])
    if case == "same-name-changed":
        seen = {**control._undo_state(), "clean": False}
        monkeypatch.setattr(control, "_undo_state", lambda: seen)
    was = [(path.read_bytes(), path.stat().st_mtime_ns) for path in (song, other) if path.exists()]
    if case == "changed-during-save":
        control.handlers["ctl.save"] = lambda _: _other_load(control, tmp_path, "new-song")
    elif case == "missing-ack":
        def lost(_):
            raise errors.control_plane_unavailable("ctl.save", 1.0)
        control.handlers["ctl.save"] = lost
    expected = {"stale": "0" * 64, "blank": "", "short": "1"}.get(case, key)
    wire = _desktop_asks(session, "fl.save()", expected, mode, tmp_path, monkeypatch)
    saved = [op for op, _ in control.calls if op == "ctl.save"]
    assert len(saved) == int(
        case in {"host-file", "host-file-linked", "changed-during-save", "missing-ack"})
    if case in {"host-file", "host-file-linked"}:
        assert wire["_meta"].pop(PROJECT_SESSION) == key
        _named_file(wire, tmp_path / "song.flp")
        assert wire["structuredContent"]["actions"] == ["Saved the song"]
    else:
        _refused(wire)
        assert was == [(path.read_bytes(), path.stat().st_mtime_ns) for path in (song, other) if path.exists()]
        assert not {op for op, _ in control.calls} & {"ctl.edit", "general.saveUndo"}
        if case.startswith("same-name") or case in {"twin-opened", "open-before-fl-mcp"}:
            assert OTHER_SONG in json.dumps(wire)
        if case == "file-changed":
            assert OTHER_FILE in json.dumps(wire)
    assert key not in json.dumps(wire)


UNSAVED = "The open song may have unsaved work: "
CHANGED = f"{UNSAVED}the song may have changes that its file does not. Nothing was changed."
OTHER_SONG = "Could not verify the open FL Studio song."
OTHER_FILE = "FL Studio does not say which folder the open song is in"
FLAGS = {"unsaved": 1, "flag-2": 2, "flag-minus": -1, "flag-unknown": None, "flag-false": False, "flag-float": 0.0,
         "flag-text": "0"}  # only the integer 0 is FL saying the file holds everything


@pytest.mark.usefixtures("known_install")
@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize(("case", "category", "message"), [
    ("saved", None, None),
    ("linked", None, None),
    *[(flag, "operation_unsafe", CHANGED) for flag in FLAGS],
    ("flag-absent", "fl_api_error", "getChangedFlag"),
    ("same-name", "operation_unsafe", OTHER_SONG),
    ("saved-twice", None, None),  # by hand, since fl last looked
    ("two-saves", "operation_unsafe", OTHER_SONG),  # the first here, the last in another folder
    ("same-name-unseen", "operation_unsafe", OTHER_SONG),  # a save the Bridge saw no file of
    ("twin-opened", "operation_unsafe", OTHER_SONG),  # another file of the same name is open
    ("file-changed", "operation_unsafe", OTHER_FILE),  # by another program, since FL opened it
    ("open-before-fl-mcp", "operation_unsafe", OTHER_SONG),
    ("file-replaced", "operation_unsafe", f"{UNSAVED}the song's file was just saved or replaced. Nothing was changed."),
    ("file-missing-during", "operation_unsafe", f"{UNSAVED}the song's file could not be found. Nothing was changed."),
    ("file-missing", "operation_unsafe", OTHER_SONG),
    ("never-saved", "operation_unsafe", OTHER_SONG),
    ("silent", "control_plane_unavailable", "did not answer in time"),
    ("stale", "operation_unsafe", OTHER_SONG),
    ("new-song", "operation_unsafe", OTHER_SONG),
    ("new-song-during", "operation_unsafe", OTHER_SONG),
    ("bridge-reloaded", "operation_unsafe", OTHER_SONG),
    ("another-file", "operation_unsafe", OTHER_SONG),
    ("trial", "operation_unsafe", OTHER_SONG),
    ("blank", "invalid_argument", "Invalid request for the open song."),
    ("short", "invalid_argument", "Invalid request for the open song."),
])
def test_desktop_restores_only_over_a_song_with_nothing_unsaved(mode, case, category, message, tmp_path, monkeypatch):
    """Desktop puts back an older copy only once FL says, in one turn, that the file it copied holds everything."""
    from fl_mcp.fl_scripts import device_FLMCP as flmcp

    session, control, key = _desktop_session(
        tmp_path, monkeypatch, opened="other" if case == "another-file" else "song", chosen=case != "never-saved")
    song, twin = tmp_path / "song.flp", tmp_path / "elsewhere" / "song.flp"
    if case == "linked":
        session.host_file = tmp_path / "linked.flp"
        session.host_file.symlink_to(song)
    general = {f"getUndoHistory{end}": lambda: 0 for end in ("Pos", "Count", "Last")} | {
        "getUndoLevelHint": lambda: "", "getChangedFlag": lambda: FLAGS.get(case, 0)}
    if case == "flag-absent":
        del general["getChangedFlag"]
    monkeypatch.setattr(flmcp, "general", SimpleNamespace(**general), raising=False)
    heard = []  # the saves the Bridge has seen
    counts = {"_edits": 0, "_outside": 0, "_seen": None, "_clean": False,
              "_ask_saves": lambda: [1, len(heard)], "_steps": None, "_read_steps": lambda: (1, [])}
    for name, value in counts.items():
        monkeypatch.setattr(flmcp, name, value)

    def script(op, args):
        said = flmcp._dispatch({"id": 1, "op": op, "args": args})
        return ControlResponse(id=1, ok=said["ok"], ret=said.get("ret"), err=said.get("err"))

    def answer(args):
        if case == "silent":
            raise errors.control_plane_unavailable("state.saved", 1.0)
        if case == "file-replaced":  # by a save, between the engine's look at the file and FL's turn
            os.utime(song, ns=(1, 1))
        if case == "file-missing-during":
            song.unlink()
        if case == "new-song-during":
            _other_load(control, tmp_path, "new-song")
        return script("state.saved", args)

    control.handlers["state.saved"] = answer
    monkeypatch.setattr(control, "_undo_state", lambda: script("state.undo_probe", []))
    if case.startswith(("twin", "same-name")) or case == "two-saves":
        twin.parent.mkdir()
        shutil.copyfile(song, twin)
    if case.startswith("twin"):
        report_song("song", file=twin)
    if case == "open-before-fl-mcp":
        report_song("song")
    if case == "file-changed":
        rewrites(song)([])
    if case.startswith("same-name") or case in {"two-saves", "saved-twice"}:
        session.live.look()
        for _ in range(1 if case.startswith("same-name") else 2):
            heard.append(1)
        if not case.startswith("same-name"):
            rewrites(song)([])
        last = {"saved-twice": song, "same-name-unseen": None}.get(case, twin)
        report_song("song", (1, len(heard)), last)
    _other_load(control, tmp_path, case)
    if case == "file-missing":
        song.unlink()
    before = song.read_bytes() if song.exists() else None
    control.calls.clear()

    expected = {"stale": "0" * 64, "blank": "", "short": "1"}.get(case, key)
    wire = _desktop_asks(session, "fl.require_saved()", expected, mode, tmp_path, monkeypatch)

    asked = {op for op, _ in control.calls}
    assert not asked & {"ctl.save", "ctl.edit", "general.saveUndo", "general.setChangedFlag"}, asked
    assert case == "file-missing-during" or (song.read_bytes() if song.exists() else None) == before
    if category is None:
        assert not wire.get("isError") and wire["_meta"].pop(PROJECT_SESSION) == key
        _named_file(wire, song)
        assert wire["structuredContent"]["outcome"] == "ok" and wire["structuredContent"]["actions"] == []
    else:
        _refused(wire)
        assert message in json.dumps(wire) and category in json.dumps(wire)


def test_explicit_null_checkpoint_cannot_run_as_a_cell():
    ctx = _ctx(kernel=SimpleNamespace(serve=lambda _: None, run=lambda _, **__: pytest.fail("checkpoint ran user code")))
    ctx.request_context.params = {"_meta": {PROJECT_SESSION: None}}
    assert server.run("fl.save()", ctx).is_error


@pytest.fixture
def kernel(fake_session, tmp_path):
    """A real kernel process over the sdk_fakes session: run is exercised end to end."""
    host = KernelHost(fake_session, Workspace.create(tmp_path / "kernel"), PosixLauncher(), os.environ)
    yield host
    host.close()


@pytest.fixture(scope="session")
def matplotlib_cache(tmp_path_factory):
    """This machine's matplotlib font cache, and where a kernel finds its own relative to
    its home: every kernel's home is a fresh directory, and building the cache there
    takes about 10 s."""
    pytest.importorskip("matplotlib.font_manager")  # builds this machine's cache on a first run
    import matplotlib

    home = tmp_path_factory.mktemp("empty-home")  # only the cache's place under it is used
    probe = "import matplotlib; print(matplotlib.get_cachedir())"
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    for name in ("MPLCONFIGDIR", "XDG_CACHE_HOME"):
        env.pop(name, None)
    out = subprocess.run([sys.executable, "-c", probe], env=env, capture_output=True, text=True, check=True)
    return pathlib.Path(matplotlib.get_cachedir()), os.path.relpath(out.stdout.strip().splitlines()[-1], home)


@pytest.fixture
def kernel_with_font_cache(fake_session, tmp_path, matplotlib_cache):
    cache, relative = matplotlib_cache
    workspace = Workspace.create(tmp_path / "kernel")
    shutil.copytree(cache, workspace.work / relative)
    host = KernelHost(fake_session, workspace, PosixLauncher(), os.environ)
    yield host
    host.close()


# -- run ----------------------------------------------------------------------


def test_run_shows_the_images_a_cell_draws_as_image_content(kernel):
    """The model sees what its code drew, like a notebook: the image crosses from the
    kernel process and follows the result as MCP image content, never base64 text."""
    result = server.run("from PIL import Image\nImage.new('RGB', (320, 200), 'navy')", _ctx(kernel=kernel))

    assert isinstance(result, CallToolResult)
    text, image = result.content
    assert (image.type, image.mime_type) == ("image", "image/png")
    assert json.loads(text.text)["images"] == ["image 1: 320x200 PNG, about 86 tokens"]
    assert image.data not in text.text
    assert json.loads(text.text) == result.structured_content


def test_listen_sends_matched_wavs_as_native_audio_only_by_request(kernel):
    import numpy as np
    import soundfile

    ctx = _ctx(kernel=kernel)
    result = server.run(
        "import soundfile as sf, numpy as np\n"
        "x = np.sin(2 * np.pi * 440 * np.arange(24000) / 24000)\n"
        "for name, volume in [('v1', .1), ('v2', .4), ('ref', .2)]:\n"
        "    sf.write(name+'.wav', np.column_stack([x, x]) * volume, 24000)\n"
        "fl.listen('v2.wav', before='v1.wav')", ctx,
    )
    assert result.outcome == "ok" and not result.audio and "+12.04 LU" in result.result
    result = server.run("fl.listen('v2.wav', before='v1.wav', reference='ref.wav', attach=True)", ctx)
    text, *clips = result.content
    assert json.loads(text.text) == result.structured_content
    assert result.structured_content["audio"] == ["before", "take", "reference"]
    assert len(clips) == 3 and "WAV -12.04 dB" in text.text
    # Desktop pairs the labels with the native audio blocks in MCP wire order.
    reply = result.model_dump(mode="json", by_alias=True)
    assert reply["structuredContent"]["audio"] == ["before", "take", "reference"]
    assert [c["data"] for c in reply["content"] if c["type"] == "audio" and c["mimeType"] == "audio/wav"] == [
        clip.data for clip in clips
    ]
    for clip in clips:
        assert (clip.type, clip.mime_type) == ("audio", "audio/wav")
        assert clip.data not in text.text
        samples, rate = soundfile.read(io.BytesIO(base64.b64decode(clip.data)))
        assert rate == 24000 and samples.shape == (24000, 2)
        assert np.max(samples) == pytest.approx(0.1, abs=0.0001)


def test_run_draws_matplotlib_into_the_result_never_a_window(kernel_with_font_cache):
    """A plt.show() in a cell must not open a window on the machine running FL: the kernel
    draws it into the result."""
    result = server.run(
        "import matplotlib.pyplot as plt\nplt.plot([1, 2])\nplt.show()", _ctx(kernel=kernel_with_font_cache)
    )

    assert isinstance(result, CallToolResult), result
    assert result.structured_content["images"] == ["image 1: 640x480 PNG, about 410 tokens"]


def test_run_returns_repr_of_last_expression(kernel):
    result = server.run("x = 2\nx * 3", _ctx(kernel=kernel))
    assert result.outcome == "ok"
    assert result.stdout == ""
    assert result.result == "6"


def test_run_captures_stdout_without_leaking_to_the_wire(kernel, capsys):
    result = server.run("print('hi')", _ctx(kernel=kernel))
    assert result.stdout == "hi\n"
    assert result.result is None
    assert capsys.readouterr().out == ""  # nothing reached the server's stdout, the JSON-RPC wire


def test_run_namespace_holds_fl_and_theory(kernel):
    assert server.run("fl.tempo", _ctx(kernel=kernel)).result == "120.0"
    assert server.run("theory.chord('C4')", _ctx(kernel=kernel)).result == "[60, 64, 67]"


def test_run_error_reads_like_python_with_no_engine_frames(kernel):
    result = server.run("print('before')\n1 / 0", _ctx(kernel=kernel))
    assert result.outcome == "error"
    assert result.stdout == "before\n"  # output up to the failure is kept
    tb = result.traceback
    assert "ZeroDivisionError" in tb
    assert '"<fl>", line 2' in tb
    assert "cell.py" not in tb  # the exec plumbing is not the user's problem
    assert result.result is None


def test_run_syntax_error_is_a_traceback_not_a_crash(kernel):
    result = server.run("def broken(:", _ctx(kernel=kernel))
    assert result.outcome == "error"
    assert "SyntaxError" in result.traceback


def test_run_is_full_python(kernel):
    """The owner's call (2026-10-18): every import, introspection, and builtin.

    The OS, not a Python allowlist, is the boundary (docs/38).
    """
    code = "import inspect, os, socket\ntype(fl).__name__, callable(getattr(fl, 'channel')), 'channel' in dir(fl)"
    result = server.run(code, _ctx(kernel=kernel))
    assert result.result == "('FL', True, True)", result


def test_the_run_description_states_this_hosts_run_budget(monkeypatch):
    """The budget is a host setting (FLMCP_RUN_BUDGET), so the description is filled from it:
    a hand-written "600 s" was false on a host that set another budget."""
    assert f"its {RUN_BUDGET_SECONDS:g} s limit" in server.run.__doc__
    monkeypatch.setenv(ENV_RUN_BUDGET, "240")
    (listed,) = anyio.run(server.create_server().list_tools)
    assert "its 240 s limit" in listed.description and "600 s" not in listed.description


def test_run_without_a_kernel_is_a_structured_error(tmp_path):
    """A kernel that cannot start reaches the model as kernel_unavailable, not a crash."""

    class _NoLaunch:
        confined = False

        def __call__(self, argv, *, workspace, env):
            raise OSError("no interpreter")

    host = KernelHost(_FakeSession(), Workspace.create(tmp_path), _NoLaunch(), {})
    response = server.run("1", _ctx(kernel=host))

    assert isinstance(response, CallToolResult)
    payload = json.loads(response.content[0].text)
    assert payload["error"] == "kernel_unavailable"
    assert "no interpreter" in payload["message"]


# -- the tool surface -----------------------------------------------------------


def test_the_model_sees_one_tool():
    """Owner, 2026-11-03: one tool, run. Reading the song, the meters, renders,
    listening, files and shell are all Python on fl inside it; setup diagnostics
    stay the operator's fl-mcp-doctor."""
    assert [fn.__name__ for fn in server.tool_definitions()] == ["run"]
    for word in ("fl.scene()", "meters(", "render(", "read_wav(", "help(fl.", "fl.guide(", "librosa"):
        assert word in server.run.__doc__, word


def test_lifespan_builds_the_kernel_workspace_under_the_box_root(monkeypatch, tmp_path):
    session = _FakeSession()
    monkeypatch.setattr(server, "create_session", lambda: session)
    monkeypatch.setenv(server.ENV_KERNEL_ROOT, str(tmp_path))
    seen = {}

    async def start_and_stop() -> None:
        async with server.lifespan(None) as context:
            seen["workspace"] = context["kernel"].workspace

    anyio.run(start_and_stop)

    assert seen["workspace"].root == tmp_path.resolve()
    assert seen["workspace"].work.is_dir() and seen["workspace"].renders.is_dir()
    assert session.audio_stream_started
    assert session.closed


def test_workspace_only_starts_no_fl_session_and_its_kernel_refuses_fl(monkeypatch, tmp_path):
    """--workspace-only (computer-use runs): run is plain Python; no FL session is
    made, so fl calls are refused instead of reaching for FL."""
    monkeypatch.setattr(server, "create_session", lambda: pytest.fail("an FL session was started"))
    monkeypatch.setattr(server, "platform_for", lambda _platform: MacPlatform())  # CI runs on Linux
    monkeypatch.setenv(server.ENV_KERNEL_ROOT, str(tmp_path))
    seen = {}

    async def start_and_stop() -> None:
        async with server.lifespan(None, with_fl=False) as context:
            seen["kernel"] = context["kernel"]
            seen["session"] = context["kernel"]._session

    anyio.run(start_and_stop)
    assert seen["session"] is None


def test_lifespan_without_a_box_root_removes_its_temp_workspace(monkeypatch):
    session = _FakeSession()
    monkeypatch.setattr(server, "create_session", lambda: session)
    monkeypatch.delenv(server.ENV_KERNEL_ROOT, raising=False)
    seen = {}

    async def start_and_stop() -> None:
        async with server.lifespan(None) as context:
            seen["root"] = context["kernel"].workspace.root
            assert seen["root"].is_dir()

    anyio.run(start_and_stop)
    assert not seen["root"].exists()


# -- main / logging -----------------------------------------------------------


def test_main_logs_to_stderr_at_the_env_level(monkeypatch):
    """stdout is the JSON-RPC wire: main() must bind logging to stderr and
    honor $FL_MCP_LOG before serving."""
    ran = {}
    monkeypatch.setattr(server.MCPServer, "run", lambda self: ran.setdefault("ok", True))
    monkeypatch.setenv(logs.LEVEL_ENV, "debug")

    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    try:
        server.main([])
        assert ran == {"ok": True}
        assert root.level == logging.DEBUG
        streams = [h.stream for h in root.handlers if not isinstance(h, logging.FileHandler)]
        assert streams == [sys.stderr]
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def test_main_caches_numba_in_the_users_app_data(monkeypatch, tmp_path):
    """librosa's numba caches beside its source unless told otherwise; the install may be
    read-only to the user, and on Windows tempfile then retries without end."""
    monkeypatch.setattr(server.MCPServer, "run", lambda self: None)
    monkeypatch.setattr(flpaths, "app_data_root", lambda: tmp_path)
    monkeypatch.delenv("NUMBA_CACHE_DIR", raising=False)
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    try:
        server.main([])
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
    assert os.environ["NUMBA_CACHE_DIR"] == str(tmp_path / "numba")


def test_version_flag_answers_without_starting_the_server(monkeypatch, capsys):
    """A person checking an install runs `fl-studio-agent --version`; it must print and
    exit, not start a stdio server that waits on the terminal forever."""
    monkeypatch.setattr(server.MCPServer, "run", lambda self: pytest.fail("the server started"))
    with pytest.raises(SystemExit) as exited:
        server.main(["--version"])
    assert exited.value.code == 0
    assert capsys.readouterr().out.strip() == f"fl-studio-agent {server.__version__}"


def test_server_info_uses_the_installed_package_version_and_build_description():
    mcp = server.create_server()

    assert mcp.name == server.SERVER_NAME
    assert mcp.version == __version__
    assert build_version() in mcp.description


# --- run() namespace (addendum A12) -------------------------------------------


def test_run_namespace_can_actually_write_notes(kernel, fake_session):
    """The regression this guards: ``Note`` was missing from run()'s namespace,
    which made the product's PRIMARY operation inexpressible. The write now
    crosses the kernel wire and lands in the server's session store.
    """
    out = server.run(
        "notes = [Note(key='C4', start=0.0, length=1.0)]\nfl.pattern().track('Bass').write(notes, mode='replace').total",
        _ctx(kernel=kernel),
    )

    assert out.traceback is None, out.traceback
    assert out.result == "1"
    assert [n.key for n in fake_session.read_notes(Target(pattern=1, channel=1))] == [60]


# --- MCP registration round trip (addendum A15) --------------------------------


def test_tools_register_with_ctx_injected_and_absent_from_the_schema():
    """The regression this guards: Context injection is ANNOTATION-based
    (`find_context_parameter` matches the Context class). With the skeleton's
    `ctx: Any`, ctx is not recognised, so it is NOT skipped from the input
    schema - it becomes a required tool argument no caller can supply, and the
    lifespan value never arrives. Verified against the installed mcp package.
    """
    from mcp.server.mcpserver import MCPServer

    srv = MCPServer(name="fl-mcp-test")
    for fn in server.tool_definitions():
        srv.add_tool(fn)

    tools = {t.name: t for t in srv._tool_manager.list_tools()}
    assert set(tools) == {"run"}
    for name, tool in tools.items():
        assert tool.context_kwarg == "ctx", f"{name}: ctx not detected for injection"
        assert "ctx" not in tool.parameters.get("properties", {}), (
            f"{name}: ctx leaked into the input schema as a caller-supplied argument"
        )
    assert "code" in tools["run"].parameters["properties"]


def test_notes_take_positional_arguments_in_the_documented_order(kernel):
    """Every model in the 2026-10-19 live run first wrote Note(60, 0, 1, 0.8) and lost a step to
    a TypeError; position or name now both work, in the cheatsheet's order."""
    same = server.run(
        "Note(60, 0, 1, 0.8) == Note(key='C4', start=0, length=1, velocity=0.8)"
        " == Note('C4', 0, 1, velocity=0.8) == Note(60, 0, 1, 0.8, 0.5, 0)",
        _ctx(kernel=kernel),
    )
    assert same.result == "True"
    too_many = server.run("Note(60, 0, 1, 0.8, 0.5, 0, 1)", _ctx(kernel=kernel))
    assert "Note takes at most 6 positional arguments (key, start, length, velocity, pan, color)" in too_many.traceback
    twice = server.run("Note(60, 0, 1, key=61)", _ctx(kernel=kernel))
    assert "Note got key both by position and by name" in twice.traceback
    invalid = server.run("Note(200, 0, 1)", _ctx(kernel=kernel))
    assert invalid.outcome == "error" and "key" in invalid.traceback
