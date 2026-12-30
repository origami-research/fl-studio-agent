r"""Install FL Studio MCP into FL's user settings, with no FL UI required.

``fl-mcp-install`` is the one FL-side setup command. Every step is idempotent:
it reports ``installed`` when it changed something and ``already current`` when
it found the file already right, so rerunning it after an upgrade is the fix
for a stale controller. Done with FL closed:
  1. the agent project            -> <FL user data>/Projects/FLMCP Agent.flp (only if missing)
  2. the piano-roll script FL MCP used to install is removed, if unchanged
  3. the controller script        -> Settings/Hardware/FLMCP/ (committed last)
  4. the MIDI controller assignment (input+output ports) and the FL options the
     engine depends on (FL_OPTIONS) -> FL's registry: reg.xml on macOS,
     HKCU\Software\Image-Line\FL Studio <N> on Windows
  5. Windows only: the two loopMIDI ports the controller talks over must exist
     (macOS needs nothing: the server opens virtual ports itself)
  6. the native Bridge plugin, which the engine needs for notes and render: the
     prebuilt one from this version's GitHub release, checksum-verified
     (fl/bridge.py); ``--bridge PATH`` installs your own build instead.
     ``--no-bridge`` is for hosts that install their own Bridge build (the
     arena boxes pin theirs by SHA-256 in provision.ps1); it is not a user choice
  7. the CC0 sample packs (VCSL, VSCO 2 CE; NOTICE.md) into the engine's sound
     folder, each file from a pinned upstream commit and checked against its
     SHA-256 (fl/sound_packs.py); fl.sounds lists them
  8. the sound model and the sound index fl.sounds ranks by (LAION's CLAP music
     checkpoint as ONNX, CC0; numbers per FL stock sound, none of FL's audio) and the
     stem model fl.separate splits with (Deezer's Spleeter 4stems as ONNX, MIT), each
     file pinned by SHA-256 (fl/sound_search.py)
  9. MCP clients (Claude Desktop, Claude Code, Codex, Antigravity, OpenCode,
     Cursor, VS Code, and Windsurf, only when already present on this machine;
     ``--no-clients`` skips this step) -> registers ``fl-studio`` with the
     resolved ``uvx`` path so GUI clients do not need the user's shell PATH

FL only loads these from fixed locations under the user's Image-Line data
folder (and the Bridge from inside FL's own install), so they are copied there
rather than referenced in place. The assignment is what removes the last
manual step (assigning the controller in FL's MIDI settings); its fields are
the ones FL writes for a hand assignment.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from fl_mcp import profile
from fl_mcp.controller_version import controller_script_bytes

from . import bridge, sound_packs, sound_search
from .paths import (
    InvalidPreferences,
    LinkedPath,
    bridge_binary_name,
    fl_settings_dirs,
    numba_cache_dir,
    piano_roll_scripts_dir,
    reg_xml_path,
)
from .process import fl_process_running
from .steps import InstallStep

if sys.platform == "win32":
    import winreg

# FL MCP used to install this piano-roll script. Run by hand, it applied queued edits a second time.
RETIRED_SCRIPT = "MCP Write Notes.pyscript"
RETIRED_SCRIPT_SHA256 = "e3dccb4649927bca35a58a79b9e0436d090eb317bd3194a36f89cfe9832f2bdb"  # every release
CONTROLLER_FILENAME = "device_FLMCP.py"
CONTROLLER_SUBDIR = "FLMCP"  # under Settings/Hardware/


# The controller assignment FL's registry expects. ScriptFolder must match the
# controller script's `# name=` header (FL keys the device by that name).
REQ_PORT_NAME = "FLMCP Req"
RES_PORT_NAME = "FLMCP Res"
SCRIPT_NAME = "FLMCP Bridge Script"
CONTROL_PORT = 1  # any matching int; input and output must agree
MCP_SERVER_KEY = "fl-studio"
MCP_SERVER_ARGS = ["--python", "3.12", "fl-studio-agent"]
OPENCODE_TIMEOUT_MS = 300_000


@dataclass(frozen=True)
class McpClientSpec:
    label: str
    path: Path
    detect_dir: Path
    also_if_file: bool = False
    fmt: Literal["json", "toml", "opencode"] = "json"
    root_key: str = "mcpServers"
    with_stdio_type: bool = False

    def is_present(self) -> bool:
        return self.detect_dir.is_dir() or (self.also_if_file and self.path.is_file())

    def server_entry(
        self, uvx_cmd: str, existing: Mapping[str, object] | None = None, *, opencode_v2: bool = False
    ) -> dict[str, object]:
        prior = dict(existing) if isinstance(existing, Mapping) else {}
        if self.fmt == "opencode":
            owned: dict[str, object] = {"type": "local", "command": [uvx_cmd, *MCP_SERVER_ARGS]}
            defaults: dict[str, object] = {} if opencode_v2 else {"enabled": True, "timeout": OPENCODE_TIMEOUT_MS}
        else:
            owned = {"command": uvx_cmd, "args": list(MCP_SERVER_ARGS)}
            if self.with_stdio_type:
                owned = {"type": "stdio", **owned}
            defaults = {}
        return {**owned, **{k: v for k, v in {**defaults, **prior}.items() if k not in owned}}


def mcp_client_configs(home: Path | None = None, *, env: Mapping[str, str] | None = None) -> list[McpClientSpec]:
    """MCP client config files, touched only when the client is already present on disk."""
    base = Path.home() if home is None else home
    environ = os.environ if env is None else env
    app_support: Path | None = None
    if sys.platform == "darwin":
        app_support = base / "Library" / "Application Support"
    elif sys.platform == "win32":
        appdata = environ.get("APPDATA")
        app_support = Path(appdata) if appdata else base / "AppData" / "Roaming"

    configs: list[McpClientSpec] = []
    if app_support is not None:
        claude_dir = app_support / "Claude"
        configs.append(McpClientSpec("Claude Desktop", claude_dir / "claude_desktop_config.json", claude_dir))
    configs.extend((
        McpClientSpec("Claude Code", base / ".claude.json", base / ".claude", also_if_file=True, with_stdio_type=True),
        McpClientSpec("Codex", base / ".codex" / "config.toml", base / ".codex", fmt="toml", root_key="mcp_servers"),
        McpClientSpec("Antigravity", base / ".gemini" / "config" / "mcp_config.json", base / ".gemini"),
        McpClientSpec(
            "OpenCode", base / ".config" / "opencode" / "opencode.json", base / ".config" / "opencode",
            fmt="opencode", root_key="mcp",
        ),
        McpClientSpec("Cursor", base / ".cursor" / "mcp.json", base / ".cursor"),
    ))
    if app_support is not None:
        vscode_dir = app_support / "Code" / "User"
        configs.append(
            McpClientSpec("VS Code", vscode_dir / "mcp.json", vscode_dir, root_key="servers", with_stdio_type=True)
        )
    windsurf_dir = base / ".codeium" / "windsurf"
    configs.append(McpClientSpec("Windsurf", windsurf_dir / "mcp_config.json", windsurf_dir))
    return configs


def _toml_ok(text: str) -> bool:
    with contextlib.suppress(tomllib.TOMLDecodeError):
        tomllib.loads(text)
        return True
    return False


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def _toml_value(val: object) -> str:
    if isinstance(val, float) and (val != val or val in (float("inf"), float("-inf"))):
        return str(val)
    if isinstance(val, bool | int | float | str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, list):
        return f"[{', '.join(_toml_value(item) for item in val)}]"
    if isinstance(val, Mapping):
        return "{ " + ", ".join(f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in val.items()) + " }" if val else "{}"
    return str(val.isoformat()) if hasattr(val, "isoformat") else json.dumps(str(val), ensure_ascii=False)


def _upsert_toml_server(raw: str, root_key: str, server_key: str, entry: Mapping[str, object]) -> str:
    lines = raw.splitlines()
    parsed = [
        (i, tomllib.loads(s).get(root_key, {}).get(server_key))
        for i, line in enumerate(lines)
        if (s := line.lstrip(" \t")).startswith("[") and _toml_ok("\n".join(lines[:i]))
    ]
    subkeys = {next(iter(srv)) for _, srv in parsed if isinstance(srv, dict) and srv} - {"command", "args"}
    block = [
        f"[{_toml_key(root_key)}.{_toml_key(server_key)}]",
        *(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in entry.items() if k not in subkeys),
    ]
    if not raw.strip():
        return "\n".join(block) + "\n"
    for pos, (start, srv) in enumerate(parsed):
        if srv != {}:
            continue
        end = parsed[pos + 1][0] if pos + 1 < len(parsed) else len(lines)
        while end > start + 1 and lines[end - 1].lstrip(" \t")[:1] in ("", "#") and _toml_ok("\n".join(lines[start : end - 1])):
            end -= 1
        return "\n".join([*lines[:start], *block, *lines[end:]]) + "\n"
    return raw.rstrip("\r\n") + "\n\n" + "\n".join(block) + "\n"


def _is_opencode_v2(root_map: Mapping[str, object]) -> bool:
    sv = root_map.get("servers")
    return isinstance(sv, dict) and not ({"type", "command", "url"} & sv.keys())


def _read_client_config(spec: McpClientSpec) -> tuple[str, dict]:
    """A client's settings file and what it says. ValueError: not the shape this client writes."""
    try:
        raw = spec.path.read_bytes().decode("utf-8")  # Keep exact line endings for backup and comparison.
        doc = tomllib.loads(raw) if spec.fmt == "toml" else json.loads(raw)
    except (OSError, tomllib.TOMLDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not parse ({exc})") from exc
    if not isinstance(doc, dict) or (spec.root_key in doc and not isinstance(doc[spec.root_key], dict)):
        raise ValueError(f"expected {spec.root_key} map")
    if spec.fmt == "opencode" and not isinstance(doc.get(spec.root_key, {}).get("servers", {}), dict):
        raise ValueError(f"expected {spec.root_key}.servers map")
    return raw, doc


def _client_servers(spec: McpClientSpec, doc: Mapping[str, object]) -> tuple[dict, bool, dict]:
    """The root map, whether it is OpenCode's v2 shape, and the map of server entries."""
    root_map = doc.get(spec.root_key) or {}
    opencode_v2 = spec.fmt == "opencode" and _is_opencode_v2(root_map)
    return root_map, opencode_v2, root_map["servers"] if opencode_v2 else root_map


def _install_one_mcp_client(spec: McpClientSpec, uvx_cmd: str) -> tuple[Literal["ok", "warn", "fail"], str]:
    path = spec.path
    try:
        target = path.resolve()
    except (OSError, RuntimeError) as exc:
        return "warn", f"{spec.label} ({path}): cannot resolve settings ({exc})"
    existed = path.is_file()
    raw, doc = "", {}
    if existed:
        try:
            raw, doc = _read_client_config(spec)
        except UnicodeDecodeError:
            raise  # not a settings problem this function reports
        except ValueError as exc:
            return "warn", f"{spec.label} ({path}): {exc}; left untouched"
    elif path.exists():
        return "warn", f"{spec.label} ({path}): not a regular file; left untouched"

    root_map, opencode_v2, servers = _client_servers(spec, doc)
    existing = servers.get(MCP_SERVER_KEY)
    entry = spec.server_entry(uvx_cmd, existing if isinstance(existing, dict) else None, opencode_v2=opencode_v2)
    if existing == entry:
        return "ok", f"{spec.label}: {path} (already current)"

    if spec.fmt == "toml":
        rendered = _upsert_toml_server(raw, spec.root_key, MCP_SERVER_KEY, entry)
        try:
            tomllib.loads(rendered)
        except tomllib.TOMLDecodeError as exc:
            return "warn", f"{spec.label} ({path}): could not update {MCP_SERVER_KEY} table ({exc}); left untouched"
    else:
        next_servers = {**servers, MCP_SERVER_KEY: entry}
        next_root = {**root_map, "servers": next_servers} if opencode_v2 else next_servers
        rendered = json.dumps({**doc, spec.root_key: next_root}, indent=2) + "\n"

    try:
        _rewrite(path, target, raw.encode("utf-8") if existed else None, rendered)
        readback = path.read_text(encoding="utf-8")
        stored = tomllib.loads(readback) if spec.fmt == "toml" else json.loads(readback)
    except OSError as exc:
        return "warn", f"{spec.label} ({path}): could not write ({exc})"

    stored_root = stored.get(spec.root_key, {})
    stored_servers = stored_root.get("servers", {}) if opencode_v2 else stored_root
    if stored_servers.get(MCP_SERVER_KEY) != entry:
        return "fail", f"{path} did not read back the {MCP_SERVER_KEY} entry"
    return "ok", f"{spec.label}: {path} ({'installed, backup written' if existed else 'installed'})"


def install_mcp_clients() -> InstallStep:
    """Register ``fl-studio`` in every detected MCP client (Claude Desktop,
    Claude Code, Codex, Antigravity, OpenCode, Cursor, VS Code, Windsurf).

    Uses the full path ``shutil.which("uvx")`` resolves so GUI apps (which do not
    inherit shell PATH) never fail with ``spawn uvx ENOENT``. Preserves all other
    keys, comments, and servers, writes a ``.bak`` before changing an existing file,
    and returns WARN without touching a file whose JSON or TOML is unreadable.
    """
    present = [spec for spec in mcp_client_configs() if spec.is_present()]
    if not present:
        return InstallStep(status="OK", detail="no MCP clients found (skipped)")
    uvx_cmd = shutil.which("uvx") or "uvx"
    notes: list[str] = []
    warnings: list[str] = []
    for spec in present:
        kind, message = _install_one_mcp_client(spec, uvx_cmd)
        if kind == "fail":
            return InstallStep(status="FAIL", detail=message)
        if kind == "warn":
            warnings.append(message)
        else:
            notes.append(message)
    if warnings:
        return _warn("; ".join([*warnings, *notes]))
    return InstallStep(status="OK", detail="; ".join(notes))


def _ok(where: str) -> InstallStep:
    return InstallStep(status="OK", detail=f"controller assigned to {REQ_PORT_NAME}/{RES_PORT_NAME} port {CONTROL_PORT} ({where})")


def _warn(detail: str) -> InstallStep:
    return InstallStep(status="WARN", detail=detail)


def _rewrite(path: Path, target: Path, before: bytes | None, text: str) -> None:
    """Back up and replace only the settings we read. Keep dotfile links intact."""
    def verify() -> None:
        if path.resolve() != target or (target.read_bytes() if target.is_file() else None) != before:
            raise OSError("Settings changed during setup. Rerun fl-mcp-install.")

    if before is not None:
        _place(path.with_name(f"{path.name}.bak"), before, verify=verify)
    data = text.replace("\r\n", "\n").replace("\n", os.linesep).encode("utf-8")
    _place(target, data, verify=verify)


def _restore_device(dest: Path, staged: os.stat_result, data: bytes, before: bytes | None) -> None:
    """Undo only our own swap. A failed rename or a concurrent edit is not ours to replace."""
    from .device_plan import _read

    def verify() -> None:
        if fl_process_running() or not os.path.samestat(staged, dest.lstat()) or _read(dest) != data:
            raise OSError(f"Cannot safely restore {dest}. Close FL Studio and rerun fl-mcp-install.")

    if _read(dest) == before:
        return
    verify()
    if before is None:
        dest.unlink()
    else:
        _place(dest, before, verify=verify)


def _place(dest: Path, data: bytes, *, verify: Callable[[], None] | None = None,
           undo: contextlib.ExitStack | None = None) -> InstallStep:
    """Publish a complete, read-back file. Never truncate one that is in use."""
    before = dest.read_bytes() if dest.is_file() else None
    if before == data:
        return InstallStep(status="OK", detail=f"{dest} (already current)")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as cleanup:
        with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".tmp", delete=False) as temp:
            staged = Path(temp.name)
            cleanup.callback(staged.unlink, missing_ok=True)
            if dest.is_file():
                staged.chmod(dest.stat().st_mode)  # a new temporary file is private to its owner
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        # Close before replacement on Windows. No fallible cleanup after the swap.
        if staged.read_bytes() != data:
            raise OSError(f"Could not verify the new copy of {dest}")
        if verify:
            verify()
        if undo is not None:
            # Register before rename so an interrupt immediately after it is recoverable too.
            undo.callback(_restore_device, dest.resolve(), staged.stat(), data, before)
        staged.replace(dest)
        cleanup.pop_all()
        if undo is not None and dest.read_bytes() != data:
            raise OSError(f"Could not verify {dest}")
    return InstallStep(status="OK", detail=f"{dest} (installed)")


