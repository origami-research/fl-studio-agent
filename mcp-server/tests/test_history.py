"""The undo ledger (session/history.py): positions around each call, FL's ring, what undo refuses."""

from __future__ import annotations

import pytest

from fl_mcp import errors
from fl_mcp.session.history import RING, History


class Ring:
    """FL's undo history as the controller reports it: a ring pointer, a count and the steps undone."""

    def __init__(self) -> None:
        self.pos = 0
        self.last = 0

    def step(self, n: int = 1) -> None:
        self.pos = (self.pos + n) % RING
        self.last = 0

    def call(self, op: str):
        assert op == "state.undo_probe"
        return {"history_pos": self.pos, "history_count": min(self.pos, RING), "history_last": self.last}

    def command(self, op: str) -> None:
        assert op == "general.undoUp"
        self.last += 1


@pytest.fixture
def ring():
    return Ring()


@pytest.fixture
def cache():
    return {"notes": 0}


@pytest.fixture
def history(ring, cache):
    def restore(taken):
        cache.update(taken)

    return History(ring, lambda: dict(cache), restore)


def write(history, ring, cache, action="write_notes", steps=1):
    with history.record(action):
        ring.step(steps)
        cache["notes"] += 1


def test_undo_takes_back_the_last_call_however_many_steps_it_made(history, ring, cache):
    write(history, ring, cache)
    write(history, ring, cache, "place_sound", steps=3)

    assert history.undo(None) == 1
    assert (ring.last, cache) == (3, {"notes": 1})
    assert history.undo(None) == 1
    assert (ring.last, cache) == (4, {"notes": 0})


def test_undo_steps_over_a_render_to_the_last_change(history, ring, cache):
    write(history, ring, cache)
    write(history, ring, cache, "render_wav", steps=62)

    assert history.undo(None) == 1
    assert ring.last == 63
    assert cache == {"notes": 0}


def test_undo_with_nothing_changed_raises(history):
    with pytest.raises(errors.ToolError, match="nothing"):
        history.undo(None)


def test_a_mark_takes_back_everything_after_it(history, ring, cache):
    write(history, ring, cache)
    mark = history.mark()
    write(history, ring, cache)
    write(history, ring, cache, "clear_notes")

    assert history.undo(mark) == 2
    assert cache == {"notes": 1}
    assert history.undo(mark) == 0


def test_undo_refuses_when_fl_was_edited_elsewhere(history, ring, cache):
    write(history, ring, cache)
    ring.step()  # a step made in FL's own window

    with pytest.raises(errors.ToolError, match="outside fl"):
        history.undo(None)
    with pytest.raises(errors.ToolError, match="nothing"):
        history.undo(None)  # the ledger is dropped, not guessed


@pytest.mark.parametrize("action", ["set_channel_levels", "add_channel", "set_tempo", "route_channel", "place"])
def test_undo_refuses_a_write_fl_does_not_revert_and_moves_nothing(history, ring, cache, action):
    write(history, ring, cache)
    write(history, ring, cache, action)

    with pytest.raises(errors.ToolError, match=f"does not revert {action}"):
        history.undo(None)
    assert ring.last == 0


def test_the_ring_wraps_without_losing_the_position(history, ring, cache):
    ring.pos = RING - 1
    write(history, ring, cache, steps=2)  # the pointer wraps to 1

    assert history.undo(None) == 1
    assert ring.last == 2


def test_calls_that_left_the_ring_cannot_be_undone(history, ring, cache):
    start = history.mark()
    write(history, ring, cache)
    write(history, ring, cache, steps=60)
    write(history, ring, cache, steps=60)  # 121 steps: only this call's are still in FL's ring

    with pytest.raises(errors.ToolError, match="not one"):
        history.undo(start)
    assert history.undo(None) == 1


def test_a_failed_landing_is_reported(history, ring, cache):
    write(history, ring, cache)
    ring.command = lambda op: None  # FL ignores the undo

    with pytest.raises(errors.ToolError, match="moved to"):
        history.undo(None)
