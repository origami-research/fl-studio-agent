"""The Windows AppContainer launch, with the Win32 calls injected.

Real Windows verification is a box run (docs/38). These tests pin what the
orchestration asks Windows for: the grants that define the boundary, the one
capability, the suspended-then-jobbed start, and cleanup when a step fails.
"""

from __future__ import annotations

import os
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock

import pytest
from win32_fakes import SID, FakeWin32

from fl_mcp.kernel.launch import KERNEL_JOB, Workspace
from fl_mcp.kernel.windows import (
    APPCONTAINER_NAME,
    INTERNET_CLIENT_SID,
    RENDERS_GRANT,
    RUNTIME_FILE_GRANT,
    RUNTIME_GRANT,
    STOCK_GRANT,
    WORK_GRANT,
    AppContainerLauncher,
    CtypesWin32,
    env_block,
    grants_read_execute,
    job_limits,
    runtime_dirs,
)


@pytest.fixture
def workspace(tmp_path) -> Workspace:
    return Workspace.create(tmp_path / "kernel root")


def _launch(api, workspace):
    argv = [r"C:\FLMCP\venv\Scripts\python.exe", "-I", "-m", "fl_mcp.kernel.child"]
    return AppContainerLauncher(api, stock=())(argv, workspace=workspace, env={"PATH": r"C:\py", "HOME": "w"})


def test_grants_define_the_boundary_and_nothing_else(workspace):
    """Read/write work, read renders: every other path is denied by AppContainer default."""
    api = FakeWin32()
    _launch(api, workspace)
    assert [c for c in api.calls if c[0] in {"appcontainer_sid", "grant"}] == [
        ("appcontainer_sid", APPCONTAINER_NAME),
        ("grant", workspace.work, SID, WORK_GRANT),
        ("grant", workspace.renders, SID, RENDERS_GRANT),
    ]
    assert WORK_GRANT == "(OI)(CI)M" and RENDERS_GRANT == "(OI)(CI)RX"


# A user's own install: uvx's venv in %LOCALAPPDATA%\uv\cache and uv's managed Python
# in %APPDATA%\uv\python, folders the user owns and no AppContainer can read.
USER_RUNTIME = (Path(r"C:\Users\u\AppData\Local\uv\cache\archive-v0\env"), Path(r"C:\Users\u\AppData\Roaming\uv\python\cpython-3.12"))


def test_a_user_install_runtime_is_granted_read_once_before_the_kernel_starts(workspace):
    """The public install path (2026-10-26 box run): the kernel exited 106 "No pyvenv.cfg file"
    because its own venv was unreadable inside the container, so `run` never worked on a
    user's Windows machine. The launcher grants the interpreter read and execute, once."""
    api = FakeWin32(unreadable=USER_RUNTIME)
    launcher = AppContainerLauncher(api, runtime=USER_RUNTIME, stock=())
    argv = ["python", "-I", "-m", "fl_mcp.kernel.child"]
    for _ in range(2):
        launcher(argv, workspace=workspace, env={})
    grants = [c for c in api.calls if c[0] == "grant"]
    assert grants[:4] == [
        ("grant", USER_RUNTIME[0], SID, RUNTIME_GRANT),
        ("grant", USER_RUNTIME[0], SID, RUNTIME_FILE_GRANT, "recursive"),
        ("grant", USER_RUNTIME[1], SID, RUNTIME_GRANT),
        ("grant", USER_RUNTIME[1], SID, RUNTIME_FILE_GRANT, "recursive"),
    ]
    assert len(grants) == 6  # the runtime and the workspace, each once
    names = [c[0] for c in api.calls]
    assert names.index("grant") < names.index("create_process")
    assert RUNTIME_GRANT == "(OI)(CI)RX" and RUNTIME_FILE_GRANT == "RX"  # read and run, never write


