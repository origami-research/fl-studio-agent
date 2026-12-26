"""Read one explicit FL installation as evidence for offline comparison.

No FL calls, profile overrides, spool reads or writes. The internal static
projection lets the comparison library consume the existing profile types.
Use report() for serialization. Its shape deliberately excludes a deployable profile.
"""

from __future__ import annotations

import hashlib
import stat
import struct
from dataclasses import asdict, dataclass
from pathlib import Path

from fl_mcp.profile import (
    CapabilityProfile,
    DispatcherFacts,
    FLBuild,
    ProfileCapabilities,
    ProfileError,
    ProfileMeta,
    TickFacts,
    build_from_plist,
    packaged_profiles,
    parse_profile,
    windows_pair_build,
)

from . import scrape_rtti as rtti


class ObservationError(ValueError):
    """The specified installation cannot be read as a consistent pair."""


@dataclass(frozen=True)
class Observation:
    build: FLBuild | None
    engine_sha256: str
    launcher_sha256: str | None
    profile: CapabilityProfile | None

    def report(self) -> dict:
        """Stable path-free evidence. Omit placeholders, addresses and executable instructions."""
        gaps = ["live_capabilities", "getters", "push_events", "tick", "inert_ids"]
        if self.launcher_sha256 is not None:
            identity = "packaged_sha256_pair" if self.build else "unknown_pair"
        else:
            identity = "bundle_plist_and_arm64_slice" if self.build else "unverified_mach_o"
        if not self.build:
            gaps.append("build")
        provenance = {"build": identity, "digests": "file_bytes"}
        if self.profile is None:
            gaps.extend(["structs", "dispatcher"])
        else:
            provenance.update(
                struct_layouts="rtti",
                field_names="sdk_position_or_ordinal",
                dispatcher="vmt_and_instruction_decode",
                unsafe_ids="packaged_safety_ledger",
                format_ppq_and_spool_roots="packaged_defaults",
            )
        return {
            "build": asdict(self.build) if self.build else None,
            "engine_sha256": self.engine_sha256,
            "launcher_sha256": self.launcher_sha256,
            "provenance": provenance,
            "gaps": gaps,
        }


def _snapshot(*files: Path) -> list[tuple[int, ...]]:
    """Reject links, special files and replacements during the two-file observation."""
    result = []
    for file in files:
        meta = file.lstat()
        if not stat.S_ISREG(meta.st_mode) or not meta.st_size:
            raise ObservationError("Expected two nonempty ordinary files")
        result.append((meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns))
    return result


def _digest(file: Path) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _windows(app: Path) -> Observation:
    engine = app.with_name("FLEngine_x64.dll")
    before = _snapshot(app, engine)
    launcher_sha, engine_sha = _digest(app), _digest(engine)
    if _snapshot(app, engine) != before:
        raise ObservationError("Windows installation changed during observation")
    build = windows_pair_build(launcher_sha, engine_sha, packaged_profiles())
    return Observation(build, engine_sha, launcher_sha, None)


def _project(build: FLBuild, result: rtti.ScrapeResult) -> CapabilityProfile | None:
    # Never merge unmeasured dispatcher fields or live permissions from a baseline.
    if (
        result.handled_max_id is None
        or result.jump_table_addr is None
        or result.structs.keys() != set(rtti.STRUCT_NAMES)
    ):
        return None
    profiles = [
        parse_profile(doc)
        for doc in packaged_profiles().values()
        if (doc["meta"]["os"].partition(" ")[0], doc["meta"]["arch"]) == (build.system, build.arch)
    ]

    # The schema requires these defaults even though no Mach-O scrape measures them.
    # Reject disagreement rather than choosing an arbitrary reference profile.
    def defaults(p: CapabilityProfile) -> tuple:
        return p.flp, p.fst, p.ppq_default, p.spool_roots

    if not profiles or any(defaults(p) != defaults(profiles[0]) for p in profiles):
        raise ObservationError("No common packaged format defaults")
    base = profiles[0]
    unsafe = {}
    for profile in profiles:
        for key, fact in profile.dispatcher.unsafe.items():
            if unsafe.setdefault(key, fact) != fact:
                raise ObservationError("Conflicting packaged safety evidence")
    return CapabilityProfile(
        meta=ProfileMeta(
            build.version, build.build, build.arch, build.system, "", result.dylib_sha256, ("rtti", "vmt")
        ),
        dispatcher=DispatcherFacts(
            result.vmt_first_method_offset,
            result.host_dispatcher_addr,
            result.jump_table_addr,
            result.handled_max_id,
            (),
            unsafe,
        ),
        structs=result.structs,
        getters=(),
        push_events=frozenset(),
        flp=base.flp,
        fst=base.fst,
        ppq_default=base.ppq_default,
        spool_roots=base.spool_roots,
        capabilities=ProfileCapabilities(False, False, False, False),
        tick=TickFacts(0, 0, True),
    )


def _mac(app: Path) -> Observation:
    contents = app / "Contents"
    libs = contents / "Libs"
    if any(not stat.S_ISDIR(folder.lstat().st_mode) for folder in (app, contents, libs)):
        raise ObservationError("Expected ordinary bundle directories")
    plist = contents / "Info.plist"
    engine = libs / "FLEngine_x64.dylib"
    before = _snapshot(plist, engine)
    build = build_from_plist(plist, "arm64")
    if not build:
        raise ObservationError("Missing or invalid FL bundle version")
    try:
        result = rtti.scrape(engine)
    except (rtti.ScrapeError, struct.error):
        observation = Observation(None, _digest(engine), None, None)
    else:
        observation = Observation(build, result.dylib_sha256, None, _project(build, result))
    if _snapshot(plist, engine) != before:
        raise ObservationError("macOS installation changed during observation")
    return observation


def observe(app: Path) -> Observation:
    """Inspect an explicit .app or FL64.exe on any host. Never launch the input."""
    try:
        if app.name.lower() == "fl64.exe":
            return _windows(app)
        if app.suffix.lower() == ".app":
            return _mac(app)
    except ProfileError as exc:
        raise ObservationError(str(exc)) from exc
    except OSError:
        raise ObservationError("Cannot read the FL installation pair") from None
    raise ObservationError("Specify an FL Studio .app or FL64.exe")
