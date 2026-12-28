"""The capability profile: every version-specific FL fact, in one loadable artifact.

One discovery run against one FL install emits one JSON document (docs/research/
r4-streamline-and-audit.md §A1) describing that exact build: struct layouts read
from FL's own RTTI, the dispatcher surface, the live-probe verdicts, the file
format facts. This module is the runtime loader for that document, and the
single home the hardcoded constants migrate into (docs/27 §4).

It also owns reading the installed FL Studio (``read_installation``). Any
version installs and runs, and a live session reads no fact from here.

Loader precedence:

    FLMCP_PROFILE env var           - explicit override, fails loudly if bad
    <spool>/profile.json            - the per-install profile discovery wrote
    packaged profiles/ matching     - the checked-in baseline for the detected
      the installed FL version        FL version
    BUILTIN_FALLBACK                - offline facts from the original packaged
                                      profile, with separate provenance and a
                                      warning naming each fact

Everything is a frozen dataclass: a profile is evidence, not state.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import plistlib
import stat
import sys
from dataclasses import asdict, dataclass, field, replace
from importlib import resources
from pathlib import Path
from xml.parsers.expat import ExpatError

from fl_mcp.fl import paths as flpaths

log = logging.getLogger(__name__)

PROFILE_VERSION = 1
PROFILE_FILENAME = "profile.json"


# --- the facts ---------------------------------------------------------------


@dataclass(frozen=True)
class ProfileMeta:
    fl_version: str  # "26.1.5"
    fl_build: int  # 5384
    arch: str  # "arm64"
    os: str  # "macOS 26.5.1"
    generated: str  # ISO-8601 timestamp of the discovery run
    engine_dylib_sha256: str  # of the shipped (fat) FLEngine_x64.dylib
    sources: tuple[str, ...]  # e.g. ("rtti", "vmt", "live-probe")
    launcher_sha256: str | None = None  # Windows also has a distinct FL64.exe


@dataclass(frozen=True)
class UnsafeFact:
    """A dispatcher id that must never be called blind, with its evidence."""

    hazard: str  # "crashes_host" | "hangs_host"
    evidence: str  # pointer into the evidence tree


@dataclass(frozen=True)
class DispatcherFacts:
    vmt_first_method_offset: int  # 200: the FPC VMT header size
    host_dispatcher_addr: int  # TFruityHost.Dispatcher in the arm64 slice
    jump_table_addr: int  # the id jump table the dispatcher indexes
    handled_max_id: int  # ids 0..this are the whole handled surface
    inert_in_range: tuple[int, ...]  # in-range ids that hit the default branch
    unsafe: dict[int, UnsafeFact] = field(default_factory=dict)


@dataclass(frozen=True)
class StructField:
    name: str  # SDK label (RTTI carries no field names; order is declaration order)
    offset: int  # scraped from FL's record RTTI
    type: str  # RTTI type name: "LongInt" | "Single" | "SmallInt" | "PChar" | "array"


@dataclass(frozen=True)
class StructLayout:
    size: int  # RecSize from the RTTI (for TNotesParams: with one note)
    fields: tuple[StructField, ...]


@dataclass(frozen=True)
class GetterFact:
    id: int
    name: str
    convention: str  # "guarded_buffer" | "index_only" | "returns_pointer"
    median_ns: int


@dataclass(frozen=True)
class FlpFacts:
    event_size_overrides: dict[int, int] = field(default_factory=dict)
    playlist_stride: int = 88
    note_flags_default: int = 0x4000


@dataclass(frozen=True)
class FstFieldFact:
    offset: int
    value: int


@dataclass(frozen=True)
class FstFacts:
    version_string: str  # "11.5.5"
    wrapper_bytes: int  # 52-byte plugin-wrapper record (event 212)
    wrapper_kind: FstFieldFact  # 2 @ offset 8 marks a third-party native plugin
    wrapper_generator: FstFieldFact  # 16 @ offset 16 marks a generator (0 = effect)


@dataclass(frozen=True)
class TickFacts:
    mean_ms: float
    max_ms: float
    frontmost_required: bool


@dataclass(frozen=True)
class CapabilityProfile:
    meta: ProfileMeta
    dispatcher: DispatcherFacts
    structs: dict[str, StructLayout]
    getters: tuple[GetterFact, ...]
    push_events: frozenset[str]
    flp: FlpFacts
    fst: FstFacts
    ppq_default: int
    tick: TickFacts
    spool_roots: tuple[str, ...]


# --- JSON <-> dataclass ------------------------------------------------------


class ProfileError(ValueError):
    """A profile document that cannot be trusted: unreadable, wrong version, malformed."""


@dataclass(frozen=True)
class FLBuild:
    version: str
    build: int
    arch: str
    system: str = "macOS"

    @property
    def major(self) -> int:
        """FL stores preferences by major, including across different minor releases."""
        return int(self.version.partition(".")[0])

    def label(self) -> str:
        return f"FL {self.version} build {self.build} ({self.arch})"

    def matches(self, meta: ProfileMeta) -> bool:
        return (self.version, self.build, self.arch, self.system) == (
            meta.fl_version, meta.fl_build, meta.arch, meta.os.partition(" ")[0],
        )


@dataclass(frozen=True, kw_only=True)
class Installation(FLBuild):
    """The FL Studio on disk: its version and the hashes of the files that carry it."""

    engine_sha256: str
    launcher_sha256: str | None  # FL64.exe on Windows; a Mac bundle has no separate one


def _arch() -> str:
    machine = platform.machine().lower()
    return {"aarch64": "arm64", "amd64": "x86_64"}.get(machine, machine)


def _addr(value: object) -> int:
    """Addresses are hex strings in JSON ("0x427bc0") and ints in memory."""
    if isinstance(value, str):
        return int(value, 16)
    if isinstance(value, int):
        return value
    raise ProfileError(f"not an address: {value!r}")


def _wrapper_field(raw: dict) -> FstFieldFact:
    return FstFieldFact(offset=int(raw["offset"]), value=int(raw["value"]))


def parse_profile(doc: dict) -> CapabilityProfile:
    """Validate + freeze one profile document (the §A1 schema)."""
    version = doc.get("profile_version") if isinstance(doc, dict) else None
    if version != PROFILE_VERSION:
        raise ProfileError(f"profile_version {version!r} != {PROFILE_VERSION}")
    try:
        meta = ProfileMeta(
            fl_version=str(doc["meta"]["fl_version"]),
            fl_build=int(doc["meta"]["fl_build"]),
            arch=str(doc["meta"]["arch"]),
            os=str(doc["meta"]["os"]),
            generated=str(doc["meta"]["generated"]),
            engine_dylib_sha256=str(doc["meta"]["engine_dylib_sha256"]),
            sources=tuple(doc["meta"]["sources"]),
            launcher_sha256=doc["meta"].get("launcher_sha256"),
        )
        d = doc["dispatcher"]
        dispatcher = DispatcherFacts(
            vmt_first_method_offset=int(d["vmt_first_method_offset"]),
            host_dispatcher_addr=_addr(d["host_dispatcher_addr"]),
            jump_table_addr=_addr(d["jump_table_addr"]),
            handled_max_id=int(d["handled_max_id"]),
            inert_in_range=tuple(int(i) for i in d["inert_in_range"]),
            unsafe={
                int(u["id"]): UnsafeFact(hazard=str(u["hazard"]), evidence=str(u["evidence"]))
                for u in d["unsafe"]
            },
        )
        structs = {
            name: StructLayout(
                size=int(s["size"]),
                fields=tuple(
                    StructField(name=str(f["name"]), offset=int(f["offset"]), type=str(f["type"]))
                    for f in s["fields"]
                ),
            )
            for name, s in doc["structs"].items()
        }
        getters = tuple(
            GetterFact(
                id=int(g["id"]),
                name=str(g["name"]),
                convention=str(g["convention"]),
                median_ns=int(g["median_ns"]),
            )
            for g in doc["getters"]
        )
        flp = FlpFacts(
            event_size_overrides={int(k): int(v) for k, v in doc["flp"]["event_size_overrides"].items()},
            playlist_stride=int(doc["flp"]["playlist_stride"]),
            note_flags_default=int(doc["flp"]["note_flags_default"]),
        )
        fst = FstFacts(
            version_string=str(doc["fst"]["version_string"]),
            wrapper_bytes=int(doc["fst"]["wrapper_bytes"]),
            wrapper_kind=_wrapper_field(doc["fst"]["wrapper_kind"]),
            wrapper_generator=_wrapper_field(doc["fst"]["wrapper_generator"]),
        )
        tick = TickFacts(
            mean_ms=float(doc["tick"]["mean_ms"]),
            max_ms=float(doc["tick"]["max_ms"]),
            frontmost_required=bool(doc["tick"]["frontmost_required"]),
        )
        return CapabilityProfile(
            meta=meta,
            dispatcher=dispatcher,
            structs=structs,
            getters=getters,
            push_events=frozenset(doc["push_events"]),
            flp=flp,
            fst=fst,
            ppq_default=int(doc["ppq"]["default"]),
            tick=tick,
            spool_roots=tuple(doc["spool_roots"]),
        )
    except ProfileError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise ProfileError(f"malformed profile document: {exc!r}") from exc


def profile_to_dict(profile: CapabilityProfile) -> dict:
    """Encode the §A1 document, converting only fields with a distinct wire shape."""
    meta = asdict(profile.meta)
    meta["sources"] = list(profile.meta.sources)
    if not profile.meta.launcher_sha256:
        del meta["launcher_sha256"]
    dispatcher = asdict(profile.dispatcher)
    for key in ("host_dispatcher_addr", "jump_table_addr"):
        dispatcher[key] = hex(dispatcher[key])
    dispatcher["inert_in_range"] = list(profile.dispatcher.inert_in_range)
    dispatcher["unsafe"] = [{"id": uid, **fact} for uid, fact in sorted(dispatcher["unsafe"].items())]
    flp = asdict(profile.flp)
    flp["event_size_overrides"] = {str(k): v for k, v in profile.flp.event_size_overrides.items()}
    return {
        "profile_version": PROFILE_VERSION,
        "meta": meta,
        "ppq": {"source": "flp_header_u16_at_4", "default": profile.ppq_default},
        "dispatcher": dispatcher,
        "getters": [asdict(g) for g in profile.getters],
        "push_events": sorted(profile.push_events),
        "tick": asdict(profile.tick),
        "structs": {
            name: {"size": layout.size, "fields": [asdict(f) for f in layout.fields]}
            for name, layout in profile.structs.items()
        },
        "flp": flp,
        "fst": asdict(profile.fst),
        "spool_roots": list(profile.spool_roots),
    }


# Offline defaults must not acquire live evidence from the installation,
# or spool. Load only the reviewed package resource here.
def _offline_profile() -> CapabilityProfile:
    path = resources.files(__package__) / "profiles" / "fl-26.1.5-5384-arm64.json"
    baseline = parse_profile(json.loads(path.read_text(encoding="utf-8")))
    return replace(baseline, meta=replace(baseline.meta, sources=("builtin-fallback",)))


BUILTIN_FALLBACK = _offline_profile()
_FALLBACK_FACTS = {
    # fact name -> (value summary, where the constant lives today)
    "dispatcher.handled_max_id": ("109", "native/abi/fl_dispatch_ledger.h kHandledMaxId"),
    "dispatcher.unsafe": ("ids 94 (crashes), 99 (hangs)", "native/abi/fl_dispatch_ledger.h kLedger"),
    "dispatcher.vmt_first_method_offset": ("200", "native/abi/fl_host_abi.h kFpcVmtHeaderBytes"),
    "structs.TNoteParams/TNotesParams": ("32/52 bytes, Vol=Single@12", "native/bridge/src/bridge_core.cpp static_asserts"),
    "ppq.default": ("96", "native/bridge/src/bridge_core.h kDefaultPPQ"),
    "flp.event_size_overrides": ("{172: 1}", "flpkit _EVENT_SIZE_OVERRIDES"),
    "flp.playlist_stride": ("88", "flpkit stride detector's FL 2026 answer"),
    "flp.note_flags_default": ("0x4000", "flpkit NOTE_FLAGS_DEFAULT"),
    "fst": ("11.5.5, 52-byte wrapper", "git 2ad0d74: native/probe/make_fst.py"),
    "spool_roots": ("Piano roll scripts/FLMCP", "fl_mcp/fl/paths.py SPOOL_SUBDIRS"),
    "tick": ("probe verdicts of 2026-08-30", "native/probe/PROBE_VERDICT_2026-08-30.md"),
}


# --- the loader --------------------------------------------------------------


def _load_file(path: Path) -> CapabilityProfile:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProfileError(f"cannot read profile {path}: {exc}") from exc
    return parse_profile(doc)


def _spool_profile_path() -> Path | None:
    """<spool>/profile.json in the preferred existing spool root, if present."""
    override = os.environ.get("FLMCP_SPOOL_ROOT")
    roots = (
        [Path(override)]
        if override
        else [settings / sub for settings in flpaths.fl_settings_dirs() for sub in flpaths.SPOOL_SUBDIRS]
    )
    for root in roots:
        candidate = root / PROFILE_FILENAME
        if candidate.is_file():
            return candidate
    return None


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def windows_pair_build(launcher_hash: str, engine_hash: str, catalog: dict[str, dict]) -> FLBuild | None:
    """An exact pair must identify a single reviewed Windows installation."""
    matches = []
    for doc in catalog.values():
        meta = parse_profile(doc).meta
        if (meta.os, meta.arch, meta.launcher_sha256, meta.engine_dylib_sha256) == (
            "Windows", "x86_64", launcher_hash, engine_hash,
        ):
            matches.append(FLBuild(meta.fl_version, meta.fl_build, meta.arch, meta.os))
    if len(matches) > 1:
        raise ProfileError("Ambiguous Windows binary pair")
    return matches[0] if matches else None


def _file_stamp(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        raise OSError("Expected an ordinary engine file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _build_from_version(text: str, arch: str, system: str) -> FLBuild | None:
    """Split FL's four-part version ("26.2.3.5893") into version and build."""
    parts = text.split(".")
    if len(parts) != 4 or not all(part.isascii() and part.isdecimal() and len(part) <= 10 for part in parts):
        return None
    if not int(parts[0]) or not int(parts[3]):
        return None
    return FLBuild(".".join(parts[:3]), int(parts[3]), arch, system)


