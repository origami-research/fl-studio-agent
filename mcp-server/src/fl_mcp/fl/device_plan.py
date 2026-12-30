"""Produce a closed-host device plan. Only Desktop publishes these resources."""

from __future__ import annotations

import base64
import hashlib
import stat
import subprocess
import sys
from pathlib import Path

from fl_mcp import profile

from . import bridge, client_pins, install
from . import paths as flpaths
from .process import running_fl_app


class PlanError(OSError):
    """A setup failure with a recovery code independent of local paths and diagnostics."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


def _read(path: Path) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_reparse_tag", 0):
        raise flpaths.LinkedPath("Expected an ordinary unlinked device file")
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Expected an ordinary unlinked device file")
    return path.read_bytes()


def registry_plan(registry: install.FLRegistry, major: int) -> list[dict]:
    """Describe FL's string values only. Desktop verifies original types before writing."""
    name = f"FL Studio {major}"
    root = f"{install.IMAGE_LINE_KEY}\\{name}"
    if name not in registry.subkeys(install.IMAGE_LINE_KEY):
        raise PlanError("fl_not_initialized", "Start FL once to create MIDI settings")
    owned = {**install.WINDOWS_ASSIGNMENT, **install.FL_OPTIONS}
    if install.RES_PORT_NAME in registry.subkeys(rf"{root}\Devices\MIDI input"):
        owned = {install.RES_INPUT: None, **owned}
    keys = {f"{root}\\{suffix}": values for suffix, values in owned.items()}
    result = []
    for path, after in keys.items():
        try:
            before = registry.values(path)
        except flpaths.InvalidPreferences as exc:
            raise PlanError("invalid_preferences", str(exc)) from exc
        if path.removeprefix(f"{root}\\") in install.FL_OPTIONS:
            before = {key: before[key] for key in after if key in before}
        missing = []
        probe = path
        while probe != root:
            parent, _, name = probe.rpartition("\\")
            if name in registry.subkeys(parent):
                break
            missing.append(probe)
            probe = parent
        result.append({"key": path, "before": before, "after": after,
                       "existed": not missing, "parents": missing[1:]})
    return result


def midi_ready(major: int) -> bool | None:
    """Whether FL's settings assign the controller and let it reply, read only. None when they cannot be read.
    FL adds values of its own to these keys, and lists our reply port as an input again, so only what setup
    writes is compared."""
    try:
        if sys.platform != "win32":
            data = _read(install.reg_xml_path())
            state = install._reg_xml_state((data or b"").decode(), major)
            return None if state == "invalid" else state == "ok"
        rows = registry_plan(install.CurrentUserRegistry(), major)
    except (OSError, ValueError, LookupError):
        return None
    return all(row["before"].get(name) == value for row in rows for name, value in (row["after"] or {}).items())


def open_fl_midi_ready(pid: int) -> bool | None:
    """``midi_ready`` for the FL Studio this process runs. None when that cannot be told."""
    try:
        installed = profile.inspect_host(running_fl_app(pid)).installation
    except (OSError, subprocess.SubprocessError, IndexError, RuntimeError):
        return None
    return midi_ready(installed.major) if installed else None


def _midi_xml(original: bytes | None, major: int) -> bytes:
    if original is None:
        raise PlanError("fl_not_initialized", "Start FL once to create preferences")
    try:
        text = original.decode()
        state = install._reg_xml_state(text, major)
        if state == "midi_disabled":
            raise PlanError("midi_disabled", "Enable MIDI output in FL Studio")
        if state == "no_fl":
            raise PlanError("fl_not_initialized", "Start FL once to create preferences")
        if state == "ok":
            return original
        if state == "stale":
            updated = install._patch_reg_xml(text, major)
            if install._reg_xml_state(updated, major) == "ok":
                return updated.encode()
    except (ValueError, LookupError) as exc:
        raise PlanError("invalid_preferences", "Cannot read FL MIDI settings") from exc
    raise PlanError("invalid_preferences", "Cannot verify FL MIDI settings")


def _identity(installation: profile.Installation) -> dict:
    return {"engine": installation.engine_sha256, "launcher": installation.launcher_sha256}


def _host_row(host: profile.Host) -> dict:
    """Report disk prerequisites only. No release, MIDI port, running process or project probes."""
    found = host.installation
    row = {
        "app": str(host.app), "version": found.version if found else None,
        "build": found.build if found else None, "major": found.major if found else None,
        "host": _identity(found) if found else None, "bridge_sha256": None, "state": "unreadable",
    }
    if found is None:
        if isinstance(host.error, flpaths.LinkedPath):
            row["state"] = "linked"
        return row

    try:
        plugin = bridge.checked_plugin_dir(host.app)
        binary = _read(plugin / bridge.bridge_binary_name())
        if binary is not None:
            row["bridge_sha256"] = hashlib.sha256(binary).hexdigest()
        if not plugin.parent.is_dir():
            return row
        if sys.platform == "win32":
            registry_plan(install.CurrentUserRegistry(), found.major)
        else:
            _midi_xml(_read(install.reg_xml_path()), found.major)
        install._controller_target()
        row["state"] = "ready"
    except flpaths.InvalidPreferences:
        row["state"] = "invalid_preferences"
    except flpaths.LinkedPath:
        row["state"] = "linked"
    except FileNotFoundError:
        row["state"] = "not_initialized"
    except PlanError as exc:
        row["state"] = "not_initialized" if exc.code == "fl_not_initialized" else exc.code
    except (OSError, ValueError, RuntimeError):
        row["state"] = "unreadable"
    return row


