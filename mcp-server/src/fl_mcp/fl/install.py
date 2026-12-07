r"""Install FL Studio MCP into FL's user settings, with no FL UI required.

``fl-mcp-install`` is the one FL-side setup command. Every step is idempotent:
it reports ``installed`` when it changed something and ``already current`` when
it found the file already right, so rerunning it after an upgrade is the fix
for a stale controller. Done with FL closed:
  1. the agent project            -> <FL user data>/Projects/FLMCP Agent.flp (only if missing)
  2. the piano-roll note script  -> Settings/Piano roll scripts/
  3. the controller script        -> Settings/Hardware/FLMCP/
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
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Mapping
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


def _toml_scan_lines(lines: list[str]) -> tuple[list[tuple[int, str]], list[bool]]:
    """Return ([(line_index, stripped_header), ...], multiline_continuation_per_line) for valid TOML."""
    headers: list[tuple[int, str]] = []
    multiline_cont: list[bool] = []
    in_multiline: str | None = None
    bracket_depth = 0
    for idx, line in enumerate(lines):
        started_in_multiline = in_multiline is not None
        multiline_cont.append(started_in_multiline)
        if not started_in_multiline and bracket_depth == 0:
            stripped = line.lstrip(" \t")
            if stripped.startswith("["):
                headers.append((idx, stripped))
                continue
        i = 0
        while i < len(line):
            if in_multiline is not None:
                if in_multiline == '"""' and line[i] == "\\":
                    i += 2
                    continue
                if line.startswith(in_multiline, i):
                    quote_ch = in_multiline[0]
                    while i + 3 < len(line) and line[i + 3] == quote_ch:
                        i += 1
                    i += 3
                    in_multiline = None
                    continue
                i += 1
                continue
            ch = line[i]
            if ch == "#":
                break
            if line.startswith(('"""', "'''"), i):
                in_multiline = line[i : i + 3]
                i += 3
            elif ch == '"':
                i += 1
                while i < len(line):
                    if line[i] == "\\":
                        i += 2
                    elif line[i] == '"':
                        i += 1
                        break
                    else:
                        i += 1
            elif ch == "'":
                end_q = line.find("'", i + 1)
                i = len(line) if end_q == -1 else end_q + 1
            elif ch == "[":
                bracket_depth += 1
                i += 1
            elif ch == "]":
                bracket_depth = max(0, bracket_depth - 1)
                i += 1
            else:
                i += 1
    return headers, multiline_cont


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
    lines = raw.splitlines() if raw else []
    headers, multiline_cont = _toml_scan_lines(lines) if lines else ([], [])
    q_srv = rf"(?:{re.escape(server_key)}|\"{re.escape(server_key)}\"|'{re.escape(server_key)}')"
    target_re = re.compile(rf"^\[\s*{re.escape(root_key)}\s*\.\s*{q_srv}\s*\]\s*(?:#.*)?$")
    sub_re = re.compile(
        rf"^\[\[?\s*{re.escape(root_key)}\s*\.\s*{q_srv}\s*\.\s*([A-Za-z0-9_-]+|\"(?:\\.|[^\"\\])*\"|'[^']*')"
    )
    subkeys = {
        next(iter(tomllib.loads(f"{m.group(1)} = 1"))) for _, s in headers if (m := sub_re.match(s))
    } - {"command", "args"}
    block = [f"[{root_key}.{server_key}]", *(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in entry.items() if k not in subkeys)]
    if not raw:
        return "\n".join(block) + "\n"
    for pos, (start, stripped) in enumerate(headers):
        if not target_re.match(stripped):
            continue
        end = headers[pos + 1][0] if pos + 1 < len(headers) else len(lines)
        while end > start + 1 and not multiline_cont[end - 1] and lines[end - 1].lstrip(" \t")[:1] in ("", "#"):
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


def script_dir() -> Path | None:
    return piano_roll_scripts_dir()


