"""Tests for the root one-command POSIX installer (install.sh)."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

INSTALL_SH = Path(__file__).resolve().parents[2] / "install.sh"


def _write_exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nset -eu\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _base_bin(tmp_path: Path, os_name: str = "Darwin") -> Path:
    bin_dir = tmp_path / "bin"
    _write_exe(bin_dir / "uname", f'printf "%s\\n" "{os_name}"')
    # Symlink standard POSIX utilities used by install.sh so PATH can be isolated from host uvx.
    for util in ("sh", "cat", "printf", "mkdir", "chmod"):
        for sys_dir in ("/bin", "/usr/bin"):
            candidate = Path(sys_dir) / util
            if candidate.exists():
                (bin_dir / util).symlink_to(candidate)
                break
    return bin_dir


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh tests run on macOS and Linux")
def test_install_sh_is_executable_and_valid_posix_syntax():
    assert os.access(INSTALL_SH, os.X_OK), "install.sh must be executable (chmod +x)"
    checked = subprocess.run(["sh", "-n", str(INSTALL_SH)], capture_output=True, text=True, check=False)
    assert checked.returncode == 0, checked.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh tests run on macOS and Linux")
def test_install_sh_runs_uvx_with_forwarded_args_and_prints_finish_steps(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = _base_bin(tmp_path, "Darwin")
    recorded = tmp_path / "uvx-args.txt"
    _write_exe(bin_dir / "uvx", f'printf "%s\\n" "$@" > "{recorded}"')

    res = subprocess.run(
        ["sh", str(INSTALL_SH), "--no-bridge"],
        env={"HOME": str(home), "PATH": str(bin_dir)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert res.returncode == 0, res.stderr
    assert recorded.read_text(encoding="utf-8").splitlines() == [
        "--python",
        "3.12",
        "--from",
        "fl-studio-agent@latest",
        "fl-mcp-install",
        "--no-bridge",
    ]
    assert f'open "{home}/Documents/Image-Line/FL Studio/Projects/FLMCP Agent.flp"' in res.stdout
    assert "Claude Desktop, Claude Code, Codex, Antigravity, OpenCode, Cursor, VS Code, or Windsurf" in res.stdout


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh tests run on macOS and Linux")
def test_install_sh_discovers_uvx_in_local_bin_without_curl(tmp_path):
    home = tmp_path / "home"
    bin_dir = _base_bin(tmp_path, "Darwin")
    recorded = tmp_path / "local-uvx.txt"
    _write_exe(home / ".local" / "bin" / "uvx", f'printf "%s|%s\\n" "$PATH" "$*" > "{recorded}"')
    _write_exe(bin_dir / "curl", "exit 99")

    res = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), "--json"],
        env={"HOME": str(home), "PATH": str(bin_dir)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert res.returncode == 0, res.stderr
    path_seen, args_seen = recorded.read_text(encoding="utf-8").strip().split("|", 1)
    assert str(home / ".local" / "bin") in path_seen.split(":")
    assert args_seen == "--python 3.12 --from fl-studio-agent@latest fl-mcp-install --json"
    assert res.stdout == ""


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh tests run on macOS and Linux")
def test_install_sh_bootstraps_uv_when_missing(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = _base_bin(tmp_path, "Darwin")
    recorded = tmp_path / "uvx-path.txt"
    # Fake curl prints a shell snippet that installs uvx into $HOME/.local/bin, just like astral.sh/uv/install.sh.
    uvx_target = home / ".local" / "bin" / "uvx"
    _write_exe(
        bin_dir / "curl",
        f"""cat <<'BOOTSTRAP'
mkdir -p "{uvx_target.parent}"
cat > "{uvx_target}" <<'INNER'
#!/bin/sh
printf "%s|%s\\n" "$PATH" "$*" > "{recorded}"
INNER
chmod +x "{uvx_target}"
BOOTSTRAP""",
    )

    # Also test piped stdin (`curl ... | sh` with zero positional args).
    res = subprocess.run(
        ["sh"],
        input=INSTALL_SH.read_text(encoding="utf-8"),
        env={"HOME": str(home), "PATH": str(bin_dir)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert res.returncode == 0, res.stderr
    path_seen, args_seen = recorded.read_text(encoding="utf-8").strip().split("|", 1)
    assert str(home / ".local" / "bin") in path_seen.split(":")
    assert args_seen == "--python 3.12 --from fl-studio-agent@latest fl-mcp-install"


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh tests run on macOS and Linux")
def test_install_sh_prints_powershell_instructions_on_git_bash_and_rejects_linux(tmp_path):
    home = tmp_path / "home"
    home.mkdir()

    mingw_bin = _base_bin(tmp_path / "mingw", "MINGW64_NT-10.0")
    mingw = subprocess.run(
        ["sh", str(INSTALL_SH)],
        env={"HOME": str(home), "PATH": str(mingw_bin)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert mingw.returncode == 0
    assert "irm https://astral.sh/uv/install.ps1 | iex" in mingw.stdout
    assert "uvx --python 3.12 --from fl-studio-agent@latest fl-mcp-install" in mingw.stdout

    linux_bin = _base_bin(tmp_path / "linux", "Linux")
    linux = subprocess.run(
        ["sh", str(INSTALL_SH)],
        env={"HOME": str(home), "PATH": str(linux_bin)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert linux.returncode == 1
    assert "macOS or Windows" in linux.stderr
