"""Tests for fl-mcp-install's MCP client registration across all 8 supported clients."""

from __future__ import annotations

import importlib.util
import json
import sys
import tomllib
from pathlib import Path

import pytest

from fl_mcp.fl import install

_REAL_CLIENT_CONFIGS = install.mcp_client_configs
_LINKS_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "install_links.py"
_UVX = "/Users/producer/.local/bin/uvx"
_ARGS = ["--python", "3.12", "fl-studio-agent"]


@pytest.fixture
def client_home(tmp_path, monkeypatch):
    monkeypatch.setattr(install.sys, "platform", "darwin")
    monkeypatch.setattr(install, "mcp_client_configs", lambda: _REAL_CLIENT_CONFIGS(tmp_path, env={}))
    monkeypatch.setattr(install.shutil, "which", lambda cmd: _UVX if cmd == "uvx" else None)
    return tmp_path


def test_no_client_folders_skips_cleanly_without_creating_any(client_home):
    step = install.install_mcp_clients()

    assert step.status == "OK"
    assert step.detail == "no MCP clients found (skipped)"
    assert list(client_home.iterdir()) == []


def test_creates_claude_desktop_and_cursor_configs_preserving_other_servers_and_keys(client_home):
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
    expected_entry = {"command": _UVX, "args": _ARGS}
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


def test_claude_code_preserves_user_state_and_detects_file_or_directory(client_home):
    claude_json = client_home / ".claude.json"
    original = json.dumps(
        {
            "numStartups": 42,
            "oauthAccount": {"emailAddress": "producer@example.com"},
            "projects": {"/Users/producer/beat": {"hasTrustDialogAccepted": True}},
            "mcpServers": {"memory": {"type": "stdio", "command": "npx", "args": ["server-memory"]}},
        },
        indent=2,
    )
    claude_json.write_text(original, encoding="utf-8")

    first = install.install_mcp_clients()
    second = install.install_mcp_clients()

    assert first.status == "OK" and "Claude Code" in first.detail and "backup written" in first.detail
    assert second.status == "OK" and "(already current)" in second.detail
    assert claude_json.with_name(".claude.json.bak").read_text(encoding="utf-8") == original
    parsed = json.loads(claude_json.read_text(encoding="utf-8"))
    assert parsed["numStartups"] == 42
    assert parsed["oauthAccount"] == {"emailAddress": "producer@example.com"}
    assert parsed["projects"] == {"/Users/producer/beat": {"hasTrustDialogAccepted": True}}
    assert parsed["mcpServers"] == {
        "memory": {"type": "stdio", "command": "npx", "args": ["server-memory"]},
        "fl-studio": {"type": "stdio", "command": _UVX, "args": _ARGS},
    }


def test_claude_code_creates_claude_json_when_dot_claude_dir_exists(client_home):
    (client_home / ".claude").mkdir()

    step = install.install_mcp_clients()

    assert step.status == "OK"
    claude_json = client_home / ".claude.json"
    assert json.loads(claude_json.read_text(encoding="utf-8")) == {
        "mcpServers": {"fl-studio": {"type": "stdio", "command": _UVX, "args": _ARGS}}
    }
    assert not claude_json.with_name(".claude.json.bak").exists()


def test_codex_creates_config_toml_and_rerun_is_already_current(client_home):
    codex_dir = client_home / ".codex"
    codex_dir.mkdir()
    codex_cfg = codex_dir / "config.toml"

    first = install.install_mcp_clients()
    written = codex_cfg.read_text(encoding="utf-8")
    second = install.install_mcp_clients()

    assert first.status == "OK" and "Codex" in first.detail and "(installed)" in first.detail
    assert not codex_cfg.with_name("config.toml.bak").exists()
    assert tomllib.loads(written) == {"mcp_servers": {"fl-studio": {"command": _UVX, "args": _ARGS}}}
    assert second.status == "OK" and "(already current)" in second.detail
    assert codex_cfg.read_text(encoding="utf-8") == written


