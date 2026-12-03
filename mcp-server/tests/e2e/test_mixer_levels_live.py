"""fl.mixer[mixer_track].set_levels() against real FL: the fader and pan a render hears.

Run deliberately with ``FL_E2E=1`` (see RUNBOOK_E2E.md). This starts FL through the
dev-session owner, which also tears it down; it refuses to overlap another FL session.
The fast suite (tests/test_session_routing_presets.py) pins the readback and refusals
against a fake FL; this proves FL's own reading: lowering the kick's mixer track makes
its render quieter, hard left and hard right move it as mirror images, and fl.mixer
reports the levels. The pan moves it only slightly: the engine's template has Maximus and
Fruity PanOMatic on the master ahead of the capture, which keep a kick near mono (live on
FL 2026, 2026-12-03: L/R 0.201/0.206 at -1, 0.206/0.201 at +1, 0.279 each centred).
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


def test_a_mixer_tracks_fader_and_pan_change_what_its_render_hears() -> None:
    if not os.environ.get("FL_E2E"):
        pytest.skip("live-FL e2e disabled; set FL_E2E=1 to run")
    if not fl_app().exists():
        pytest.skip("FL Studio not installed")
    if fl_process_running():
        pytest.skip("the live check requires FL Studio closed before it starts")

    source = '''
import json
import numpy as np
from fl_mcp import theory

kick = fl.channels[0]
assert kick.mixer_track is not None, "FL reported no mixer track for the kick"
fl.pattern().track(kick.index).write(theory.drums("x...x...x...x...", key="C1"), mode="replace")

def rms(name):
    audio, _ = fl.read_wav(fl.render(name, bars=1, solo=[kick.index]))
    return [float(np.sqrt(np.mean(audio[:, side] ** 2))) for side in (0, 1)]

unity = fl.mixer[kick.mixer_track].set_levels(volume=0.8, pan=0.0)
before = rms("unity.wav")
moved = fl.mixer[kick.mixer_track].set_levels(volume=0.4, pan=-1.0)
after = rms("moved.wav")
fl.mixer[kick.mixer_track].set_levels(pan=1.0)
mirrored = rms("mirrored.wav")
fl.mixer[kick.mixer_track].set_levels(pan=-1.0)
shown = next(t for t in fl.mixer if t.index == kick.mixer_track)
print("RESULT=" + json.dumps({
    "unity": unity.model_dump(), "moved": moved.model_dump(),
    "before": before, "after": after, "mirrored": mirrored, "shown": [shown.volume, shown.pan],
}))
'''
    completed = subprocess.run(
        [sys.executable, "-m", "fl_mcp.dev_session", "--exec", source],
        capture_output=True,
        check=False,
        text=True,
        timeout=300,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    line = next(line for line in completed.stdout.splitlines() if line.startswith("RESULT="))
    result = json.loads(line.removeprefix("RESULT="))
    assert result["moved"]["volume"] == pytest.approx(0.4, abs=0.01), result
    assert result["moved"]["pan"] == pytest.approx(-1.0, abs=0.01), result
    assert result["shown"] == pytest.approx([0.4, -1.0], abs=0.01), result
    (left_before, right_before), (left_after, right_after) = result["before"], result["after"]
    assert left_before > 0 and right_before > 0, "the unity render must hear the kick"
    assert left_after + right_after < (left_before + right_before) / 2, "a lower fader must render quieter"
    left_mirrored, right_mirrored = result["mirrored"]
    assert left_after != pytest.approx(right_after, rel=0.005), "a hard pan must move the render"
    assert (left_after, right_after) == pytest.approx((right_mirrored, left_mirrored), rel=0.005), result
