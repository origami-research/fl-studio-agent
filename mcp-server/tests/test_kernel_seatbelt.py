"""The macOS boundary: the run kernel and the workspace tools under Seatbelt (docs/38).

The profile tests run everywhere and pin what the generated profile allows.
The sandbox tests run real cells and shell commands through ``sandbox-exec``
on macOS (CI's macos-sandbox job) and prove the contract the Windows
AppContainer keeps: the workspace and the public internet are reachable; the user's home, other workspaces, this
machine's own services, other processes and everything outside the
workspace are not; the fl calls still reach the server over the kernel's
pipes; and a stopped call takes its whole process tree with it.
"""

from __future__ import annotations

import contextlib
import os
import socket
import time
import venv
from collections.abc import Iterator
from pathlib import Path

import pytest
from sdk_fakes import DEFAULT_CHANNELS, FakeSession, started_ahead
from test_kernel import _wheel

from fl_mcp.kernel import seatbelt
from fl_mcp.kernel.host import KernelHost
from fl_mcp.kernel.launch import Workspace
from fl_mcp.kernel.seatbelt import SANDBOX_EXEC, Profile, SeatbeltLauncher, _Reach, build_profile
from fl_mcp.schemas import Target
from fl_mcp.store import Store

# The real-sandbox tests start sandbox-exec, kernels and network calls, so they
# run where asked: CI's macos-sandbox job sets FLMCP_SANDBOX_TESTS=1.
_on_a_mac = pytest.mark.platform("darwin")
_asked = pytest.mark.skipif(
    os.environ.get("FLMCP_SANDBOX_TESTS") != "1", reason="real Seatbelt runs; set FLMCP_SANDBOX_TESTS=1"
)


def sandbox(test):
    return _asked(_on_a_mac(test))


network = pytest.mark.skipif(os.environ.get("FLMCP_NETWORK_TESTS") != "1", reason="set FLMCP_NETWORK_TESTS=1")


@pytest.fixture
def workspace(tmp_path) -> Workspace:
    return Workspace.create(tmp_path / "kernel")


def test_runtime_discovery_never_writes_into_the_interpreter(tmp_path):
    # The path query runs outside Seatbelt. -I ignores PYTHONDONTWRITEBYTECODE.
    venv.create(tmp_path, symlinks=os.name != "nt")
    (packages,) = tmp_path.glob("Lib/site-packages" if os.name == "nt" else "lib/python*/site-packages")
    python = tmp_path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    # A .pth line imports it at startup. Ubuntu's own sitecustomize would shadow one written here.
    (packages / "flmcp_probe.py").write_text('import sys; sys.path.append("probe-visible")')
    (packages / "flmcp_probe.pth").write_text("import flmcp_probe")
    assert Path("probe-visible") in seatbelt.runtime_paths(python)
    assert not (packages / "__pycache__").exists()


# -- the generated profile ------------------------------------------------------------------


def _profile(workspace: Workspace, runtime: tuple[Path, ...] = ()) -> Profile:
    return build_profile(workspace, runtime)


def _param(profile: Profile, path: Path) -> str:
    return next(name for name, value in profile.params if value == str(path))


def test_the_profile_denies_by_default_and_lets_only_the_workspace_be_written(workspace):
    profile = _profile(workspace)
    lines = [line for line in profile.text.splitlines() if line and not line.startswith(";")]
    assert lines[:2] == ["(version 1)", "(deny default)"]
    writes = [line for line in lines if "file-write*" in line and "/dev/" not in line]
    assert writes == [f'(allow file-write* (subpath (param "{_param(profile, workspace.work)}")))']
    renders = f'(subpath (param "{_param(profile, workspace.renders)}"))'
    assert renders in next(line for line in lines if line.startswith('(allow file-read* (literal "/")'))
    assert all(value != str(workspace.canary) for _, value in profile.params)
    # The root itself is passed through (metadata), never readable as a tree.
    assert f'(subpath (param "{_param(profile, workspace.root)}"))' not in profile.text


def test_paths_reach_the_profile_only_as_parameters(tmp_path):
    """A workspace path with SBPL syntax in it must not change the profile."""
    hostile = Workspace.create(tmp_path / 'a") (allow default) ("')
    profile = _profile(hostile)
    assert "allow default" not in profile.text
    assert (str(hostile.work)) in dict(profile.params).values()
    command = profile.command(["python", "-I"])
    assert command[0] == str(SANDBOX_EXEC) and command[-3:] == ["--", "python", "-I"]
    assert f"P0={hostile.work}" in command