def test_a_dll_its_folder_does_not_cover_is_granted_on_the_file_itself(workspace, tmp_path):
    """#289, reproduced on a box 2026-11-02: the uvx environment's folder granted the container,
    but pydantic_core's DLL below it kept an ACL of its own (uv hard-links installed files, and
    a recursive permission change under another of the file's paths recomputed it), so the
    folder check passed and every `run` failed with "DLL load failed ... Access is denied".
    The launcher checks every file and adds the grant to each one explicitly."""
    env = tmp_path / "uv" / "cache" / "archive-v0" / "env"
    dll = env / "Lib" / "site-packages" / "pydantic_core" / "_pydantic_core.pyd"
    dll.parent.mkdir(parents=True)
    dll.write_bytes(b"MZ")
    (env / "pyvenv.cfg").write_text("home = C:/py")
    api = FakeWin32(unreadable={dll})
    AppContainerLauncher(api, runtime=(env,), stock=())(["python"], workspace=workspace, env={})
    assert dll in [c[1] for c in api.calls if c[0] == "readable"]
    names = [c[0] for c in api.calls]
    assert [c for c in api.calls if c[0] == "grant"][:2] == [
        ("grant", env, SID, RUNTIME_GRANT),
        ("grant", env, SID, RUNTIME_FILE_GRANT, "recursive"),
    ]
    assert names.index("grant") < names.index("create_process")


