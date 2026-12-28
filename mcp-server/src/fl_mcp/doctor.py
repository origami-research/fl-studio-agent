"""``fl-mcp-doctor``: the operator's setup report for this user's running FL, as JSON.

It builds the same session the MCP server builds (same environment, same
defaults), so a box install can prove what a later ``fl-studio-agent`` will see without
an MCP client. Exit 0 only when FL's controller and the Bridge both answer.
"""

from __future__ import annotations

import argparse
import json
from typing import TYPE_CHECKING

from fl_mcp import __version__

if TYPE_CHECKING:
    from fl_mcp.session import FLSession


def _trace(session: FLSession) -> int:
    """Run the very first read before doctor can warm or repair the link."""
    try:
        session.tempo()
        first = "passed"
    except Exception:  # noqa: BLE001 - report the failed attempt without serializing exception text
        first = "failed"
    steps = session.link.diagnostics()
    report = session.doctor()
    # An explicit allowlist. Even a successful doctor contains local paths.
    print(json.dumps({
        "trace_version": 1, "engine": __version__, "build": report.fl_build,
        "first_read": first, "steps": steps, "recheck": report.status,
        "midi": report.control_plane.connected, "bridge": report.note_plane.connected,
        "project": report.project_file.connected,
    }))
    return 0 if first == "passed" and report.status == "ok" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fl-mcp-doctor", allow_abbrev=False,
        description="Check the running FL Studio connection and print a JSON report.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--json", action="store_true", help="print JSON (the default)")
    parser.add_argument("--trace", action="store_true",
                        help="probe the first live read and emit a path-free connection trace instead of the normal report")
    parser.add_argument("--connect", action="store_true",
                        help="add the FL MCP Bridge to the open song when it lacks one, then report")
    options = parser.parse_args(argv)

    # Help, version checks and argument errors must never probe the live host.
    from fl_mcp.session import create_session

    # Only --trace simulates ordinary startup. Doctor probes both planes itself. Warming the write path first can
    # spend a full cold-boot deadline before the diagnostic even begins.
    session = create_session(prewarm=options.trace)
    try:
        if options.trace:
            return _trace(session)
        report = session.connect() if options.connect else session.doctor()
    finally:
        session.close()
    print(report.model_dump_json())
    return 0 if report.status == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
