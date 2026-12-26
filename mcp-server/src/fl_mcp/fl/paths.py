"""Where FL Studio and our own data live on this machine.

Two distinct trees, easy to conflate:

* FL's sandboxed Settings tree (``fl_settings_dirs``). FL's embedded Python
  has a restricted ``open()``: a piano roll script can *see* a file anywhere
  (``os.path.exists`` works) but can only *read* files inside FL's own data
  tree - anything else fails with ``<class '_io.FileIO'> returned NULL
  without setting an exception``. So the v0 script spool lives under
  'Image-Line/FL Studio/Settings' (verified on macOS FL 2025, docs/10).

* Our per-user app-data root (``app_data_root``, docs/11 "Storage layout"):

      ~/Library/Application Support/FLMCP/     (macOS)
      %LOCALAPPDATA%\\FLMCP\\                    (Windows)
      ~/.local/share/FLMCP/                    (other POSIX)
      +-- spool/<session>/...        SpoolSession dirs - GC'd on start
      +-- projects/<project-key>/    shadow.json, actions.jsonl, manifest.json,
                                     params/<plugin>.json
      +-- sounds/CC0/<pack>/...      the CC0 sample packs (sound_packs.py)
      +-- logs/                      the server's and the broker's logs (logs.py)
      +-- user-sounds/               roots.json, user-index.npz (user_sounds.py)

  The Bridge plugin and the store are native/host code with no sandbox
  restriction, so their data lives in the conventional location.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from xml.sax.saxutils import unescape


def fl_app() -> Path:
    """The FL Studio application bundle to drive.

    ``$FL_APP`` wins if set (the operator knows where it is); otherwise the
    newest installed ``/Applications/FL Studio*.app`` - so a machine with FL
    2026 is never targeted with a hardcoded 2025 path. One resolver, so the
    server and the e2e harness never disagree on which app to launch.
    """
    override = os.environ.get("FL_APP")
    if override:
        return Path(override)
    if sys.platform == "win32":
        program_files = os.environ.get("PROGRAMFILES", r"C:\\Program Files")
        installed = sorted(Path(program_files).glob("Image-Line/FL Studio*/FL64.exe"), key=lambda p: _fl_version(p.parent))
        return installed[-1] if installed else Path(program_files) / "Image-Line" / "FL Studio" / "FL64.exe"
    installed = sorted(Path("/Applications").glob("FL Studio*.app"), key=_fl_version)
    return installed[-1] if installed else Path("/Applications/FL Studio.app")


def _fl_version(install: Path) -> int:
    """The number in 'FL Studio 2026' or 'FL Studio 21.app' (0 when unnumbered).
    By number, not by name: 'FL Studio 21' sorts after 'FL Studio 2026' as text,
    which put an upgrader's Bridge into their old FL."""
    match = re.search(r"FL Studio (\d+)", install.name)
    return int(match.group(1)) if match else 0


def fl_patches_dir() -> Path:
    """FL's stock content folder (plugin presets, sample packs) inside its install."""
    if sys.platform == "win32":
        return fl_app().parent / "Data" / "Patches"
    return fl_app() / "Contents" / "Resources" / "FL" / "Data" / "Patches"


BRIDGE_NAME = "FL MCP Bridge"


def bridge_plugin_dir() -> Path:
    """Where FL loads the native Bridge effect from: inside FL's own install,
    the only place FL looks for native ("Fruity") plugins.

    macOS: <FL Studio.app>/Contents/Resources/FL/Plugins/Fruity/Effects/FL MCP Bridge
    Windows: <FL install>\\Plugins\\Fruity\\Effects\\FL MCP Bridge (fl_app() is FL64.exe)
    """
    if sys.platform == "win32":
        return fl_app().parent / "Plugins" / "Fruity" / "Effects" / BRIDGE_NAME
    return fl_app() / "Contents" / "Resources" / "FL" / "Plugins" / "Fruity" / "Effects" / BRIDGE_NAME


def bridge_binary_name() -> str:
    """The Bridge library file FL expects on this OS (FL's _x64 naming on both)."""
    return f"{BRIDGE_NAME}_x64.dll" if sys.platform == "win32" else f"{BRIDGE_NAME}_x64.dylib"


# Subdirectories of FL's Settings folder that hold the spool.
#
# FL's permissions are asymmetric and narrower for writes than reads. Measured
# on FL Studio 2025 (from the script's own report of which roots accepted a
# write):
#
#   Settings/Piano roll scripts/         read + write
#   Settings/Piano roll scripts/FLMCP/   read + write   <- preferred
#   Settings/FLMCP/                      read only      <- unusable, dropped
#
# So write access follows 'Piano roll scripts' recursively, not all of
# 'Settings'. The dedicated subfolder is preferred to keep spool files out of
# the folder FL scans for scripts; the bare folder is the fallback.
SPOOL_SUBDIRS = ("Piano roll scripts/FLMCP", "Piano roll scripts")