def test_later_rules_carve_the_exceptions_out_of_the_allows(workspace):
    """Seatbelt applies the last matching rule, so each deny must follow the allow it narrows."""
    lines = _profile(workspace).text.splitlines()
    assert lines.index('(deny network-outbound (remote ip "localhost:*"))') > lines.index(
        '(allow network-outbound (remote ip "*:*"))'
    )
    assert lines.index("(allow process-info* (target same-sandbox))") > lines.index("(deny process-info*)")
    assert lines.index('(deny process-exec (literal "/usr/sbin/system_profiler"))') > next(
        i for i, line in enumerate(lines) if line.startswith("(allow process-exec ")
    )
    data = next(i for i, line in enumerate(lines) if line.startswith("(deny file-read* process-exec"))
    assert data > next(i for i, line in enumerate(lines) if line.startswith("(allow file-read*"))
    # The only Unix socket the kernel may reach is the system DNS resolver.
    assert [line for line in lines if "unix-socket" in line] == [
        '(allow network-outbound (remote unix-socket (path-literal "/private/var/run/mDNSResponder")))'
    ]


def test_a_runtime_behind_symlinks_is_readable_through_every_link(tmp_path):
    """A uv venv's python links into a version folder that is itself a link; each hop must resolve."""
    real = tmp_path / "python-3.12.9"
    (real / "bin").mkdir(parents=True)
    (real / "bin" / "python3.12").write_text("")
    (tmp_path / "python-3.12").symlink_to(real)
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(tmp_path / "python-3.12" / "bin" / "python3.12")
    reach = _Reach()
    reach.add(venv / "python")
    resolved = real.resolve()
    assert reach.trees == {resolved / "bin" / "python3.12"}
    assert {venv / "python", tmp_path / "python-3.12"} <= reach.links
    assert resolved.parent in reach.dirs and Path("/") in reach.dirs


def test_nested_readable_trees_collapse_into_their_parent(tmp_path):
    reach = _Reach()
    reach.add(tmp_path)
    reach.add(tmp_path)  # the same tree twice
    (tmp_path / "inner").mkdir()
    reach.add(tmp_path / "inner")
    assert reach.roots() == {tmp_path.resolve()}


def _fake_fl(root: Path) -> Path:
    """An FL bundle laid out like FL's: its stock folder, and a program beside it."""
    patches = root / "FL Studio 2026.app" / "Contents" / "Resources" / "FL" / "Data" / "Patches"
    (patches / "Packs" / "Drums").mkdir(parents=True)
    (patches / "Packs" / "Drums" / "Kick.wav").write_bytes(b"RIFF....WAVE")
    (patches / "run.sh").write_text("#!/bin/sh\necho ran\n")
    (patches / "run.sh").chmod(0o755)
    program = root / "FL Studio 2026.app" / "Contents" / "MacOS" / "FL Studio"
    program.parent.mkdir(parents=True)
    program.write_text("the rest of FL")
    return patches


def test_user_registered_sample_roots_are_read_only_data_never_writable_or_runnable(workspace, tmp_path, monkeypatch):
    """Registered user sample folders join stock_dirs() as read-only data subpaths in Seatbelt,
    while user-sounds/ metadata and the user's home remain excluded."""
    from fl_mcp import user_sounds
    from fl_mcp.kernel import launch as launch_mod

    store = tmp_path / "app-data" / "user-sounds"
    samples = tmp_path / "external-samples"
    (samples / "Drums").mkdir(parents=True)
    (samples / "Drums" / "Snare.wav").write_bytes(b"RIFF....WAVE")

    monkeypatch.setattr(user_sounds, "user_sounds_dir", lambda: store)
    monkeypatch.setattr(launch_mod, "fl_patches_dir", lambda: tmp_path / "no-patches")
    monkeypatch.setattr(launch_mod, "sound_library_dir", lambda: tmp_path / "no-cc0")

    user_sounds.add_root(samples, name="ExtDrums", index=False, store_dir=store)
    dirs = launch_mod.stock_dirs()
    assert dirs == (samples.resolve(),)

    profile = build_profile(workspace, (), dirs)
    lines = profile.text.splitlines()
    user_param = f'(subpath (param "{_param(profile, samples.resolve())}"))'
    assert user_param in next(line for line in lines if line.startswith('(allow file-read* (literal "/")'))
    assert user_param not in next(line for line in lines if line.startswith("(allow file-write*"))
    assert user_param not in next(line for line in lines if line.startswith("(allow process-exec"))
    assert all(value != str(store) for _, value in profile.params)


