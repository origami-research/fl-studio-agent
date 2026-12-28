"""Which file on disk is the song FL has open: the one the Bridge saw FL read the song from or save it to.

FL tells the open song's name without its folder, and another file can have that name, so a file is never
looked for by it. A song that got the Bridge after FL opened it has shown no file until its next save.
Until then its file is an answer of its own ("never saved", "not shown"): notes read from another song's
file would be worse than none.
"""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from fl_mcp import flp
from fl_mcp.schemas import FileAction

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SongFile:
    """The open song's file, or why there is none to read."""

    path: Path | None = None
    why: str = ""
    fix: str = ""
    action: FileAction | None = None
    user_fix: str = ""


STILL_READ = "fl.tempo, fl.channels and fl.mixer still read what FL has now, and notes written with fl can be read."
LICENSED_SAVE = "That needs a licensed FL Studio: the trial scrambles the songs it saves."
UNREPORTED = SongFile(
    why="FL Studio has not said which song file is open yet",
    fix="Run it again in a moment.",
    action="wait",
    user_fix="Finish any prompt in FL Studio. Check again in a moment.",
)
# FL's name for a song never saved. A file can have it too, and nothing tells the two apart.
UNTITLED = "Untitled project"
NEVER_SAVED = SongFile(
    why="This song has never been saved under its own name",
    fix=f"{STILL_READ} For the rest, ask the user to save the song in FL Studio under a name "
    f'other than "{UNTITLED}", then run again. {LICENSED_SAVE}',
    action="save",
    user_fix="Use Save As in FL Studio, then return here.",
)
NOT_SHOWN = SongFile(
    why="Nothing shows yet which file holds the song open in FL Studio",
    fix=f"{STILL_READ} For the rest, ask the user to change something in the song and save it in "
    "FL Studio, then run again. fl.save() after an edit does the same, and saves the user's own changes with it. "
    f"{LICENSED_SAVE}",
    action="save",
    user_fix="Change something in the song and save it in FL Studio, then return here.",
)


def shown(name: str, path: Path | None) -> SongFile:
    """The file of the song FL reports as ``name``, when the Bridge saw FL read it from or save it to ``path``."""
    if name in ("", UNTITLED):  # FL can have read it from a template
        return NEVER_SAVED
    if path is None or not _same_name(path.stem, name) or not path.is_file():
        return NOT_SHOWN
    return SongFile(path)


def read(path: Path) -> flp.FlpProject | SongFile:
    """The song's file parsed, or why it cannot be read. A trial scrambles what it saves: the notes
    are there under pattern numbers in the thousands, so pattern 1 would read as empty."""
    try:
        project = flp.read(path)
    except (OSError, flp.FlpError) as exc:
        log.warning("could not read the song file %s: %s", path, exc)
        return SongFile(
            why="The song's file could not be read",
            fix="FL may be saving it. Read again before changing it.",
            action="wait",
            user_fix="Wait for FL Studio to finish saving, then check again.",
        )
    if not project.trial_saved:
        return project
    return SongFile(
        why=f'The open song "{path.stem}" was last saved by the FL Studio trial, which scrambles the songs it saves',
        fix="Notes written with fl can be read. The rest can be read once a licensed FL Studio has saved the song. "
        "Saving it again in the trial does not help.",
        action="save",
        user_fix="Save this song in a licensed FL Studio, then return here. Saving it in the trial does not help.",
    )


def _same_name(a: str, b: str) -> bool:
    """macOS and Windows both keep a name's case and accents but do not tell files apart by them."""
    return unicodedata.normalize("NFC", a).casefold() == unicodedata.normalize("NFC", b).casefold()
