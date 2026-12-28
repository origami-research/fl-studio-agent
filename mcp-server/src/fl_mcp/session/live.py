"""Whether the song's file and this session's writes still say what FL has.

FL cannot report notes, so they are read from the song's file and from what fl wrote. That
holds only while FL shows no change but fl's own. The controller counts the changes of FL's
undo history (``edits``) and those made between its turns (``outside``: by hand). An undo and a new
edit made in one such gap can leave the history, and so both counts, as they were. That is enough to
read by, not to delete by: notes are overwritten only while FL's changed flag is clear, so that the
song is its file (``clean``), and that file is known to be the open one (``OpenFile``). FL checks the
first again as it overwrites (session/notes.py ``saved_roll``).

A change fl has no record of making also stops its edits (``may_edit``): for the rest of the run that
found it, and after that until a new run has read the song. With an app it is the rest of the user's
message, which the model can answer in several runs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fl_mcp import errors
from fl_mcp.store import ProjectRevision, file_revision

if TYPE_CHECKING:
    from fl_mcp.core.heartbeat import Heartbeat
    from fl_mcp.store import Store

    from .link import ControlLink

log = logging.getLogger(__name__)

# FL wrote the new file 25-58 ms after it was asked, and the Bridge reports it 50-180 ms later.
SAVE_READBACK_DELAYS = (0.0, 0.02, 0.03, *[0.05] * 12)
# What needs FL's changes in the file has nothing else to go by, so it waits for a large song's save.
SLOW_SAVE_DELAYS = (*SAVE_READBACK_DELAYS, *[0.25] * 20)
# A song nothing has changed: FL may write no file for it, and the file already holds everything.
CLEAN_SAVE_DELAYS = (*SAVE_READBACK_DELAYS, *[0.25] * 2)
REPORT_DELAYS = (0.0, *[0.05] * 40)


HISTORY = ("history_pos", "history_count", "history_last")  # where FL's own undo history stands


def undo_probe(link: ControlLink) -> dict[str, Any]:
    """One look at FL's undo history, with the count of its changes and of those made by hand, whether the song
    has no unsaved change, and what its Bridge says of FL's saves."""
    answer = link.call("state.undo_probe")
    if (
        isinstance(answer, dict) and type(answer.get("clean")) is bool
        and all(type(answer.get(k)) is int for k in ("edits", "outside", *HISTORY))
    ):
        match answer.get("saves", ...):
            case None | [int(), int()]:
                return answer
    raise errors.fl_api_error("state.undo_probe", f"answered {answer!r}")


class OpenFile:
    """Which file FL has open. FL names the open song without its folder, so after a Save As into another folder
    every name still agrees. But the Bridge sees the file that FL itself reads the song from or writes it to, and
    reports it with its own number and the saves it has seen. The controller asks the Bridge of the open song for
    the same two, so an equal answer is about the open song as it is now. Nothing else shows the file: not a name,
    a time, a count or a file the user chose."""

    def __init__(
        self, project: Callable[[], Path | None], report: Callable[[], Heartbeat], sleep: Callable[[float], None]
    ) -> None:
        self._project = project
        self._report = report
        self._sleep = sleep
        self.saves: list[int] | None = None  # the Bridge's answer at fl's last look; None: no Bridge in the song
        self.path: Path | None = None  # the file it reported with that; None: it saw none
        self._stamp: tuple[int, int] | None = None

    def revision(self) -> ProjectRevision | None:
        """The song's file as it is on disk now. A change of any part counts, not only a later time: replacing
        a file can keep its timestamp."""
        path = self._project()
        try:
            return None if path is None else file_revision(path)
        except OSError:
            return None

    def is_of_another_song(self, saves: list[int] | None) -> bool:
        """Whether the Bridge that now says ``saves`` is not the one of fl's last look. No two have one number."""
        return self.saves is not None and (saves is None or saves[0] != self.saves[0])

    def looked(self, saves: list[int] | None) -> bool:
        """The open song's Bridge says ``saves``. It writes its report a moment after FL has saved. Whether FL
        has read or written a file since the last look."""
        before = self.path, self._stamp
        self.saves, self.path, self._stamp = saves, None, None
        if saves is None:
            return False
        for delay in REPORT_DELAYS:
            if delay:
                self._sleep(delay)
            report = self._report()
            if report.saves == tuple(saves):
                self.path, self._stamp = report.song_file, report.song_stamp
                return (self.path, self._stamp) != before
        log.warning("the Bridge did not report the file of the open song")
        return True

    def is_open(self) -> bool:
        """Whether the song's file is the one FL has open, and is still as FL read or wrote it."""
        revision = self.revision()
        return self.path is not None and self.path == self._project() and (
            revision is not None and revision[2:] == self._stamp)

    def rewritten(self, delays: Sequence[float]) -> bool:
        """Whether FL has written the song to a file since the last look, or does within ``delays``. The report of
        another song's Bridge says nothing of it."""
        for delay in delays:
            if delay:
                self._sleep(delay)
            report = self._report()
            of_this_song = None not in (report.saves, self.saves) and report.saves[0] == self.saves[0]
            if of_this_song and report.song_file and (report.song_file, report.song_stamp) != (self.path, self._stamp):
                return True
        return False