def test_codex_updates_existing_fl_studio_table_preserving_comments_and_other_sections(client_home):
    codex_dir = client_home / ".codex"
    codex_dir.mkdir()
    codex_cfg = codex_dir / "config.toml"
    original = (
        '# User model preference\n'
        'model = "gpt-5.4"\n'
        'instructions = """\n'
        '[not_a_real_table]\n'
        'keep this multiline block\n'
        '"""\n'
        '\n'
        '[mcp_servers."fl-studio"]\n'
        '# stale bare uvx path\n'
        'command = "uvx"\n'
        'args = [\n'
        '  "--python",\n'
        '  "3.11",\n'
        '  "fl-studio-agent",\n'
        ']\n'
        '\n'
        '# Keep filesystem server comment\n'
        '[mcp_servers.filesystem]\n'
        'command = "npx"\n'
        'args = ["-y", "@modelcontextprotocol/server-filesystem"]\n'
    )
    codex_cfg.write_text(original, encoding="utf-8")

    first = install.install_mcp_clients()
    updated = codex_cfg.read_text(encoding="utf-8")
    second = install.install_mcp_clients()

    assert first.status == "OK" and "installed, backup written" in first.detail
    assert codex_cfg.with_name("config.toml.bak").read_text(encoding="utf-8") == original
    assert "# User model preference" in updated
    assert "# Keep filesystem server comment" in updated
    assert "# stale bare uvx path" not in updated
    assert tomllib.loads(updated) == {
        "model": "gpt-5.4",
        "instructions": "[not_a_real_table]\nkeep this multiline block\n",
        "mcp_servers": {
            "fl-studio": {"command": _UVX, "args": _ARGS},
            "filesystem": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem"]},
        },
    }
    assert second.status == "OK" and "(already current)" in second.detail
    assert codex_cfg.read_text(encoding="utf-8") == updated
    assert codex_cfg.with_name("config.toml.bak").read_text(encoding="utf-8") == original


def test_codex_appends_to_existing_config_and_escapes_windows_backslash_paths(client_home, monkeypatch):
    win_uvx = r"C:\Users\alice\.local\bin\uvx.exe"
    monkeypatch.setattr(install.shutil, "which", lambda cmd: win_uvx if cmd == "uvx" else None)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir()
    codex_cfg = codex_dir / "config.toml"
    original = '# Existing Codex settings\nmodel = "gpt-5.4"\n'
    codex_cfg.write_text(original, encoding="utf-8")

    first = install.install_mcp_clients()
    written = codex_cfg.read_text(encoding="utf-8")
    second = install.install_mcp_clients()

    assert first.status == "OK"
    assert "# Existing Codex settings" in written
    parsed = tomllib.loads(written)
    assert parsed == {
        "model": "gpt-5.4",
        "mcp_servers": {"fl-studio": {"command": win_uvx, "args": _ARGS}},
    }
    assert second.status == "OK" and "(already current)" in second.detail
    assert codex_cfg.read_text(encoding="utf-8") == written