def remove_retired_script() -> InstallStep:
    """Delete the retired piano-roll script, only if it is byte for byte the one FL MCP installed.
    A script that cannot be read or deleted is a warning: setup does not depend on it."""
    folder = piano_roll_scripts_dir()
    if folder is None:
        return InstallStep(status="OK", detail=f"{RETIRED_SCRIPT} is not installed")
    path = folder / RETIRED_SCRIPT
    try:
        if hashlib.sha256(path.read_bytes()).hexdigest() != RETIRED_SCRIPT_SHA256:
            return _warn(f"Kept {path}: it differs from the script FL MCP installed. "
                         "Running it can repeat an edit, so delete it if you do not need it.")
        path.unlink()
    except FileNotFoundError:
        return InstallStep(status="OK", detail=f"{RETIRED_SCRIPT} is not installed")
    except OSError as exc:
        return _warn(f"Could not remove {path}: {exc.strerror}. "
                     "Running it can repeat an edit, so delete it if it is there.")
    return InstallStep(status="OK", detail=f"Removed {path}, which FL MCP no longer uses")


@dataclass(frozen=True)
class _ControllerTarget:
    path: Path
    previous_sha256: str | None

    def verify(self) -> None:
        if fl_process_running():
            raise OSError("Close FL Studio before changing the controller, then rerun fl-mcp-install.")
        if _controller_target() != self:
            raise OSError("The controller or FL settings changed during installation. Rerun fl-mcp-install.")