class Live:
    def __init__(
        self, link: ControlLink, store: Store, file: OpenFile, follow: Callable[[], None],
        renamed: dict[tuple[int | None, int], int | None],
    ) -> None:
        """``follow`` takes the file FL is now seen to have open as the song's. ``renamed``: by FL process and
        Bridge, how many saves of FL's may lack the name this session last gave a pattern there (``renames``)."""
        self._link = link
        self._store = store
        self.file = file
        self._follow = follow
        self._renamed = renamed
        self._whole = False
        self._heard = False
        self._clean = False
        self._missed = False  # notes FL has that neither the file nor fl's writes hold, until the next save
        self.empty: set[int] = set()  # patterns where a track with no write of fl's holds no notes
        self._edits: int | None = None  # the count after fl's last look; None: nothing to compare
        self.outside = 0  # those made by hand, at fl's last look
        self._compares = False  # whether the last look was at this song, so that a difference is a new change
        self._script: str | None = None  # the load of FL's controller script that counted; each begins again
        self._steps: tuple[int, ...] = ()  # FL's undo history then, which goes on when the script is loaded again
        self._looked = False  # whether this run, or the app's message it is part of, has looked at FL
        self._unread = False  # a change by hand that nothing has read the song since
        self._stopped = False  # it came in the middle of that
        self._gap = False  # FL's counts began again during the app's message: a change could have gone unseen

    @property
    def whole(self) -> bool:
        """Whether the song's file plus the session's writes are what FL has, as of the last look."""
        return self._heard and self._whole and not self._missed

    def clean(self) -> bool:
        """Look at FL: whether it says the song's file holds every change. False while FL does not answer."""
        self.sync()
        return self._clean

    def sync(self) -> None:
        """``look``, for a read, which can go on without FL's answer."""
        try:
            self.look()
        except errors.ToolError as exc:
            log.info("FL did not say whether it has changed: %s", exc.message)

    def look(self) -> bool:
        """Look at FL: whether the song's file holds every change. A change that was not fl's makes everything
        remembered about notes unknown.
        Raises when FL does not answer, so an edit stops before it is sent: FL could still run it later."""
        try:
            script, seen = self._ask()
            if self.file.is_of_another_song(seen["saves"]):
                self.forget()
            wrote = self.file.looked(seen["saves"])
        except errors.ToolError:  # nothing is known until the next answer
            self._heard = self._clean = False
            self.empty.clear()
            raise
        self._heard, self._clean = True, seen["clean"]
        if not self.file.is_open():
            self._follow()
        if self._edits is not None and (self._script, self._edits) != (script, seen["edits"]):
            self.forget()
        self._count(script, seen)
        if not self.file.is_open():
            self._whole = False
        elif self._clean:
            self._whole = True
        elif wrote:  # what FL has now may be neither in the file fl read nor in the new one
            self._whole = False
        return self._clean

    def ran(self) -> None:
        """An fl call succeeded, so the changes it made are known. One made by hand meanwhile is not."""
        try:
            script, seen = self._ask()
        except errors.ToolError as exc:
            log.info("FL did not say whether it has changed: %s", exc.message)
            self.forget()
            return
        if self._by_hand(script, seen):
            self.forget()
        self._count(script, seen)

    def _ask(self) -> tuple[str | None, dict[str, Any]]:
        """What FL says now, and the load of its script that says it: no other one answers the question."""
        seen = undo_probe(self._link)
        script = self._link.controller_id  # after the question, which first binds the link to it
        if seen["saves"] is not None:
            number, saves = seen["saves"]
            song = self._link.controlled_pid(), number
            if song in self._renamed:
                if self._renamed[song] is None:  # the first look since: a save up to now may have come before the name
                    self._renamed[song] = saves
                if saves <= self._renamed[song]:
                    seen["clean"] = False
        return script, seen

    def _by_hand(self, script: str | None, seen: dict[str, Any]) -> bool:
        """Whether there is a change since the last look that fl has no record of making."""
        if script == self._script:
            return seen["outside"] > self.outside
        # A new load counts from 0. What came before its first look shows in FL's history alone, and an undo and a
        # new edit since then only in the count.
        return seen["outside"] > 0 or tuple(seen[k] for k in HISTORY) != self._steps

    def _count(self, script: str | None, seen: dict[str, Any]) -> None:
        if self._compares and self._by_hand(script, seen):
            self._unread = True
            self._stopped = self._stopped or self._looked
        self._gap = self._gap or not self._compares or script != self._script
        self._edits, self.outside = seen["edits"], seen["outside"]
        self._script, self._steps = script, tuple(seen[k] for k in HISTORY)
        self._compares = self._looked = True

    def begin_message(self) -> None:
        """An app has just saved the song, as it does before each message of its user. What changes from here on
        stops the edits of every run until the next message."""
        self._stopped = self._gap = False

    def changed_in_message(self) -> bool | None:
        """Look at FL: whether the song has a change since the message began that fl did not make. None: FL does
        not say, or was not counting all that time."""
        try:
            self.look()
        except errors.ToolError as exc:
            log.info("FL did not say whether it has changed: %s", exc.message)
            return None
        return True if self._stopped else None if self._gap else False

    def begin_run(self, *, in_message: bool = False) -> None:
        """A run's first fl call: what changed before it can be read in it, what changes from here on cannot.
        ``in_message``: the run is part of a message of an app's user, which began earlier."""
        if not in_message:
            self._looked = self._stopped = False
        if self._compares:
            self.sync()

    def was_read(self) -> None:
        """The model has read the song."""
        self._unread = self._stopped

    @property
    def changed(self) -> bool:
        """Whether the song has a change fl did not make, and the model has not read it since in a new run."""
        return self._unread

    def may_edit(self, so: str) -> None:
        """Raise when it does not. ``so``: what was therefore not done."""
        if self.changed:
            raise errors.song_changed(so)

    def renames(self) -> None:
        """fl is about to name a pattern, which FL's changed flag does not show. The controller script knows until
        FL loads it again, so remember it here as well: only a save after the next look surely has the name."""
        if self.file.saves is not None:
            self._renamed[self._link.controlled_pid(), self.file.saves[0]] = None

    def adds_bridge(self) -> None:
        """The computer hands FL the Bridge, so FL counts that change as made by hand."""
        self._compares = False

    def missed(self) -> None:
        """An fl call made notes it could not read."""
        self._missed = True

    def saved(self) -> None:
        """FL has just written the song to its file as fl asked. Which file that is, is for FL's next answer to
        show: the user can save the song somewhere else before it."""
        self._missed = False
        self.ran()
        self.sync()

    def forget(self) -> None:
        self._store.restore({})
        self.empty.clear()
        self._whole = False
        self._edits = None
