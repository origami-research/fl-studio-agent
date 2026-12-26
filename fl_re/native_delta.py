"""Offline triage of the native adapter. No outcome grants runtime access.

Compare record layouts, including field types of equal byte width. Dispatcher
addresses move between builds and evidence files move between laboratories.
Neither is a calling convention. Even an identical contract needs validation
on the actual host with the candidate Bridge.
"""

from __future__ import annotations

import re

from fl_mcp.profile import BUILTIN_FALLBACK, CapabilityProfile, StructLayout

from .scrape_rtti import KNOWN_FIELD_NAMES

TYPE_WIDTH = {"LongInt": 4, "Single": 4, "SmallInt": 2, "PChar": 8}


def _complete(record: StructLayout | None, labels: tuple[str, ...]) -> bool:
    if record is None or tuple(f.name for f in record.fields) != labels:
        return False
    for field in record.fields:
        if field.name in ("NoteParams", "Reserved"):
            if field.type != "array":
                return False
        elif field.type not in TYPE_WIDTH:
            return False
        if field.offset < 0 or field.offset + TYPE_WIDTH.get(field.type, 1) > record.size:
            return False
    return True


def missing_static(profile: CapabilityProfile) -> list[str]:
    """Reject placeholder, incomplete or inherited layouts before planning or codegen."""
    meta, d = profile.meta, profile.dispatcher
    issues = []
    # The static scraper reads the arm64 Mach-O slice. In particular the
    # Windows SDK defaults in the catalog do not constitute measured RTTI.
    if (meta.os.partition(" ")[0], meta.arch) != ("macOS", "arm64"):
        issues.append("target")
    if "rtti" not in meta.sources or "vmt" not in meta.sources:
        issues.append("meta.sources")
    if (
        not re.fullmatch(r"[0-9a-f]{64}", meta.engine_dylib_sha256)
        or meta.engine_dylib_sha256 == "0" * 64
        or meta.fl_build <= 0
        or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", meta.fl_version)
    ):
        issues.append("meta.identity")
    if profile.ppq_default <= 0:
        issues.append("ppq.default")
    if min(d.vmt_first_method_offset, d.host_dispatcher_addr, d.jump_table_addr) <= 0:
        issues.append("dispatcher.table")
    if len(set(d.inert_in_range)) != len(d.inert_in_range) or any(
        i < 0 or i > d.handled_max_id for i in d.inert_in_range
    ):
        issues.append("dispatcher.inert_in_range")
    # A safety floor only. The built-in profile cannot provide host evidence.
    if BUILTIN_FALLBACK.dispatcher.unsafe.keys() - d.unsafe.keys() or any(
        i < 0
        or i > d.handled_max_id
        or i in d.inert_in_range
        or not u.evidence.strip()
        or not u.evidence.isprintable()
        or u.hazard not in ("crashes_host", "hangs_host")
        for i, u in d.unsafe.items()
    ):
        issues.append("dispatcher.unsafe")
    for name, labels in KNOWN_FIELD_NAMES.items():
        if not _complete(profile.structs.get(name), labels):
            issues.append(f"structs.{name}")
    return sorted(issues)


def _native(profile: CapabilityProfile) -> dict:
    d = profile.dispatcher
    return {
        **{f"structs.{name}": profile.structs.get(name) for name in KNOWN_FIELD_NAMES},
        "dispatcher.vmt_first_method_offset": d.vmt_first_method_offset,
        "dispatcher.unsafe": {i: u.hazard for i, u in d.unsafe.items()},
        "ppq.default": profile.ppq_default,
    }


def _surface(profile: CapabilityProfile) -> dict:
    return {
        "dispatcher.handled_max_id": profile.dispatcher.handled_max_id,
        "dispatcher.inert_in_range": sorted(profile.dispatcher.inert_in_range),
        "getters": sorted((g.id, g.name, g.convention) for g in profile.getters),
        "push_events": profile.push_events,
        "capabilities": profile.capabilities,
        "tick.frontmost_required": profile.tick.frontmost_required,
    }


def compare(baseline: CapabilityProfile, candidate: CapabilityProfile) -> dict:
    """Choose the next lab step. Never run a probe, patch a profile or install a binary."""

    def changed(facts):
        old, new = facts(baseline), facts(candidate)
        return {key for key in old if old[key] != new[key]}

    native, surface = changed(_native), changed(_surface)
    gaps: set[str] = set()
    reviews = surface.copy()
    for side, profile in (("baseline", baseline), ("candidate", candidate)):
        gaps.update(f"{side}.{issue}" for issue in missing_static(profile))
        if "live-probe" not in profile.meta.sources:
            reviews.add(f"{side}.live-probe")
    if baseline.dispatcher.unsafe.keys() - candidate.dispatcher.unsafe.keys():
        gaps.add("candidate.dispatcher.unsafe")
    if gaps:
        action = "unverified"
    elif native:
        action = "rebuild"
    elif reviews:
        action = "review"
    else:
        action = "validate"
    return {"action": action, "reasons": sorted(gaps | native | reviews), "changed": sorted(native | surface)}