class ControllerPlan(InstallStep):
    """An unapplied controller for an owner that commits the engine and script together."""

    path: str
    previous_sha256: str | None
    sha256: str
    script_base64: str


def _controller_target() -> _ControllerTarget:
    roots = list(dict.fromkeys(s for s in fl_settings_dirs() if s.is_dir()))
    if not roots:
        raise FileNotFoundError("Could not find FL Studio's Settings folder; start FL Studio once, then rerun.")
    if len(roots) != 1:
        raise InvalidPreferences("Multiple FL settings folders. Select the user data folder in FL Studio, close it and rerun.")
    settings = roots[0]
    if not settings.is_absolute() or ".." in settings.parts:
        raise InvalidPreferences("FL Studio's Settings folder must be an absolute path without parent references.")
    dest = settings / "Hardware" / CONTROLLER_SUBDIR / CONTROLLER_FILENAME
    for path in (settings.parent, settings, dest.parent.parent, dest.parent, dest):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return _ControllerTarget(dest, None)
        if stat.S_ISLNK(info.st_mode) or (
            hasattr(info, "st_reparse_tag") and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
        ):
            raise LinkedPath(f"Cannot install through a linked controller path at {path}")
        if path != dest and not stat.S_ISDIR(info.st_mode):
            raise OSError(f"Expected a controller folder at {path}")
    if info.st_nlink != 1:
        raise LinkedPath(f"Cannot install through a linked controller file at {dest}")
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"Expected an ordinary unlinked controller file at {dest}")
    return _ControllerTarget(dest, hashlib.sha256(dest.read_bytes()).hexdigest())


