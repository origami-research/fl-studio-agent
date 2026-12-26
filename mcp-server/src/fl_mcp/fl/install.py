r"""Install FL Studio MCP into FL's user settings, with no FL UI required.

``fl-mcp-install`` is the one FL-side setup command. Every step is idempotent:
it reports ``installed`` when it changed something and ``already current`` when
it found the file already right, so rerunning it after an upgrade is the fix
for a stale controller. Done with FL closed:
  1. the agent project            -> <FL user data>/Projects/FLMCP Agent.flp (only if missing)
  2. the piano-roll note script  -> Settings/Piano roll scripts/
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
from importlib.resources import files
from pathlib import Path
from typing import Literal, Protocol

from fl_mcp.controller_version import controller_script_bytes

from . import bridge, sound_packs, sound_search
from .paths import bridge_binary_name, fl_settings_dirs, numba_cache_dir, piano_roll_scripts_dir, reg_xml_path
from .process import fl_process_running
from .steps import InstallStep

if sys.platform == "win32":
    import winreg

SCRIPT_FILENAME = "MCP Write Notes.pyscript"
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


def _install_one_mcp_client(spec: McpClientSpec, uvx_cmd: str) -> tuple[Literal["ok", "warn", "fail"], str]:
    path = spec.path
    existed = path.is_file()
    raw, doc = "", {}
    if existed:
        try:
            raw = path.read_text(encoding="utf-8")
            doc = tomllib.loads(raw) if spec.fmt == "toml" else json.loads(raw)
        except (OSError, tomllib.TOMLDecodeError, json.JSONDecodeError) as exc:
            return "warn", f"{spec.label} ({path}): could not parse ({exc}); left untouched"
        if not isinstance(doc, dict) or (spec.root_key in doc and not isinstance(doc[spec.root_key], dict)):
            return "warn", f"{spec.label} ({path}): expected {spec.root_key} map; left untouched"
        if spec.fmt == "opencode" and not isinstance(doc.get(spec.root_key, {}).get("servers", {}), dict):
            return "warn", f"{spec.label} ({path}): expected {spec.root_key}.servers map; left untouched"
    elif path.exists():
        return "warn", f"{spec.label} ({path}): not a regular file; left untouched"

    root_map = doc.get(spec.root_key) or {}
    opencode_v2 = spec.fmt == "opencode" and _is_opencode_v2(root_map)
    servers = root_map["servers"] if opencode_v2 else root_map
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
        path.parent.mkdir(parents=True, exist_ok=True)
        if existed:
            shutil.copy2(path, path.with_name(f"{path.name}.bak"))
        path.write_text(rendered, encoding="utf-8")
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


def _place(dest: Path, data: bytes, *, verify: Callable[[], None] | None = None) -> InstallStep:
    """Publish a complete, read-back script. Never truncate one FL can load."""
    if dest.is_file() and dest.read_bytes() == data:
        return InstallStep(status="OK", detail=f"{dest} (already current)")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as cleanup:
        with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".tmp", delete=False) as temp:
            staged = Path(temp.name)
            cleanup.callback(staged.unlink, missing_ok=True)
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        # Close before replacement on Windows. No fallible cleanup after the swap.
        if staged.read_bytes() != data:
            raise OSError(f"Could not verify the staged script for {dest}")
        if verify:
            verify()
        staged.replace(dest)
        cleanup.pop_all()
    return InstallStep(status="OK", detail=f"{dest} (installed)")


def install_note_script() -> InstallStep:
    """Copy the packaged piano-roll script into Settings/Piano roll scripts/."""
    target_dir = piano_roll_scripts_dir()
    if target_dir is None:
        searched = "\n  ".join(str(p) for p in fl_settings_dirs()) or "(none)"
        raise FileNotFoundError(
            "Could not find FL Studio's 'Piano roll scripts' folder; start FL Studio once, then rerun.\n"
            "Searched:\n  " + searched
        )
    return _place(target_dir / SCRIPT_FILENAME, files("fl_mcp.fl_scripts").joinpath(SCRIPT_FILENAME).read_bytes())


@dataclass(frozen=True)
class _ControllerTarget:
    path: Path
    previous_sha256: str | None


class ControllerPlan(InstallStep):
    """An unapplied controller for an owner that commits the engine and script together."""

    path: str
    previous_sha256: str | None
    sha256: str
    script_base64: str


def _controller_target() -> _ControllerTarget:
    settings = next((s for s in fl_settings_dirs() if s.is_dir()), None)
    if settings is None:
        raise FileNotFoundError("Could not find FL Studio's Settings folder; start FL Studio once, then rerun.")
    if not settings.is_absolute() or ".." in settings.parts:
        raise OSError("FL Studio's Settings folder must be an absolute path without parent references.")
    dest = settings / "Hardware" / CONTROLLER_SUBDIR / CONTROLLER_FILENAME
    for path in (settings, dest.parent.parent, dest.parent, dest):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return _ControllerTarget(dest, None)
        if stat.S_ISLNK(info.st_mode) or (
            hasattr(info, "st_reparse_tag") and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
        ):
            raise OSError(f"Cannot install through a linked controller path at {path}")
        if path != dest and not stat.S_ISDIR(info.st_mode):
            raise OSError(f"Expected a controller folder at {path}")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError(f"Expected an ordinary unlinked controller file at {dest}")
    return _ControllerTarget(dest, hashlib.sha256(dest.read_bytes()).hexdigest())


def install_controller(target: _ControllerTarget, *, defer: bool) -> InstallStep:
    """A managed update returns bytes to its owner without creating any controller files."""
    def verify() -> None:
        if fl_process_running():
            raise OSError("Close FL Studio before changing the controller, then rerun fl-mcp-install.")
        if _controller_target() != target:
            raise OSError("The controller or FL settings changed during installation. Rerun fl-mcp-install.")

    data = controller_script_bytes()
    verify()
    if defer:
        return ControllerPlan(
            status="OK", detail="Controller prepared for activation. No controller file changed.",
            path=str(target.path), previous_sha256=target.previous_sha256,
            sha256=hashlib.sha256(data).hexdigest(), script_base64=base64.b64encode(data).decode("ascii"),
        )
    return _place(target.path, data, verify=verify)


def install_agent_project() -> InstallStep:
    """Create the one project the agent writes into, from the packaged template.
    An existing agent project is the user's work in progress and is kept."""
    from fl_mcp import make_agent_project  # imports the session package; only this step needs it

    target = make_agent_project.destination()
    existed = target.is_file()
    make_agent_project.create()
    return InstallStep(status="OK", detail=f"{target} ({'already present' if existed else 'created'})")


