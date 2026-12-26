"""FL's undo history, read around every fl call, so fl.undo and fl.draft take back exactly fl's changes.

FL's history holds steps, not calls: one call makes one step (a note write) or several (a placed
clip), and a solo render's mute changes add dozens of their own. FL keeps 100 steps in a ring: it
reports where the ring points (``history_pos``) and how many steps are undone (``history_last``),
so the position is the pointer less the undone steps, modulo 100, and ``general.undoUp`` moves one
step back (``general.undo`` toggles, so a second one redoes). The ledger holds each call's position
before and after it and the session's caches before it, so undoing to a position puts FL and those
caches back together. Only some writes are steps FL's undo reverts (docs/research/undo-live-2026-12-03.md).
A value write (levels, routing, a send, the tempo, a plugin parameter) is not: FL records its step
and undoing the step leaves the value, so the write reads the value it replaces and hands it to
``take_back`` as the controller write that puts it back, and undo runs those writes itself, back to
front among the calls' ``undoUp`` steps. Every inverse write appends steps and drops FL's undone
ones, so a call weighs its steps twice when it has an inverse: the ledger keeps only calls whose
steps and inverse steps together fit the ring, so undo's last ``undoUp`` run always lands on the
position it was asked for. The ledger refuses to undo past a write that is neither, and steps over a
render. When FL's position is not where the ledger's last call left it, someone edited in FL's own
windows, and fl cannot tell which steps are its own: the ledger is dropped and an undo is refused
rather than guessed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fl_mcp import errors

if TYPE_CHECKING:
    from .link import ControlLink

log = logging.getLogger(__name__)

RING = 100  # FL's undo history length

# Calls that change only what a render plays (a solo or a mute that is set back): FL records the
# steps, and fl.undo steps over them to the last call that changed the song.
RENDERS = frozenset({"render_wav", "check", "audition"})

# The writes whose FL steps `general.undoUp` reverts, measured live on FL 2026 (the research note).
# A write outside it has to leave an inverse (``History.take_back``), or undo refuses to go past it.
REVERTS = frozenset({"write_notes", "clear_pattern", "place_sound", "load_sound"})


def _position(read: Any) -> int:
    if isinstance(read, dict):
        pos, last = read.get("history_pos"), read.get("history_last")
        if type(pos) is int and type(last) is int and 0 <= pos < RING and 0 <= last <= RING:
            return (pos - last) % RING
    raise errors.fl_api_error("state.undo_probe", "invalid undo position")


def _nothing() -> errors.ToolError:
    return errors.ToolError(
        "fl_api_error", "There is nothing fl can safely undo.", "Check FL's undo history before making another edit."
    )


Write = tuple[str, list[Any]]  # a controller op and its arguments


@dataclass(frozen=True)
class _Call:
    before: int
    after: int
    action: str
    caches: Any
    inverse: tuple[Write, ...] = ()  # the writes that put back what the call replaced, in call order

    @property
    def undoable(self) -> bool:
        return self.action in REVERTS or bool(self.inverse)

    @property
    def weight(self) -> int:
        """FL ring slots undoing the call can use: its steps, and again for its inverse writes."""
        return (self.after - self.before) % RING * (2 if self.inverse else 1)

    @property
    def changes_song(self) -> bool:
        return self.action not in RENDERS


class History:
    def __init__(self, link: ControlLink, snapshot: Callable[[], Any], restore: Callable[[Any, bool], None]) -> None:
        self._link = link
        self._snapshot = snapshot
        self._restore = restore
        self._calls: list[_Call] = []
        self._inverse: list[Write] = []

    def position(self) -> int:
        """FL's undo position: the steps in its history, less those undone."""
        try:
            return _position(self._link.call("state.undo_probe"))
        except Exception:
            self._calls.clear()  # the ring can return to the same position during a gap
            raise

    def take_back(self, op: str, args: list[Any]) -> None:
        """Note, before the write inside the current call, the controller write that puts back the
        value it replaces."""
        self._inverse.append((op, args))

    @contextmanager
    def record(self, action: str) -> Iterator[None]:
        """Note the steps the call inside the block makes, whether it returns or raises."""
        try:
            before = self.position()
        except errors.ToolError as exc:
            if exc.category != "control_plane_unavailable":
                raise
            yield  # no controller, no FL undo: a note write through the Bridge still goes ahead
            return
        if self._calls and self._calls[-1].after != before:
            self._calls.clear()
        caches = self._snapshot()
        self._inverse = []
        try:
            yield
        finally:
            try:
                after = self.position()
            except Exception as exc:  # noqa: BLE001 - bookkeeping cannot replace the edit's result or error
                log.warning("Lost undo history after %s: %s", action, exc)
            else:
                if after != before:
                    self._calls.append(_Call(before, after, action, caches, tuple(self._inverse)))
                    while sum(c.weight for c in self._calls) >= RING:
                        del self._calls[0]  # the oldest steps have left FL's ring

    def mark(self) -> int:
        return self.position()

    def undo(self, to: int | None) -> int:
        """Take back the steps after position ``to`` (a mark), or those of the last call that
        changed the song. Returns how many such calls it took back."""
        now = self.position()
        if to == now:
            return 0
        if not self._calls:
            raise _nothing()
        if self._calls[-1].after != now:
            self._calls.clear()
            raise errors.ToolError(
                "fl_api_error",
                "FL's undo history has changed outside fl since fl's last change, so fl cannot tell which steps are its own.",
                "Undo in FL's own window, or write the change back.",
            )
        if to is None:
            last = next((c for c in reversed(self._calls) if c.changes_song), None)
            if last is None:
                raise _nothing()
            to = last.before
        start = next((i for i, c in enumerate(self._calls) if c.before == to), None)
        if start is None:
            raise errors.invalid_argument("fl.undo", "that position is not one fl's calls left FL at")
        taken = self._calls[start:]
        stuck = next((c.action for c in taken if c.changes_song and not c.undoable), None)
        if stuck:
            raise errors.ToolError(
                "fl_api_error",
                f"FL's undo does not revert {stuck}, and nothing was undone.",
                "Set it back with the call that made it.",
            )
        # An inverse can land even when its reply is lost. Only reinstate the
        # earlier ledger after the entire operation and its readback succeed.
        earlier, self._calls = self._calls[:start], []
        budget = 0
        for call in reversed(taken):
            budget += call.weight
            if call.action in REVERTS:
                self._step_back_to(call.before, budget)
                budget = 0
            for op, args in reversed(call.inverse):
                self._link.command(op, args)
        if budget:
            self._step_back_to(to, budget)
        self._calls = earlier
        self._restore(taken[0].caches, any(c.action in REVERTS for c in taken))
        return sum(c.changes_song for c in taken)

    def _step_back_to(self, target: int, budget: int) -> None:
        # Never turn a one-step overshoot into another RING - 1 undo commands.
        distance = (self.position() - target) % RING
        if not 0 < distance <= budget:
            raise errors.ToolError(
                "fl_api_error", "FL's history moved outside this undo.", "Check FL's undo history before editing again."
            )
        for _ in range(distance):
            self._link.command("general.undoUp")
        if (landed := self.position()) != target:
            raise errors.ToolError(
                "fl_api_error", f"FL's undo moved to step {landed}, not {target}.", "Read FL's state before changing anything."
            )