def install_controller(target: _ControllerTarget, *, defer: bool,
                       undo: contextlib.ExitStack | None = None) -> InstallStep:
    """A managed update returns bytes to its owner without creating any controller files."""
    data = controller_script_bytes()
    target.verify()
    if defer:
        return ControllerPlan(
            status="OK", detail="Controller prepared for activation. No controller file changed.",
            path=str(target.path), previous_sha256=target.previous_sha256,
            sha256=hashlib.sha256(data).hexdigest(), script_base64=base64.b64encode(data).decode("ascii"),
        )
    return _place(target.path, data, verify=target.verify, undo=undo)


def install_agent_project() -> InstallStep:
    """Create the one project the agent writes into, from the packaged template.
    An existing agent project is the user's work in progress and is kept."""
    from fl_mcp import make_agent_project  # imports the session package; only this step needs it

    target = make_agent_project.destination()
    existed = target.is_file()
    make_agent_project.create()
    return InstallStep(status="OK", detail=f"{target} ({'already present' if existed else 'created'})")


IMAGE_LINE_KEY = r"Software\Image-Line"


class FLRegistry(Protocol):
    """The slice of HKEY_CURRENT_USER the Windows assignment touches."""

    def subkeys(self, path: str) -> list[str]: ...
    def values(self, path: str) -> dict[str, str]: ...
    def set_values(self, path: str, values: Mapping[str, str]) -> None: ...
    def delete_key(self, path: str) -> None: ...


class CurrentUserRegistry:
    """FLRegistry over the real HKEY_CURRENT_USER (Windows only)."""

    def subkeys(self, path: str) -> list[str]:
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path)
        except FileNotFoundError:
            return []
        names: list[str] = []
        with key:
            while True:
                try:
                    names.append(winreg.EnumKey(key, len(names)))
                except OSError:  # ERROR_NO_MORE_ITEMS ends the enumeration
                    return names

    def values(self, path: str) -> dict[str, str]:
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path)
        except FileNotFoundError:
            return {}
        # Setup replaces whole device keys, but owns just the named values in General.
        section = path.removeprefix(IMAGE_LINE_KEY + "\\").partition("\\")[2]
        device = section in WINDOWS_ASSIGNMENT or section == RES_INPUT
        options = {name.casefold() for name in FL_OPTIONS.get(section, {})}
        found: dict[str, str] = {}
        with key:
            while True:
                try:
                    name, data, kind = winreg.EnumValue(key, len(found))
                except OSError:  # ERROR_NO_MORE_ITEMS ends the enumeration
                    return found
                if (device or name.casefold() in options) and (kind != 1 or not isinstance(data, str)):  # REG_SZ
                    raise InvalidPreferences(f"Expected a string in HKCU\\{path} for {name}")
                found[name] = str(data)

    def set_values(self, path: str, values: Mapping[str, str]) -> None:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as key:
            for name, value in values.items():
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)

    def delete_key(self, path: str) -> None:
        """Delete one leaf key (FL's device keys have no subkeys); an absent key is already gone."""
        with contextlib.suppress(FileNotFoundError):
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)


# loopMIDI ports are bidirectional, so FL also lists "FLMCP Req" as an output.
# At startup FL links a scripted input to the same-named output when that
# output has no port, and the script then replies into its own input instead
# of "FLMCP Res", so that output is parked on another port.
PARKED_PORT = CONTROL_PORT + 1