def test_fls_stock_folder_is_read_only_data_never_the_whole_bundle(workspace, tmp_path):
    """The kernel reads stock samples to choose one (docs/38); the folder must not widen to
    the .app bundle (as a runtime path would) or become runnable."""
    patches = _fake_fl(tmp_path)
    profile = build_profile(workspace, (), (patches,))
    lines = profile.text.splitlines()
    stock = f'(subpath (param "{_param(profile, patches.resolve())}"))'
    assert stock in next(line for line in lines if line.startswith('(allow file-read* (literal "/")'))
    assert stock not in next(line for line in lines if line.startswith("(allow process-exec"))
    bundle = str((tmp_path / "FL Studio 2026.app").resolve())
    assert f'(subpath (param "{_param(profile, bundle)}"))' not in profile.text  # only looked up, never read


# -- the run kernel under the real sandbox ----------------------------------------------------


@pytest.fixture
def session(tmp_path) -> FakeSession:
    return FakeSession(store=Store("seatbelt", root=tmp_path / "store"), channels=DEFAULT_CHANNELS)


@pytest.fixture
def host(session, workspace) -> Iterator[KernelHost]:
    kernel = started_ahead(KernelHost(session, workspace, SeatbeltLauncher(), os.environ, run_budget=60.0))
    yield kernel
    kernel.close()


@contextlib.contextmanager
def _listener(host: str = "127.0.0.1") -> Iterator[int]:
    """A service on this machine the kernel must not reach, like the FL control broker."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.create_server((host, 0), family=family) as server:
        yield server.getsockname()[1]


def _lan_address() -> str | None:
    """This machine's own network address, which reaches services bound to every interface."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # no packet is sent; this only picks the route
        except OSError:
            return None
        address = probe.getsockname()[0]
    return None if address.startswith("127.") else address


def _denied(host: KernelHost, code: str) -> str:
    result = host.run(code)
    assert result.outcome == "error", result
    return result.traceback.strip().splitlines()[-1]


@sandbox
def test_fl_calls_reach_the_server_over_the_pipes_while_loopback_is_denied(host, session):
    """The Bridge path is the server's: a confined cell's fl calls still work end to end."""
    with _listener() as port:
        code = (
            "bass = fl.pattern().track('Bass')\n"
            "receipt = bass.write([Note(key='C4', start=0.0, length=1.0)])\n"
            "wav = fl.render('mix.wav')\n"
            "receipt.total, fl.set_tempo(128.0), fl.tempo, wav.read_bytes()[:4]"
        )
        assert host.run(code).result == "(1, 128.0, 128.0, b'RIFF')"
        assert "PermissionError" in _denied(
            host, f"import socket\nsocket.create_connection(('127.0.0.1', {port}), timeout=3)"
        )
    assert [n.key for n in session.read_notes(Target(pattern=1, channel=1))] == [60]


@sandbox
def test_no_address_of_this_machine_is_reachable(host):
    """Seatbelt's localhost covers IPv6 loopback and the machine's own address, not only 127.0.0.1."""
    targets = [("::1", "::1")]
    if (lan := _lan_address()) is not None:
        targets.append(("0.0.0.0", lan))  # a service bound to every interface
    for bind, connect in targets:
        with _listener(bind) as port:
            code = f"import socket\nsocket.create_connection(({connect!r}, {port}), timeout=3)"
            assert "PermissionError" in _denied(host, code), connect


@sandbox
def test_the_kernel_cannot_write_outside_its_workspace(host, workspace, tmp_path):
    assert host.run("open('inside.txt', 'w').write('ok')").result == "2"
    for outside in (tmp_path / "outside.txt", workspace.renders / "x.wav", Path.home() / "flmcp-escape.txt"):
        assert "PermissionError" in _denied(host, f"open({str(outside)!r}, 'w')")
        assert not outside.exists()


@sandbox
def test_the_kernel_cannot_read_the_users_home_or_its_secrets(host, workspace, tmp_path):
    # A fresh account may have no .ssh. Probe existing synthetic secrets so a
    # missing path cannot masquerade as a denial or expose a user's real files.
    keys = tmp_path / "home" / ".ssh"
    keys.mkdir(parents=True)
    secret = keys / "private"
    secret.write_text("test only")
    for code in (
        f"import os\nos.listdir({str(Path.home())!r})",
        f"import os\nos.listdir({str(keys)!r})",
        f"open({str(secret)!r}).read()",
        f"open({str(workspace.canary)!r}).read()",
        f"import os\nos.link({str(workspace.canary)!r}, 'canary-link')",
    ):
        assert "PermissionError" in _denied(host, code), code