def test_the_runtime_walk_skips_linked_folders_and_files_that_vanish(workspace, tmp_path):
    """Review of #289's fix: a link out of the runtime is not the runtime's to check (nor a
    loop), and Python's temporary bytecode files can vanish mid-walk."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.dll").write_bytes(b"MZ")
    env = tmp_path / "env"
    env.mkdir()
    (env / "linked").symlink_to(outside, target_is_directory=True)
    gone = env / "x.pyc.123"
    gone.write_bytes(b"")

    class Vanishing(FakeWin32):
        def readable(self, path, sid):
            if path == gone:
                raise FileNotFoundError(path)
            return super().readable(path, sid)

    api = Vanishing()
    AppContainerLauncher(api, runtime=(env,), stock=())(["python"], workspace=workspace, env={})
    checked = [c[1] for c in api.calls if c[0] == "readable"]
    assert outside / "secret.dll" not in checked and env / "linked" / "secret.dll" not in checked
    assert [c for c in api.calls if c[0] == "grant"][:1] == [("grant", workspace.work, SID, WORK_GRANT)]


def test_a_runtime_file_the_grant_cannot_reach_fails_the_launch_naming_it(workspace, tmp_path):
    env = tmp_path / "env"
    dll = env / "x.pyd"
    dll.parent.mkdir(parents=True)
    dll.write_bytes(b"MZ")
    api = FakeWin32(unreadable={dll}, grants_stick=False)
    with pytest.raises(OSError, match=r"x\.pyd still denies it"):
        AppContainerLauncher(api, runtime=(env,), stock=())(["python"], workspace=workspace, env={})
    assert "create_process" not in [c[0] for c in api.calls]


def test_a_provisioned_runtime_is_left_alone(workspace):
    """A box grants its venv (C:/FLMCP/venv) and Program Files is readable by every container:
    the FL user cannot rewrite those ACLs and does not need to."""
    api = FakeWin32()
    AppContainerLauncher(api, runtime=USER_RUNTIME, stock=())(["python"], workspace=workspace, env={})
    assert [c[1] for c in api.calls if c[0] == "readable"] == list(USER_RUNTIME)
    assert [c[1] for c in api.calls if c[0] == "grant"] == [workspace.work, workspace.renders]


def test_a_runtime_this_user_cannot_grant_fails_the_launch_and_says_how_to_fix_it(workspace):
    api = FakeWin32(fail="grant", unreadable=USER_RUNTIME)
    with pytest.raises(OSError, match=r"not readable by its AppContainer.*Box contract"):
        AppContainerLauncher(api, runtime=USER_RUNTIME, stock=())(["python"], workspace=workspace, env={})
    assert "create_process" not in [c[0] for c in api.calls]


STOCK = (Path(r"D:\FL Studio 2026\Data\Patches"),)


def test_fls_stock_content_is_granted_read_only_when_the_container_cannot_read_it(workspace):
    """The kernel reads stock samples to choose one (docs/38). Under Program Files every
    container reads it already; an install elsewhere gets one read-only grant, checked once."""
    api = FakeWin32(unreadable=STOCK)
    launcher = AppContainerLauncher(api, runtime=(), stock=STOCK)
    for _ in range(2):
        launcher(["python"], workspace=workspace, env={})
    assert [c for c in api.calls if c[0] == "grant" and c[1] == STOCK[0]] == [("grant", STOCK[0], SID, STOCK_GRANT)]
    assert [c for c in api.calls if c[0] == "readable"] == [("readable", STOCK[0], SID)]
    assert STOCK_GRANT == "(OI)(CI)RX"  # read, never write; what readable() checks for


def test_a_cc0_pack_file_its_sounds_folder_does_not_cover_is_granted_recursively(workspace, tmp_path):
    """When CC0 packs are swapped into sounds/CC0 from a staged archive, sounds itself can
    grant the container while a WAV below CC0 keeps a non-inheriting ACL, raising
    PermissionError on fl.read_wav(sound). Every file under a CC0 sounds folder is checked
    and granted RX explicitly."""
    sounds = tmp_path / "sounds"
    wav = sounds / "CC0" / "VCSL" / "Hand Percussion" / "Vibraslap.wav"
    wav.parent.mkdir(parents=True)
    wav.write_bytes(b"RIFF")
    api = FakeWin32(unreadable={wav})
    launcher = AppContainerLauncher(api, runtime=(), stock=(sounds,))
    for _ in range(2):
        launcher(["python"], workspace=workspace, env={})
    assert wav in [c[1] for c in api.calls if c[0] == "readable"]
    assert [c for c in api.calls if c[0] == "grant" and c[1] == sounds] == [
        ("grant", sounds, SID, STOCK_GRANT),
        ("grant", sounds, SID, RUNTIME_FILE_GRANT, "recursive"),
    ]
    names = [c[0] for c in api.calls]
    assert names.index("grant") < names.index("create_process")


def test_user_registered_sample_roots_are_granted_read_only_dynamically(workspace, tmp_path, monkeypatch):
    """User sample folders registered with fl-mcp-samples are granted read-only RX access
    (including non-inheriting files inside them), never modify access, while user-sounds/
    metadata itself stays outside stock_dirs()."""
    from fl_mcp import user_sounds
    from fl_mcp.kernel import launch as launch_mod

    store = tmp_path / "app-data" / "user-sounds"
    samples = tmp_path / "my-samples"
    wav = samples / "Kicks" / "Punchy.wav"
    wav.parent.mkdir(parents=True)
    wav.write_bytes(b"RIFF")

    monkeypatch.setattr(user_sounds, "user_sounds_dir", lambda: store)
    monkeypatch.setattr(launch_mod, "fl_patches_dir", lambda: tmp_path / "no-patches")
    monkeypatch.setattr(launch_mod, "sound_library_dir", lambda: tmp_path / "no-cc0")

    user_sounds.add_root(samples, name="MyKicks", index=False, store_dir=store)
    resolved_samples = samples.resolve()
    assert launch_mod.stock_dirs() == (resolved_samples,)
    assert store not in launch_mod.stock_dirs()

    api = FakeWin32(unreadable={wav.resolve()})
    launcher = AppContainerLauncher(api, runtime=())  # stock=None -> queries stock_dirs() dynamically
    for _ in range(2):
        launcher(["python"], workspace=workspace, env={})

    sample_grants = [c for c in api.calls if c[0] == "grant" and c[1] == resolved_samples]
    assert sample_grants == [
        ("grant", resolved_samples, SID, STOCK_GRANT),
        ("grant", resolved_samples, SID, RUNTIME_FILE_GRANT, "recursive"),
    ]
    assert not any(c[0] == "grant" and c[1] == store for c in api.calls)


def test_stock_content_this_user_cannot_grant_leaves_the_kernel_running_without_it(workspace):
    """Stock content is optional, unlike the runtime: fl.sounds still searches it server-side."""

    class NotOurs(FakeWin32):
        def grant(self, path, sid, rights, *, recursive=False):
            super().grant(path, sid, rights, recursive=recursive)
            if path == STOCK[0]:
                raise OSError("Access is denied.")

    api = NotOurs(unreadable=STOCK)
    AppContainerLauncher(api, runtime=(), stock=STOCK)(["python"], workspace=workspace, env={})
    assert [c[1] for c in api.calls if c[0] == "grant"] == [STOCK[0], workspace.work, workspace.renders]
    assert "create_process" in [c[0] for c in api.calls]


def test_runtime_dirs_are_this_interpreters_venv_and_base():
    import sys

    dirs = runtime_dirs()
    assert dirs[0] == Path(sys.prefix).resolve()
    assert set(dirs) == {Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()}


def test_read_execute_is_read_by_any_of_its_spellings():
    assert grants_read_execute(0x001200A9)  # (RX), what icacls and Program Files write
    assert grants_read_execute(0x001F01FF)  # (F)
    assert grants_read_execute(0x10000000)  # GENERIC_ALL
    assert grants_read_execute(0xA0000000)  # GENERIC_READ | GENERIC_EXECUTE
    assert not grants_read_execute(0x00120089)  # read without execute
    assert not grants_read_execute(0x80000000)  # GENERIC_READ alone


def test_process_starts_in_the_container_with_only_internet_client(workspace):
    api = FakeWin32()
    process = _launch(api, workspace)
    assert api.request["appcontainer_sid"] == SID
    assert api.request["capabilities"] == (INTERNET_CLIENT_SID,) == ("S-1-15-3-1",)
    assert api.request["cwd"] == workspace.work
    assert api.request["command_line"] == r"C:\FLMCP\venv\Scripts\python.exe -I -m fl_mcp.kernel.child"
    assert api.request["env_block"] == "HOME=w\0PATH=C:\\py\0"
    assert process.pid == 4242
    assert all(handle >= 1000 for handle in api.request["std_handles"])


def test_kernel_joins_its_job_before_it_runs(workspace):
    """Suspended start, then the job, then resume: no child of the kernel escapes the kill."""
    api = FakeWin32()
    _launch(api, workspace)
    order = [c[0] for c in api.calls if c[0] in {"create_job", "create_process", "assign", "resume", "close"}]
    assert order == ["create_job", "create_process", "assign", "resume", "close"]
    assert ("assign", 7, 11) in api.calls


@pytest.mark.parametrize("failure", ["create_process", "assign", "resume", None])
def test_service_objects_live_until_launch_failure_or_reap(workspace, failure):
    released = []

    class Service(FakeWin32):
        def create_process(self, *args, lifetime, **kwargs):
            lifetime.callback(released.append, "station")
            lifetime.callback(released.append, "desktop")
            return super().create_process(*args, lifetime=lifetime, **kwargs)

    api = Service(fail=failure)
    if failure:
        with pytest.raises(OSError, match=failure):
            _launch(api, workspace)
    else:
        process = _launch(api, workspace)
        assert not released
        process.kill()
        assert process.wait() == process.wait() == 1
    assert released == ["desktop", "station"]


@pytest.mark.parametrize("interactive,fail", [(True, False), (False, False), (False, True)])
def test_private_desktop_never_changes_the_interactive_station_and_restores_on_error(interactive, fail):
    api = object.__new__(CtypesWin32)
    api._adv = Mock()
    api._k32 = Mock()
    user = api._user = Mock()
    user.GetProcessWindowStation.return_value = 10
    user.CreateWindowStationW.return_value = 20
    user.CreateDesktopW.return_value = 30
    if fail:
        user.CreateDesktopW.side_effect = OSError("desktop creation failed")

    def flags(handle, kind, data, size, written):
        assert (handle, kind) == (10, 1)
        data._obj.flags = int(interactive)
        return True

    user.GetUserObjectInformationW.side_effect = flags
    with ExitStack() as lifetime:
        if fail:
            with pytest.raises(OSError, match="desktop creation failed"):
                api._kernel_desktop(SID, lifetime)
        else:
            name = api._kernel_desktop(SID, lifetime)
            if interactive:
                assert name is None
                user.CreateWindowStationW.assert_not_called()
                user.SetProcessWindowStation.assert_not_called()
                return
            assert name == user.CreateWindowStationW.call_args.args[0] + "\\Default"
        assert user.CreateWindowStationW.call_args.args[1] == 1  # create only
        assert [c.args[0] for c in user.SetProcessWindowStation.call_args_list] == [20, 10]
        user.CloseWindowStation.assert_not_called()
        user.CloseDesktop.assert_not_called()
    user.CloseWindowStation.assert_called_once_with(20)
    if fail:
        user.CloseDesktop.assert_not_called()
    else:
        user.CloseDesktop.assert_called_once_with(30)


def test_kill_terminates_the_whole_job_and_reaping_closes_the_handles(workspace):
    api = FakeWin32()
    process = _launch(api, workspace)
    assert process.poll() is None
    process.kill()
    assert ("terminate_job", 7) in api.calls
    assert process.wait(1) == 1
    assert ("close", 11) in api.calls and ("close", 7) in api.calls  # no handle leak per restart
    closes = len([c for c in api.calls if c[0] == "close"])
    assert process.wait() == 1 and process.poll() == 1
    process.kill()
    assert len([c for c in api.calls if c[0] == "close"]) == closes  # reaped once


def test_release_withdraws_the_session_grants(workspace):
    """All sessions share one SID, so a finished workspace must stop being reachable."""
    api = FakeWin32()
    AppContainerLauncher(api, stock=()).release(workspace)
    assert [c for c in api.calls if c[0] == "revoke"] == [
        ("revoke", workspace.work, SID),
        ("revoke", workspace.renders, SID),
    ]


def test_job_limits_protect_fl_from_the_kernel_tree():
    limits = job_limits(KERNEL_JOB)
    basic = limits.BasicLimitInformation
    assert basic.LimitFlags & 0x2000 and basic.LimitFlags & 0x400  # kill on close, no WER dialog
    assert basic.LimitFlags & 0x200 and limits.JobMemoryLimit == KERNEL_JOB.memory_bytes == 4 << 30
    assert basic.LimitFlags & 0x8 and basic.ActiveProcessLimit == KERNEL_JOB.processes == 32
    # Normal, fixed: below normal starved the kernel while FL's web view was busy (#324), and
    # model code cannot raise it above FL's own threads.
    assert basic.LimitFlags & 0x20 and basic.PriorityClass == 0x20


def test_the_kernel_launch_asks_for_the_kernel_job(workspace):
    """The kernel's own launch keeps its limits; the workspace tools ask for smaller ones."""
    api = FakeWin32()
    _launch(api, workspace)
    assert ("create_job", KERNEL_JOB) in api.calls