def _windows_version(path: Path) -> str | None:
    """The file version Windows records in an executable, read without loading it."""
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("version")
    api.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
    api.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    api.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    api.GetFileVersionInfoW.restype = wintypes.BOOL
    api.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p]
    api.VerQueryValueW.restype = wintypes.BOOL
    size = api.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return None
    block = ctypes.create_string_buffer(size)
    fixed, length = ctypes.c_void_p(), wintypes.UINT()
    if not api.GetFileVersionInfoW(str(path), 0, size, block) or not api.VerQueryValueW(
        block, "\\", ctypes.byref(fixed), ctypes.byref(length)
    ) or length.value < 16:
        return None
    # The head of VS_FIXEDFILEINFO: signature, structure version, file version high and low.
    signature, _, high, low = ctypes.cast(fixed, ctypes.POINTER(wintypes.DWORD * 4)).contents
    if signature != 0xFEEF04BD:
        return None
    return f"{high >> 16}.{high & 0xFFFF}.{low >> 16}.{low & 0xFFFF}"


@dataclass(frozen=True)
class Host:
    app: Path
    installation: Installation | None
    error: OSError | None = None


def inspect_host(app: Path) -> Host:
    try:
        return Host(app, require_installation(app))
    except OSError as exc:
        return Host(app.absolute(), None, exc)