def _place(dest: Path, data: bytes) -> InstallStep:
    """Write ``data`` to ``dest`` unless it is already exactly that; say which."""
    if dest.is_file() and dest.read_bytes() == data:
        return InstallStep(status="OK", detail=f"{dest} (already current)")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return InstallStep(status="OK", detail=f"{dest} (installed)")


def install_note_script() -> InstallStep:
    """Copy the packaged piano-roll script into Settings/Piano roll scripts/."""
    target_dir = script_dir()
    if target_dir is None:
        searched = "\n  ".join(str(p) for p in fl_settings_dirs()) or "(none)"
        raise FileNotFoundError(
            "Could not find FL Studio's 'Piano roll scripts' folder; start FL Studio once, then rerun.\n"
            "Searched:\n  " + searched
        )
    return _place(target_dir / SCRIPT_FILENAME, files("fl_mcp.fl_scripts").joinpath(SCRIPT_FILENAME).read_bytes())


def install_controller() -> InstallStep:
    """Copy the controller (MIDI device) script into Settings/Hardware/FLMCP/."""
    settings = next((s for s in fl_settings_dirs() if s.is_dir()), None)
    if settings is None:
        raise FileNotFoundError("Could not find FL Studio's Settings folder; start FL Studio once, then rerun.")
    return _place(settings / "Hardware" / CONTROLLER_SUBDIR / CONTROLLER_FILENAME, controller_script_bytes())


def install_agent_project() -> InstallStep:
    """Create the one project the agent writes into, from the packaged template.
    An existing agent project is the user's work in progress and is kept."""
    from fl_mcp import make_agent_project  # imports the session package; only this step needs it

    target = make_agent_project.destination()
    existed = target.is_file()
    make_agent_project.create()
    return InstallStep(status="OK", detail=f"{target} ({'already present' if existed else 'created'})")


def _set_int_value(data: str, key_name: str, value_name: str, new_value: int) -> tuple[str, bool]:
    """Set <Value Name="value_name" Type="2">N</Value> inside the given key's
    own block only. The body matcher `(?:(?!</Key>).)*?` refuses to cross a
    </Key>, so a missing value in this key can never make the match overreach
    into a later, unrelated device's key. Returns (data, matched).
    """
    pattern = (
        r'(<Key Name="' + re.escape(key_name) + r'">(?:(?!</Key>).)*?'
        r'<Value Name="' + re.escape(value_name) + r'" Type="2">)-?\d+(</Value>)'
    )
    data, n = re.subn(pattern, r"\g<1>" + str(new_value) + r"\g<2>", data, count=1, flags=re.DOTALL)
    return data, bool(n)


def _remove_numbered_port_keys(data: str, port_name: str) -> tuple[str, int]:
    """Remove FL's duplicate virtual-port registry entries, never a real device."""
    pattern = (
        r'\s*<Key Name="' + re.escape(port_name) + r' #\d+">'
        r'(?:(?!</Key>).)*?</Key>'
    )
    return re.subn(pattern, "", data, flags=re.DOTALL)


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

