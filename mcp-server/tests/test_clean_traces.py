"""Clean traces: what a model sees while it writes and reads on a trial FL.

Live runs bdea5e90 and b5343990 (2026-10-18, FL Trial 26.1.6, session mode)
lost 5-8 of ~25 steps doubting the engine. Every write came back
``unconfirmed_write=True`` (a trial cannot save, so the save-and-reparse
readback never ran), reads came from the stale project file (tempo 130, no
notes after set_tempo(100) and 16 kick notes), and results spoke of bridges,
backends and receipts. The models slept, re-read, called fl.save() and
fl_doctor, and read docstrings.

This replays those sequences through the shipped path - the real FLSession,
note lanes, store, MCP tools and a real kernel process - with only FL itself
faked (its controller answers and the Bridge's acknowledgements), and holds
the line: a write is definitive, an immediate read returns it, the scene shows
the live tempo, and no model-facing payload names the engine's internals. The
second half scans every model-facing string the engine can produce.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import re
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.types import CallToolResult
from pydantic import BaseModel
from session_fakes import (
    FIVE_CHANNEL_PROJECT,
    HELLO,
    FakeControl,
    FakeSpool,
    bars,
    bridge_ticks,
    live_untargeted_bridge,
    make_session,
)

from fl_mcp import actions, schemas, sdk, server
from fl_mcp.contract import FLLicense, build_contract
from fl_mcp.kernel.host import KernelHost
from fl_mcp.kernel.launch import PosixLauncher, Workspace
from fl_mcp.schemas import Note, SpoolResponse, Target
from fl_mcp.store import Store

pytestmark = pytest.mark.usefixtures("known_install")

# The engine's internals, as the models in those runs quoted them back.
INTERNAL_WORDS = re.compile(
    r"bridge|\blanes?\b|backend|spool|receipt|unconfirmed|provenance|shadow|project[ _-]?file|\.flp\b|fl_doctor",
    re.IGNORECASE,
)
TEMPLATE_CHANNELS = ["808 Kick", "808 Clap", "808 HiHat", "808 Snare", "FLEX Bass"]
ACK = {
    "ping": SpoolResponse(id=0, ok=True, op="ping"),
    "add_notes": SpoolResponse(id=0, ok=True, op="add_notes", notes_written=999),  # an echo, never trusted
    "load_in_channel": SpoolResponse(id=0, ok=True, op="load_in_channel"),
}


def trial_fl() -> FakeControl:
    """FL's controller as a trial box answers it: live tempo, channel selection,
    and meters where the kick's mixer track sounds."""
    state = {"tempo": 130_000, "selected": 0, "pattern": 1}

    snapshot = lambda args: {  # noqa: E731 - one expression, read in place
        "tempo": state["tempo"],
        "ppq": 96,
        "playing": False,
        "current_pattern": state["pattern"],
        "mixer": [
            {"idx": i, "name": name, "vol": 0.8, "pan": 0.0, "muted": False, "solo": False}
            for i, name in enumerate(["Master", *TEMPLATE_CHANNELS])
        ],
        "channels": [
            {"idx": i, "name": name, "vol": 0.78, "pan": 0.0, "muted": False, "target_mixer_track": i + 1}
            for i, name in enumerate(TEMPLATE_CHANNELS)
        ],
    }
    return FakeControl(
        hello=HELLO,
        handlers={
            "mixer.setCurrentTempo": lambda args: state.update(tempo=round(args[0] * 1000)),
            "mixer.getCurrentTempo": lambda args: state["tempo"],
            "general.getRecPPQ": lambda args: 96,
            **bars(96),
            "channels.getChannelName": lambda args: TEMPLATE_CHANNELS[args[0]],
            "channels.selectedChannel": lambda args: state["selected"],
            "channels.selectOneChannel": lambda args: state.update(selected=args[0]),
            "state.snapshot": snapshot,
            "transport.getLoopMode": lambda args: 0,
            "patterns.getPatternLength": lambda args: 64,
            # fl.scene reads the patterns and the mixer as fl.patterns and fl.mixer do.
            "patterns.patternCount": lambda args: 1,
            "patterns.patternMax": lambda args: 999,
            "patterns.jumpToPattern": lambda args: state.update(pattern=args[0]),
            "patterns.patternNumber": lambda args: state["pattern"],
            "patterns.isPatternDefault": lambda args: args[0] != 1,
            "patterns.getPatternName": lambda args: f"Pattern {args[0]}",
            "state.mixer": lambda args: [
                {"idx": i, "name": name, "vol": 0.8, "pan": 0.0, "muted": False, "solo": False,
                 "effects": [], "sends": [[0, 0.8]] if i else []}
                for i, name in enumerate(["Master", *TEMPLATE_CHANNELS])
            ],
            "transport.stop": lambda args: None,
            "ctl.record": lambda args: state.update(meters=args[0]["meters"], first=args[0]["start"]) or {"job": 1},
            "ctl.job": lambda args: {
                "id": 1, "phase": "done", "first": state["first"],
                "peaks": [[t, 0.5 if t in (0, 1) else 0.0] for t in state["meters"]],
            },
        },
    )


