"""The observer: FL user actions as one typed event stream (docs/27 §5).

LAZY - read when a caller asks, never a realtime loop (owner directive; VERDICT
Q4 makes realtime affordable, but nothing consumes it).

``poll()`` is the score-edit checkpoint. Score edits have NO push and NO
  live readback (VERDICT Q1/Q3), so when the project file changes
  (the user hit Cmd+S), the file is parsed ONCE and every (pattern, channel)
  is diffed against the last-seen baseline; each non-empty delta becomes a
  ``score_edit`` event. Between saves a user's edit is invisible by
  hardware fact, not by choice - the docstrings keep saying so.

The concurrency rule the note lanes consult (docs/27 §5): ``guard_write``
refuses - with a retryable ToolError - while a fresh user ``score_edit``
touched the same target within ``GUARD_WINDOW_SECONDS``. The lane reports its
own verified writes through ``record_agent_write`` so the agent's effects are
never presented (or guarded) as user activity.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import ValidationError

from fl_mcp import errors, flp
from fl_mcp.clock import now
from fl_mcp.schemas import Note, NoteDelta, Target
from fl_mcp.store import ProjectRevision, diff_notes, file_revision

log = logging.getLogger(__name__)

# How long after a user score_edit an agent write to the same target defers.
GUARD_WINDOW_SECONDS = 5.0

UserActionKind = Literal[
    "transport", "position", "selection", "focus", "context", "routing", "score_edit"
]

_KINDS: frozenset[str] = frozenset(
    ("transport", "position", "selection", "focus", "context", "routing", "score_edit")
)

@dataclass(frozen=True)
class UserAction:
    """One user-visible FL action - THE frozen event type (docs/27 §5).

    ``detail`` is kind-specific and validated at construction; a
    ``score_edit`` always carries an addressable target (``pattern`` >= 1,
    ``channel`` >= 0) and a ``NoteDelta`` under ``delta``, because the
    concurrency guard keys on exactly those fields.
    """

    kind: UserActionKind
    at: datetime
    detail: dict[str, Any]

    def __post_init__(self) -> None:
        if self.kind not in _KINDS:
            raise ValueError(f"unknown UserAction kind {self.kind!r}; expected one of {sorted(_KINDS)}")
        if not isinstance(self.detail, dict):
            raise TypeError(f"UserAction detail must be a dict, got {type(self.detail).__name__}")
        # A private copy: frozen semantics end at the field reference, so the
        # one mutable member is decoupled from whatever the caller passed in.
        object.__setattr__(self, "detail", dict(self.detail))
        if self.kind == "score_edit":
            pattern, channel = self.detail.get("pattern"), self.detail.get("channel")
            if not (isinstance(pattern, int) and pattern >= 1):
                raise ValueError(f"score_edit detail needs an int pattern >= 1, got {pattern!r}")
            if not (isinstance(channel, int) and channel >= 0):
                raise ValueError(f"score_edit detail needs an int channel >= 0, got {channel!r}")
            if not isinstance(self.detail.get("delta"), NoteDelta):
                raise ValueError("score_edit detail needs a NoteDelta under 'delta'")


class UserEditing(errors.ToolError):
    """A fresh user score edit touched the write's target; defer or merge."""

    def __init__(self, target: Target, action: UserAction, window: float) -> None:
        super().__init__(
            "operation_unsafe",
            f"The user edited pattern {target.pattern} channel {target.channel} "
            f"within the last {window:g}s; refusing to clobber their work.",
            "Wait for the user to pause and retry (the guard clears after "
            f"{window:g}s), re-read the target to fold their edit in, or use "
            "mode='merge' if the write is purely additive.",
            retryable=True,
        )
        self.target = target
        self.action = action


