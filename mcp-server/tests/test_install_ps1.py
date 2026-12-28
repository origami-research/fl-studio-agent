"""Tests for the root one-command Windows PowerShell bootstrap (install.ps1) and install surfaces."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL_PS1 = ROOT / "install.ps1"
PROVISION_PS1 = ROOT / "scripts" / "windows" / "provision.ps1"
ALLOWLIST = ROOT / "docs" / "oss" / "public-allowlist.txt"
INSTALL_LINKS = ROOT / "scripts" / "install_links.py"

EXPECTED_ONE_LINER = "irm https://raw.githubusercontent.com/origami-research/fl-studio-agent/main/install.ps1 | iex"


def test_install_ps1_is_in_public_allowlist_next_to_install_sh():
    entries = [
        line.strip()
        for line in ALLOWLIST.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert "install.ps1" in entries
    ps1_idx = entries.index("install.ps1")
    sh_idx = entries.index("install.sh")
    assert sh_idx == ps1_idx + 1


def test_generated_install_surfaces_are_current_and_carry_windows_one_liner():
    checked = subprocess.run(
        [sys.executable, str(INSTALL_LINKS), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr
    for rel in ("README.md", "mcp-server/README.md", "mcpb/manifest.json", "SETUP.md", "install.sh"):
        content = (ROOT / rel).read_text(encoding="utf-8")
        assert EXPECTED_ONE_LINER in content, f"{rel} missing Windows bootstrap command"


def test_install_ps1_is_powershell_5_1_compatible_and_pins_loopmidi_sha256():
    text = INSTALL_PS1.read_text(encoding="utf-8")
    provision = PROVISION_PS1.read_text(encoding="utf-8")

    # Pure ASCII ensures Windows PowerShell 5.1 reads the script identically with or without a UTF-8 BOM.
    assert text.isascii(), "install.ps1 must stay pure ASCII for Windows PowerShell 5.1 compatibility"
    assert "Set-StrictMode -Version Latest" in text
    assert "$ErrorActionPreference = 'Stop'" in text

    # Forbid PowerShell 7-only syntax operators that fail to parse in Windows PowerShell 5.1.
    for ps7_pattern in (r"\?\?", r"\?\.", r"&&", r"\|\|"):
        assert re.search(ps7_pattern, text) is None, f"PS 7-only operator {ps7_pattern} found in install.ps1"

    # Must match the exact loopMIDI URL and SHA-256 pin from scripts/windows/provision.ps1.
    url_match = re.search(r"\$LoopMidiZipUrl\s*=\s*'([^']+)'", provision)
    sha_match = re.search(r"\$LoopMidiZipSha256\s*=\s*'([0-9A-Fa-f]{64})'", provision)
    assert url_match and sha_match
    assert f"$LoopMidiZipUrl = '{url_match.group(1)}'" in text
    assert f"$LoopMidiZipSha256 = '{sha_match.group(1)}'" in text


def test_install_ps1_enforces_elevation_fl_closed_nondestructive_ports_and_uvx_forwarding():
    text = INSTALL_PS1.read_text(encoding="utf-8")

    # 1. Windows OS check & elevation with self-contained ScriptBlock -> temp .ps1 (works for irm | iex and file).
    assert "$env:OS -ne 'Windows_NT'" in text
    assert "[Security.Principal.WindowsBuiltInRole]::Administrator" in text
    assert "[switch]$NoElevate" in text
    assert "$MyInvocation.MyCommand.ScriptBlock.ToString()" in text
    assert "-Verb RunAs" in text

    # 2. FL Studio closed check with optional -StopFL override.
    assert "[switch]$StopFL" in text
    assert "Get-Process -Name 'FL64'" in text

    # 3. uv / uvx discovery and bootstrap.
    assert "https://astral.sh/uv/install.ps1" in text
    assert ".local\\bin" in text
    assert ".cargo\\bin" in text

    # 4. loopMIDI silent install, non-destructive HKCU Ports setup, autostart, and minimized restart.
    assert "${env:ProgramFiles(x86)}" in text and "$env:ProgramFiles" in text
    assert "'/quiet', '/norestart'" in text
    assert "@(0, 3010)" in text
    assert r"HKCU:\Software\Tobias Erichsen\loopMIDI\Ports" in text
    assert "'FLMCP Req'" in text and "'FLMCP Res'" in text
    assert "SysexSize" in text and "CommandTreshhold" in text and "TreshholdDuration" in text
    # Must never wipe HKCU:\...\loopMIDI or HKCU:\...\Ports (user's existing ports must survive).
    assert re.search(r"Remove-Item[^\r\n]*loopMIDI", text, re.IGNORECASE) is None
    assert re.search(r"Clear-ItemProperty[^\r\n]*Ports", text, re.IGNORECASE) is None
    assert r"HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" in text
    assert "-WindowStyle Minimized" in text

    # 5. Forwards remaining arguments to fl-mcp-install and propagates exit code.
    assert text.count("[string]$Package = 'fl-studio-agent@latest'") == 2
    assert "'--python', '3.12', '--from', $Package, 'fl-mcp-install'" in text
    assert "ValueFromRemainingArguments = $true" in text
    assert "$LASTEXITCODE" in text


def test_install_ps1_returns_only_the_exit_code_from_its_bootstrap_block():
    # The block's caller casts its whole output stream to [int], so every child whose output
    # would otherwise join that stream must send it to the host.
    lines = [line.strip() for line in INSTALL_PS1.read_text(encoding="utf-8").splitlines()]
    uvx_runs = [i for i, line in enumerate(lines) if line.startswith("& $uvxExe @uvxArgs")]
    assert len(uvx_runs) == 2
    logged, console = uvx_runs
    assert lines[logged].endswith("| ForEach-Object {") and lines[logged + 1] == 'Write-Notice "$_"'
    assert lines[console].endswith("| Out-Host")
    assert [line for line in lines if "| Invoke-Expression" in line] == [
        "Invoke-RestMethod -Uri $UvInstallUrl | Invoke-Expression | Out-Host"
    ]