def test_a_workspace_is_granted_once_and_a_release_is_final(workspace):
    """icacls rewrites every file below a granted folder, and a lost kernel relaunches:
    regranting on each launch would walk .packages every time. A launch racing
    shutdown must not grant a finished session again (review, 2026-10-22)."""
    api = FakeWin32()
    launcher = AppContainerLauncher(api, stock=())
    argv = ["python", "-I", "-m", "fl_mcp.kernel.child"]
    for _ in range(3):
        launcher(argv, workspace=workspace, env={})
    assert len([c for c in api.calls if c[0] == "grant"]) == 2  # work and renders, once
    launcher.release(workspace)
    with pytest.raises(OSError, match="session is over"):
        launcher(argv, workspace=workspace, env={})
    assert len([c for c in api.calls if c[0] == "grant"]) == 2


def test_release_attempts_both_revokes_when_the_first_fails(workspace):
    api = FakeWin32(fail="revoke")
    with pytest.raises(OSError):
        AppContainerLauncher(api, stock=()).release(workspace)
    assert [c[1] for c in api.calls if c[0] == "revoke"] == [workspace.work, workspace.renders]


def test_a_failed_job_assignment_kills_the_suspended_process(workspace):
    api = FakeWin32(fail="assign")
    with pytest.raises(OSError, match="assign failed"):
        _launch(api, workspace)
    names = [c[0] for c in api.calls]
    assert "resume" not in names
    assert names[-4:] == ["close", "terminate_process", "close", "close"]  # thread, process, process, job


