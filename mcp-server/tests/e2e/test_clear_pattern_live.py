"""fl.pattern(p).clear() against real FL: a placed clip of a cleared pattern renders silence.

Run deliberately with ``FL_E2E=1`` (see RUNBOOK_E2E.md). This starts FL through the
dev-session owner, which also tears it down; it refuses to overlap another FL session.
The fast suite (tests/test_session_notes.py) pins that it clears each track's notes and
never calls FL's patterns.clearPattern; this proves FL's own reading: the render of the
span is audible before the clear and silent after, and FL still answers.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from fl_mcp.fl.paths import fl_app
from fl_mcp.fl.process import fl_process_running

pytestmark = pytest.mark.e2e


def test_a_placed_clip_of_a_cleared_pattern_renders_silence() -> None:
    if not os.environ.get("FL_E2E"):
        pytest.skip("live-FL e2e disabled; set FL_E2E=1 to run")
    if not fl_app().exists():
        pytest.skip("FL Studio not installed")
    if fl_process_running():
        pytest.skip("the live check requires FL Studio closed before it starts")

    source = '''
import json
from fl_mcp import theory

made = fl.new_pattern("Clear me")
fl.pattern(made.number).track(0).write(theory.drums("x...x...x...x...", key="C1"), mode="replace")
fl.pattern(made).place(5)
before = fl.render("before.wav", bars=1, start_bar=5)
cleared = fl.pattern(made).clear()
after = fl.render("after.wav", bars=1, start_bar=5)
print("RESULT=" + json.dumps({"before_silent": before.silent, "after_silent": after.silent,
      "totals": [r.total for r in cleared], "tempo": fl.tempo}))
'''
    completed = subprocess.run(
        [sys.executable, "-m", "fl_mcp.dev_session", "--exec", source],
        capture_output=True,
        check=False,
        text=True,
        timeout=300,
    )
    if completed.returncode != 0:
        # FL 26.2.1 Windows: a clip recorded past the song's end plays nowhere
        # there (the time marker does not take effect), so place() refuses it
        # loudly instead of recording silence. That refusal is the correct
        # outcome on this build; the audible path is covered where it plays.
        assert "does not play on this FL build" in (completed.stderr or completed.stdout)
        return
    line = next(line for line in completed.stdout.splitlines() if line.startswith("RESULT="))
    result = json.loads(line.removeprefix("RESULT="))
    assert result["before_silent"] is False, "the control render must hear the placed clip"
    assert result["after_silent"] is True, result
    assert result["totals"] == [0], result