def reg_xml_path() -> Path:
    """FL's macOS preferences file (its emulated registry). A function, not an
    import-time constant: binding Path.home() at import captured ambient config
    before a test (or an unusual HOME) could redirect it. FL for Windows has no
    reg.xml; it uses the real registry (see install.configure_midi_registry).
    """
    return Path.home() / "Library" / "Preferences" / "Image-Line" / "reg.xml"


_SHARED_DATA = re.compile(r'<Value Name="Shared data"[^>]*>([^<]*)</Value>')


def _windows_registry_user_data_dir() -> Path | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Image-Line\Shared\Paths") as key:
            raw, _ = winreg.QueryValueEx(key, "Shared data")
    except OSError:
        return None
    cleaned = str(raw).strip().rstrip("/\\") if raw else ""
    return Path(cleaned) if cleaned else None


def _registered_user_data_dir() -> Path | None:
    """The folder FL records as its user data folder (Options > File settings),
    or None when reg.xml / HKCU Shared\\Paths or the value is missing."""
    win_reg = _windows_registry_user_data_dir()
    if win_reg is not None:
        return win_reg
    try:
        text = reg_xml_path().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _SHARED_DATA.search(text)
    value = unescape(match.group(1)).strip().rstrip("/\\") if match else ""
    return Path(value) if value else None


def fl_user_data_dir() -> Path:
    """FL's user data folder: what FL's registry/reg.xml records (the user can move it),
    else OneDrive Documents on Windows 11 when active, else ~/Documents/Image-Line."""
    registered = _registered_user_data_dir()
    if registered is not None:
        return registered
    home = Path.home()
    default = home / "Documents" / "Image-Line"
    if sys.platform == "win32":
        one_drive = os.environ.get("ONEDRIVE")
        od_root = (Path(one_drive) if one_drive else home / "OneDrive") / "Documents" / "Image-Line"
        if (od_root / "FL Studio" / "Settings").is_dir() or (not default.is_dir() and od_root.is_dir()):
            return od_root
    return default


def fl_settings_dirs() -> list[Path]:
    """Candidate 'Image-Line/FL Studio/Settings' directories, most likely first.
    A folder FL records for itself is the only candidate: an old default left
    behind after a move is stale, not a second spool."""
    registered = _registered_user_data_dir()
    if registered:
        settings = registered / "FL Studio" / "Settings"
        return [settings] if settings.is_dir() else []
    home = Path.home()
    if sys.platform == "win32":
        one_drive = os.environ.get("ONEDRIVE")
        od_root = (Path(one_drive) if one_drive else home / "OneDrive") / "Documents" / "Image-Line"
        roots = [od_root, home / "Documents" / "Image-Line"]
    else:
        roots = [home / "Documents" / "Image-Line", home / "Image-Line"]
    seen: list[Path] = []
    for r in roots:
        candidate = r / "FL Studio" / "Settings"
        if candidate.is_dir() and candidate not in seen:
            seen.append(candidate)
    return seen


def primary_settings_dir() -> Path | None:
    dirs = fl_settings_dirs()
    return dirs[0] if dirs else None


def piano_roll_scripts_dir() -> Path | None:
    for settings in fl_settings_dirs():
        target = settings / "Piano roll scripts"
        if target.is_dir():
            return target
    return None


def app_data_root() -> Path:
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "FLMCP"
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else home / "AppData" / "Local"
        return base / "FLMCP"
    return home / ".local" / "share" / "FLMCP"


def numba_cache_dir() -> Path:
    """Where numba keeps the code it compiles for the server (librosa's stretch). Its default, beside the
    source, is an install the user may not write, where Windows' tempfile retries forever (arena box,
    0.1.28: place() hung)."""
    return app_data_root() / "numba"


def log_dir() -> Path:
    """Where the server and the broker keep their logs (logs.py)."""
    return app_data_root() / "logs"


def sound_library_dir() -> Path:
    """The CC0 sample packs fl-mcp-install downloads (sound_packs.py): ``CC0/<pack>/...``.
    The run kernel may read it, like FL's stock folder (docs/38)."""
    return app_data_root() / "sounds"


def sound_search_dir() -> Path:
    """The models fl-mcp-install downloads (fl/sound_search.py): the sound model and the
    sound index fl.sounds ranks by, and the stem model fl.separate splits with. Read by the
    server only, never the run kernel."""
    return app_data_root() / "sound-search"


def user_sounds_dir() -> Path:
    """User-registered external sample folders and their index (user_sounds.py):
    ``roots.json`` and ``user-index.npz``. Read by the server only, never the run kernel;
    each registered folder itself is granted read-only to the kernel (docs/38)."""
    return app_data_root() / "user-sounds"


def projects_dir() -> Path:
    return app_data_root() / "projects"


def project_dir(project_key: str) -> Path:
    # A key containing a separator is a bug at the call site, not a layout
    # choice: pathlib REPLACES the base when joined with an absolute path, so
    # an absolute key would silently point the store at (say) the .flp file
    # itself - found live when a full project path was used as the key.
    if "/" in project_key or "\\" in project_key:
        raise ValueError(f"project_key must be a single path component, got {project_key!r}")
    return projects_dir() / project_key