# What FL 2026 for Windows itself writes (REG_SZ, read back from a hand
# assignment): the reg.xml fields, under <FL Studio N>\Devices.
WINDOWS_ASSIGNMENT: dict[str, dict[str, str]] = {
    rf"Devices\MIDI input\{REQ_PORT_NAME}": {
        "Type": "-3", "ScriptFolder": SCRIPT_NAME, "IDString": "-", "Port": str(CONTROL_PORT), "Enabled": "1",
    },
    rf"Devices\MIDI output\{RES_PORT_NAME}": {"Port": str(CONTROL_PORT), "IDString": "-"},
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
    """One section of FL for Windows' settings for this user (empty when FL never ran),
    e.g. "RMC", where FL keeps the questions it was told not to ask again: ticking "Don't
    show this in the future" on its record question wrote RMC\\PopupRec=1 at once (live,
    2026-11-09)."""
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
    (FL closed): reg.xml on macOS, configure_midi_registry on Windows.

    Idempotent. If the FLMCP input/output keys are absent, they are inserted
    into the MIDI input/output sections. If present, the input and output Port
    values are normalized to CONTROL_PORT (they must agree for FL to route
    request/response) and the input Enabled flag is set. Never raises on a
    missing/oddly-shaped reg.xml and never edits outside the FLMCP keys -
    returns WARN so the installer can fall back to a one-time manual assignment.
    """
    if fl_process_running():
        return _warn("FL Studio is running; close it before changing its MIDI registry")
    if sys.platform == "win32":
        return configure_midi_registry(CurrentUserRegistry())
    reg_xml = reg_xml_path()
    if not reg_xml.is_file():
        return _warn(f"reg.xml not found at {reg_xml}; assign the controller once in FL's MIDI settings")
    original = data = reg_xml.read_text(encoding="utf-8")

    input_key = (
        f'<Key Name="{REQ_PORT_NAME}">\n'
        f'                  <Value Name="Type" Type="2">-3</Value>\n'
        f'                  <Value Name="ScriptFolder" Type="2">{SCRIPT_NAME}</Value>\n'
        f'                  <Value Name="IDString" Type="2">-</Value>\n'
        f'                  <Value Name="Port" Type="2">{CONTROL_PORT}</Value>\n'
        f'                  <Value Name="Enabled" Type="2">1</Value>\n'
        f'                </Key>'
    )
    output_key = (
        f'<Key Name="{RES_PORT_NAME}">\n'
        f'                  <Value Name="Port" Type="2">{CONTROL_PORT}</Value>\n'
        f'                  <Value Name="IDString" Type="2">-</Value>\n'
        f'                </Key>'
    )

    data, _ = _remove_numbered_port_keys(data, REQ_PORT_NAME)
    data, _ = _remove_numbered_port_keys(data, RES_PORT_NAME)
    enabled_missing = False

    # --- input key ---
    if f'<Key Name="{REQ_PORT_NAME}">' in data:
        data, ok = _set_int_value(data, REQ_PORT_NAME, "Port", CONTROL_PORT)
        if not ok:
            return _warn(f"{REQ_PORT_NAME} key present but has no Port value; "
                         "unexpected reg.xml shape - assign the controller once in FL")
        data, enabled_ok = _set_int_value(data, REQ_PORT_NAME, "Enabled", 1)
        enabled_missing = not enabled_ok  # an OK below must not overclaim this
    else:
        data, n = re.subn(r'(<Key Name="MIDI input">\s*)',
                          r'\g<1>' + input_key + "\n                ", data, count=1)
        if not n:
            return _warn('could not locate <Key Name="MIDI input"> in reg.xml; assign controller once in FL')

    # --- output key ---
    if f'<Key Name="{RES_PORT_NAME}">' in data:
        data, ok = _set_int_value(data, RES_PORT_NAME, "Port", CONTROL_PORT)
        if not ok:
            return _warn(f"{RES_PORT_NAME} key present but has no Port value; "
                         "unexpected reg.xml shape - assign the controller once in FL")
    else:
        data, n = re.subn(r'(<Key Name="MIDI output">\s*)',
                          r'\g<1>' + output_key + "\n                ", data, count=1)
        if not n:
            return _warn('could not locate <Key Name="MIDI output"> in reg.xml; assign controller once in FL')

    data = _set_fl_options(data)
    if data is None:
        return _warn("reg.xml has no FL Studio <N> key; start FL once, then rerun the install")
    if enabled_missing:
        if data != original:
            _write_reg_xml(reg_xml, data)
        return _warn(f"ports assigned, but {REQ_PORT_NAME} has no Enabled value to set; "
                     "check the controller is enabled in FL's MIDI settings")
    if data == original:
        return _ok("reg.xml; already current")
    _write_reg_xml(reg_xml, data)
    if _set_fl_options(stored := reg_xml.read_text(encoding="utf-8")) != stored:
        return InstallStep(status="FAIL", detail=f"{reg_xml} reads back without {FL_OPTIONS}")
    return _ok("reg.xml; backup written")


_REG_XML_TAG = re.compile(r'<Key Name="([^"]*)">|</Key>')


def _reg_xml_keys(data: str) -> dict[tuple[str, ...], tuple[int, int]]:
    """Each key's path of names from the top and the span of its body, by tag
    depth (the first of duplicate paths)."""
    spans: dict[tuple[str, ...], tuple[int, int]] = {}
    open_keys: list[tuple[str, int]] = []
    for m in _REG_XML_TAG.finditer(data):
        if m.group(1) is not None:
            open_keys.append((m.group(1), m.end()))
        elif open_keys:
            path = tuple(name for name, _ in open_keys)
            spans.setdefault(path, (open_keys.pop()[1], m.start()))
    return spans


def _own_value(data: str, body: tuple[int, int], name: str) -> re.Match[str] | None:
    """The key's own <Value Name=name>, never one in a key nested inside it."""
    depth = 0
    pattern = re.compile(r'<Key Name="[^"]*">|</Key>|<Value Name="' + re.escape(name) + r'" Type="\d+">[^<]*</Value>')
    for m in pattern.finditer(data, *body):
        if m.group().startswith("<Value") and depth == 0:
            return m
        depth += 1 if m.group().startswith("<Key") else -1 if m.group() == "</Key>" else 0
    return None


def _set_fl_options(data: str) -> str | None:
    """reg.xml with FL_OPTIONS set under the newest FL Studio <N> key, creating
    the keys they live in; None when FL never wrote its settings key."""
    versions = [(int(m.group(1)), path) for path in _reg_xml_keys(data)
                if len(path) > 1 and path[-2] == "Image-Line" and (m := _FL_SETTINGS_KEY.fullmatch(path[-1]))]
    if not versions:
        return None
    root = max(versions)[1]
    for subkey, values in FL_OPTIONS.items():
        path = root + tuple(subkey.split("\\"))
        for name, value in values.items():
            spans = _reg_xml_keys(data)
            element = f'<Value Name="{name}" Type="2">{value}</Value>'
            if path in spans:
                own = _own_value(data, spans[path], name)
                start, end = own.span() if own else (spans[path][0], spans[path][0])
                data = data[:start] + (element if own else "\n" + element) + data[end:]
                continue
            have = max(i for i in range(len(path)) if path[:i] in spans)
            for key in reversed(path[have:]):
                element = f'\n<Key Name="{key}">{element}\n</Key>'
            data = data[:spans[path[:have]][0]] + element + data[spans[path[:have]][0]:]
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


# The stretch place() runs on a stereo sound (session/loading.py stretched); mono reads as the same 2-D float32.
# A session's first calls, without FL: the modules the engine imports on first use, a sound search (the
# library listing, the index and the text model) and a loop's decode and stretch (numba's compiled code).
WARM = """
import av, scipy.signal
import fl_mcp.server
from fl_mcp import sounds
from fl_mcp.audio import decode_audio
from fl_mcp.session.loading import stretched
lib = sounds.library()
hits = sounds.search(lib, "drum loop", kind="sample", limit=1)
if not hits:
    raise SystemExit(f"no drum loop in the sound library ({lib.stock}, {lib.packs})")
stretched(decode_audio(sounds.resolve(lib, hits[0].path, "sample").read_bytes())[0], 1.25)
"""


def warm(cache: Path | None = None) -> InstallStep:
    """Run a session's first calls once (WARM), so the server's first ones do not wait: numba compiles
    place()'s stretch into the server's numba cache (``cache``, numba_cache_dir() by default), and the files
    those calls read are read. fl-mcp-install runs it, and so does a host whose disk is fresh at every boot
    (a cloud box restored from a snapshot reads each block from storage the first time). A fresh process,
    because numba reads NUMBA_CACHE_DIR once, when it is first imported."""
    cache = numba_cache_dir() if cache is None else cache
    env = {**os.environ, "NUMBA_CACHE_DIR": str(cache)}
    started = time.monotonic()
    done = subprocess.run([sys.executable, "-c", WARM], env=env, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        last = (done.stderr.strip().splitlines() or [f"exit {done.returncode}"])[-1]
        return InstallStep(status="FAIL", detail=f"a session's first calls failed: {last}")
    return InstallStep(
        status="OK", detail=f"a session's first calls ran in {time.monotonic() - started:.0f} s; stretch compiled into {cache}"
    )


def install_all(
    bridge_library: Path | None = None,
    *,
    with_bridge: bool = True,
    with_clients: bool = True,
) -> dict[str, InstallStep]:
    """Full FL-side install, each step independent: one failing never skips the rest."""
    results: dict[str, InstallStep] = {}
    for name, step in (
        ("agent_project", install_agent_project),
        ("note_script", install_note_script),
        ("controller_script", install_controller),
    ):
        try:
            results[name] = step()
        except OSError as exc:  # a missing FL folder, or one this user cannot write
            results[name] = InstallStep(status="FAIL", detail=str(exc))
    results["midi_assignment"] = configure_midi()
    if sys.platform == "win32":
        results["midi_ports"] = check_midi_ports()
    if bridge_library is not None:
        results["bridge"] = bridge.install_built(bridge_library)
    elif with_bridge:
        results["bridge"] = bridge.install_release()
    results["sound_packs"] = sound_packs.install()
    results["sound_search"] = sound_search.install()
    results["warm"] = warm()
    if with_clients:
        results["mcp_clients"] = install_mcp_clients()
    return results


NEXT_STEPS = (
    "Next: open FLMCP Agent.flp in FL Studio (File > Open, FL's Projects folder), "
    "then start or restart your MCP client (it launches the server). "
    "Check the connection any time with fl-mcp-doctor."
)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Install what FL Studio needs for FL MCP, for this user: the scripts, the MIDI "
        "assignment, the agent project, the Bridge plugin, and MCP client entries. "
        "Safe to rerun; close FL Studio first."
    )
    parser.add_argument("--json", action="store_true", help="print one JSON object of step results")
    parser.add_argument("--no-clients", action="store_true",
                        help="skip registering fl-studio in detected MCP clients "
                        "(Claude Desktop, Claude Code, Codex, Antigravity, OpenCode, Cursor, VS Code, Windsurf)")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--bridge", type=Path, metavar="PATH",
                        help=f"install this Bridge library ({bridge_binary_name()}) instead of the prebuilt release")
    source.add_argument("--no-bridge", action="store_true",
                        help="for hosts that install their own Bridge build (CI, provisioned boxes): skip the "
                        "Bridge step. The engine still needs a Bridge in FL; a normal install never uses this")
    args = parser.parse_args(argv)
    results = install_all(args.bridge, with_bridge=not args.no_bridge, with_clients=not args.no_clients)
    failed = any(step.status == "FAIL" for step in results.values())
    waiting = [name for name, step in results.items() if step.status == "WARN"]
    if args.json:
        print(json.dumps({name: step.model_dump() for name, step in results.items()}))
    else:
        for name, step in results.items():
            print(f"  [{step.status}] {name}: {step.detail}")
        if failed:
            footer = "Some steps failed; fix them and rerun fl-mcp-install."
        elif waiting:
            # A missing Bridge means no render: "Next: open FL" read as done (2026-10-26).
            footer = f"Not finished: {', '.join(waiting)} needs you (see WARN above); fix it and rerun fl-mcp-install."
        else:
            footer = NEXT_STEPS
        print("\n" + footer)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