@sandbox
def test_the_kernel_reads_fls_stock_samples_and_nothing_else_of_fl(session, workspace, tmp_path, monkeypatch):
    patches = _fake_fl(tmp_path)
    monkeypatch.setattr(seatbelt, "stock_dirs", lambda: (patches,))
    host = started_ahead(KernelHost(session, workspace, SeatbeltLauncher(), os.environ, run_budget=60.0))
    try:
        kick = patches / "Packs" / "Drums" / "Kick.wav"
        assert host.run(f"open({str(kick)!r}, 'rb').read()[:4]").result == "b'RIFF'"
        assert host.run(f"import os\nos.listdir({str(patches / 'Packs')!r})").result == "['Drums']"
        program = tmp_path / "FL Studio 2026.app" / "Contents" / "MacOS" / "FL Studio"
        for code in (
            f"open({str(kick)!r}, 'ab')",
            f"open({str(patches / 'new.wav')!r}, 'w')",
            f"open({str(program)!r}).read()",
            f"import os\nos.listdir({str(program.parent.parent)!r})",
            f"import subprocess\nsubprocess.run([{str(patches / 'run.sh')!r}])",
        ):
            assert "PermissionError" in _denied(host, code), code
    finally:
        host.close()


@sandbox
def test_the_kernel_cannot_read_another_sessions_workspace(host, tmp_path):
    other = Workspace.create(tmp_path / "other-session")
    (other.work / "secret.txt").write_text("not yours")
    assert "PermissionError" in _denied(host, f"open({str(other.work / 'secret.txt')!r}).read()")


@sandbox
def test_the_kernel_cannot_reach_other_processes(host):
    """Another process's command line and environment hold credentials; signals could stop the server."""
    code = (
        "import ctypes, os\n"
        "libc = ctypes.CDLL(None, use_errno=True)\n"
        "mib = (ctypes.c_int * 3)(1, 49, os.getppid())  # KERN_PROCARGS2 of the server\n"
        "size = ctypes.c_size_t(1 << 16)\n"
        "buf = ctypes.create_string_buffer(size.value)\n"
        "libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0), ctypes.get_errno()"
    )
    assert host.run(code).result == "(-1, 1)"  # EPERM
    assert "PermissionError" in _denied(host, "import os\nos.kill(os.getppid(), 0)")


@sandbox
def test_pip_installs_into_the_workspace_and_the_package_imports(host, workspace, tmp_path):
    wheels = workspace.renders  # readable by the kernel, written by the server
    wheel = _wheel(tmp_path)
    (wheels / wheel.name).write_bytes(wheel.read_bytes())
    installed = host.run(f"%pip install --no-index {wheels / wheel.name}")
    assert installed.outcome == "ok", installed
    assert host.run("import flmcp_probe_pkg\nflmcp_probe_pkg.VALUE").result == "42"


