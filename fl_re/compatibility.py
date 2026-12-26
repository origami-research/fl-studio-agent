"""Plan an offline lab check from one explicit installation. Never admit a host.

python -m fl_re.compatibility /path/to/FL.app [--check-sdk | --header candidate.h | --lab new-dir]
python -m fl_re.compatibility /path/to/FL64.exe

The report contains no local paths or replayable commands. An optional header
is for a local SDK compile only. It requires an exact catalog identity and
independent agreement on every measured layout fact.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

from fl_mcp.profile import CapabilityProfile, packaged_profiles, parse_profile, profile_to_dict

from .gen_layout import GenError, generate
from .native_delta import compare
from .observe import Observation, observe

HEADER = Path(__file__).resolve().parents[1] / "native/generated/fl_profile_generated.h"


def native_baseline(catalog: dict[str, dict], header: str) -> CapabilityProfile:
    """Identify the compiled contract by reproducing it, never by guessing the newest profile."""
    matches = []
    for doc in catalog.values():
        try:
            if generate(doc) == header:
                matches.append(parse_profile(doc))
        except GenError:
            continue
    if len(matches) != 1:
        raise ValueError("No unique profile reproduces the native header")
    return matches[0]


def _measurements(profile: CapabilityProfile) -> dict:
    # Exclude placeholders and live observations from a static delta.
    return {
        "dispatcher.handled_max_id": profile.dispatcher.handled_max_id,
        "dispatcher.vmt_first_method_offset": profile.dispatcher.vmt_first_method_offset,
        **{f"structs.{name}": asdict(record) for name, record in sorted(profile.structs.items())},
    }


def _identity(observed: Observation, catalog: dict[str, dict]) -> tuple[str, dict | None]:
    build = observed.build
    if build is None:
        return "unverified", None
    matches = [doc for doc in catalog.values() if build.matches(parse_profile(doc).meta)]
    if len(matches) > 1:
        return "ambiguous", None
    doc = matches[0] if matches else None
    if doc is not None:
        meta = parse_profile(doc).meta
        if (meta.engine_dylib_sha256, meta.launcher_sha256) != (observed.engine_sha256, observed.launcher_sha256):
            return "digest_mismatch", None
    measured = observed.profile
    if measured is not None and (
        not build.matches(measured.meta) or measured.meta.engine_dylib_sha256 != observed.engine_sha256
    ):
        return "identity_mismatch", None
    if doc is None:
        return "unknown", None
    if measured is not None:
        packaged = parse_profile(doc)
        if _measurements(packaged) != _measurements(measured):
            return "measurement_mismatch", None
        if packaged.dispatcher.unsafe != measured.dispatcher.unsafe or packaged.ppq_default != measured.ppq_default:
            return "safety_mismatch", None
    return "exact", doc


def plan(observed: Observation, *, header: str | None = None) -> tuple[dict, str | None]:
    """Return the next lab decision and, only for reproducible evidence, SDK compile input."""
    catalog = packaged_profiles()
    identity, exact = _identity(observed, catalog)
    report = {"schema": 1, "observation": observed.report(), "catalog": identity,
              "action": "unverified", "changes": {}, "header_available": False}
    if observed.profile is None:
        # A Windows digest pair identifies the binaries but cannot prove layouts.
        return report, None
    base = native_baseline(catalog, HEADER.read_text(encoding="utf-8") if header is None else header)
    previous, current = _measurements(base), _measurements(observed.profile)
    changes = {
        key: {"before": previous.get(key), "after": current.get(key)}
        for key in sorted(previous.keys() | current.keys()) if previous.get(key) != current.get(key)
    }
    report.update(reference_build=base.meta.fl_build, changes=changes)
    if identity not in ("exact", "unknown"):
        return report, None
    # The projection has no measured live results. Never count its empty lists
    # as evidence that FL removed a previously supported operation.
    delta = compare(base, observed.profile)
    report["action"] = delta["action"]
    report["reasons"] = [
        r for r in delta["reasons"]
        if r in changes or r in ("dispatcher.unsafe", "ppq.default") or r.startswith(("candidate.", "baseline."))
    ]
    # A new release may resemble a shipped layout more closely than the compiled
    # baseline. This only chooses controls for the lab, never an adapter to load.
    if identity == "unknown" and delta["action"] != "unverified":
        controls = []
        for doc in catalog.values():
            control = parse_profile(doc)
            comparison = compare(control, observed.profile)
            if comparison["action"] not in ("validate", "review"):
                continue
            if _measurements(control) == current:
                controls.append(control.meta.fl_build)
        report["matching_layout_builds"] = sorted(controls)
    if exact is None or delta["action"] == "unverified":
        return report, None
    generated = generate(exact)
    report["header_available"] = True
    return report, generated


def check_sdk(app: Path) -> dict:
    """Type-check the measured ABI even before catalog admission. Never link or run a plugin."""
    observed = observe(app)
    report, _ = plan(observed)
    if sys.platform != "darwin" or not observed.profile or report["action"] == "unverified":
        raise ValueError("Need a complete measured Mac layout and Mac lab")
    # Use only the observed projection, even for a known release. The compiler
    # sees our own adapter and headers. No executable input from the bundle.
    header = generate(profile_to_dict(observed.profile)).encode()
    native = HEADER.parents[1]
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / HEADER.name).write_bytes(header)
        check = subprocess.run([
            "clang++", "-std=c++17", "-fsyntax-only", "-arch", "arm64",
            f"-I{tmp}", f"-I{native / 'sdk'}", f"-I{native / 'abi'}",
            '-DFL_MCP_PLUGIN_API_HEADER="fp_' + 'plugclass.h"', "-DFLMCP_LAB_PROFILE=1",
            "-Wno-ignored-attributes", "-Wno-macro-redefined", "-Wno-deprecated-declarations",
            str(native / "bridge/src/bridge_core.cpp"),
        ], check=False)
    if observe(app) != observed:
        raise ValueError("Installation changed during SDK check")
    report["sdk_check"] = {
        "header_sha256": hashlib.sha256(header).hexdigest(),
        "compile": "passed" if check.returncode == 0 else "failed",
    }
    return report


def rehearse(app: Path, output: Path) -> dict:
    """Generate, compile and test a private Mac Bridge in a new directory.

    A successful receipt describes the local experiment only. No native
    library is loaded into FL and no installation location is modified.
    """
    first = observe(app)
    report, header = plan(first)
    if header is None or sys.platform != "darwin":
        raise ValueError("A measured, catalogued Mac build and a Mac lab are required")
    directory = output.resolve()
    directory.mkdir()
    reference = directory / "fl_profile_generated.h"
    reference.write_bytes(header.encode())
    build = directory / "build"
    commands = [
        ["cmake", "-S", str(HEADER.parents[1]), "-B", str(build),
         "-DCMAKE_BUILD_TYPE=Release", f"-DFL_LAB_PROFILE_DIR={directory}"],
        ["cmake", "--build", str(build)],
        ["ctest", "--test-dir", str(build), "--no-tests=error", "--output-on-failure"],
    ]
    with (directory / "build.log").open("xb") as log:
        for command in commands:
            subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True)
    bridge = build / "FL MCP Bridge_x64.dylib"
    if not bridge.is_file() or not bridge.stat().st_size or reference.read_bytes() != header.encode():
        raise ValueError("Missing Bridge or changed header")
    if observe(app) != first:
        raise ValueError("Installation changed during build")
    report["lab"] = {
        "header_sha256": hashlib.sha256(header.encode()).hexdigest(),
        "bridge_sha256": hashlib.sha256(bridge.read_bytes()).hexdigest(),
        "native_tests": "passed", "live_test": "pending",
    }
    receipt = directory / "receipt.json"
    temporary = directory / "receipt.tmp"
    temporary.write_text(json.dumps(report, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    temporary.replace(receipt)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path, help="FL Studio .app or FL64.exe")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check-sdk", action="store_true", help="check a measured Mac layout without linking a plugin")
    group.add_argument("--lab", type=Path, help="generate, compile and run native tests in a new lab directory")
    group.add_argument("--header", type=Path, help="new lab header, never overwrites an existing file")
    args = parser.parse_args(argv)
    try:
        if args.check_sdk:
            report = check_sdk(args.app)
            print(json.dumps(report, sort_keys=True, indent=2))
            if report["sdk_check"]["compile"] != "passed":
                return 2
            return int(not report["header_available"])
        if args.lab is not None:
            print(json.dumps(rehearse(args.app, args.lab), sort_keys=True, indent=2))
            return 0
        report, header = plan(observe(args.app))
        if args.header is not None and header is not None:
            with args.header.open("x", encoding="utf-8", newline="\n") as out:
                out.write(header)
    except subprocess.CalledProcessError:
        print("Native lab check failed. See build.log in the lab directory.", file=sys.stderr)
        return 2
    except (GenError, ValueError, OSError):
        print("Cannot verify the local installation, reference header or output location.", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, indent=2))
    # A successful observation does not approve an update. Exit 1 denotes gaps.
    return int(header is None)


if __name__ == "__main__":
    sys.exit(main())