# What FL 2026 itself writes (Type="2" in reg.xml on macOS, REG_SZ on Windows)
# under <FL Studio N>\Devices for a hand assignment.
MACOS_ASSIGNMENT: dict[str, dict[str, str]] = {
    rf"Devices\MIDI input\{REQ_PORT_NAME}": {
        "Type": "-3", "ScriptFolder": SCRIPT_NAME, "IDString": "-", "Port": str(CONTROL_PORT), "Enabled": "1",
    },
    rf"Devices\MIDI output\{RES_PORT_NAME}": {"Port": str(CONTROL_PORT), "IDString": "-"},
}
WINDOWS_ASSIGNMENT: dict[str, dict[str, str]] = {
    **MACOS_ASSIGNMENT,
    rf"Devices\MIDI output\{REQ_PORT_NAME}": {"Port": str(PARKED_PORT), "IDString": "-"},
}


# FL options the engine depends on, as FL stores them under FL Studio <N> (REG_SZ
# on Windows, Type="2" in reg.xml).
# With "Auto switch display filter" on, placing an audio clip switches the channel
# rack to its "Audio clips" group, and FL then selects no channel outside that
# group, so every later note write or sound load fails (live on a box, 2026-12-04).
# With "Enable MIDI output" missing or off, FL sends the controller's replies
# nowhere once it remembers any device without a port, which it does from its first
# session on. FL writes the switch itself on a normal exit, as off when it was
# missing, so an off on Windows is not the user's choice (docs/35).
FL_OPTIONS: dict[str, dict[str, str]] = {
    r"General\StepSeqForm": {"AutoSwitchChanFilter": "0"},
    "General": {"Enable MIDI output": "1"},
}


# macOS asks before overriding an explicit off (_reg_xml_state "midi_disabled").
_MAC_SETTINGS = {**MACOS_ASSIGNMENT, **FL_OPTIONS}


# loopMIDI lists our reply port as an input too. Setup drops what FL keeps there,
# or a controller someone assigned to it by hand would answer as a second one.
RES_INPUT = rf"Devices\MIDI input\{RES_PORT_NAME}"


def fl_settings(section: str, major: int, registry: FLRegistry | None = None) -> dict[str, str]:
    """Read one section of FL Studio ``major``'s settings, e.g. the dismissed questions in RMC.

    FL names its settings by major version alone (26.1 and 26.2 share "FL Studio 26").
    A section FL has not written is empty; settings that cannot be read raise."""
    if registry is None and sys.platform == "darwin":
        node = _fl_xml(ET.parse(reg_xml_path()).getroot(), major)
        target = _xml_subkey(node, section.split("\\")) if node is not None else None
        if target is None:
            return {}
        return {v.attrib["Name"]: v.text or "" for v in target.findall("Value") if "Name" in v.attrib}
    registry = registry if registry is not None else CurrentUserRegistry()
    return registry.values(f"{IMAGE_LINE_KEY}\\FL Studio {major}\\{section}")


def configure_midi_registry(registry: FLRegistry, majors: tuple[int, ...]) -> InstallStep:
    """Validate all roots before the first write. Retry only the entries that still differ."""
    from .device_plan import PlanError, registry_plan

    changes = []
    for major in majors:
        try:
            changes.extend(registry_plan(registry, major))
        except PlanError as exc:
            return _warn(f"FL Studio {major}: {exc}. Close it and rerun fl-mcp-install.")
    for row in changes:
        path, values = row["key"], row["after"]
        if row["before"] == values:
            continue
        try:
            if fl_process_running():
                return _warn(f"Close FL Studio and rerun fl-mcp-install to finish HKCU\\{path}.")
            device = "\\Devices\\" in path
            if device:  # Device keys are ours. FL options share a key with unrelated settings.
                registry.delete_key(path)
            if values is not None:
                registry.set_values(path, values)
            stored = registry.values(path)
            if not device:
                stored = {name: stored.get(name) for name in values}
            if stored != (values or {}):
                return InstallStep(status="FAIL", detail=f"HKCU\\{path} did not read back. Rerun fl-mcp-install.")
        except OSError as exc:
            return InstallStep(status="FAIL", detail=f"HKCU\\{path}: {exc}. Rerun fl-mcp-install.")
    return _ok(", ".join(f"HKCU\\{IMAGE_LINE_KEY}\\FL Studio {major}" for major in majors))


def configure_midi(majors: tuple[int, ...]) -> InstallStep:
    """Assign each installed major once. All Mac versions share one file and backup."""
    from .device_plan import PlanError, _midi_xml, _read

    if fl_process_running():
        return _warn("FL Studio is running; close it before changing its MIDI registry")
    if sys.platform == "win32":
        return configure_midi_registry(CurrentUserRegistry(), majors)
    reg_xml = reg_xml_path()
    original = data = _read(reg_xml)
    for major in majors:
        try:
            data = _midi_xml(data, major)
        except PlanError as exc:
            return _warn(f"FL Studio {major}: {exc}. Close it and rerun fl-mcp-install.")
    where = "reg.xml for " + ", ".join(f"FL Studio {major}" for major in majors)
    if data == original:
        return _ok(f"{where}; already current")

    def verify() -> None:
        if fl_process_running() or _read(reg_xml) != original:
            raise OSError("FL Studio or its preferences changed. Close FL and rerun fl-mcp-install.")

    _place(reg_xml.with_name("reg.xml.bak"), original, verify=verify)
    _place(reg_xml, data, verify=verify)
    if _read(reg_xml) != data:
        return InstallStep(status="FAIL", detail=f"{where} did not read back. Rerun fl-mcp-install.")
    return _ok(f"{where}; backup written")


_REG_XML_TAG = re.compile(r'<Key\s+Name="([^"]*)"\s*(/)?>|</Key>')
_DUP_PORT_RE = re.compile(rf"(?:{re.escape(REQ_PORT_NAME)}|{re.escape(RES_PORT_NAME)}) #\d+")