class TrialClock:
    """Time that moves only when the engine waits, so a check plays instantly."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A trial session in session mode on a fresh template, with a live Bridge."""
    # The fake Bridge cannot refresh its heartbeat while the real kernel boots.
    stamp = live_untargeted_bridge(monkeypatch, tmp_path)
    project = tmp_path / "FLMCP Agent.flp"
    shutil.copyfile(FIVE_CHANNEL_PROJECT, project)
    clock = TrialClock()
    control = trial_fl()

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        bridge_ticks(lambda: stamp)

    session, _ = make_session(
        clock=lambda: stamp,
        monotonic=clock,
        sleep=sleep,
        control=control,
        transport=FakeSpool(responses=dict(ACK)),
        store=Store("trial", root=tmp_path / "store"),
        project=project,
        session_spool_root=tmp_path,
        fl_license=FLLicense.TRIAL,
    )
    kernel = KernelHost(session, Workspace.create(tmp_path / "kernel"), PosixLauncher(), os.environ)
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            params=None, session=SimpleNamespace(client_params=None),
            lifespan_context={"fl": sdk.connect(session), "session": session, "kernel": kernel}
        )
    )
    yield SimpleNamespace(ctx=ctx, control=control, payloads=[])
    kernel.close()


def call(box: Any, tool: Any, **args: Any) -> Any:
    """Call an MCP tool as the model does and keep the payload it would see.

    Every action it reports must speak plainly and stay under the runaway cap."""
    result = tool(ctx=box.ctx, **args)
    text = result.content[0].text if isinstance(result, CallToolResult) else result.model_dump_json()
    box.payloads.append(text)
    for sentence in getattr(result, "actions", []):
        assert len(sentence) <= actions.MAX_CHARS and not INTERNAL_WORDS.search(sentence), sentence
    return result


def run(box: Any, code: str) -> Any:
    result = call(box, server.run, code=code)
    assert result.outcome == "ok", result.traceback
    return result


