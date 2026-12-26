"""Produce a closed-host device plan. Only Desktop publishes these resources."""

from __future__ import annotations

import base64
import hashlib
import stat
import sys
from importlib.resources import files
from pathlib import Path

from fl_mcp import profile

from . import bridge, install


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
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_reparse_tag", 0):
        raise OSError("Expected an ordinary unlinked device file")
    return path.read_bytes()


def registry_plan(registry: install.FLRegistry, major: int) -> list[dict]:
    """Describe FL's string values only. Desktop verifies original types before writing."""
    name = f"FL Studio {major}"
    root = f"{install.IMAGE_LINE_KEY}\\{name}"
    if name not in registry.subkeys(install.IMAGE_LINE_KEY):
        raise PlanError("fl_not_initialized", "Start FL once to create MIDI settings")
    keys = dict.fromkeys(install._stale_device_keys(registry, root + r"\Devices"))
    keys.update({f"{root}\\{suffix}": values for suffix, values in install.WINDOWS_ASSIGNMENT.items()})
    keys.update({f"{root}\\{suffix}": values for suffix, values in install.FL_OPTIONS.items()})
    result = []
    for path, after in keys.items():
        before = registry.values(path)
        if path.endswith(r"\General\StepSeqForm"):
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


def _bundled_release(bundle: Path) -> bridge.Release:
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

    return bridge.prepare_release(local_asset)


def prepare(bundle: Path | None = None) -> dict:
    """Downloads and cache warmup may occur. No FL project, preferences, plugin or controller writes."""
    approved = profile.load_profile(live=True)
    check = profile.check_build(approved)
    if not check.supported or not check.build:
        raise OSError("Check this FL Studio installation before setup")
    if install.fl_process_running():
        raise PlanError("busy", "Close FL Studio before setup")
    try:
        target = install._controller_target()
    except FileNotFoundError as exc:
        raise PlanError("fl_not_initialized", "Start FL once to create settings") from exc
    notes = install.piano_roll_scripts_dir()
    if notes is None:
        raise PlanError("fl_not_initialized", "Start FL once to create the piano roll scripts folder")
    if notes.parent != target.path.parents[2]:
        raise OSError("Expected piano roll scripts in the selected FL settings")
    plugin = bridge.bridge_plugin_dir()
    library = plugin / bridge.bridge_binary_name()
    if plugin.is_symlink() or notes.is_symlink():
        raise OSError("Cannot plan a linked device directory")
    paths = {
        "notes": notes / install.SCRIPT_FILENAME,
        "binary": library,
        "plugin": plugin / "Plugin.nfo",
        "source": plugin / bridge.SOURCE_RECORD,
        "label": plugin / profile.BRIDGE_BUILD_RECORD,
    }
    # FL keeps old settings after an upgrade or uninstall. Configure the
    # host whose binaries passed the build check, even with a newer key.
    major = int(approved.meta.fl_version.split(".")[0])
    windows = sys.platform == "win32"
    if not windows:
        paths["midi"] = install.reg_xml_path()
    snapshot = {name: _read(path) for name, path in paths.items()}
    after = {"notes": files("fl_mcp.fl_scripts").joinpath(install.SCRIPT_FILENAME).read_bytes()}
    report = {}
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
        release = bridge.prepare_release() if bundle is None else _bundled_release(bundle)
    except PermissionError:
        raise
    except (OSError, ValueError) as exc:
        raise PlanError("bridge_unavailable", "Cannot obtain a verified Bridge for this installation") from exc
    if release.library != library.resolve():
        raise OSError("FL application changed")
    digest = hashlib.sha256(release.data).hexdigest()
    after.update(binary=release.data, source=f"{release.source}\nsha256 {digest}\n".encode(),
                 plugin=b"ps_Vendorname=FL MCP\n", label=f"{check.detail}\n".encode())
    steps = {"warm": install.warm}
    if bundle is None:
        steps.update(sound_packs=install.sound_packs.install, sound_search=install.sound_search.install)
    for name, run in steps.items():
        step = run()
        if step.status == "FAIL" or (name == "warm" and step.status != "OK"):
            raise OSError(step.detail)
        report[name] = step.model_dump()
    if profile.check_build(approved) != check or bridge.bridge_plugin_dir() != plugin or any(
        _read(path) != snapshot[key] for key, path in paths.items()
    ):
        raise OSError("FL changed while preparing setup")
    plan = install.install_controller(target, defer=True)
    report["controller_plan"] = plan.model_dump()
    report.update({key: {"status": "OK"} for key in ("note_script", "bridge", "midi_assignment")})
    report["devices"] = {
        "build": check.build, "library": str(library), "registry": registry,
        "host": {"engine": approved.meta.engine_dylib_sha256, "launcher": approved.meta.launcher_sha256},
        "files": {
            key: {"previous": hashlib.sha256(old).hexdigest() if old is not None else None,
                  "data": base64.b64encode(after[key]).decode()}
            for key, old in snapshot.items()
        },
    }
    return report
