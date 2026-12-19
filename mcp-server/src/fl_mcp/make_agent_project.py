"""Create the project the agent writes into.

Derived from a stock FL template so it has real instrument channels to play
notes on, then saved where the autonomous backend looks for it. Nothing here
touches the GUI.

    python -m fl_mcp.make_agent_project
"""

from __future__ import annotations

import shutil
import sys
from itertools import count
from pathlib import Path

from fl_mcp.fl import paths as flpaths
from fl_mcp.template import template_path

from .session import DEFAULT_PROJECT_NAME  # THE definition; session resolves the same path


def destination() -> Path:
    settings = flpaths.primary_settings_dir()
    if settings is None:
        raise FileNotFoundError(
            "FL Studio settings folder not found "
            f"({flpaths.fl_user_data_dir() / 'FL Studio' / 'Settings'})"
        )
    projects = settings.parent / "Projects"
    projects.mkdir(parents=True, exist_ok=True)
    return projects / DEFAULT_PROJECT_NAME


def create(force: bool = False) -> Path:
    target = destination()
    if force:
        shutil.copy2(template_path(), target)
    else:
        _copy_if_free(target)
    return target


def _copy_if_free(target: Path) -> bool:
    # Never truncate a song saved after we chose the name.
    try:
        file = target.open("xb")
    except FileExistsError:
        if target.is_dir():
            raise
        return False
    try:
        with file, template_path().open("rb") as src:
            shutil.copyfileobj(src, file)
    except OSError:
        target.unlink(missing_ok=True)
        raise
    return True


def new_project() -> Path:
    """Create an independent starter in FL's configured Projects folder."""
    base = target = destination()
    for n in count(2):
        if _copy_if_free(target):
            return target
        target = base.with_stem(f"{base.stem} {n}")


def main() -> int:
    try:
        path = create(force="--force" in sys.argv)
    except FileNotFoundError as exc:
        print(f"Failed: {exc}", file=sys.stderr)
        return 1
    print(f"Agent project: {path}")
    print("\nNotes written by the agent go here, and FL is opened on it.")
    print("Use --force to reset it back to the packaged session template.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