def test_write_then_read_on_a_trial_fl_is_definitive_and_plain(box):
    # Run bdea5e90 steps 0-3: look, set the tempo, write the kick.
    run(box, "print(fl.scene())")
    run(box, "print(fl.channels)")
    wrote = run(
        box,
        'print(fl.set_tempo(100.0))\n'
        'kick = theory.drums("x...x...x...x..." * 4)\n'
        'print(fl.pattern().track("808 Kick").write(kick, mode="replace"))',
    )
    # Definitive: what was written, where, and the total - nothing to doubt.
    assert wrote.stdout == "100.0\nwrote=16 track='808 Kick' pattern=1 mode='replace' total=16\n"
    assert wrote.actions == ["Set tempo to 100 BPM", "Replaced the notes on 808 Kick (16 notes)"]

    # Step 4 ("That status is still unconfirmed"): an immediate read returns it.
    assert run(box, 'print(len(fl.pattern().track("808 Kick").notes())); print(fl.tempo)').stdout == "16\n100.0\n"
    # Step 6 read the track's notes: the scene's notes are the same read.
    assert run(box, 'print(len(fl.scene("notes", channel=0, pattern=1).notes))').stdout == "16\n"

    # Run b5343990 step 5 ("The scene seems stale, showing tempo 130 but no notes").
    scene = run(box, 's = fl.scene()\nprint(s.tempo, {c["name"]: c["notes"] for c in s.channels})')
    assert scene.actions == [], "a read did nothing in FL"
    tempo, counts = scene.stdout.split(" ", 1)
    assert tempo == "100.0"
    assert "'808 Kick': 16" in counts
    assert "'FLEX Bass': 0" in counts, "an empty channel reads as empty, not missing"

    # Run b5343990 step 9: a one-note test write, read straight back.
    bass = run(box, 'b = fl.pattern().track("FLEX Bass")\nprint(b.write([Note(key="A2", start=0, length=1)], mode="replace"))\nb.notes()')
    assert bass.stdout == "wrote=1 track='FLEX Bass' pattern=1 mode='replace' total=1\n"
    assert bass.result == repr([Note(key=45, start=0, length=1)])
    merged = run(box, 'fl.pattern().track("FLEX Bass").write([Note(key="E3", start=1, length=1)])')
    assert merged.result == "WriteResult(wrote=1, track='FLEX Bass', pattern=1, mode='merge', total=2)"
    detail = run(box, 'print([n.midi for n in fl.scene("notes", channel=4).notes])')
    assert detail.stdout == "[45, 52]\n"

    # Run bdea5e90 step 9: fl.save() on a trial says plainly that nothing is lost.
    saved = call(box, server.run, code="fl.save()")
    assert saved.outcome == "error" and saved.actions == [], "a refused save is an error, not an action"
    assert "This FL Studio is a trial, which cannot save" in saved.traceback
    assert saved.traceback.startswith('Traceback (most recent call last):\n  File "<fl>", line 1')
    assert "kernel" not in saved.traceback and "sdk.py" not in saved.traceback, "engine frames are hidden"

    # A bad argument reads like Python: the model's line, then the reason - no engine frames or chains.
    bad = call(box, server.run, code="fl.pattern().track(1.5)")
    assert bad.traceback.count("File ") == 1 and "ValidationError" not in bad.traceback.split("\n")[0]
    assert "During handling" not in bad.traceback and "direct cause" not in bad.traceback

    assert "ctl.save" not in [op for op, _ in box.control.calls], "a trial FL is never asked to save"
    for payload in box.payloads:
        assert not INTERNAL_WORDS.search(payload), payload


def test_trial_rejects_a_stale_roll_and_can_reselect_it_in_the_next_cell(box, monkeypatch):
    run(box, 'kick = fl.pattern().track("808 Kick")')
    monkeypatch.setattr(__name__ + ".TEMPLATE_CHANNELS", ["New kick", *TEMPLATE_CHANNELS[1:]])
    refused = call(box, server.run, code="kick.write([Note(36, 0, 1)])")
    assert refused.outcome == "error" and not refused.actions
    assert "New kick" in refused.traceback and "fl.channels" in refused.traceback
    sent = box.ctx.request_context.lifespan_context["session"].transport.sent
    assert not any(op == "add_notes" for op, _ in sent)
    fixed = run(box, 'fl.pattern().track("New kick").write([Note(36, 0, 1)])')
    assert len(fixed.actions) == 1 and "New kick" in fixed.actions[0]
    assert [op for op, _ in sent].count("add_notes") == 1
    assert not any(op == "ctl.save" for op, _ in box.control.calls)


def test_meters_prove_what_sounds_in_plain_words(box):
    """The cheap proof a model was missing: write, then read the meters, instead of a full render."""
    run(box, 'fl.pattern().track("808 Kick").write(theory.drums("x...x...x...x..."), mode="replace")')
    checked = run(
        box,
        "m = fl.meters()\nk, b = (next(c for c in m.channels if c.name == n) for n in ('808 Kick', 'FLEX Bass'))\n"
        "print(k.sounded, k.peak_dbfs, b.reason)\nprint(m.summary)",
    )
    first, summary = checked.stdout.splitlines()
    assert first == "True -6.0 it has no notes in bars 1-2"
    assert summary.startswith("1 of 5 channels sounded in bars 1-2; the master peaked at -6 dBFS.")
    assert checked.actions == ["Checked bars 1-2: 1 of 5 tracks sound, master -6.0 dBFS"]
    assert box.control.calls[-1] == ("ctl.job", []), "the controller stopped FL before it answered"
    for payload in box.payloads:
        assert not INTERNAL_WORDS.search(payload), payload


