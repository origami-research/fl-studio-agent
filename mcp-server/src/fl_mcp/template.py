"""The canonical packaged FL Studio session template."""

from __future__ import annotations

import argparse
import hashlib
from importlib.resources import files
from pathlib import Path
from typing import Sequence


def template_path() -> Path:
    """Return the installed session template's absolute filesystem path."""
    return Path(files("fl_mcp").joinpath("assets/session-template.flp")).resolve()


def main(argv: Sequence[str] | None = None) -> int:
    """Locate the starter template or create a fresh project in FL Studio."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sha", action="store_true", help="print the template SHA-256")
    mode.add_argument("--new-project", action="store_true", help="create a fresh copy and print its path")
    args = parser.parse_args(argv)
    if args.new_project:
        from .make_agent_project import new_project

        try:
            print(new_project())
        except OSError as exc:
            parser.error(str(exc))
        return 0
    path = template_path()
    print(hashlib.sha256(path.read_bytes()).hexdigest() if args.sha else path)
    return 0