def test_the_host_keeps_only_its_pipe_ends(workspace):
    """The child's ends close in the server, so the kernel's exit reaches the host as EOF."""
    api = FakeWin32()
    process = _launch(api, workspace)
    for handle in api.request["std_handles"]:
        with pytest.raises(OSError):
            os.fstat(handle - 1000)
    assert not process.stdin.closed and not process.stdout.closed and not process.stderr.closed


def test_env_block_is_sorted_case_insensitively_and_nul_terminated():
    assert env_block({"b": "2", "A": "1", "PATH": "x"}) == "A=1\0b=2\0PATH=x\0"


# -- renders the kernel can open ------------------------------------------------------

_PRIVATE = 0o700


def _container_can_read(path: Path, grants: dict[Path, str], private_dirs: set[Path]) -> bool:
    """Windows ACL inheritance as the kernel meets it.

    A new file takes the inheritable grants of the folders above it, up to the
    nearest folder that was granted explicitly. A folder made private on the way
    (mode 0o700: an owner-only, non-inheriting ACL since Python 3.12.4) cuts
    that chain, so nothing below it reaches the container.
    """
    for folder in path.parents:
        if folder in private_dirs:
            return False
        rights = grants.get(folder)
        if rights is not None:
            return "(OI)" in rights and ("RX" in rights or "M" in rights)
    return False