def test_a_refused_write_is_a_plain_error_and_reads_stay_true(box):
    """A refusal raises (never a maybe), and the track still reads what FL has."""
    box.ctx.request_context.lifespan_context["session"].transport.responses["add_notes"] = SpoolResponse(
        id=0, ok=False, op="add_notes", err="protocol mismatch: command is v2, bridge is v3"
    )
    refused = call(box, server.run, code='fl.pattern().track("808 Kick").write([Note(key=36, start=0, length=1)])')
    assert refused.outcome == "error" and refused.actions == []
    assert "No notes were written to pattern 1, channel 0. FL Studio refused it." in refused.traceback
    assert run(box, 'print(fl.scene("notes", channel=0).notes)').stdout == "[]\n"
    for payload in box.payloads:
        assert not INTERNAL_WORDS.search(payload), payload


# -- every model-facing string -------------------------------------------------


def test_tool_descriptions_and_schemas_speak_plainly():
    contract = build_contract()
    for tool in contract["tools"]:
        text = tool["description"] + json.dumps(tool["inputSchema"]) + json.dumps(tool["outputSchema"])
        assert not INTERNAL_WORDS.search(text), (tool["name"], INTERNAL_WORDS.search(text))


def _sdk_docs() -> list[tuple[str, str]]:
    """Every docstring help() shows a model for the SDK and what it returns."""
    docs: list[tuple[str, str]] = []
    for cls in (sdk.FL, sdk.Track, sdk.Sample, sdk.Arrangement):
        docs.append((cls.__name__, cls.__doc__ or ""))
        for name, member in vars(cls).items():
            if not name.startswith("_"):
                docs.append((f"{cls.__name__}.{name}", inspect.getdoc(member) or ""))
    returned = [Note, Target, sdk.SamplePreview, sdk.SampleBank, sdk.SoundEffect, schemas.WriteResult, schemas.Channel, schemas.ChannelLevels, schemas.CheckResult,
                schemas.ChannelCheck, schemas.AudioReport, schemas.AudioComparison, sdk.ReferenceMatch, sdk.DuckPreview,
                schemas.PluginParam, schemas.AutomationPoint,
                schemas.ChannelRoute, schemas.MixerSend, schemas.ChannelPreset, schemas.Sound,
                schemas.ChannelSound, schemas.MixerEffect, schemas.PatternInfo, schemas.PlacedClip,
                schemas.AutomationTake, schemas.PlaylistClip, sdk.Section]
    for model in returned:
        docs.append((model.__name__, model.__dict__.get("__doc__") or ""))
        docs.extend((f"{model.__name__}.{field}", field) for field in model.model_fields)
    return docs


def test_sdk_docstrings_and_returned_types_speak_plainly():
    for where, text in _sdk_docs():
        assert not INTERNAL_WORDS.search(where + " " + text), where


def test_returned_models_carry_no_internal_fields():
    for model in (schemas.WriteResult, schemas.AutomationTake):
        assert issubclass(model, BaseModel)
        assert not INTERNAL_WORDS.search(" ".join(model.model_fields)), model


_ERROR_TYPES = {
    "ToolError",
    "WriteRejected",
    "NotePlaneUnavailable",
    "ConcurrentWrite",
    "ToolErrorResult",
    "WireError",
}


def _error_strings() -> list[tuple[str, str]]:
    """Every string literal inside a construction of a model-facing error, engine-wide."""
    found: list[tuple[str, str]] = []
    for path in sorted((Path(sdk.__file__).parent).rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            is_error_super = name == "__init__" and isinstance(func, ast.Attribute) and isinstance(func.value, ast.Call)
            if name in _ERROR_TYPES or is_error_super:
                found.extend(
                    (f"{path.name}:{const.lineno}", const.value)
                    for const in ast.walk(node)
                    if isinstance(const, ast.Constant) and isinstance(const.value, str)
                )
    return found


def test_every_action_sentence_speaks_plainly():
    """Action rows are model- and user-facing text too: scan every literal they are built from."""
    tree = ast.parse(Path(actions.__file__).read_text(encoding="utf-8"))
    sentences = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert any(text.startswith("Replaced the notes on ") for text in sentences), "the scan must see the sentences"
    assert [text for text in sentences if INTERNAL_WORDS.search(text)] == []


def test_every_error_message_and_fix_speaks_plainly():
    strings = _error_strings()
    assert len(strings) > 50, "the scan must actually see the engine's errors"
    offenders = [(where, text) for where, text in strings if INTERNAL_WORDS.search(text)]
    assert offenders == []