class Observer:
    """The docs/27 §5 Observer: lazy checkpoint poll + guard.

    All reads happen inside the caller's thread when a method is invoked;
    there is no background loop to start or stop. State is lock-guarded
    because MCP dispatches tool calls on concurrent threads.
    """

    def __init__(
        self,
        project: Path | None = None,
        *,
        clock: Callable[[], datetime] = now,
    ) -> None:
        """``project=None`` means no score to diff (poll returns [])."""
        self._project = project
        self._clock = clock
        self._lock = threading.RLock()
        # None until the first poll SEEDS it: pre-existing notes are state,
        # not actions, so the first read never emits events.
        self._baseline: dict[tuple[int, int], list[Note]] | None = None
        self._baseline_revision: ProjectRevision | None = None
        self._recent_edits: deque[UserAction] = deque(maxlen=256)

    # -- score edits (lazy poll-and-diff at checkpoints) -------------------------

    def poll(self, *, require_project_read: bool = False) -> list[UserAction]:
        """The checkpoint read: ``score_edit`` events for every target whose
        saved notes changed since the last look. Costs one stat while the
        project file is unchanged; one parse when it is not (VERDICT Q4's
        cheap-poll verdict, made lazy). The FIRST poll seeds the baseline
        and emits nothing - pre-existing notes are not user actions.

        ``require_project_read`` is for the write guard: passive observation may
        skip a torn save and try again later, but a guarded write must fail
        closed when the project cannot be checked for concurrent user edits.
        """
        if self._project is None:
            return []
        with self._lock:
            try:
                revision = file_revision(self._project)
            except OSError as exc:
                message = f"could not stat project file: {exc}"
                if require_project_read:
                    raise errors.concurrency_guard_unavailable(self._project, message) from exc
                log.warning("%s; skipping checkpoint diff", message)
                return []
            if self._baseline is not None and revision == self._baseline_revision:
                return []
            score = self._read_score(require_project_read=require_project_read)
            if score is None:
                return []
            if self._baseline is None:
                self._baseline, self._baseline_revision = score, revision
                return []
            at = self._clock()
            actions: list[UserAction] = []
            for pattern, channel in sorted(set(self._baseline) | set(score)):
                delta = diff_notes(
                    self._baseline.get((pattern, channel), []), score.get((pattern, channel), [])
                )
                if delta.is_empty():
                    continue
                actions.append(
                    UserAction(
                        kind="score_edit",
                        at=at,
                        detail={"pattern": pattern, "channel": channel, "delta": delta},
                    )
                )
            self._baseline, self._baseline_revision = score, revision
            self._recent_edits.extend(actions)
            return actions

    def _read_score(
        self, *, require_project_read: bool
    ) -> dict[tuple[int, int], list[Note]] | None:
        """Every addressable target's notes from the project file, in tool
        units, or None for a file we refuse to diff (unparseable mid-save
        states resolve on the next checkpoint; a wrong diff would not)."""
        assert self._project is not None  # poll() gates on this
        try:
            project = flp.read(self._project)
            ppq = project.ppq or 96
            score: dict[tuple[int, int], list[Note]] = {}
            for n in project.notes:
                if n.pattern < 1:
                    continue  # unattributed blob; not addressable as a Target
                score.setdefault((n.pattern, n.channel), []).append(
                    Note(
                        key=n.key,
                        start=n.position / ppq,
                        length=n.length / ppq,
                        # FL stores 0..128; this SDK exposes 0..1, where 127 is full.
                        velocity=min(n.velocity / 127, 1.0),
                        pan=n.pan / 128,
                        color=int(getattr(n, "color", 0)),
                    )
                )
        except (flp.FlpError, OSError, ValidationError) as exc:
            message = f"could not read project file for a checkpoint diff: {exc}"
            if require_project_read:
                raise errors.concurrency_guard_unavailable(self._project, message) from exc
            log.warning("%s; skipping it", message)
            return None
        return score

    # -- the concurrency rule (docs/27 §5) --------------------------------------

    def guard_write(self, target: Target, *, window: float = GUARD_WINDOW_SECONDS) -> None:
        """The gate a note lane calls before writing: runs the checkpoint
        poll, then raises ``UserEditing`` (a retryable ToolError) if a user
        ``score_edit`` touched ``target`` within ``window`` seconds. Returns
        None when the write may proceed."""
        self.poll(require_project_read=True)
        with self._lock:
            horizon = self._clock() - timedelta(seconds=window)
            for action in reversed(self._recent_edits):  # newest first
                if action.at < horizon:
                    break  # append-ordered, so everything earlier is staler
                if (
                    action.detail["pattern"] == target.pattern
                    and action.detail["channel"] == target.channel
                ):
                    raise UserEditing(target, action, window)

    def reseed(self) -> None:
        """Take the song's next read as the baseline: fl itself just changed the file."""
        with self._lock:
            self._baseline = None

    def record_agent_write(self, target: Target, notes: list[Note]) -> bool:
        """The agent-echo suppressant: after a verified write, the note lane
        reports the target's post-write notes (its READBACK, never its
        intent) so the next checkpoint does not attribute the agent's own
        change to the user - and so the guard never blocks the agent on
        itself."""
        try:
            with self._lock:
                if self._baseline is not None:
                    quantized = [
                        Note(
                            key=n.key,
                            start=n.start,
                            length=n.length,
                            velocity=min(round(n.velocity * 127) / 127, 1.0),
                            pan=max(-1.0, min(1.0, round(n.pan * 128) / 128)),
                            color=n.color,
                        )
                        for n in notes
                    ]
                    self._baseline[(target.pattern, target.channel)] = quantized
        except Exception:
            # This is bookkeeping after an applied write.  A malformed
            # observer baseline must never turn that write into a failure.
            log.exception("could not record confirmed agent write in observer")
            return False
        else:
            return True