class _Recorder:
    """The server's own folder creation during a render, as Windows would see it."""

    def __init__(self, monkeypatch) -> None:
        self.private: set[Path] = set()
        real_mkdir = os.mkdir

        def mkdir(path, mode=0o777, *, dir_fd=None):
            if mode == _PRIVATE:
                self.private.add(Path(path).resolve())
            real_mkdir(path, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "mkdir", mkdir)


def test_every_render_the_server_writes_is_one_the_kernel_can_open(workspace, monkeypatch):
    """Live run 2026-10-19: on locked-down Windows boxes a model rendered, then could not
    open the file. The render tool wrote into a tempfile.mkdtemp folder inside renders,
    which the server (unlike the kernel) does not patch, so the folder was owner-only and
    the container's inherited read grant never reached the WAV. Every render now lands
    where fl.render names it, directly in renders."""
    api = FakeWin32()
    _launch(api, workspace)
    grants = {c[1]: c[3] for c in api.calls if c[0] == "grant"}
    recorder = _Recorder(monkeypatch)
    fl_render = workspace.output_path(Path("mix.wav"))  # where fl.render("mix.wav") lands
    fl_render.write_bytes(b"RIFF....WAVE")  # as the server's render_wav writes it
    assert _container_can_read(fl_render, grants, recorder.private)
    assert fl_render.parent == workspace.renders, "no folder between renders and the WAV"


def test_the_acl_model_rejects_a_render_in_a_private_folder(workspace):
    """The check above would have caught the old layout."""
    grants = {workspace.renders: RENDERS_GRANT, workspace.work: WORK_GRANT}
    private = workspace.renders / "render-abc"
    assert _container_can_read(workspace.renders / "mix.wav", grants, set())
    assert not _container_can_read(private / "render.wav", grants, {private})
    assert not _container_can_read(workspace.root / "boundary-canary", grants, set())