def _xml_subkey(node: ET.Element, parts: tuple[str, ...] | list[str]) -> ET.Element | None:
    cur: ET.Element | None = node
    for part in parts:
        if cur is None:
            return None
        children = [k for k in cur.findall("Key") if k.get("Name") == part]
        if len(children) > 1:
            raise ValueError(f"Ambiguous FL Studio settings key {part}")
        cur = children[0] if children else None
    return cur


def _fl_xml(xml_root: ET.Element, major: int) -> ET.Element | None:
    matches = xml_root.findall(f'.//Key[@Name="Image-Line"]/Key[@Name="FL Studio {major}"]')
    if matches and len(xml_root.findall(f'.//Key[@Name="FL Studio {major}"]')) != 1:
        raise ValueError(f"Ambiguous FL Studio {major} preferences")
    return matches[0] if matches else None


def _reg_xml_state(text: str, major: int) -> Literal["ok", "stale", "no_fl", "invalid", "midi_disabled"]:
    try:
        fl_node = _fl_xml(ET.fromstring(text), major)
    except ET.ParseError:
        return "invalid"
    if fl_node is None:
        return "no_fl"
    # Check every owned path before returning "stale" for the first missing value.
    sections = {key: _xml_subkey(fl_node, key.split("\\")) for key in _MAC_SETTINGS}
    switches = fl_node.findall('./Key[@Name="General"]/Value[@Name="Enable MIDI output"]')
    if switches:
        if len(switches) != 1 or switches[0].get("Type") != "2" or switches[0].text not in ("0", "1"):
            return "invalid"
        if switches[0].text == "0":
            return "midi_disabled"
    for section in ("MIDI input", "MIDI output"):
        sec = _xml_subkey(fl_node, ("Devices", section))
        if sec is not None and any(_DUP_PORT_RE.fullmatch(k.get("Name", "")) for k in sec.findall("Key")):
            return "stale"
    for subkey, expected in _MAC_SETTINGS.items():
        target = sections[subkey]
        if target is None:
            return "stale"
        for name, val in expected.items():
            matches = [v for v in target.findall("Value") if v.get("Name") == name]
            if len(matches) != 1 or matches[0].get("Type") != "2" or (matches[0].text or "") != val:
                return "stale"
    return "ok"


def _reg_xml_keys(data: str) -> dict[tuple[str, ...], tuple[int, int]]:
    """Each key's path of names from the top and the span of its body, by tag depth."""
    spans: dict[tuple[str, ...], tuple[int, int]] = {}
    open_keys: list[tuple[str, int]] = []
    for m in _REG_XML_TAG.finditer(data):
        if m.group(1) is not None:
            if m.group(2) != "/":
                open_keys.append((m.group(1), m.end()))
        elif open_keys:
            path = tuple(name for name, _ in open_keys)
            spans.setdefault(path, (open_keys.pop()[1], m.start()))
    return spans


def _own_values(data: str, body: tuple[int, int], name: str) -> list[re.Match[str]]:
    """The key's own <Value Name=name> elements, never one in a key nested inside it."""
    depth = 0
    found: list[re.Match[str]] = []
    pattern = re.compile(
        r'<Key\s+Name="[^"]*"\s*(/)?>|</Key>|'
        r'<Value\s+Name="' + re.escape(name) + r'"[^>]*?(?:\s*/>|>[^<]*</Value>)'
    )
    for m in pattern.finditer(data, *body):
        tok = m.group()
        if tok.startswith("<Value") and depth == 0:
            found.append(m)
        elif tok.startswith("<Key") and m.group(1) != "/":
            depth += 1
        elif tok == "</Key>":
            depth -= 1
    return found


def _patch_reg_xml(data: str, major: int) -> str:
    """Patch the one verified settings subtree, leaving stale versions byte-for-byte intact."""
    name = f"FL Studio {major}"
    data = re.sub(rf'<Key\s+Name="{name}"\s*/>', f'<Key Name="{name}"></Key>', data)
    spans = _reg_xml_keys(data)
    (root,) = (path for path in spans if path[-2:] == ("Image-Line", name))
    r0, r1 = spans[root]
    target_names = "|".join(
        re.escape(part) for sub in _MAC_SETTINGS for part in sub.split("\\")
    )
    body = re.sub(rf'<Key\s+Name="({target_names})"\s*/>', r'<Key Name="\1"></Key>', data[r0:r1])
    body = re.sub(
        rf'\s*<Key\s+Name="{_DUP_PORT_RE.pattern}"(?:\s*/>|>(?:(?!</Key>).)*?</Key>)', "", body, flags=re.DOTALL
    )
    data = data[:r0] + body + data[r1:]
    for subkey, values in _MAC_SETTINGS.items():
        path = root + tuple(subkey.split("\\"))
        spans = _reg_xml_keys(data)
        if path not in spans:
            have = max(i for i in range(len(path)) if path[:i] in spans)
            block = "".join(f'\n<Value Name="{k}" Type="2">{v}</Value>' for k, v in values.items())
            for key in reversed(path[have:]):
                block = f'\n<Key Name="{key}">{block}\n</Key>'
            pos = spans[path[:have]][0]
            data = data[:pos] + block + data[pos:]
            continue
        for name, value in values.items():
            spans = _reg_xml_keys(data)
            element = f'<Value Name="{name}" Type="2">{value}</Value>'
            matches = _own_values(data, spans[path], name)
            if matches:
                for extra in reversed(matches[1:]):
                    data = data[: extra.start()] + data[extra.end() :]
                first = matches[0]
                data = data[: first.start()] + element + data[first.end() :]
            else:
                pos = spans[path][1]
                data = data[:pos] + element + "\n" + data[pos:]
    return data


