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
        self.values: dict[str, float] = {}

    def step(self, n: int = 1) -> None:
        """A new write: FL drops the undone steps, then appends its own."""
        self.pos = (self.pos - self.last + n) % RING
        self.last = 0

    def call(self, op: str):
        assert op == "state.undo_probe"
        return {"history_pos": self.pos, "history_count": min(self.pos, RING), "history_last": self.last}

    def command(self, op: str, args=None) -> None:
        if op == "set":  # a value write: one step FL's undo does not revert
            self.values[args[0]] = args[1]
            self.step()
            return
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
    def restore(taken, edited):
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


def unavailable(op):
    raise errors.control_plane_unavailable(op, 2)


@pytest.mark.parametrize("lost", ["before", "after", "malformed"])
def test_lost_probe_keeps_the_edit_and_forgets_old_undo(history, ring, cache, lost):
    write(history, ring, cache)
    probe = ring.call
    if lost == "before":
        ring.call = unavailable
    with history.record("write_notes"):
        ring.step(RING)  # same pointer as the old edit, which is no longer in FL's history
        cache["notes"] += 1
        ring.call = (lambda op: {"history_pos": True, "history_last": 0}) if lost == "malformed" else unavailable
    ring.call = probe

    with pytest.raises(errors.ToolError, match="nothing"):
        history.undo(None)
    assert (ring.last, cache) == (0, {"notes": 2})
    write(history, ring, cache)
    assert history.undo(None) == 1
    assert cache == {"notes": 2}


def test_lost_final_probe_preserves_the_original_edit_error(history, ring):
    failure = errors.fl_api_error("write_notes", "edit failed")
    with pytest.raises(errors.ToolError) as caught, history.record("write_notes"):
        ring.call = unavailable
        raise failure
    assert caught.value is failure


def test_a_mark_takes_back_everything_after_it(history, ring, cache):
    write(history, ring, cache)
    mark = history.mark()
    write(history, ring, cache)
    write(history, ring, cache)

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


def set_value(history, ring, key, value, action="set_tempo"):
    with history.record(action):
        history.take_back("set", [key, ring.values.get(key)])
        ring.command("set", [key, value])


def test_undo_after_a_value_write_puts_the_old_value_back(history, ring):
    ring.values["level"] = 0.8
    set_value(history, ring, "level", 0.2, "set_channel_levels")

    assert history.undo(None) == 1
    assert ring.values["level"] == 0.8
    assert history.position() == 0


def test_a_draft_over_a_note_write_and_a_tempo_change_restores_both(history, ring, cache):
    ring.values["tempo"] = 120
    mark = history.mark()
    write(history, ring, cache)
    set_value(history, ring, "tempo", 90)

    assert history.undo(mark) == 2
    assert ring.values["tempo"] == 120
    assert cache == {"notes": 0}
    assert history.position() == mark


def test_inverses_run_back_to_front_among_the_undo_steps(history, ring, cache):
    ring.values["tempo"] = 120
    set_value(history, ring, "tempo", 100)
    write(history, ring, cache)
    set_value(history, ring, "tempo", 90)
    seen = []
    command = ring.command
    ring.command = lambda op, args=None: (seen.append((op, args)), command(op, args))[1]

    history.undo(0)

    undo = ("general.undoUp", None)
    assert seen == [("set", ["tempo", 100]), undo, undo, undo, ("set", ["tempo", 120]), undo, undo]
    assert ring.values["tempo"] == 120


def test_an_earlier_note_write_is_still_undone_after_a_value_undo(history, ring, cache):
    write(history, ring, cache)
    set_value(history, ring, "level", 0.2, "set_channel_levels")

    assert history.undo(None) == 1
    assert history.undo(None) == 1
    assert cache == {"notes": 0}
    assert history.position() == 0


def test_an_inverse_write_never_pushes_the_calls_it_undoes_out_of_the_ring(history, ring, cache):
    start = history.mark()
    write(history, ring, cache, steps=40)
    set_value(history, ring, "level", 1, "set_channel_levels")  # 40 + 2 x 1 steps
    set_value(history, ring, "level", 2, "set_channel_levels")
    write(history, ring, cache, steps=30)
    for _ in range(20):
        set_value(history, ring, "level", 3, "set_channel_levels")  # weight 2 each: the first calls leave the ledger

    with pytest.raises(errors.ToolError, match="not one"):
        history.undo(start)
    assert history.undo(None) == 1


@pytest.mark.parametrize("action", ["add_channel", "place"])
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


@pytest.mark.parametrize("movement", [0, 2])
def test_unexpected_undo_landing_stops_at_the_first_batch(history, ring, cache, movement):
    write(history, ring, cache)
    write(history, ring, cache)
    sent = []

    def changed(op):
        sent.append(op)
        ring.last += movement  # stalled, or a simultaneous manual Undo

    ring.command = changed
    with pytest.raises(errors.ToolError):
        history.undo(None)
    assert sent == ["general.undoUp"]
    assert cache["notes"] == 2
    with pytest.raises(errors.ToolError, match="nothing"):
        history.undo(None)


def test_extra_step_before_undo_cannot_expand_the_recorded_range(history, ring, cache):
    write(history, ring, cache)
    probe = ring.call

    def moved(op):
        current = probe(op)
        if ring.pos == 1:
            ring.step()
        return current

    ring.call = moved
    with pytest.raises(errors.ToolError):
        history.undo(None)
    assert ring.last == 0


def test_lost_inverse_reply_cannot_repeat_the_command(history, ring):
    set_value(history, ring, "tempo", 90)
    sent = []

    def lost(op, args):
        sent.append((op, args))
        raise errors.control_plane_unavailable(op, 1)

    ring.command = lost
    with pytest.raises(errors.ToolError):
        history.undo(None)
    with pytest.raises(errors.ToolError, match="nothing"):
        history.undo(None)
    assert len(sent) == 1
