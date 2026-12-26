"""Measure saved-score readability by the FL version embedded in each distinct project.

Run on trusted local fixtures. No live host, file writes or project identifiers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path

import flpkit
from fl_mcp import flp, scene
from flpkit import codec
from flpkit.detect import EVENT_SIZE_OVERRIDES_FALLBACK


class _Warnings(logging.Handler):
    """Keep decoder diagnostics out of the report, including paths and plugin names."""

    count = 0

    def emit(self, record: logging.LogRecord) -> None:
        self.count += 1


def candidate_widths(raw: bytes, event: int) -> list[int] | None:
    """Try each fixed width independently. None means the event was not observed."""
    header, data = codec.chunks(raw)
    if len(raw) != 16 + len(header) + len(data):
        return []
    expected = int.from_bytes(header[2:4], "little")
    candidates = []
    for width in (1, 2, 4):
        overrides = {**EVENT_SIZE_OVERRIDES_FALLBACK, event: width}
        seen = False
        channels = 0
        try:
            for key, offset, size in codec.Stream(data, overrides):
                seen |= key == event
                channels += key == codec.EVENT_CHANNEL_NEW
                if key == flpkit.EVENT_PATTERN_NOTES and size % 24:
                    break
                if key == flpkit.EVENT_TEMPO:
                    millis = int.from_bytes(data[offset:offset + size], "little")
                    if not 10_000 <= millis <= 999_000:
                        break
            else:
                if channels == expected:
                    if not seen:
                        return None
                    candidates.append(width)
        except flpkit.FlpError:
            continue
    return candidates


def measure(paths: Iterable[Path], *, event: int | None = None) -> dict:
    widths = Counter()
    versions = defaultdict(Counter)
    seen = set()
    rejected = duplicates = 0
    for path in paths:
        try:
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).digest()
            if digest in seen:
                duplicates += 1
                continue
            seen.add(digest)
            if event is not None:
                fits = candidate_widths(raw, event)
                if fits is not None:
                    widths[tuple(fits)] += 1
            warnings = _Warnings(logging.WARNING)
            logger = logging.getLogger("flpkit")
            logger.addHandler(warnings)
            try:
                project = flpkit.read(flp._RawPath("fixture.flp", raw))
            finally:
                logger.removeHandler(warnings)
            notes = scene.rows_from_project(project)
            clips = scene.clips_from_project(project)
        except (OSError, flpkit.FlpError, ValueError, OverflowError):
            rejected += 1
            continue
        version = project.fl_version
        if not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){1,3}", version):
            rejected += 1
            continue
        counts = versions[version]
        if warnings.count:
            counts["partial"] += 1
        else:
            counts.update(decoded=1, notes=len(notes), clips=len(clips), channels=len(project.channels))
    report = dict(scope="saved_score", versions=dict(versions), rejected=rejected, duplicates=duplicates)
    if event is not None:
        report["event"] = event
        report["widths"] = [{"bytes": list(k), "files": v} for k, v in sorted(widths.items())]
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path, help="FLP file or directory of factory projects")
    parser.add_argument("--require", type=int, action="append", default=[], help="required FL major version")
    parser.add_argument("--probe-event", type=int, help="compare fixed widths for one event ID (0-191)")
    args = parser.parse_args(argv)
    if args.probe_event is not None and not 0 <= args.probe_event < 192:
        parser.error("expected a fixed-width event ID (0-191)")
    files = (p for root in args.paths for p in (root.rglob("*.[fF][lL][pP]") if root.is_dir() else [root]))
    report = measure(files, event=args.probe_event)
    versions = report["versions"]
    decoded = {int(v.split(".")[0]) for v, counts in versions.items() if counts["decoded"]}
    report["missing"] = sorted(set(args.require) - decoded)
    print(json.dumps(report, sort_keys=True))
    if args.probe_event is not None:
        widths = report["widths"]
        if len(widths) != 1 or len(widths[0]["bytes"]) != 1:
            return 1
    partial = any(counts["partial"] for counts in versions.values())
    return 0 if decoded and not report["missing"] and not report["rejected"] and not partial else 1


if __name__ == "__main__":
    raise SystemExit(main())