IMAGE_LINE_KEY = r"Software\Image-Line"
_FL_SETTINGS_KEY = re.compile(r"FL Studio (\d+)")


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
        found: dict[str, str] = {}
        with key:
            while True:
                try:
                    name, data, _kind = winreg.EnumValue(key, len(found))
                except OSError:  # ERROR_NO_MORE_ITEMS ends the enumeration
                    return found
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
# on Windows, Type="2" in reg.xml). With "Auto switch display filter" on, placing
# an audio clip switches the channel rack to its "Audio clips" group, and FL then
# selects no channel outside that group, so every later note write or sound load
# fails (live on a box, 2026-12-04).
FL_OPTIONS: dict[str, dict[str, str]] = {
    r"General\StepSeqForm": {"AutoSwitchChanFilter": "0"},
}


# A fresh macOS profile can assign both ports yet leave controller replies
# disabled. Only initialize a missing switch. Never override an explicit off.
_MAC_SETTINGS = {**MACOS_ASSIGNMENT, **FL_OPTIONS, "General": {"Enable MIDI output": "1"}}


# FL for Windows rewrites Devices on every clean exit with an entry for every
# MIDI port it has seen, and started from that rewrite it links no output to
# the controller script (docs/35). So the assignment owns its ports' keys
# outright and drops outputs FL remembers without a port; an output with a
# port (a real device someone assigned) is kept.
NO_PORT = "-1"


def _stale_device_keys(registry: FLRegistry, devices: str) -> list[str]:
    """Keys under ``devices`` FL must not start with: entries for our ports that
    are not the assignment's own, and outputs remembered without a port."""
    stale: list[str] = []
    for section in ("MIDI input", "MIDI output"):
        for name in registry.subkeys(f"{devices}\\{section}"):
            if rf"Devices\{section}\{name}" in WINDOWS_ASSIGNMENT:
                continue
            path = f"{devices}\\{section}\\{name}"
            ours = name in (REQ_PORT_NAME, RES_PORT_NAME)
            portless = section == "MIDI output" and registry.values(path).get("Port", NO_PORT) == NO_PORT
            if ours or portless:
                stale.append(path)
    return stale


