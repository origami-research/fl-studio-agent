"""Lane K test seam: a fake FLSession wired to fakes, per docs/21.

``sdk.connect(fake)`` is the deliberate injection point. FL IO is faked; the
Store is REAL (on tmp_path) so the write-through path - record_write, deltas,
the action log - is the shipped code, not a mock of it.
"""

from __future__ import annotations

import sys

import pytest
from sdk_fakes import DEFAULT_CHANNELS, FakeControl, FakeSession

from fl_mcp import sounds, user_sounds
from fl_mcp.fl import install, paths, sound_packs, sound_search
from fl_mcp.fl.steps import InstallStep
from fl_mcp.store import Store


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
        config.hook.pytest_deselected(items=[item for n, item in enumerate(items) if n % count != index - 1])
        items[:] = [item for n, item in enumerate(items) if n % count == index - 1]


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
def _no_real_fl_registry(monkeypatch):
    """This machine's HKCU Shared\\Paths is FL's real user-data folder. Tests
    that script reg.xml / a fake home (or assert no FL settings exist) must
    not see it: on Windows it outranks both. A test that wants the registry
    lookup re-patches paths._windows_registry_user_data_dir itself."""
    monkeypatch.setattr(paths, "_windows_registry_user_data_dir", lambda: None)


@pytest.fixture
def control() -> FakeControl:
    return FakeControl()


@pytest.fixture
def fake_session(tmp_path, control) -> FakeSession:
    return FakeSession(store=Store("test", root=tmp_path), channels=DEFAULT_CHANNELS, control=control)