def installations() -> list[Host]:
    """Inspect every candidate independently. Folder names never identify or rank a build."""
    hosts = [inspect_host(app) for app in dict.fromkeys(flpaths.fl_apps())]

    def version(host: Host) -> tuple[int, ...]:
        found = host.installation
        return (*map(int, found.version.split(".")), found.build) if found else ()

    return sorted(hosts, key=version, reverse=True)


def require_installation(app: Path | None = None) -> Installation:
    """Read the installed FL Studio, or raise OSError saying why it cannot be read."""
    app = app or flpaths.fl_app()
    if not app.is_absolute() or ".." in app.parts:
        raise OSError(f"Set FL_APP to an absolute path without parent references: {app}")
    windows = sys.platform == "win32"
    if windows:
        engine, described_by = app.parent / "FLEngine_x64.dll", app
        found = app.name.lower() == "fl64.exe" and app.is_file()
    elif sys.platform == "darwin":
        contents = app / "Contents"
        engine, described_by = contents / "Libs" / "FLEngine_x64.dylib", contents / "Info.plist"
        found = described_by.is_file()
    else:
        raise OSError("FL Studio requires macOS or Windows")
    for path in ((app.parent, app, engine) if windows else (app, contents, described_by, engine.parent, engine)):
        flpaths.check_unlinked(path)
    if not found:
        target = "FL64.exe" if windows else "the FL Studio app"
        raise OSError(f"No FL Studio found at {app}. Install FL Studio, or set FL_APP to the full path of {target}.")
    unreadable = f"Cannot read the FL Studio version and program files at {app}. Repair FL Studio, then try again."
    try:
        before = _file_stamp(described_by), _file_stamp(engine)
        if windows:
            version = _windows_version(app)
            build = _build_from_version(version, "x86_64", "Windows") if version else None
        else:
            build = build_from_plist(described_by, _arch())
        engine_sha256 = _file_sha256(engine)
        launcher_sha256 = _file_sha256(app) if windows else None
        after = _file_stamp(described_by), _file_stamp(engine)
    except OSError as exc:
        raise OSError(unreadable) from exc
    if before != after:
        raise OSError(f"FL Studio at {app} changed while it was being read. Let its update finish, then try again.")
    if build is None:
        raise OSError(unreadable)
    return Installation(**asdict(build), engine_sha256=engine_sha256, launcher_sha256=launcher_sha256)