def _newest_fl_key(registry: FLRegistry) -> str | None:
    versions = [(int(m.group(1)), name) for name in registry.subkeys(IMAGE_LINE_KEY)
                if (m := _FL_SETTINGS_KEY.fullmatch(name))]
    return f"{IMAGE_LINE_KEY}\\{max(versions)[1]}" if versions else None


def fl_settings(section: str, registry: FLRegistry | None = None) -> dict[str, str]:
    """Read one section of the newest FL settings, e.g. the dismissed questions in RMC."""
    if registry is None and sys.platform == "darwin":
        try:
            node = _newest_fl_xml(ET.parse(reg_xml_path()).getroot())
        except (OSError, ET.ParseError):
            return {}
        target = _xml_subkey(node, section.split("\\")) if node is not None else None
        if target is None:
            return {}
        return {v.attrib["Name"]: v.text or "" for v in target.findall("Value") if "Name" in v.attrib}
    registry = registry if registry is not None else CurrentUserRegistry()
    root = _newest_fl_key(registry)
    return registry.values(f"{root}\\{section}") if root is not None else {}


def configure_midi_registry(registry: FLRegistry) -> InstallStep:
    """Make the newest ``FL Studio <N>`` settings key hold exactly the FLMCP
    controller assignment and nothing FL remembered that unlinks it, and
    FL_OPTIONS, then read both back. FL reads them at startup and rewrites them
    on a clean exit, so the caller closes FL first, and a box re-applies them
    before every FL launch."""
    root = _newest_fl_key(registry)
    if root is None:
        return _warn(f"no HKCU\\{IMAGE_LINE_KEY}\\FL Studio <N> key; start FL once as this user, then rerun the install")
    devices = f"{root}\\Devices"
    for path in _stale_device_keys(registry, devices):
        registry.delete_key(path)
    for subkey, values in {**WINDOWS_ASSIGNMENT, **FL_OPTIONS}.items():
        path = f"{root}\\{subkey}"
        if subkey in WINDOWS_ASSIGNMENT:  # the assignment owns its keys; an option shares its key with FL's own
            registry.delete_key(path)
        registry.set_values(path, values)
        stored = registry.values(path)
        if {name: stored.get(name) for name in values} != values:
            return InstallStep(status="FAIL", detail=f"HKCU\\{path} reads back {stored}, wrote {values}")
    return _ok(f"HKCU\\{root}")


def configure_midi() -> InstallStep:
    """Write the FLMCP controller assignment and FL_OPTIONS into FL's registry
    (FL closed): the newest ``FL Studio <N>`` subtree in reg.xml on macOS, or
    configure_midi_registry on Windows, then verify readback.
    """
    if fl_process_running():
        return _warn("FL Studio is running; close it before changing its MIDI registry")
    if sys.platform == "win32":
        return configure_midi_registry(CurrentUserRegistry())
    reg_xml = reg_xml_path()
    if not reg_xml.is_file():
        return _warn(f"reg.xml not found at {reg_xml}. Start FL Studio once, close it and rerun fl-mcp-install.")
    original = reg_xml.read_text(encoding="utf-8")
    state = _reg_xml_state(original)
    if state == "ok":
        return _ok("reg.xml; already current")
    if state == "midi_disabled":
        return _warn("MIDI output is disabled. Enable MIDI output in FL Studio, quit it and rerun fl-mcp-install.")
    if state != "stale":
        return _warn("reg.xml has no FL Studio <N> key; start FL once, then rerun the install")
    data = _patch_reg_xml(original)
    if _reg_xml_state(data) != "ok":
        return _warn("Unexpected MIDI settings. Check FL Studio's MIDI settings, close it and rerun fl-mcp-install.")
    _write_reg_xml(reg_xml, data)
    if _reg_xml_state(reg_xml.read_text(encoding="utf-8")) != "ok":
        return InstallStep(status="FAIL", detail=f"{reg_xml} did not read back the MIDI assignment and {FL_OPTIONS}")
    return _ok("reg.xml; backup written")


_REG_XML_TAG = re.compile(r'<Key\s+Name="([^"]*)"\s*(/)?>|</Key>')
_DUP_PORT_RE = re.compile(rf"(?:{re.escape(REQ_PORT_NAME)}|{re.escape(RES_PORT_NAME)}) #\d+")


