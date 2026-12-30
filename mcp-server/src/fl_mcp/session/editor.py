"""One copy of the engine edits an FL Studio at a time (docs/design-decisions.md ENGINE-ONE-EDITOR).

Several apps can be connected to one FL Studio, each through its own engine process. Two things make one of them
the editor, and it needs both:

- A locked file on this computer says who may ask FL for the hold. The operating system frees it when the process
  ends, however it ends. Nobody waits for it: a second editor is refused.
- FL's controller script runs only edits that carry the number of the hold it was last given (``ctl.hold``). A freed
  lock says that an engine is gone, not that all it sent has run. A new number does: FL takes requests in turn, so an
  edit of the engine before has either run by then or is refused.

It stops other copies of the engine, and nothing else. The user and scripts of others in FL are not held back.
What they change is found by looking at FL (live.py).
"""

from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, ClassVar, Literal, Self

from pydantic import BaseModel, Field, ValidationError

from fl_mcp import errors
from fl_mcp.core import shared_file
from fl_mcp.fl.paths import app_data_root
from fl_mcp.fl.process import process_started
from fl_mcp.schemas import EditorReport

if TYPE_CHECKING:
    from fl_mcp.core.heartbeat import Heartbeat

log = logging.getLogger(__name__)

# ``now`` takes the "editing" lock for a moment to see whether it is free.
_CHECK_SECONDS = 0.05
_RETRY_SECONDS = 0.005
SAME_START_SECONDS = 2.0  # an engine of another release can have written it down only to the second


def _file(pid: int, kind: Literal["lock", "editing", "json", "bridge", "save", "name"]) -> Path:
    """Of the FL Studio with this process ID: the lock that only an editor takes, so that finding it taken means
    another editor; the one it takes next, by which others see it; who it is; what FL was asked and may not
    have done yet; and the pattern name that the song's file may lack."""
    folder = app_data_root() / "editing"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{pid}.{kind}"


def _lock(pid: int, kind: Literal["lock", "editing"]) -> BinaryIO | None:
    lease = _file(pid, kind).open("a+b")
    try:
        if shared_file.claim(lease):
            return lease
    except BaseException:
        lease.close()
        raise
    lease.close()
    return None


def _editing(pid: int) -> BinaryIO | None:
    """The "editing" lock. None: an editor has it. Whoever only looks has it for a moment, and that is waited out."""
    deadline = time.monotonic() + _CHECK_SECONDS
    while (lease := _lock(pid, "editing")) is None and time.monotonic() < deadline:
        time.sleep(_RETRY_SECONDS)
    return lease


def now(pid: int) -> EditorReport | None:
    """What the engine that edits this FL Studio says of itself, or None when none does."""
    if (lease := _editing(pid)) is not None:
        lease.close()
        return None
    try:
        return EditorReport.model_validate(shared_file.read_object(_file(pid, "json")))
    except (shared_file.Unreadable, ValidationError):
        return EditorReport(state="unknown")


class Asked(BaseModel):
    """What an engine asked of an FL Studio that no number can hold back and FL can still do. It is written down
    before FL is asked, and stays, also when the engine ends or FL loads its script again, until FL is seen to have
    done it or has closed. Time that passes shows neither. Whoever saw FL do it takes back that one note: another
    engine can have asked for something new since."""

    kind: ClassVar[Literal["bridge", "save", "name"]]
    number: str = Field(default_factory=lambda: uuid.uuid4().hex)  # of this one request
    fl_started: float | None = None  # which process ``note`` was for: another one can get its number later

    @classmethod
    def of(cls, pid: int) -> Self | None:
        path = _file(pid, cls.kind)
        said = shared_file.read_object(path)
        try:
            asked = None if said is None else cls.model_validate(said)
        except ValidationError as exc:
            raise shared_file.Unreadable(path, exc) from exc
        if asked is None or asked.fl_started is None or (started := process_started(pid)) is None:
            return asked
        return asked if abs(started - asked.fl_started) <= SAME_START_SECONDS else None

    def done(self, pid: int) -> bool:
        """Take this note back. False: there is a newer one, which stays."""
        path = _file(pid, self.kind)
        with shared_file.locked(path):
            if (last := self.of(pid)) is not None and last.number != self.number:
                return False
            shared_file.remove(path)
        return True

    def note(self, pid: int) -> None:
        path, noted = _file(pid, self.kind), self.model_copy(update={"fl_started": process_started(pid)})
        with shared_file.locked(path):
            shared_file.write_object(path, noted.model_dump())


class BridgeSent(Asked):
    """The computer was told to open the Bridge's preset in FL."""

    kind = "bridge"
    song: str  # the load of FL's controller script that answered for the song then


class SaveAsked(Asked):
    """FL's save command, which FL carries out in a turn of its own."""

    kind = "save"
    saves: tuple[int, int]  # the number of the song's Bridge and the saves it had seen
    file: str | None  # the song's file as that Bridge last saw it, with its size and time
    stamp: tuple[int, int] | None

    def is_made(self, said: Heartbeat) -> bool:
        """Whether the same Bridge has seen a later save and which file FL wrote. It gives no count while FL
        writes. An autosave leaves the song's file as it was. Another Bridge, or none, or one that saw no file,
        shows nothing."""
        if said.saves is None or said.saves[0] != self.saves[0] or said.saves[1] <= self.saves[1]:
            return False
        return said.song_file is not None and (str(said.song_file), said.song_stamp) != (self.file, self.stamp)


class PatternNamed(Asked):
    """A pattern was given a name. FL saves it, but its changed flag does not show it, and the controller script
    forgets it when FL loads it again. Seen done once a save surely has the name."""

    kind = "name"
    song: int  # the number of the song's Bridge, which no other song's has
    saves: int | None = None  # FL's saves that may lack the name; None: FL can still be about to give it


class Editor:
    """This engine's side of the lock."""

    def __init__(self) -> None:
        self.writer: Literal["desktop", "assistant"] = "assistant"  # the kind of app this engine works for
        self.number: str | None = None  # of this unbroken hold; None: this engine is not the editor
        self._pid: int | None = None
        self._leases: list[BinaryIO] = []

    def take(self, pid: int, action: str) -> None:
        """Be the one that may edit the FL Studio with this process ID, or raise with nothing sent to it."""
        if self._pid == pid:
            return
        self.release()  # of an FL Studio that was closed
        if (lease := _lock(pid, "lock")) is None:
            other = now(pid)
            raise errors.editor_busy(other.writer if other else None, action)
        self._leases = [lease]
        try:
            if (seen := _editing(pid)) is not None:
                self._leases.append(seen)
                self._pid, self.number = pid, uuid.uuid4().hex
                self._say(pid, "writing")
        except BaseException:
            self.release()
            raise
        if seen is None:  # one that only looks has it for longer than looking takes
            self.release()
            raise errors.editor_busy(None, action)

    def _say(self, pid: int, state: Literal["writing", "stopping"]) -> None:
        shared_file.write_object(_file(pid, "json"), EditorReport(state=state, writer=self.writer).model_dump())

    def stopping(self) -> None:
        """For other apps to show. The stop itself does not depend on it."""
        if (pid := self._pid) is not None:
            try:
                self._say(pid, "stopping")
            except (OSError, shared_file.Unreadable) as exc:
                log.warning("could not say that the edits are being stopped: %s", exc)

    def release(self) -> None:
        leases, self._leases, self._pid, self.number = self._leases, [], None, None
        for lease in reversed(leases):
            lease.close()