def read_installation() -> Installation | None:
    """The installed FL Studio, or None when it cannot be read consistently."""
    try:
        return require_installation()
    except OSError as exc:
        log.warning("%s", exc)
        return None


def build_from_plist(plist: Path, arch: str) -> FLBuild | None:
    """Read a macOS bundle identity for the requested slice."""
    try:
        with plist.open("rb") as fh:
            doc = plistlib.load(fh)
        if not isinstance(doc, dict):
            return None
        return _build_from_version(str(doc["CFBundleShortVersionString"]), arch, "macOS")
    except (OSError, KeyError, ValueError, IndexError, plistlib.InvalidFileException, ExpatError):
        return None


def packaged_profiles() -> dict[str, dict]:
    """All checked-in profile documents, keyed by resource filename."""
    out: dict[str, dict] = {}
    root = resources.files(__package__) / "profiles"
    for entry in root.iterdir():
        if entry.name.endswith(".json"):
            out[entry.name] = json.loads(entry.read_text(encoding="utf-8"))
    return out


def _packaged_profile(installation: Installation) -> CapabilityProfile | None:
    """The one packaged profile reviewed against exactly these files, if any."""
    matches = []
    for name, doc in sorted(packaged_profiles().items()):
        try:
            profile = parse_profile(doc)
        except ProfileError as exc:
            log.warning("packaged profile %s is malformed, skipping: %s", name, exc)
            continue
        meta = profile.meta
        if installation.matches(meta) and (meta.engine_dylib_sha256, meta.launcher_sha256) == (
            installation.engine_sha256, installation.launcher_sha256,
        ):
            matches.append(profile)
    if len(matches) > 1:
        log.warning("ambiguous packaged profiles for %s", installation.label())
        return None
    return matches[0] if matches else None


