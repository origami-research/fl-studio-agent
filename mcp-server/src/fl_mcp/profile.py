"""The capability profile: every version-specific FL fact, in one loadable artifact.

One discovery run against one FL install emits one JSON document (docs/research/
r4-streamline-and-audit.md §A1) describing that exact build: struct layouts read
from FL's own RTTI, the dispatcher surface, the live-probe verdicts, the file
format facts. This module is the runtime loader for that document, and the
single home the hardcoded constants migrate into (docs/27 §4).

Offline loader precedence (live sessions prefer a matched package over the spool):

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
from contextvars import ContextVar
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
class ProfileCapabilities:
    """The machine form of the live-probe verdicts (PROBE_VERDICT_2026-08-30)."""

    note_readback_live: bool
    pattern_targeting_live: bool
    channel_targeting_live: bool
    score_edit_push: bool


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
    capabilities: ProfileCapabilities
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

    def label(self) -> str:
        return f"FL {self.version} build {self.build} ({self.arch})"

    def matches(self, meta: ProfileMeta) -> bool:
        return (self.version, self.build, self.arch, self.system) == (
            meta.fl_version, meta.fl_build, meta.arch, meta.os.partition(" ")[0],
        )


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
        capabilities = ProfileCapabilities(
            note_readback_live=bool(doc["capabilities"]["note_readback_live"]),
            pattern_targeting_live=bool(doc["capabilities"]["pattern_targeting_live"]),
            channel_targeting_live=bool(doc["capabilities"]["channel_targeting_live"]),
            score_edit_push=bool(doc["capabilities"]["score_edit_push"]),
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
            capabilities=capabilities,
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
        "capabilities": asdict(profile.capabilities),
    }


# Offline defaults must not acquire live evidence from the installation,
# spool or signed catalog. Load only the reviewed package resource here.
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
    "spool_roots": ("Piano roll scripts[/FLMCP]", "fl_mcp/fl/paths.py SPOOL_SUBDIRS"),
    "capabilities+tick": ("probe verdicts of 2026-08-30", "native/probe/PROBE_VERDICT_2026-08-30.md"),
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


def _windows_build(app: Path) -> FLBuild | None:
    """Identify the reviewed x64 pair without executing or loading either binary.

    The launcher can survive a partial update. Check the sibling engine too.
    An unrecognized pair must never reach the offline or macOS fallback.
    """
    if app.name.lower() != "fl64.exe":
        return None
    engine = app.with_name("FLEngine_x64.dll")
    try:
        before = _file_stamp(app), _file_stamp(engine)
        pair = _file_sha256(app), _file_sha256(engine)
        if before != (_file_stamp(app), _file_stamp(engine)):
            return None
        return windows_pair_build(*pair, _approved_profiles())
    except (OSError, ProfileError):
        return None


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


def _mac_digest(engine: Path) -> str:
    """Read the bytes each time. An in-place rewrite can preserve every stamp field."""
    stamp = _file_stamp(engine)
    digest = _file_sha256(engine)
    if _file_stamp(engine) != stamp:
        raise OSError("Engine changed while reading")
    return digest


def detect_fl_version() -> FLBuild | None:
    """Resolve a Windows binary pair or the requested slice of a Mac bundle."""
    app = flpaths.fl_app()
    if sys.platform == "win32":
        return _windows_build(app)
    contents = app / "Contents"
    plist = contents / "Info.plist"
    engine = contents / "Libs" / "FLEngine_x64.dylib"
    try:
        revision = _file_stamp(plist)
        build = build_from_plist(plist, _arch())
        if build is None:
            return None
        # Keep an unknown build number for diagnostics. A known version string
        # cannot vouch for a missing, replaced or partially upgraded library.
        approved = _approved_match(build)
        if approved is not None and _mac_digest(engine) != approved.meta.engine_dylib_sha256:
            return None
        return build if revision == _file_stamp(plist) else None
    except OSError:
        return None


def build_from_plist(plist: Path, arch: str) -> FLBuild | None:
    """Read a macOS bundle identity for the requested slice."""
    try:
        with plist.open("rb") as fh:
            doc = plistlib.load(fh)
        if not isinstance(doc, dict):
            return None
        parts = str(doc["CFBundleShortVersionString"]).split(".")
        if len(parts) != 4 or not all(part.isascii() and part.isdecimal() for part in parts):
            return None
        return FLBuild(".".join(parts[:3]), int(parts[3]), arch)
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


_pinned_profiles: ContextVar[dict | None] = ContextVar("pinned_profiles", default=None)


def _approved_profiles() -> dict[str, dict]:
    # Catalog verification belongs to the host. The confined SDK needs
    # profile types without loading the host's native verifier at startup.
    from fl_mcp import catalog

    pinned = _pinned_profiles.get()
    return pinned if pinned is not None else catalog.current(packaged_profiles())[1]


def _approved_match(build: FLBuild) -> CapabilityProfile | None:
    found = None
    for name, doc in sorted(_approved_profiles().items()):
        try:
            profile = parse_profile(doc)
        except ProfileError as exc:
            log.warning("packaged profile %s is malformed, skipping: %s", name, exc)
            continue
        if build.matches(profile.meta):
            if profile.meta.sources == BUILTIN_FALLBACK.meta.sources:
                return None
            if found is not None:
                log.warning("ambiguous packaged profiles for %s", build.label())
                return None
            found = profile
    return found


def load_profile(*, live: bool = False) -> CapabilityProfile:
    """Load offline evidence, preferring a reviewed package over spool data when live.

    A live caller must separately authorize the returned facts with check_build.
    """
    override = os.environ.get("FLMCP_PROFILE")
    if override:
        # An explicit override that does not load is an error, never a fallback:
        # the operator asked for THIS profile.
        profile = _load_file(Path(override))
        log.info("capability profile: FLMCP_PROFILE=%s", override)
        return profile

    build = detect_fl_version()
    # A stale local research profile must not strand a working installation.
    # Explicit overrides remain visible and must independently pass check_build.
    approved = _approved_match(build) if build else None
    if live and approved is not None:
        return approved
    spool_path = _spool_profile_path()
    if spool_path is not None:
        try:
            profile = _load_file(spool_path)
        except ProfileError as exc:
            log.warning("spool profile %s unusable (%s); trying packaged profiles", spool_path, exc)
        else:
            if build is None or build.matches(profile.meta):
                log.info("capability profile: spool %s", spool_path)
                return profile
            log.warning("ignoring spool profile %s for a different build than %s", spool_path, build.label())

    if approved is not None:
        return approved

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


@dataclass(frozen=True)
class BuildCheck:
    supported: bool
    detail: str
    build: int | None = None


def profile_gate(active: CapabilityProfile | None = None) -> tuple[bool, str]:
    check = check_build(active)
    return check.supported, check.detail


def check_build(active: CapabilityProfile | None = None) -> BuildCheck:
    """Require a known installation and, for a session, its original profile.

    Offline callers may still load profiles without an installation. Only
    positive, matching evidence may authorize a live operation.
    """
    from fl_mcp import catalog

    # Resolve both the on-disk identity and the original session against
    # one view. An approval arriving during detection must not substitute
    # for the digest check that an unknown Mac bundle would have skipped.
    packaged = packaged_profiles()
    generation, docs = catalog.current(packaged)
    if generation == -1:
        return BuildCheck(False, "FL compatibility data unavailable. Re-check the connection.")
    token = _pinned_profiles.set(docs)
    try:
        check = _check_pinned(active)
    finally:
        _pinned_profiles.reset(token)
    if check.supported and generation is not None and catalog.current(packaged) != (generation, docs):
        return BuildCheck(False, "FL compatibility data changed. Re-check the connection.")
    return check


def _check_pinned(active: CapabilityProfile | None) -> BuildCheck:
    build = detect_fl_version()
    if build is None:
        if sys.platform == "win32":
            # An install outside Program Files can answer MIDI even when the
            # default path is absent. Offline profile loading is independent.
            return BuildCheck(
                False, "unsupported FL build (cannot verify Windows FL64.exe and FLEngine_x64.dll together). "
                "For a custom install, set FL_APP to the full path to FL64.exe."
            )
        if (flpaths.fl_app() / "Contents").is_dir():
            return BuildCheck(False, "unsupported FL build (could not verify the installed app version and engine together)")
        return BuildCheck(False, "unsupported FL build (no FL Studio application detected)")
    approved = _approved_match(build)
    if approved is None:
        return BuildCheck(False, f"unsupported {build.label()}", build.build if build.build > 0 else None)
    # A local profile may be studied offline. Copying a catalog identity onto
    # new layouts or capabilities cannot authorize those facts for live use.
    if active is not None and active != approved:
        return BuildCheck(
            False, f"unsupported FL build for this session ({build.label()} does not match its profile)", build.build
        )
    return BuildCheck(True, build.label(), build.build)


# Written by fl-mcp-install --bridge beside the library; same text as profile_detail.
BRIDGE_BUILD_RECORD = "bridge_installed_for.txt"


def installed_bridge_build() -> str | None:
    """The exact build the installer put the native dylib beside, if recorded."""
    record = flpaths.bridge_plugin_dir() / BRIDGE_BUILD_RECORD
    try:
        return record.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


__all__ = [
    "BUILTIN_FALLBACK",
    "BuildCheck",
    "CapabilityProfile",
    "DispatcherFacts",
    "FLBuild",
    "FlpFacts",
    "FstFacts",
    "FstFieldFact",
    "GetterFact",
    "ProfileCapabilities",
    "ProfileError",
    "ProfileMeta",
    "StructField",
    "StructLayout",
    "TickFacts",
    "UnsafeFact",
    "check_build",
    "detect_fl_version",
    "installed_bridge_build",
    "load_profile",
    "packaged_profiles",
    "parse_profile",
    "profile_gate",
    "profile_to_dict",
    "windows_pair_build",
]
