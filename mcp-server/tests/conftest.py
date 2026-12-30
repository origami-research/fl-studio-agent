"""Lane K test seam: a fake FLSession wired to fakes, per docs/21.

``sdk.connect(fake)`` is the deliberate injection point. FL IO is faked; the
Store is REAL (on tmp_path) so the write-through path - record_write, deltas,
the action log - is the shipped code, not a mock of it.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from sdk_fakes import DEFAULT_CHANNELS, FakeControl, FakeSession

from fl_mcp import logs, profile, sounds, user_sounds
from fl_mcp.core.carriers import spool
from fl_mcp.fl import install, paths, sound_packs, sound_search
from fl_mcp.fl.steps import InstallStep
from fl_mcp.session import attach, editor, notes, state
from fl_mcp.session import link as link_mod
from fl_mcp.store import Store


@pytest.fixture
def known_install(monkeypatch, tmp_path):
    """Fake-wire tests run against a real packaged identity even on a host with no FL."""
    meta = profile.packaged_profiles()["fl-26.1.5-5384-arm64.json"]["meta"]
    installed = profile.Installation(
        version=meta["fl_version"], build=meta["fl_build"], arch=meta["arch"], system="macOS",
        engine_sha256=meta["engine_dylib_sha256"], launcher_sha256=None,
    )
    monkeypatch.delenv("FLMCP_PROFILE", raising=False)
    monkeypatch.setattr(profile, "_spool_profile_path", lambda: None)
    monkeypatch.setattr(profile, "require_installation", lambda app=None: installed)
    monkeypatch.setattr(paths, "SYSTEM_APPLICATIONS", tmp_path / "Applications")
    monkeypatch.setattr(state, "running_fl_app", lambda pid: paths.fl_app())


@pytest.fixture
def setup_host(known_install, tmp_path, monkeypatch):
    """Give setup step tests one identified host without inspecting the machine."""
    from fl_mcp.fl import device_plan

    monkeypatch.setattr(device_plan, "_host_row", lambda host: {"state": "ready"})
    monkeypatch.setattr(profile, "installations", lambda: [profile.Host(tmp_path, profile.require_installation())])


def pytest_addoption(parser):
    parser.addoption(
        "--shard",
        metavar="K/N",
        help="run only every N-th collected test starting at the K-th; CI runs the N shards as parallel jobs",
    )


def pytest_configure(config):
    config.addinivalue_line("markers", "platform(name): test requires one operating-system contract")


def pytest_collection_modifyitems(config, items):
    for item in items:
        marker = item.get_closest_marker("platform")
        if marker and marker.args and marker.args[0] != sys.platform:
            item.add_marker(pytest.mark.skip(reason=f"requires platform {marker.args[0]!r}"))
    shard = config.getoption("shard")
    if shard:
        # Interleaved, not by file: one file's slow kernel tests spread over every shard,
        # and the N shards together are exactly the collected suite.
        index, count = (int(part) for part in shard.split("/"))
        if not 1 <= index <= count:
            raise pytest.UsageError(f"--shard {shard}: K must be between 1 and N")
        # Shards are the gates' full suite. A filter there once hid broken tests until the release check.
        narrowed = [
            o for o in ("markexpr", "keyword", "ignore", "ignore_glob", "deselect") if config.getoption(o)
        ]
        if narrowed or config.args_source is not pytest.Config.ArgsSource.TESTPATHS:
            raise pytest.UsageError(
                f"--shard runs the whole suite; remove the test selection {narrowed or config.args}"
            )
        config.hook.pytest_deselected(items=[item for n, item in enumerate(items) if n % count != index - 1])
        items[:] = [item for n, item in enumerate(items) if n % count == index - 1]


@pytest.fixture(autouse=True)
def no_live_control_link(request, monkeypatch):
    """A real FL instance must not send a silent fake into a two-minute port recycle.
    Live tests use the host and hot-plug tests supply their own process states.
    """
    if request.node.get_closest_marker("e2e") is None:
        monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [])
        monkeypatch.setattr(link_mod, "process_started", lambda pid: None)  # a test's process ID may be a real one
        monkeypatch.setattr(link_mod, "ExitWatch", lambda pid: SimpleNamespace(pid=pid, exited=None, by=lambda: 0.0))
        monkeypatch.setattr(state, "known_fl_pids", lambda: [])
        monkeypatch.setattr("fl_mcp.core.carriers.broker_client.fl_pids", lambda: [])


REAL_FL_SETTINGS = frozenset(paths.fl_settings_dirs())


@pytest.fixture(autouse=True)
def no_live_bridge(request, monkeypatch):
    """Offline tests never read or write the Bridge folder of an FL installed on this
    computer: an open FL's live heartbeat would change their results. Folders a test makes still count.
    """
    if request.node.get_closest_marker("e2e") is None:
        monkeypatch.setattr(
            spool, "fl_settings_dirs", lambda: [d for d in paths.fl_settings_dirs() if d not in REAL_FL_SETTINGS]
        )


@pytest.fixture(autouse=True)
def no_real_fl_opened(request, tmp_path_factory, monkeypatch):
    """The fast suite never hands a file to the FL Studio open on this computer."""
    if request.node.get_closest_marker("e2e") is not None:
        return

    def refuse(*_args):
        raise AssertionError("a fast test tried to add the Bridge to a real FL Studio")

    monkeypatch.setattr(attach, "open_in_fl", refuse)
    monkeypatch.setattr(attach, "app_data_root", lambda: tmp_path_factory.getbasetemp() / "attach")
    monkeypatch.setattr(notes, "app_data_root", lambda: tmp_path_factory.getbasetemp() / "notes")
    editing = tmp_path_factory.mktemp("editing")  # one FL's process ID stands for a different FL in every test
    monkeypatch.setattr(editor, "app_data_root", lambda: editing)


@pytest.fixture(autouse=True)
def _no_real_sound_folders(tmp_path_factory, monkeypatch):
    """fl-mcp-install's sound steps must never reach the network or a real sound
    folder from a test: an install_all test would otherwise download 360 MB, and
    the steps remove files their manifests do not list. A search never reads this
    machine's real sound index either. Nor does an install_all test compile librosa's
    stretch into this machine's numba cache (test_session_loading tests that step itself)."""
    root = tmp_path_factory.mktemp("sounds")
    search = tmp_path_factory.mktemp("sound-search")
    user = tmp_path_factory.mktemp("user-sounds")
    monkeypatch.setattr(sound_packs, "sound_library_dir", lambda: root)
    monkeypatch.setattr(sound_search, "sound_search_dir", lambda: search)
    monkeypatch.setattr(sounds, "sound_search_dir", lambda: search)
    monkeypatch.setattr(sounds, "user_sounds_dir", lambda: user)
    monkeypatch.setattr(user_sounds, "user_sounds_dir", lambda: user)
    monkeypatch.setattr(user_sounds, "sound_search_dir", lambda: search)

    def offline(url: str) -> bytes:
        raise OSError(f"no network in tests: {url}")

    monkeypatch.setattr(sound_packs, "download", offline)
    monkeypatch.setattr(sound_search, "download", offline)
    monkeypatch.setattr(install, "warm", lambda: InstallStep(status="OK", detail="not in tests"))
    clients = tmp_path_factory.mktemp("mcp-clients")
    real_client_configs = install.mcp_client_configs
    monkeypatch.setattr(install, "mcp_client_configs", lambda: real_client_configs(clients, env={}))


@pytest.fixture(autouse=True)
def _no_real_log_folder(tmp_path_factory, monkeypatch):
    folder = tmp_path_factory.mktemp("logs")
    monkeypatch.setattr(logs, "log_dir", lambda: folder)


@pytest.fixture
def control() -> FakeControl:
    return FakeControl()


@pytest.fixture
def fake_session(tmp_path, control) -> FakeSession:
    return FakeSession(store=Store("test", root=tmp_path), channels=DEFAULT_CHANNELS, control=control)
