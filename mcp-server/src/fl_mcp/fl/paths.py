"""Where FL Studio and our own data live on this machine.

Two distinct trees, easy to conflate:

* FL's sandboxed Settings tree (``fl_settings_dirs``). FL's embedded Python
  has a restricted ``open()``: a piano roll script can *see* a file anywhere
  (``os.path.exists`` works) but can only *read* files inside FL's own data
  tree - anything else fails with ``<class '_io.FileIO'> returned NULL
  without setting an exception``. So the v0 script spool lives under
  'Image-Line/FL Studio/Settings' (verified on macOS FL 2025).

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
import stat
import sys
from pathlib import Path
from xml.sax.saxutils import unescape

SYSTEM_APPLICATIONS = Path("/Applications")


class InvalidPreferences(OSError):
    """The user's settings do not identify one safe target."""


class LinkedPath(OSError):
    """A setup target redirects a write outside its installation."""


def check_unlinked(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) or (
        stat.S_ISREG(info.st_mode) and info.st_nlink != 1
    ):
        raise LinkedPath(f"Cannot install through a linked path at {path}")


def fl_apps() -> list[Path]:
    """Candidate launch paths. FL_APP explicitly limits setup and launch to one host."""
    if override := os.environ.get("FL_APP"):
        return [Path(override)]
    return standard_fl_apps()


def standard_fl_apps() -> list[Path]:
    """All standard installations, including those outside an explicit FL_APP selection."""
    if sys.platform == "win32":
        root = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Image-Line"
        apps = root.glob("FL Studio*/FL64.exe")
        return sorted(apps, key=lambda p: (_fl_version(p.parent), p))
    apps = (app for root in (Path.home() / "Applications", SYSTEM_APPLICATIONS)
            for app in root.glob("FL Studio*.app"))
    return sorted(apps, key=lambda p: (_fl_version(p), p))


def matches_fl_app(app: Path) -> bool:
    """A running process may serve an explicit selection only at that exact application."""
    if not (pin := os.environ.get("FL_APP")):
        return True
    selected = Path(pin)
    return selected.is_absolute() and ".." not in selected.parts and selected.resolve() == app.resolve()


def fl_app() -> Path:
    """Launch one app by default. Setup verifies each candidate independently."""
    if installed := fl_apps():
        return installed[-1]
    if sys.platform == "win32":
        return Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Image-Line/FL Studio/FL64.exe"
    return Path("/Applications/FL Studio.app")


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


def bridge_plugin_dir(app: Path | None = None) -> Path:
    """Where FL (``app``, or the one fl_app() finds) loads the native Bridge effect from:
    inside its own install, the only place FL looks for native ("Fruity") plugins.

    macOS: <FL Studio.app>/Contents/Resources/FL/Plugins/Fruity/Effects/FL MCP Bridge
    Windows: <FL install>\\Plugins\\Fruity\\Effects\\FL MCP Bridge (``app`` is FL64.exe)
    """
    app = app or fl_app()
    if sys.platform == "win32":
        return app.parent / "Plugins" / "Fruity" / "Effects" / BRIDGE_NAME
    return app / "Contents" / "Resources" / "FL" / "Plugins" / "Fruity" / "Effects" / BRIDGE_NAME


def bridge_binary_name() -> str:
    """The Bridge library file FL expects on this OS (FL's _x64 naming on both)."""
    return f"{BRIDGE_NAME}_x64.dll" if sys.platform == "win32" else f"{BRIDGE_NAME}_x64.dylib"


# Under 'Settings'. Each FL process has its mailbox in a folder named by its process id here.
SPOOL_SUBDIRS = ("Piano roll scripts/FLMCP",)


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
            raw, kind = winreg.QueryValueEx(key, "Shared data")
    except FileNotFoundError:
        return None
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(raw, str):
        raise InvalidPreferences("Invalid FL Shared data registry value")
    cleaned = raw.strip().rstrip("/\\") if raw else ""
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
    roots = {
        Path(unescape(value, {"&quot;": '"', "&apos;": "'"}).strip())
        for value in _SHARED_DATA.findall(text) if value.strip()
    }
    if len(roots) > 1:
        raise InvalidPreferences("Conflicting FL Studio user data folders in reg.xml. Check File settings in FL Studio.")
    return next(iter(roots), None)


def _data_roots() -> tuple[Path, ...]:
    """A moved library is exclusive, even when currently offline."""
    registered = _registered_user_data_dir()
    if registered is not None:
        return (registered,)
    home = Path.home()
    default = home / "Documents" / "Image-Line"
    if sys.platform == "win32":
        cloud = Path(os.environ.get("ONEDRIVE") or home / "OneDrive")
        return cloud / "Documents" / "Image-Line", default
    return default, home / "Image-Line"


def fl_user_data_dir() -> Path:
    """Use the same priority as the controller and Bridge, even on a custom install."""
    roots = _data_roots()
    for root in roots:
        if (root / "FL Studio" / "Settings").is_dir():
            return root
    if sys.platform == "win32" and (roots[-1].is_dir() or not roots[0].is_dir()):
        return roots[-1]
    return roots[0]


def fl_settings_dirs() -> list[Path]:
    """Existing FL settings directories in device installation order."""
    return [settings for root in dict.fromkeys(_data_roots()) if (settings := root / "FL Studio" / "Settings").is_dir()]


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