@pytest.mark.parametrize(
    "bad_toml",
    [
        "not = [valid toml",
        'mcp_servers = "not-a-table"\n',
        'mcp_servers = ["not-a-table"]\n',
    ],
)
def test_codex_malformed_toml_warns_without_overwriting_and_updates_healthy_client(client_home, bad_toml):
    codex_dir = client_home / ".codex"
    codex_dir.mkdir()
    codex_cfg = codex_dir / "config.toml"
    codex_cfg.write_text(bad_toml, encoding="utf-8")
    cursor_dir = client_home / ".cursor"
    cursor_dir.mkdir()

    step = install.install_mcp_clients()

    assert step.status == "WARN"
    assert str(codex_cfg) in step.detail
    assert codex_cfg.read_text(encoding="utf-8") == bad_toml
    assert not codex_cfg.with_name("config.toml.bak").exists()
    assert "fl-studio" in json.loads((cursor_dir / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]


def test_antigravity_creates_config_subdir_only_when_gemini_exists(client_home):
    gemini_dir = client_home / ".gemini"
    gemini_dir.mkdir()
    cfg = gemini_dir / "config" / "mcp_config.json"

    first = install.install_mcp_clients()
    second = install.install_mcp_clients()

    assert first.status == "OK" and "Antigravity" in first.detail
    assert json.loads(cfg.read_text(encoding="utf-8")) == {
        "mcpServers": {"fl-studio": {"command": _UVX, "args": _ARGS}}
    }
    assert not cfg.with_name("mcp_config.json.bak").exists()
    assert second.status == "OK" and "(already current)" in second.detail


def test_opencode_v1_preserves_other_servers_writes_timeout_backup_and_is_idempotent(client_home):
    # ~/.config alone (without opencode/) must not trigger OpenCode config creation.
    (client_home / ".config").mkdir()
    skipped = install.install_mcp_clients()
    assert skipped.status == "OK" and skipped.detail == "no MCP clients found (skipped)"
    assert not (client_home / ".config" / "opencode").exists()

    opencode_dir = client_home / ".config" / "opencode"
    opencode_dir.mkdir()
    opencode_cfg = opencode_dir / "opencode.json"
    original = json.dumps(
        {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {"other": {"type": "local", "command": ["npx", "x"], "enabled": True}},
        },
        indent=2,
    )
    opencode_cfg.write_text(original, encoding="utf-8")

    first = install.install_mcp_clients()
    written = opencode_cfg.read_text(encoding="utf-8")
    second = install.install_mcp_clients()

    assert first.status == "OK" and "OpenCode" in first.detail and "backup written" in first.detail
    assert opencode_cfg.with_name("opencode.json.bak").read_text(encoding="utf-8") == original
    assert json.loads(written) == {
        "$schema": "https://opencode.ai/config.json",
        "mcp": {
            "other": {"type": "local", "command": ["npx", "x"], "enabled": True},
            "fl-studio": {
                "type": "local",
                "command": [_UVX, *_ARGS],
                "enabled": True,
                "timeout": 300000,
            },
        },
    }
    assert second.status == "OK" and "(already current)" in second.detail
    assert opencode_cfg.read_text(encoding="utf-8") == written
    assert opencode_cfg.with_name("opencode.json.bak").read_text(encoding="utf-8") == original


def test_opencode_v2_writes_under_mcp_servers_preserving_other_keys_and_is_idempotent(client_home):
    opencode_dir = client_home / ".config" / "opencode"
    opencode_dir.mkdir(parents=True)
    opencode_cfg = opencode_dir / "opencode.json"
    original = json.dumps(
        {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {
                "timeout": 120000,
                "servers": {"other": {"type": "local", "command": ["npx", "x"]}},
            },
        },
        indent=2,
    )
    opencode_cfg.write_text(original, encoding="utf-8")

    first = install.install_mcp_clients()
    written = opencode_cfg.read_text(encoding="utf-8")
    second = install.install_mcp_clients()

    assert first.status == "OK" and "OpenCode" in first.detail and "backup written" in first.detail
    assert opencode_cfg.with_name("opencode.json.bak").read_text(encoding="utf-8") == original
    assert json.loads(written) == {
        "$schema": "https://opencode.ai/config.json",
        "mcp": {
            "timeout": 120000,
            "servers": {
                "other": {"type": "local", "command": ["npx", "x"]},
                "fl-studio": {"type": "local", "command": [_UVX, *_ARGS]},
            },
        },
    }
    assert second.status == "OK" and "(already current)" in second.detail
    assert opencode_cfg.read_text(encoding="utf-8") == written


@pytest.mark.parametrize(
    "bad_opencode",
    [
        "{not valid json",
        "[]",
        '{"mcp": "not-a-dict"}',
        '{"mcp": ["not-a-dict"]}',
        '{"mcp": {"servers": ["not-a-dict"]}}',
    ],
)
def test_opencode_malformed_config_warns_and_leaves_file_untouched(client_home, bad_opencode):
    opencode_dir = client_home / ".config" / "opencode"
    opencode_dir.mkdir(parents=True)
    opencode_cfg = opencode_dir / "opencode.json"
    opencode_cfg.write_text(bad_opencode, encoding="utf-8")
    cursor_dir = client_home / ".cursor"
    cursor_dir.mkdir()

    step = install.install_mcp_clients()

    assert step.status == "WARN"
    assert str(opencode_cfg) in step.detail
    assert opencode_cfg.read_text(encoding="utf-8") == bad_opencode
    assert not opencode_cfg.with_name("opencode.json.bak").exists()
    assert "fl-studio" in json.loads((cursor_dir / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]


def test_vscode_uses_servers_root_key_and_stdio_type(client_home):
    vscode_dir = client_home / "Library" / "Application Support" / "Code" / "User"
    vscode_dir.mkdir(parents=True)
    vscode_cfg = vscode_dir / "mcp.json"
    original = json.dumps(
        {
            "inputs": [{"id": "token", "type": "promptString"}],
            "servers": {"github": {"type": "http", "url": "https://api.githubcopilot.com/mcp/"}},
        },
        indent=2,
    )
    vscode_cfg.write_text(original, encoding="utf-8")

    first = install.install_mcp_clients()
    second = install.install_mcp_clients()

    assert first.status == "OK" and "VS Code" in first.detail and "backup written" in first.detail
    parsed = json.loads(vscode_cfg.read_text(encoding="utf-8"))
    assert "mcpServers" not in parsed
    assert parsed == {
        "inputs": [{"id": "token", "type": "promptString"}],
        "servers": {
            "github": {"type": "http", "url": "https://api.githubcopilot.com/mcp/"},
            "fl-studio": {"type": "stdio", "command": _UVX, "args": _ARGS},
        },
    }
    assert vscode_cfg.with_name("mcp.json.bak").read_text(encoding="utf-8") == original
    assert second.status == "OK" and "(already current)" in second.detail


def test_windsurf_requires_windsurf_dir_and_writes_mcp_config_json(client_home):
    # ~/.codeium alone (without windsurf/) must not trigger Windsurf config creation.
    (client_home / ".codeium").mkdir()
    skipped = install.install_mcp_clients()
    assert skipped.status == "OK" and skipped.detail == "no MCP clients found (skipped)"
    assert not (client_home / ".codeium" / "windsurf").exists()

    windsurf_dir = client_home / ".codeium" / "windsurf"
    windsurf_dir.mkdir()
    cfg = windsurf_dir / "mcp_config.json"

    first = install.install_mcp_clients()
    second = install.install_mcp_clients()

    assert first.status == "OK" and "Windsurf" in first.detail
    assert json.loads(cfg.read_text(encoding="utf-8")) == {
        "mcpServers": {"fl-studio": {"command": _UVX, "args": _ARGS}}
    }
    assert second.status == "OK" and "(already current)" in second.detail


def test_installs_all_eight_clients_in_one_pass_and_rerun_is_already_current(client_home):
    (client_home / "Library" / "Application Support" / "Claude").mkdir(parents=True)
    (client_home / ".claude").mkdir()
    (client_home / ".codex").mkdir()
    (client_home / ".gemini").mkdir()
    (client_home / ".config" / "opencode").mkdir(parents=True)
    (client_home / ".cursor").mkdir()
    (client_home / "Library" / "Application Support" / "Code" / "User").mkdir(parents=True)
    (client_home / ".codeium" / "windsurf").mkdir(parents=True)

    first = install.install_mcp_clients()
    second = install.install_mcp_clients()

    assert first.status == "OK"
    for label in (
        "Claude Desktop",
        "Claude Code",
        "Codex",
        "Antigravity",
        "OpenCode",
        "Cursor",
        "VS Code",
        "Windsurf",
    ):
        assert f"{label}:" in first.detail
        assert f"{label}:" in second.detail
    assert first.detail.count("(installed)") == 8
    assert second.status == "OK" and second.detail.count("(already current)") == 8


def test_upgrades_bare_uvx_to_resolved_path_and_rerun_is_already_current(client_home):
    claude_dir = client_home / "Library" / "Application Support" / "Claude"
    claude_dir.mkdir(parents=True)
    claude_cfg = claude_dir / "claude_desktop_config.json"
    before = json.dumps({"mcpServers": {"fl-studio": {"command": "uvx", "args": _ARGS}}})
    claude_cfg.write_text(before, encoding="utf-8")

    first = install.install_mcp_clients()
    written = claude_cfg.read_text(encoding="utf-8")
    second = install.install_mcp_clients()

    assert first.status == "OK" and "installed, backup written" in first.detail
    assert json.loads(written)["mcpServers"]["fl-studio"]["command"] == _UVX
    assert second.status == "OK" and "(already current)" in second.detail
    assert claude_cfg.read_text(encoding="utf-8") == written
    assert claude_cfg.with_name("claude_desktop_config.json.bak").read_text(encoding="utf-8") == before


def test_reinstall_preserves_user_env_enabled_timeout_across_json_toml_and_opencode(client_home):
    trial_env = {"FLMCP_FL_LICENSE": "trial"}
    claude_cfg = client_home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    code_cfg = client_home / ".claude.json"
    agy_cfg = client_home / ".gemini" / "config" / "mcp_config.json"
    codex_cfg = client_home / ".codex" / "config.toml"
    opencode_cfg = client_home / ".config" / "opencode" / "opencode.json"

    claude_before = json.dumps({"mcpServers": {"fl-studio": {"command": "uvx", "args": _ARGS, "env": trial_env}}})
    codex_before = (
        '[mcp_servers.fl-studio]\ncommand = "uvx"\nargs = ["--python", "3.11", "fl-studio-agent"]\n'
        'enabled = false\nenv = { FLMCP_FL_LICENSE = "trial" }\n'
    )
    for path, content in (
        (claude_cfg, claude_before),
        (code_cfg, json.dumps({"mcpServers": {"fl-studio": {"command": "/old/uvx", "args": [], "env": trial_env}}})),
        (agy_cfg, json.dumps({"mcpServers": {"fl-studio": {"command": "uvx", "args": _ARGS, "env": trial_env, "disabled": True}}})),
        (codex_cfg, codex_before),
        (
            opencode_cfg,
            json.dumps({
                "mcp": {
                    "servers": {"type": "local", "command": ["npx", "other"], "enabled": True},
                    "fl-studio": {"type": "local", "command": ["uvx", *_ARGS], "enabled": False, "timeout": 600000, "environment": trial_env},
                }
            }),
        ),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    first = install.install_mcp_clients()
    snapshots = {p: p.read_text(encoding="utf-8") for p in (claude_cfg, code_cfg, agy_cfg, codex_cfg, opencode_cfg)}
    second = install.install_mcp_clients()

    assert first.status == "OK" and first.detail.count("installed, backup written") == 5
    assert second.status == "OK" and second.detail.count("(already current)") == 5
    assert {p: p.read_text(encoding="utf-8") for p in snapshots} == snapshots
    assert claude_cfg.with_name("claude_desktop_config.json.bak").read_text(encoding="utf-8") == claude_before
    assert codex_cfg.with_name("config.toml.bak").read_text(encoding="utf-8") == codex_before
    assert json.loads(snapshots[claude_cfg])["mcpServers"]["fl-studio"] == {"command": _UVX, "args": _ARGS, "env": trial_env}
    assert json.loads(snapshots[code_cfg])["mcpServers"]["fl-studio"] == {"type": "stdio", "command": _UVX, "args": _ARGS, "env": trial_env}
    assert json.loads(snapshots[agy_cfg])["mcpServers"]["fl-studio"] == {"command": _UVX, "args": _ARGS, "env": trial_env, "disabled": True}
    assert tomllib.loads(snapshots[codex_cfg])["mcp_servers"]["fl-studio"] == {"command": _UVX, "args": _ARGS, "enabled": False, "env": trial_env}
    assert json.loads(snapshots[opencode_cfg])["mcp"] == {
        "servers": {"type": "local", "command": ["npx", "other"], "enabled": True},
        "fl-studio": {"type": "local", "command": [_UVX, *_ARGS], "enabled": False, "timeout": 600000, "environment": trial_env},
    }


def test_codex_preserves_subtable_env_section_without_duplicate_key(client_home):
    codex_cfg = client_home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir()
    codex_cfg.write_text(
        "lit = '''\n[mcp_servers.fl-studio]\n'''\n"
        "nested = [\n  ['x'],\n]\n\n"
        "[mcp_servers.'fl-studio']\ncommand = \"uvx\"\nargs = []\nenabled = false\n\n"
        "[mcp_servers.fl-studio.env]\nFLMCP_FL_LICENSE = \"trial\"\n",
        encoding="utf-8",
    )

    first = install.install_mcp_clients()
    second = install.install_mcp_clients()

    assert first.status == "OK" and second.status == "OK" and "(already current)" in second.detail
    parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert parsed["lit"] == "[mcp_servers.fl-studio]\n"
    assert parsed["nested"] == [["x"]]
    assert parsed["mcp_servers"]["fl-studio"] == {
        "command": _UVX, "args": _ARGS, "enabled": False, "env": {"FLMCP_FL_LICENSE": "trial"},
    }


def test_falls_back_to_uvx_when_not_found_on_path(client_home, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda _cmd: None)
    cursor_dir = client_home / ".cursor"
    cursor_dir.mkdir()

    step = install.install_mcp_clients()

    assert step.status == "OK"
    assert json.loads((cursor_dir / "mcp.json").read_text(encoding="utf-8")) == {
        "mcpServers": {"fl-studio": {"command": "uvx", "args": _ARGS}}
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


def test_platform_client_paths_match_macos_and_windows_and_stay_isolated_under_home(tmp_path, monkeypatch):
    monkeypatch.setattr(install.sys, "platform", "darwin")
    mac_specs = _REAL_CLIENT_CONFIGS(tmp_path, env={})
    assert [(s.label, s.path, s.root_key, s.fmt, s.with_stdio_type) for s in mac_specs] == [
        (
            "Claude Desktop",
            tmp_path / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
            "mcpServers",
            "json",
            False,
        ),
        ("Claude Code", tmp_path / ".claude.json", "mcpServers", "json", True),
        ("Codex", tmp_path / ".codex" / "config.toml", "mcp_servers", "toml", False),
        ("Antigravity", tmp_path / ".gemini" / "config" / "mcp_config.json", "mcpServers", "json", False),
        ("OpenCode", tmp_path / ".config" / "opencode" / "opencode.json", "mcp", "opencode", False),
        ("Cursor", tmp_path / ".cursor" / "mcp.json", "mcpServers", "json", False),
        (
            "VS Code",
            tmp_path / "Library" / "Application Support" / "Code" / "User" / "mcp.json",
            "servers",
            "json",
            True,
        ),
        ("Windsurf", tmp_path / ".codeium" / "windsurf" / "mcp_config.json", "mcpServers", "json", False),
    ]
    for spec in mac_specs:
        assert spec.path.is_relative_to(tmp_path)
        assert spec.detect_dir.is_relative_to(tmp_path)

    monkeypatch.setattr(install.sys, "platform", "win32")
    appdata = tmp_path / "CustomRoaming"
    win_custom = _REAL_CLIENT_CONFIGS(tmp_path, env={"APPDATA": str(appdata)})
    assert [(s.label, s.path) for s in win_custom] == [
        ("Claude Desktop", appdata / "Claude" / "claude_desktop_config.json"),
        ("Claude Code", tmp_path / ".claude.json"),
        ("Codex", tmp_path / ".codex" / "config.toml"),
        ("Antigravity", tmp_path / ".gemini" / "config" / "mcp_config.json"),
        ("OpenCode", tmp_path / ".config" / "opencode" / "opencode.json"),
        ("Cursor", tmp_path / ".cursor" / "mcp.json"),
        ("VS Code", appdata / "Code" / "User" / "mcp.json"),
        ("Windsurf", tmp_path / ".codeium" / "windsurf" / "mcp_config.json"),
    ]

    win_default = _REAL_CLIENT_CONFIGS(tmp_path, env={})
    assert [(s.label, s.path) for s in win_default] == [
        ("Claude Desktop", tmp_path / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"),
        ("Claude Code", tmp_path / ".claude.json"),
        ("Codex", tmp_path / ".codex" / "config.toml"),
        ("Antigravity", tmp_path / ".gemini" / "config" / "mcp_config.json"),
        ("OpenCode", tmp_path / ".config" / "opencode" / "opencode.json"),
        ("Cursor", tmp_path / ".cursor" / "mcp.json"),
        ("VS Code", tmp_path / "AppData" / "Roaming" / "Code" / "User" / "mcp.json"),
        ("Windsurf", tmp_path / ".codeium" / "windsurf" / "mcp_config.json"),
    ]
    for spec in win_default:
        assert spec.path.is_relative_to(tmp_path)
        assert spec.detect_dir.is_relative_to(tmp_path)


def test_setup_replaces_a_version_pin_and_keeps_the_rest(tmp_path):
    """What docs/design-decisions.md says of the plain setup, which nobody has decided should stay so."""
    path = tmp_path / "mcp.json"
    before = json.dumps({"mcpServers": {"other": {"command": "npx"},
                                        "fl-studio": {"command": "uvx", "args": ["fl-studio-agent==0.1.52"], "env": {"A": "b"}}}})
    path.write_text(before, encoding="utf-8")
    kind, _ = install._install_one_mcp_client(install.McpClientSpec("App", path, tmp_path), _UVX)
    assert kind == "ok"
    assert json.loads(path.read_text(encoding="utf-8")) == {"mcpServers": {
        "other": {"command": "npx"}, "fl-studio": {"command": _UVX, "args": _ARGS, "env": {"A": "b"}}}}
    assert (tmp_path / "mcp.json.bak").read_text(encoding="utf-8") == before


def test_no_clients_flag_skips_client_step(tmp_path, monkeypatch, capsys, setup_host):
    settings = tmp_path / "Settings"
    (settings / "Piano roll scripts").mkdir(parents=True)
    monkeypatch.setattr(install, "fl_settings_dirs", lambda: [settings])
    monkeypatch.setattr(install, "piano_roll_scripts_dir", lambda: settings / "Piano roll scripts")
    monkeypatch.setattr(install, "configure_midi", lambda majors: install.InstallStep(status="OK", detail="configured"))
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


def test_an_interrupted_settings_write_leaves_the_old_file(client_home, monkeypatch):
    """Issue #487: setup wrote over the file in place, so stopping it left a cut file."""
    codex_dir = client_home / ".codex"
    codex_dir.mkdir()
    codex_cfg = codex_dir / "config.toml"
    original = 'model = "mine"\n'
    codex_cfg.write_text(original, encoding="utf-8")

    def disk_full(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(install.os, "fsync", disk_full)
    step = install.install_mcp_clients()

    assert step.status == "WARN" and "No space left" in step.detail
    assert codex_cfg.read_text(encoding="utf-8") == original
    assert list(codex_dir.iterdir()) == [codex_cfg]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows needs a privilege to link, and has no file modes")
def test_a_linked_settings_file_stays_a_link_and_keeps_its_mode(client_home):
    codex_dir = client_home / ".codex"
    codex_dir.mkdir()
    dotfile = client_home / "codex.toml"
    dotfile.write_text('model = "mine"\n', encoding="utf-8")
    dotfile.chmod(0o640)
    codex_cfg = codex_dir / "config.toml"
    codex_cfg.symlink_to(dotfile)

    assert install.install_mcp_clients().status == "OK"

    assert codex_cfg.is_symlink() and "fl-studio" in dotfile.read_text(encoding="utf-8")
    assert dotfile.stat().st_mode & 0o777 == 0o640
    assert codex_cfg.with_name("config.toml.bak").read_text(encoding="utf-8") == 'model = "mine"\n'


@pytest.mark.parametrize("existing", [True, False])
def test_setup_keeps_settings_saved_while_it_stages_the_update(client_home, monkeypatch, existing):
    config = client_home / ".cursor/mcp.json"
    config.parent.mkdir()
    if existing:
        config.write_bytes(b'{"other": 1}\r\n')
    saved = b'{"other": 2}\r\n'
    sync = install.os.fsync

    def concurrent_save(fd):
        sync(fd)
        if not existing or config.with_name("mcp.json.bak").exists():
            config.write_bytes(saved)

    monkeypatch.setattr(install.os, "fsync", concurrent_save)
    step = install.install_mcp_clients()

    assert config.read_bytes() == saved
    assert step.status == "WARN" and "changed" in step.detail
    if existing:
        assert config.with_name("mcp.json.bak").read_bytes() == b'{"other": 1}\r\n'


@pytest.mark.skipif(sys.platform == "win32", reason="Windows needs a privilege to link")
def test_setup_does_not_follow_a_retargeted_settings_link(client_home, monkeypatch):
    config = client_home / ".codex/config.toml"
    config.parent.mkdir()
    first, second = client_home / "first", client_home / "second"
    first.write_bytes(b"")
    second.write_bytes(b"")
    config.symlink_to(first)
    render = install._upsert_toml_server

    def switch(*args):
        config.unlink()
        config.symlink_to(second)
        return render(*args)

    monkeypatch.setattr(install, "_upsert_toml_server", switch)
    assert install.install_mcp_clients().status == "WARN"
    assert config.resolve() == second and first.read_bytes() == second.read_bytes() == b""