LOOPMIDI_FIX = (
    "Install loopMIDI (https://www.tobias-erichsen.de/software/loopmidi.html, or "
    "`winget install TobiasErichsen.loopMIDI`), start it, add exactly two ports named "
    f"'{REQ_PORT_NAME}' and '{RES_PORT_NAME}', and keep loopMIDI running whenever FL runs; "
    "then rerun fl-mcp-install."
)


def check_midi_ports() -> InstallStep:
    """Windows: open the two loopMIDI ports the way the server will, then close them.

    WinMM has no virtual ports, so they must exist before FL and the server start;
    loopMIDI owns them and keeps them per user session while it runs."""
    from fl_mcp.core.carriers.wire import ControlUnavailable, windows_midi_control

    try:
        windows_midi_control().close()
    except ControlUnavailable as exc:
        return _warn(f"{exc} {LOOPMIDI_FIX}")
    return InstallStep(status="OK", detail=f"loopMIDI ports '{REQ_PORT_NAME}' and '{RES_PORT_NAME}' open")


# Compile the same stereo float32 stretch used by place(). A missing sample
# pack or a damaged file in the user's library must never veto device setup.
WARM = """
import av, io, scipy.signal, wave
import fl_mcp.server
from fl_mcp.audio import decode_audio
from fl_mcp.session.loading import stretched
pcm = io.BytesIO()
with wave.open(pcm, "wb") as wav:
    wav.setparams((2, 2, 44100, 0, "NONE", ""))
    wav.writeframes(bytes(44100 * 4))
stretched(decode_audio(pcm.getvalue())[0], 1.25)
"""