def _xml_subkey(node: ET.Element, parts: tuple[str, ...] | list[str]) -> ET.Element | None:
    cur: ET.Element | None = node
    for part in parts:
        cur = next((k for k in cur.findall("Key") if k.get("Name") == part), None) if cur is not None else None
    return cur


def _newest_fl_xml(xml_root: ET.Element, major: int | None = None) -> ET.Element | None:
    seen: set[tuple[str, ...]] = set()
    versions: list[tuple[int, tuple[str, ...], ET.Element]] = []

    def walk(node: ET.Element, path: tuple[str, ...] = ()) -> None:
        for child in node.findall("Key"):
            cur = (*path, child.get("Name", ""))
            if cur not in seen:
                seen.add(cur)
                if len(cur) > 1 and cur[-2] == "Image-Line" and (m := _FL_SETTINGS_KEY.fullmatch(cur[-1])):
                    versions.append((int(m.group(1)), cur, child))
            walk(child, cur)

    walk(xml_root)
    if major is not None:
        versions = [v for v in versions if v[0] == major]
    return max(versions, key=lambda item: (item[0], item[1]))[2] if versions else None


def _reg_xml_state(text: str, major: int | None = None) -> Literal["ok", "stale", "no_fl", "invalid", "midi_disabled"]:
    try:
        fl_node = _newest_fl_xml(ET.fromstring(text), major)
    except ET.ParseError:
        return "invalid"
    if fl_node is None:
        return "no_fl"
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
        target = _xml_subkey(fl_node, subkey.split("\\"))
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


def _patch_reg_xml(data: str, major: int | None = None) -> str:
    """Target the verified FL app for Desktop. Standalone setup uses the newest preferences."""
    target = str(major) if major is not None else r"\d+"
    data = re.sub(rf'<Key\s+Name="(FL Studio {target})"\s*/>', r'<Key Name="\1"></Key>', data)
    versions = [(int(m.group(1)), path) for path in _reg_xml_keys(data)
                if len(path) > 1 and path[-2] == "Image-Line" and (m := _FL_SETTINGS_KEY.fullmatch(path[-1]))]
    root = max(v for v in versions if major is None or v[0] == major)[1]
    r0, r1 = _reg_xml_keys(data)[root]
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


def _write_reg_xml(reg_xml: Path, data: str) -> None:
    shutil.copy2(reg_xml, reg_xml.with_name(f"{reg_xml.name}.bak"))
    reg_xml.write_text(data, encoding="utf-8")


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
    optional = {"sound_packs", "sound_search", "mcp_clients"}
    return [
        name for name, step in results.items()
        if step.status == "FAIL" or (step.status != "OK" and name not in optional)
    ]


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
    except OSError as exc:
        results[controller] = InstallStep(status="FAIL", detail=str(exc))

    steps: dict[str, Callable[[], InstallStep]] = {
        "agent_project": install_agent_project,
        "note_script": install_note_script,
        "midi_assignment": configure_midi,
    }
    if sys.platform == "win32":
        steps["midi_ports"] = check_midi_ports
    if bridge_library is not None:
        steps["bridge"] = lambda: bridge.install_built(bridge_library)
    elif with_bridge:
        # Desktop must verify the destination on both sides of the download
        # and read back the installed release before offering a controller plan.
        managed_mac = defer_controller and sys.platform == "darwin"
        steps["bridge"] = bridge.install_release_only if managed_mac else bridge.install_release
    steps.update(sound_packs=sound_packs.install, sound_search=sound_search.install, warm=warm)
    if with_clients:
        steps["mcp_clients"] = install_mcp_clients
    for name, step in steps.items():
        try:
            results[name] = step()
        except OSError as exc:
            results[name] = InstallStep(status="FAIL", detail=str(exc))

    if controller in results:
        return results
    blocked = _blocking_steps(results)
    if blocked:
        results[controller] = _warn(f"Controller unchanged. Resolve {', '.join(blocked)} and rerun fl-mcp-install.")
    else:
        try:
            results[controller] = install_controller(target, defer=defer_controller)
        except OSError as exc:
            results[controller] = InstallStep(status="FAIL", detail=str(exc))
    return results


NEXT_STEPS = (
    "Next: open FLMCP Agent.flp in FL Studio (File > Open, FL's Projects folder), "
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
    from fl_mcp.catalog import refresh_if_due
    refresh_if_due()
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
