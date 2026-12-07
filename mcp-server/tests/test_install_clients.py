"""Tests for fl-mcp-install's desktop MCP client registration (Claude Desktop, Cursor)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from fl_mcp.fl import install

_REAL_CLIENT_CONFIGS = install.mcp_client_configs
_LINKS_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "install_links.py"


@pytest.fixture
def client_home(tmp_path, monkeypatch):
    monkeypatch.setattr(install.sys, "platform", "darwin")
    monkeypatch.setattr(install, "mcp_client_configs", lambda: _REAL_CLIENT_CONFIGS(tmp_path, env={}))
    monkeypatch.setattr(install.shutil, "which", lambda cmd: "/Users/producer/.local/bin/uvx" if cmd == "uvx" else None)
    return tmp_path


def test_no_client_folders_skips_cleanly_without_creating_any(client_home):
    step = install.install_mcp_clients()

    assert step.status == "OK"
    assert step.detail == "no desktop MCP client folders found (skipped)"
    assert list(client_home.iterdir()) == []


def test_creates_claude_and_cursor_configs_preserving_other_servers_and_keys(client_home):
    claude_dir = client_home / "Library" / "Application Support" / "Claude"
    claude_dir.mkdir(parents=True)
    cursor_dir = client_home / ".cursor"
    cursor_dir.mkdir()
    cursor_cfg = cursor_dir / "mcp.json"
    original_cursor = json.dumps(
        {
            "globalShortcut": "Cmd+Shift+M",
            "mcpServers": {"filesystem": {"command": "npx", "args": ["-y", "server-fs"]}},
        },
        indent=2,
    )
    cursor_cfg.write_text(original_cursor, encoding="utf-8")

    step = install.install_mcp_clients()

    assert step.status == "OK"
    claude_cfg = claude_dir / "claude_desktop_config.json"
    expected_entry = {
        "command": "/Users/producer/.local/bin/uvx",
        "args": ["--python", "3.12", "fl-studio-agent"],
    }
    assert json.loads(claude_cfg.read_text(encoding="utf-8")) == {"mcpServers": {"fl-studio": expected_entry}}
    assert not claude_cfg.with_name("claude_desktop_config.json.bak").exists()
    assert json.loads(cursor_cfg.read_text(encoding="utf-8")) == {
        "globalShortcut": "Cmd+Shift+M",
        "mcpServers": {
            "filesystem": {"command": "npx", "args": ["-y", "server-fs"]},
            "fl-studio": expected_entry,
        },
    }
    assert cursor_cfg.with_name("mcp.json.bak").read_text(encoding="utf-8") == original_cursor


def test_upgrades_bare_uvx_to_resolved_path_and_rerun_is_already_current(client_home):
    claude_dir = client_home / "Library" / "Application Support" / "Claude"
    claude_dir.mkdir(parents=True)
    claude_cfg = claude_dir / "claude_desktop_config.json"
    before = json.dumps(
        {"mcpServers": {"fl-studio": {"command": "uvx", "args": ["--python", "3.12", "fl-studio-agent"]}}}
    )
    claude_cfg.write_text(before, encoding="utf-8")

    first = install.install_mcp_clients()
    written = claude_cfg.read_text(encoding="utf-8")
    second = install.install_mcp_clients()

    assert first.status == "OK" and "installed, backup written" in first.detail
    assert json.loads(written)["mcpServers"]["fl-studio"]["command"] == "/Users/producer/.local/bin/uvx"
    assert second.status == "OK" and "(already current)" in second.detail
    assert claude_cfg.read_text(encoding="utf-8") == written
    assert claude_cfg.with_name("claude_desktop_config.json.bak").read_text(encoding="utf-8") == before


def test_falls_back_to_uvx_when_not_found_on_path(client_home, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda _cmd: None)
    cursor_dir = client_home / ".cursor"
    cursor_dir.mkdir()

    step = install.install_mcp_clients()

    assert step.status == "OK"
    assert json.loads((cursor_dir / "mcp.json").read_text(encoding="utf-8")) == {
        "mcpServers": {"fl-studio": {"command": "uvx", "args": ["--python", "3.12", "fl-studio-agent"]}}
    }


@pytest.mark.parametrize("bad_content", ["{not valid json", "[]", '{"mcpServers": ["not-a-dict"]}'])
def test_malformed_json_warns_without_overwriting_and_still_updates_healthy_client(client_home, bad_content):
    claude_dir = client_home / "Library" / "Application Support" / "Claude"
    claude_dir.mkdir(parents=True)
    claude_cfg = claude_dir / "claude_desktop_config.json"
    claude_cfg.write_text(bad_content, encoding="utf-8")
    cursor_dir = client_home / ".cursor"
    cursor_dir.mkdir()

    step = install.install_mcp_clients()

    assert step.status == "WARN"
    assert str(claude_cfg) in step.detail
    assert claude_cfg.read_text(encoding="utf-8") == bad_content
    assert not claude_cfg.with_name("claude_desktop_config.json.bak").exists()
    assert "fl-studio" in json.loads((cursor_dir / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]


def test_platform_client_paths_match_macos_and_windows_locations(tmp_path, monkeypatch):
    monkeypatch.setattr(install.sys, "platform", "darwin")
    assert _REAL_CLIENT_CONFIGS(tmp_path, env={}) == [
        ("Claude Desktop", tmp_path / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"),
        ("Cursor", tmp_path / ".cursor" / "mcp.json"),
    ]

    monkeypatch.setattr(install.sys, "platform", "win32")
    appdata = tmp_path / "CustomRoaming"
    assert _REAL_CLIENT_CONFIGS(tmp_path, env={"APPDATA": str(appdata)}) == [
        ("Claude Desktop", appdata / "Claude" / "claude_desktop_config.json"),
        ("Cursor", tmp_path / ".cursor" / "mcp.json"),
    ]
    assert _REAL_CLIENT_CONFIGS(tmp_path, env={}) == [
        ("Claude Desktop", tmp_path / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"),
        ("Cursor", tmp_path / ".cursor" / "mcp.json"),
    ]


def test_no_clients_flag_skips_client_step(tmp_path, monkeypatch, capsys):
    settings = tmp_path / "Settings"
    (settings / "Piano roll scripts").mkdir(parents=True)
    monkeypatch.setattr(install, "fl_settings_dirs", lambda: [settings])
    monkeypatch.setattr(install, "piano_roll_scripts_dir", lambda: settings / "Piano roll scripts")
    monkeypatch.setattr(install, "reg_xml_path", lambda: tmp_path / "missing-reg.xml")
    monkeypatch.setattr(install, "fl_process_running", lambda: False)
    from fl_mcp import make_agent_project

    monkeypatch.setattr(make_agent_project.flpaths, "primary_settings_dir", lambda: settings)

    install.main(["--json", "--no-bridge"])
    with_clients = json.loads(capsys.readouterr().out)
    assert with_clients["mcp_clients"]["status"] == "OK"

    monkeypatch.setattr(
        install,
        "install_mcp_clients",
        lambda: pytest.fail("--no-clients must not run install_mcp_clients"),
    )
    install.main(["--json", "--no-bridge", "--no-clients"])
    without_clients = json.loads(capsys.readouterr().out)
    assert "mcp_clients" not in without_clients


def test_server_entry_stays_in_sync_with_install_links():
    spec = importlib.util.spec_from_file_location("install_links", _LINKS_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.SERVER_KEY == install.MCP_SERVER_KEY
    assert module.LAUNCH[1:] == install.MCP_SERVER_ARGS