def load_profile() -> CapabilityProfile:
    """The FL facts for research and offline tools. Live sessions read none of them."""
    override = os.environ.get("FLMCP_PROFILE")
    if override:
        # An explicit override that does not load is an error, never a fallback:
        # the operator asked for THIS profile.
        profile = _load_file(Path(override))
        log.info("capability profile: FLMCP_PROFILE=%s", override)
        return profile

    installation = read_installation()
    return (
        _spool_profile(installation)
        or (installation and _packaged_profile(installation))
        or _fallback_profile()
    )


def _spool_profile(installation: Installation | None) -> CapabilityProfile | None:
    """The spool's discovery output, unless it describes a different build."""
    spool_path = _spool_profile_path()
    if spool_path is None:
        return None
    try:
        profile = _load_file(spool_path)
    except ProfileError as exc:
        log.warning("spool profile %s unusable (%s); trying packaged profiles", spool_path, exc)
        return None
    if installation is not None and not installation.matches(profile.meta):
        log.warning("ignoring spool profile %s for a different build than %s", spool_path, installation.label())
        return None
    log.info("capability profile: spool %s", spool_path)
    return profile


def _fallback_profile() -> CapabilityProfile:
    for fact, (value, home) in _FALLBACK_FACTS.items():
        log.warning("capability profile fallback: %s = %s (hardcoded in %s, unverified on this install)",
                    fact, value, home)
    log.warning(
        "capability profile: BUILTIN_FALLBACK (FL %s build %d constants); run discovery to generate "
        "a real profile for this install",
        BUILTIN_FALLBACK.meta.fl_version,
        BUILTIN_FALLBACK.meta.fl_build,
    )
    return BUILTIN_FALLBACK


# Written by fl-mcp-install --bridge beside the library.
BRIDGE_BUILD_RECORD = "bridge_installed_for.txt"


def installed_bridge_build(app: Path | None = None) -> str | None:
    """The exact build the installer put the native dylib beside, if recorded."""
    record = flpaths.bridge_plugin_dir(app) / BRIDGE_BUILD_RECORD
    try:
        return record.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None
