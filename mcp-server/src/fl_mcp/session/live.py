"""Whether the song's file and this session's writes still say what FL has.

FL cannot report notes, so they are read from the song's file and from what fl wrote. That
holds only while FL shows no change but fl's own. The controller counts the changes of FL's
undo history (``edits``) and those made between its turns (``outside``: by hand). An undo and a new
edit made in one such gap can leave the history, and so both counts, as they were. That is enough to
read by, not to delete by: notes are overwritten only while FL's changed flag is clear, so that the
song is its file (``clean``), and that file is known to be the open one (``OpenFile``). FL checks the
first again as it overwrites (session/notes.py ``saved_roll``).

Another copy of the engine edits through the same controller, which counts its changes as fl's. Only the one with
the hold may edit (session/editor.py), so what was counted while this one did not have it is not its own.

A change fl has no record of making also stops its edits (``may_edit``): for the rest of the run that found it, and
after that until a run has read the song and ended. The code of that run was written before the model could see what
it reads. With an app that names its messages, a change during one stops the edits until the next one.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fl_mcp import errors
from fl_mcp.store import ProjectRevision, file_revision

from .editor import PatternNamed, SaveAsked

if TYPE_CHECKING:
    from fl_mcp.core.heartbeat import Heartbeat
    from fl_mcp.store import Store

    from .editor import Editor
    from .link import ControlLink

log = logging.getLogger(__name__)

# FL wrote the new file 25-58 ms after it was asked, and the Bridge reports it 50-180 ms later.
SAVE_READBACK_DELAYS = (0.0, 0.02, 0.03, *[0.05] * 12)
# What needs FL's changes in the file has nothing else to go by, so it waits for a large song's save.
SLOW_SAVE_DELAYS = (*SAVE_READBACK_DELAYS, *[0.25] * 20)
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

    def save_asked(self) -> SaveAsked:
        """What shows later that FL has made the save it is about to be asked for."""
        assert self.saves is not None
        number, count = self.saves
        return SaveAsked(
            saves=(number, count), file=None if self.path is None else str(self.path), stamp=self._stamp)

    def is_open(self) -> bool:
        """Whether the song's file is the one FL has open, and is still as FL read or wrote it."""
        revision = self.revision()
        return self.path is not None and self.path == self._project() and (
            revision is not None and revision[2:] == self._stamp)


class Live:
    def __init__(
        self, link: ControlLink, store: Store, file: OpenFile, follow: Callable[[], None],
        editor: Editor, *, unread: bool = False,
    ) -> None:
        """``follow`` takes the file FL is now seen to have open as the song's. ``unread``: the model has seen
        another song and not this one."""
        self._editor = editor
        self._turn: str | None = None  # the unbroken hold this engine had at fl's last look
        self._counted = 0  # FL's count then
        self._link = link
        self._store = store
        self.file = file
        self._follow = follow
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
        self._unread = unread  # the song is not as the model last saw it
        self._read_since = False  # a run has read it since: the next one may edit
        self._shown_by: str | None = None  # the load of the script when the model last saw the song; None: it has not
        self._begins = False  # a run has begun, and has not looked at FL yet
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
        self._shown_by = script

    def _ask(self) -> tuple[str | None, dict[str, Any]]:
        """What FL says now, and the load of its script that says it: no other one answers the question."""
        seen = undo_probe(self._link)
        script = self._link.controller_id  # after the question, which first binds the link to it
        if seen["saves"] is not None and self._lacks_name(*seen["saves"]):
            seen["clean"] = False
        return script, seen

    def _lacks_name(self, song: int, saves: int) -> bool:
        """Whether the song's file may lack a pattern's name that an engine gave, by the Bridge's answer just now."""
        pid = self._link.controlled_pid()
        if pid is None or (named := PatternNamed.of(pid)) is None or named.song != song:
            return False
        if named.saves is None:
            # The hold shows that FL has taken the name or never will. A save up to now may have come before it.
            if self._link.holds(self._editor.number):
                named.model_copy(update={"saves": saves}).note(pid)
            return True
        return saves <= named.saves or not named.done(pid)

    def _by_hand(self, script: str | None, seen: dict[str, Any]) -> bool:
        """Whether there is a change since the last look that fl has no record of making."""
        ours = self._turn is not None and self._turn == self._editor.number
        if script == self._script:
            return seen["outside"] > self.outside or (not ours and seen["edits"] != self._counted)
        # A new load counts from 0. What came before its first look shows in FL's history alone, and an undo and a
        # new edit since then only in the count.
        return seen["outside"] > 0 or (not ours and seen["edits"] > 0) or tuple(seen[k] for k in HISTORY) != self._steps

    def _count(self, script: str | None, seen: dict[str, Any]) -> None:
        # A new load of the script cannot be compared with what the model saw under another one. In the middle of a
        # run FL's history can say more, and FL does load it again by itself.
        begins, self._begins = self._begins, False
        changed = self._compares and (self._by_hand(script, seen) or (begins and self._shown_by not in (None, script)))
        # With nothing to compare, a change since the model saw the song could be there and not be told. So it has to
        # read the song again, but nothing says that there was one, which would stop the edits.
        if changed or (self.shown and not self._compares):
            self._unread, self._read_since = True, False
        self._stopped = self._stopped or (changed and self._looked)
        self._gap = self._gap or not self._compares or script != self._script
        self._edits, self.outside = seen["edits"], seen["outside"]
        self._counted, self._turn = seen["edits"], self._editor.number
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
        """A run's first fl call. ``in_message``: it is part of a message of an app's user, which began earlier."""
        if not in_message:
            self._looked = self._stopped = False
        if self._read_since and not self._stopped:
            self._unread = False
        self._read_since, self._begins = False, True
        if self._compares:
            self.sync()

    def will_read(self) -> None:
        """The model is about to read the song: look at it first, so that a change after the read can be told."""
        if not self._compares:
            self.sync()

    def was_read(self) -> None:
        """The model gets to see the song when this run ends. What it read before FL answered a look cannot be
        compared with the song later, so another read has to come before an edit."""
        if self._compares:
            self._read_since, self._shown_by = True, self._script
        else:
            self._unread = True

    @property
    def changed(self) -> bool:
        """Whether the song is not as the model last saw it."""
        return self._unread

    @property
    def shown(self) -> bool:
        """Whether the model has seen anything of this song, or of one before it."""
        return self._unread or self._shown_by is not None

    def may_edit(self, so: str) -> None:
        """Raise when it does not. ``so``: what was therefore not done."""
        if self.changed:
            raise errors.song_changed(so) if self._stopped else errors.read_first(so)

    def renames(self) -> None:
        """fl is about to name a pattern. Write it down for whichever engine looks next."""
        if self.file.saves is not None and (pid := self._link.controlled_pid()) is not None:
            PatternNamed(song=self.file.saves[0]).note(pid)

    def adds_bridge(self) -> None:
        """The computer hands FL the Bridge, so FL counts that change as made by hand. How often it does is not known,
        so one the user makes meanwhile looks the same."""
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
