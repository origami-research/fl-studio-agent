"""Bars are FL's to count: the project's time signature and the ruler's markers."""

from __future__ import annotations

import pytest
from session_fakes import HELLO, FakeControl, bars, make_session

from fl_mcp import errors
from fl_mcp.session import controls


def session(tmp_path, ruler):
    control = FakeControl(hello=HELLO)
    control.handlers.update({"general.getRecPPQ": lambda args: 48, **ruler})
    return make_session(control=control)[0]


def marked(args):
    """4/4 with a 3/4 marker at tick 768 (bar 5), as FL 2026's ruler shows it."""
    tick = args[1]
    bar, within, size = (tick // 192 + 1, tick % 192, 192) if tick < 768 else (
        (tick - 768) // 144 + 5, (tick - 768) % 144, 144)
    return f"{bar}:{within // 12 + 1:02}:{within % 12:02}"


@pytest.mark.parametrize(("per_bar", "start"), [(4, 32.0), (3, 24.0), (3.5, 28.0)])
def test_a_bar_is_as_long_as_the_songs_signature_says(tmp_path, per_bar, start):
    fl = session(tmp_path, bars(48, per_bar))
    assert controls.pattern_bar_beats(fl) == per_bar
    assert controls.bar_start(fl, 9) == start
    assert controls.bar_start(fl, 9, controls.FL_LOOP_MODE_PATTERN) == start
    assert controls.bar_count(fl, start) == 8 and controls.bar_count(fl, start + 0.25) == 9


def test_a_signature_marker_moves_the_songs_bars_but_not_a_patterns(tmp_path):
    fl = session(tmp_path, {"general.getRecPPB": lambda args: 192, "arrangement.currentTimeHint": marked})
    assert controls.bar_start(fl, 5) == 16.0
    assert controls.bar_start(fl, 9) == 28.0  # four 4/4 bars, then four of 3/4
    assert controls.bar_start(fl, 9, controls.FL_LOOP_MODE_PATTERN) == 32.0
    assert controls.bar_count(fl, 28.0) == 8


@pytest.mark.parametrize("ruler", [
    {"general.getRecPPB": lambda args: 0, "arrangement.currentTimeHint": marked},
    {"general.getRecPPB": lambda args: 192, "arrangement.currentTimeHint": lambda args: ""},
    {"general.getRecPPB": lambda args: 192, "arrangement.currentTimeHint": lambda args: "1:01:00"},
    {"general.getRecPPB": lambda args: 192, "arrangement.currentTimeHint": lambda args: "2:02:00"},
])
def test_a_bar_fl_cannot_answer_for_is_refused(tmp_path, ruler):
    with pytest.raises(errors.ToolError, match=r"getRecPPB|currentTimeHint"):
        controls.bar_start(session(tmp_path, ruler), 2)


def test_a_missing_bar_number_does_not_make_a_song_zero_bars_long(tmp_path):
    fl = session(tmp_path, {"arrangement.currentTimeHint": lambda args: "0:00:00"})
    with pytest.raises(errors.ToolError, match="currentTimeHint"):
        controls.bar_count(fl, 4)