def list_hosts() -> list[dict]:
    return [_host_row(host) for host in profile.installations()]


def _bundled_release(bundle: Path, app: Path) -> bridge.Release:
    # Only the planner consumes local media. Never let a missing file
    # turn into a network install or authorize a standalone write.
    def local_asset(url: str) -> bytes:
        name = url.rsplit("/", 1)[1]
        if name not in (bridge.CHECKSUMS_ASSET, bridge.RELEASE_ASSETS[sys.platform]):
            raise ValueError("Unexpected release asset")
        data = _read(bundle / name)
        if not data:
            raise ValueError("Missing release asset")
        return data

    return bridge.prepare_release(app, local_asset)


def prepare(bundle: Path | None = None) -> dict:
    """Plan device changes without publishing them. A bundle needs no audio setup.
    A successful plan also removes the retired piano-roll script, as setup does."""
    # Read before anything here writes. Desktop tells the producer; nothing is changed or refused.
    client_engines = client_pins.client_engines()
    host = bridge.preferred_host()
    if host is None or host.installation is None:
        raise OSError("No readable FL Studio installation")
    installation = host.installation
    if install.fl_process_running():
        raise PlanError("busy", "Close FL Studio before setup")
    try:
        target = install._controller_target()
    except FileNotFoundError as exc:
        raise PlanError("fl_not_initialized", "Start FL once to create settings") from exc
    except flpaths.InvalidPreferences as exc:
        raise PlanError("invalid_preferences", "Cannot identify FL settings") from exc
    plugin = bridge.bridge_plugin_dir(host.app)
    library = plugin / bridge.bridge_binary_name()
    if plugin.is_symlink():
        raise OSError("Cannot plan a linked device directory")
    paths = {
        "binary": library,
        "plugin": plugin / "Plugin.nfo",
        "source": plugin / bridge.SOURCE_RECORD,
        "label": plugin / profile.BRIDGE_BUILD_RECORD,
    }
    # FL keeps old settings after an upgrade or uninstall. Configure the
    # version that is installed, even with a newer key.
    major = installation.major
    windows = sys.platform == "win32"
    if not windows:
        paths["midi"] = install.reg_xml_path()
    snapshot = {name: _read(path) for name, path in paths.items()}
    after = {}
    report = {"client_engines": client_engines}
    registry = []
    if windows:
        registry = registry_plan(install.CurrentUserRegistry(), major)
        ports = install.check_midi_ports()
        if ports.status != "OK":
            raise PlanError("missing_midi", "Cannot open the loopMIDI ports")
        report["midi_ports"] = ports.model_dump()
    else:
        after["midi"] = _midi_xml(snapshot["midi"], major)

    try:
        release = bridge.prepare_release(host.app) if bundle is None else _bundled_release(bundle, host.app)
    except PermissionError:
        raise
    except (OSError, ValueError) as exc:
        raise PlanError("bridge_unavailable", "Cannot obtain a verified Bridge for this installation") from exc
    if release.library != library.resolve():
        raise OSError("FL application changed")
    digest = hashlib.sha256(release.data).hexdigest()
    after.update(binary=release.data, source=f"{release.source}\nsha256 {digest}\n".encode(),
                 plugin=b"ps_Vendorname=FL MCP\n", label=f"{installation.label()}\n".encode())
    # Desktop verifies the staged server separately. Leave time stretching
    # to the first mismatched loop instead of compiling it on every repair.
    if bundle is None:
        steps = {
            "warm": install.warm,
            "sound_packs": install.sound_packs.install,
            "sound_search": install.sound_search.install,
        }
        for name, run in steps.items():
            step = run()
            if step.status == "FAIL" or (name == "warm" and step.status != "OK"):
                raise OSError(step.detail)
            report[name] = step.model_dump()
    if bridge.preferred_host() != host or any(
        _read(path) != snapshot[key] for key, path in paths.items()
    ):
        raise OSError("FL changed while preparing setup")
    plan = install.install_controller(target, defer=True)
    report["controller_plan"] = plan.model_dump()
    # Not part of Desktop's transaction: nothing uses the file, and only our unchanged copy goes.
    report["retired_script"] = install.remove_retired_script().model_dump()
    report.update({key: {"status": "OK"} for key in ("bridge", "midi_assignment")})
    report["devices"] = {
        "build": installation.build, "library": str(library), "registry": registry,
        "host": _identity(installation),
        "files": {
            key: {"previous": hashlib.sha256(old).hexdigest() if old is not None else None,
                  "data": base64.b64encode(after[key]).decode()}
            for key, old in snapshot.items()
        },
    }
    return report