def warm(cache: Path | None = None) -> InstallStep:
    """Run a session's first calls once (WARM), so the server's first ones do not wait: numba compiles
    place()'s stretch into the server's numba cache (``cache``, numba_cache_dir() by default), and the files
    those calls read are read. fl-mcp-install runs it, and so does a host whose disk is fresh at every boot
    (a cloud box restored from a snapshot reads each block from storage the first time). A fresh process,
    because numba reads NUMBA_CACHE_DIR once, when it is first imported."""
    cache = numba_cache_dir() if cache is None else cache
    env = {**os.environ, "NUMBA_CACHE_DIR": str(cache)}
    # Set the optimization level only in this child. -O1 avoids costly LLVM passes
    # while keeping the optimized overlap-add loop in the server's cache.
    env.setdefault("NUMBA_OPT", "1")
    started = time.monotonic()
    done = subprocess.run([sys.executable, "-c", WARM], env=env, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        last = (done.stderr.strip().splitlines() or [f"exit {done.returncode}"])[-1]
        return InstallStep(status="FAIL", detail=f"a session's first calls failed: {last}")
    return InstallStep(
        status="OK", detail=f"a session's first calls ran in {time.monotonic() - started:.0f} s; stretch compiled into {cache}"
    )


def _blocking_steps(results: Mapping[str, InstallStep]) -> list[str]:
    """Withhold the controller and fail setup on exactly the same outcomes."""
    optional = {"skipped_hosts", "retired_script", "sound_packs", "sound_search", "mcp_clients"}
    return [
        name for name, step in results.items()
        if step.status == "FAIL" or (step.status != "OK" and name not in optional)
    ]


def _setup_hosts(
    expected: dict[Path, profile.Installation] | None = None, *,
    managed: bool = False, results: dict[str, InstallStep] | None = None,
) -> dict[Path, profile.Installation]:
    """Standalone setup uses the same disk prerequisites as --list-hosts."""
    from .device_plan import _host_row

    if fl_process_running():
        raise OSError("Close FL Studio and rerun fl-mcp-install.")
    hosts = {}
    skipped = []
    reasons = {
        "not_initialized": "open this version once to create its settings",
        "midi_disabled": "enable MIDI output in this version",
        "invalid_preferences": "check this version's MIDI settings",
        "linked": "linked installation or device path",
        "unreadable": "cannot verify the installation or its device files",
    }
    for host in profile.installations():
        if host.installation is None:
            skipped.append(f"{host.app}: {host.error}")
            continue
        if not managed:
            state = _host_row(host)["state"]
            if state != "ready":
                skipped.append(f"{host.app}: {reasons[state]}")
                continue
        hosts[host.app] = host.installation
    if skipped and (managed or not hosts):
        raise OSError("Cannot set up " + "; ".join(skipped) + ". Close FL Studio and rerun fl-mcp-install.")
    if not hosts:
        raise OSError("No FL Studio found. Install FL Studio or set FL_APP to the app or FL64.exe.")
    if expected is not None and hosts != expected:
        raise OSError("FL Studio changed during setup. Rerun fl-mcp-install.")
    if skipped and results is not None:
        results["skipped_hosts"] = _warn("Skipped " + "; ".join(skipped) + ". Close FL and rerun to include them.")
    return hosts


def install_all(
    bridge_library: Path | None = None,
    *,
    with_bridge: bool = True,
    with_clients: bool = True,
    defer_controller: bool = False,
) -> dict[str, InstallStep]:
    """Run independent steps first. A rejected install must not switch controller protocols."""
    controller = "controller_plan" if defer_controller else "controller_script"
    results: dict[str, InstallStep] = {}
    try:
        target = _controller_target()
        hosts = _setup_hosts(managed=defer_controller, results=results)
    except OSError as exc:
        results["midi_assignment"] = InstallStep(status="FAIL", detail=str(exc))
        if with_bridge or bridge_library is not None:
            results["bridge"] = InstallStep(status="FAIL", detail=str(exc))
        results[controller] = InstallStep(status="FAIL", detail=f"Controller unchanged. {exc}")
        return results
    majors = tuple(sorted({host.major for host in hosts.values()}))
    steps: dict[str, Callable[[], InstallStep]] = {
        "agent_project": install_agent_project,
        "retired_script": remove_retired_script,
        "midi_assignment": lambda: configure_midi(majors),
    }
    if sys.platform == "win32":
        steps["midi_ports"] = check_midi_ports
    steps.update(sound_packs=sound_packs.install, sound_search=sound_search.install, warm=warm)
    if with_clients:
        steps["mcp_clients"] = install_mcp_clients
    for name, step in steps.items():
        try:
            results[name] = step()
        except OSError as exc:
            results[name] = InstallStep(status="FAIL", detail=str(exc))

    needs_bridge = bridge_library is not None or with_bridge
    blocked = _blocking_steps(results)
    if blocked:
        unchanged = f"Resolve {', '.join(blocked)} and rerun fl-mcp-install."
        if needs_bridge:
            results["bridge"] = _warn(f"Bridge unchanged. {unchanged}")
        results[controller] = _warn(f"Controller unchanged. {unchanged}")
        return results

    try:
        # Keep the old Bridge files recoverable until the shared controller commits.
        with contextlib.ExitStack() as undo:
            if needs_bridge:
                _setup_hosts(hosts, managed=defer_controller)
                target.verify()
                step = bridge.install_hosts(hosts, bridge_library, defer_controller, undo)
                results["bridge"] = step
                if step.status != "OK":
                    results[controller] = _warn("Controller unchanged. Resolve bridge and rerun fl-mcp-install.")
                    return results
            _setup_hosts(hosts, managed=defer_controller)
            results[controller] = install_controller(target, defer=defer_controller, undo=undo)
            if results[controller].status == "OK":
                undo.pop_all()
    except OSError as exc:
        results[controller] = InstallStep(status="FAIL", detail=str(exc))
        if needs_bridge:
            results["bridge"] = InstallStep(status="FAIL", detail=f"Bridge setup incomplete. {exc}")
    return results


NEXT_STEPS = (
    "Next: open your song in FL Studio, "
    "then start or restart your MCP client (it launches the server). "
    "Check the connection any time with fl-mcp-doctor."
)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Install what FL Studio needs for FL MCP, for this user: the scripts, the MIDI "
        "assignment, the agent project, the Bridge plugin, and MCP client entries. "
        "Safe to rerun; close FL Studio first."
    )
    parser.add_argument("--json", action="store_true", help="print one JSON object of step results")
    parser.add_argument("--list-hosts", action="store_true", help="report FL installations and setup prerequisites")
    parser.add_argument("--plan-devices", action="store_true",
                        help="prepare a managed device transaction without writing FL settings or plugins")
    parser.add_argument("--bundle", type=Path, help="verified local release files for --plan-devices only")
    parser.add_argument("--defer-controller", action="store_true",
                        help="return an unapplied controller plan for a managed install with --json --no-clients")
    parser.add_argument("--no-clients", action="store_true",
                        help="skip registering fl-studio in detected MCP clients "
                        "(Claude Desktop, Claude Code, Codex, Antigravity, OpenCode, Cursor, VS Code, Windsurf)")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--bridge", type=Path, metavar="PATH",
                        help=f"install this Bridge library ({bridge_binary_name()}) instead of the prebuilt release")
    source.add_argument("--no-bridge", action="store_true",
                        help="for hosts that install their own Bridge build (CI, provisioned boxes): skip the "
                        "Bridge step. The engine still needs a Bridge in FL; a normal install never uses this")
    source.add_argument("--bridge-only", action="store_true",
                        help="with --json only, verify and install just the official Bridge for the detected FL app")
    argv = sys.argv[1:] if argv is None else argv
    args = parser.parse_args(argv)
    if args.list_hosts:
        if sorted(argv) != ["--json", "--list-hosts"]:
            parser.error("expected --json --list-hosts")
        from .device_plan import list_hosts
        print(json.dumps({"hosts": list_hosts()}))
        return
    if args.plan_devices or args.bundle is not None:
        allowed = ["--json", "--plan-devices"]
        if args.bundle is not None:
            allowed += ["--bundle", str(args.bundle)]
        if sorted(argv) != sorted(allowed):
            parser.error("expected --json --plan-devices and optionally --bundle PATH")
        from .device_plan import PlanError, prepare
        try:
            report = prepare(args.bundle)
        except (OSError, RuntimeError, ValueError) as exc:
            # The managed installer transports only a code. An exception can
            # contain a project path, local account name or network details.
            code = "setup_permission" if isinstance(exc, PermissionError) else "incomplete_install"
            if isinstance(exc, PlanError):
                code = exc.code
            print(json.dumps({"setup": {"status": "FAIL", "code": code}}))
            raise SystemExit(1) from None
        print(json.dumps(report))
        return
    if args.defer_controller and sorted(argv) not in (
        ["--defer-controller", "--json", "--no-clients"],
        ["--defer-controller", "--json", "--no-bridge", "--no-clients"],
    ):
        parser.error("--defer-controller requires --json --no-clients and optionally --no-bridge")
    if args.bridge_only and sorted(argv) != ["--bridge-only", "--json"]:
        parser.error("--bridge-only requires --json and accepts no other options")
    if args.bridge_only:
        results = {"bridge": bridge.install_release_only()}
    else:
        results = install_all(args.bridge, with_bridge=not args.no_bridge, with_clients=not args.no_clients,
                              defer_controller=args.defer_controller)
    blocked = _blocking_steps(results)
    if args.json:
        print(json.dumps({name: step.model_dump() for name, step in results.items()}))
    else:
        for name, step in results.items():
            print(f"  [{step.status}] {name}: {step.detail}")
        if blocked:
            action = "needs" if len(blocked) == 1 else "need"
            footer = f"Not finished: {', '.join(blocked)} {action} you. Resolve the issues above and rerun fl-mcp-install."
        else:
            footer = NEXT_STEPS
        print("\n" + footer)
    if blocked:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
