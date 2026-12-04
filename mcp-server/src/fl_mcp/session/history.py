"""FL's undo history, read around every fl call, so fl.undo and fl.draft take back exactly fl's changes.

FL's history holds steps, not calls: one call makes one step (a note write) or several (a placed
clip), and a solo render's mute changes add dozens of their own. FL keeps 100 steps in a ring: it
reports where the ring points (``history_pos``) and how many steps are undone (``history_last``),
so the position is the pointer less the undone steps, modulo 100, and ``general.undoUp`` moves one
step back (``general.undo`` toggles, so a second one redoes). The ledger holds each call's position
before and after it and the session's caches before it, so undoing to a position puts FL and those
caches back together. Only some writes are steps FL's undo reverts (docs/research/undo-live-2026-12-03.md):
the ledger refuses to undo past one that is not, and steps over a render. When FL's position is not
where the ledger's last call left it, someone edited in FL's own windows, and fl cannot tell which
steps are its own: the ledger is dropped and an undo is refused rather than guessed.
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
# Every other write's steps leave FL as it is when undone, so undo refuses to go past one.
REVERTS = frozenset({"write_notes", "clear_notes", "place_sound", "load_sound"})


def _nothing() -> errors.ToolError:
    return errors.ToolError(
        "fl_api_error", "fl has changed nothing in this FL session that undo can take back.", "Nothing to undo."
    )


@dataclass(frozen=True)
class _Call:
    before: int
    after: int
    action: str
    caches: Any

    @property
    def changes_song(self) -> bool:
        return self.action not in RENDERS


class History:
    def __init__(self, link: ControlLink, snapshot: Callable[[], Any], restore: Callable[[Any], None]) -> None:
        self._link = link
        self._snapshot = snapshot
        self._restore = restore
        self._calls: list[_Call] = []

    def position(self) -> int:
        """FL's undo position: the steps in its history, less those undone."""
        read = self._link.call("state.undo_probe")
        return (int(read["history_pos"]) - int(read["history_last"])) % RING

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
        try:
            yield
        finally:
            after = self.position()
            if after != before:
                self._calls.append(_Call(before, after, action, caches))
                while sum((c.after - c.before) % RING for c in self._calls) >= RING:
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
        stuck = next((c.action for c in taken if c.changes_song and c.action not in REVERTS), None)
        if stuck:
            raise errors.ToolError(
                "fl_api_error",
                f"FL's undo does not revert {stuck}, and nothing was undone.",
                "Set it back with the call that made it.",
            )
        for _ in range((now - to) % RING):
            self._link.command("general.undoUp")
        if (landed := self.position()) != to:
            raise errors.ToolError(
                "fl_api_error", f"FL's undo moved to step {landed}, not {to}.", "Read FL's state before changing anything."
            )
        self._restore(taken[0].caches)
        del self._calls[start:]
        return sum(c.changes_song for c in taken)