@sandbox
def test_the_listening_libraries_import_and_plot_under_the_sandbox(host, workspace):
    """The model listens by reading a render and plotting it itself (docs/38): numpy, scipy,
    soundfile, matplotlib, librosa, pyloudnorm, mido and music21 ship with the engine, so
    they must work confined, with no %pip. matplotlib's first plot builds its font cache in the workspace; the denied
    system font services must fail fast, not hang the cell."""
    import wave

    import numpy as np

    # Catch an unbounded system font probe even on a Mac where it happens to return quickly.
    assert "PermissionError" in _denied(
        host, "import subprocess\nsubprocess.run(['/usr/sbin/system_profiler', '-help'], timeout=3)"
    )
    wav = workspace.renders / "tone.wav"
    with wave.open(str(wav), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(44100)
        tone = (0.3 * np.sin(2 * np.pi * 440 * np.arange(44100) / 44100) * 32767).astype("<i2")
        out.writeframes(np.repeat(tone[:, None], 2, axis=1).tobytes())
    code = (
        "import matplotlib.pyplot as plt, numpy as np, scipy.signal, soundfile\n"
        f"x, sr = soundfile.read({str(wav)!r})\n"
        "f, t, s = scipy.signal.spectrogram(x.mean(axis=1), fs=sr)\n"
        "plt.pcolormesh(t, f, 10 * np.log10(s + 1e-12))\n"
        "plt.title('tone')\n"
        "int(f[s.mean(axis=1).argmax()])"
    )
    result = host.run(code)

    assert result.outcome == "ok", result
    assert abs(int(result.result) - 440) < 200
    assert len(result.shown) == 1  # the open figure showed when the cell ended

    # The rest of the preinstalled set: librosa (numba must cache in the workspace, its
    # default beside the read-only install is denied), loudness, MIDI files, notation.
    more = (
        "import librosa, mido, music21, pyloudnorm\n"
        "y = x.mean(axis=1)\n"
        "rms = float(librosa.feature.rms(y=y).mean())\n"
        "lufs = pyloudnorm.Meter(sr).integrated_loudness(x)\n"
        "onsets = librosa.onset.onset_detect(y=y, sr=sr)  # peak picking is numba-compiled\n"
        "mid = mido.MidiFile(); mid.tracks.append(mido.MidiTrack()); mid.save('t.mid')\n"
        "(rms > 0.1, bool(-20 < lufs < 0), onsets.ndim, mido.MidiFile('t.mid').type, music21.pitch.Pitch('A4').midi)"
    )
    extra = host.run(more)
    assert extra.outcome == "ok", extra
    assert extra.result == "(True, True, 1, 1, 69)"


@sandbox
@network
def test_pip_from_pypi_and_public_https_work_under_the_sandbox(host):
    assert host.run("%pip install -q six==1.17.0").outcome == "ok"
    assert host.run("import six\nsix.__version__").result == "'1.17.0'"
    fetch = "import urllib.request\nurllib.request.urlopen('https://pypi.org/simple/six/', timeout=20).status"
    assert host.run(fetch).result == "200"


@sandbox
def test_a_killed_cell_takes_its_subprocesses_with_it(session, workspace):
    kernel = started_ahead(
        KernelHost(session, workspace, SeatbeltLauncher(), os.environ, run_budget=1.0, interrupt_grace=1.0)
    )
    try:
        code = (
            "import subprocess, time\n"
            "child = subprocess.Popen(['/bin/sleep', '300'])\n"
            "open('child.pid', 'w').write(str(child.pid))\n"
            "time.sleep(300)"
        )
        assert kernel.run(code).outcome == "kernel_lost"
        assert _gone(int((workspace.work / "child.pid").read_text()))
    finally:
        kernel.close()


def _gone(pid: int, within: float = 5.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


# -- shell from run, which replaced the workspace tools (2026-11-03) ------------------------------


@sandbox
def test_a_shell_command_from_run_stays_inside_the_sandbox(host, tmp_path):
    """Files and shell are Python in run now: a subprocess inherits the kernel's
    sandbox, so it cannot write outside, read the home folder, reach this machine,
    drive other apps or read the pasteboard."""
    outside = tmp_path / "outside.txt"
    with _listener() as port:
        command = (
            f"echo x > {outside}; ls {Path.home()}; "
            f"python -c 'import socket; socket.create_connection((\"127.0.0.1\", {port}), timeout=3)'; "
            "osascript -e 'tell application \"Finder\" to get version'; "
            "pbpaste; defaults read -g AppleLocale"
        )
        result = host.run(
            "import subprocess\n"
            f"r = subprocess.run({command!r}, shell=True, capture_output=True, text=True, timeout=60)\n"
            "(r.stdout, r.stderr.count('Operation not permitted'))"
        )
    assert result.outcome == "ok", result
    stdout, denied = eval(result.result)
    assert not outside.exists()
    assert stdout == ""  # no Finder version, no pasteboard, no user preferences
    assert denied >= 3, result


@sandbox
def test_a_missing_sandbox_exec_refuses_instead_of_running_unconfined(session, workspace, monkeypatch):
    from fl_mcp.errors import ToolError
    from fl_mcp.kernel import seatbelt

    monkeypatch.setattr(seatbelt, "SANDBOX_EXEC", Path("/nonexistent/sandbox-exec"))
    kernel = KernelHost(session, workspace, SeatbeltLauncher(), os.environ)
    with pytest.raises(ToolError) as caught:
        kernel.run("open('ran.txt', 'w')")
    assert caught.value.category == "kernel_unavailable" and "sandbox-exec" in caught.value.message
    assert not (workspace.work / "ran.txt").exists()


def test_the_seatbelt_launcher_says_it_confines(workspace):
    assert SeatbeltLauncher.confined is True
    assert SeatbeltLauncher().release(workspace) is None  # nothing is granted, so nothing to withdraw
