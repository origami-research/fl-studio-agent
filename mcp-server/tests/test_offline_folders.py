"""The offline fixtures share paths within one test and leave the next test a clean disk."""

import pytest

from fl_mcp import logs, sounds, user_sounds
from fl_mcp.fl import install, sound_packs, sound_search
from fl_mcp.session import editor


@pytest.mark.parametrize("first", [sounds, user_sounds])
def test_offline_folders_are_private_to_one_test(first, offline_dir, tmp_path_factory):
    search = first.sound_search_dir()
    user = first.user_sounds_dir()
    assert search == sounds.sound_search_dir() == user_sounds.sound_search_dir() == sound_search.sound_search_dir()
    assert user == sounds.user_sounds_dir() == user_sounds.user_sounds_dir()

    clients = offline_dir("mcp-clients")
    assert all(spec.path.is_relative_to(clients) for spec in install.mcp_client_configs())
    folders = {search, user, clients, editor.app_data_root(), logs.log_dir(), sound_packs.sound_library_dir()}
    assert len(folders) == 6
    for folder in folders:
        assert folder.is_relative_to(tmp_path_factory.getbasetemp())
        assert not list(folder.iterdir())
        (folder / "left-behind").touch()
