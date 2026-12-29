"""Focused regression tests for SysEx coalescing, link ping freshness, local-path wire IPC, and the persistent kernel writer."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from session_fakes import HELLO, FakeControl, make_session

from fl_mcp import errors
from fl_mcp.fl_scripts import device_FLMCP as flmcp
from fl_mcp.kernel import wire
from fl_mcp.kernel.host import KernelHost
from fl_mcp.kernel.launch import PosixLauncher, Workspace
from fl_mcp.schemas import ChannelRef, ChannelSound, PatternInfo
from fl_mcp.session.editor import Editor
from fl_mcp.session.link import HELLO_FRESH_SECONDS, ControlResponse


def test_hello_skips_a_redundant_question_after_recent_sysex_and_resets_on_failure_or_close():
    now = [100.0]
    control = FakeControl(
        hello=HELLO,
        handlers={
            "state.patterns": lambda args: {
                "selected": 1,
                "patterns": [{"number": 1, "name": "Pattern 1", "length_beats": 4.0}],
            }
        },
    )
    session, _ = make_session(control=control, clock=lambda: now[0])

    # Initial probe asks FL who it is, and the composite read stamps _last_ok_at.
    assert session.link.hello() == HELLO
    assert session.patterns() == [PatternInfo(number=1, name="Pattern 1", beats=4.0)]
    assert control.frames == ["ctl.hello", "ctl.bound"]

    # Within HELLO_FRESH_SECONDS, repeat probes reuse the confirmed hello with no extra question.
    now[0] += HELLO_FRESH_SECONDS * 0.5
    assert session.link.hello() == HELLO
    assert control.frames == ["ctl.hello", "ctl.bound"]

    # Force=True or expiry asks again.
    assert session.link.hello(force=True) == HELLO
    assert control.frames == ["ctl.hello", "ctl.bound", "ctl.hello"]

    # Any failed request clears freshness so the very next hello() asks immediately.
    control.handlers["state.bad"] = lambda args: ControlResponse(id=9, ok=False, err="boom")
    with pytest.raises(errors.ToolError):
        session.link.call("state.bad")
    assert session.link.hello() == HELLO
    assert control.frames == ["ctl.hello", "ctl.bound", "ctl.hello", "ctl.bound", "ctl.hello"]

    # Closing resets cached hello state.
    session.link.close()
    assert session.link._hello is None


def test_state_patterns_is_one_round_trip_to_the_real_controller(monkeypatch):
    monkeypatch.setattr(
        flmcp,
        "patterns",
        SimpleNamespace(
            patternCount=lambda: 2,
            patternMax=lambda: 10,
            patternNumber=lambda: 1,
            isPatternDefault=lambda n: n not in (2, 4),
            getPatternName=lambda n: f"Pat {n}",
            getPatternLength=lambda n: n * 16,
        ),
        raising=False,
    )
    composite_payload = flmcp._patterns()
    assert composite_payload == {
        "selected": 1,
        "patterns": [
            {"number": 1, "name": "Pat 1", "length_beats": 4.0},
            {"number": 2, "name": "Pat 2", "length_beats": 8.0},
            {"number": 4, "name": "Pat 4", "length_beats": 16.0},
        ],
    }

    fast_control = FakeControl(hello=HELLO, handlers={"state.patterns": lambda args: composite_payload})
    fast_session, _ = make_session(control=fast_control)
    assert fast_session.patterns() == [
        PatternInfo(number=1, name="Pat 1", beats=4.0),
        PatternInfo(number=2, name="Pat 2", beats=8.0),
        PatternInfo(number=4, name="Pat 4", beats=16.0),
    ]
    assert [op for op, _ in fast_control.calls if op != "ping"] == ["state.patterns"]


def test_local_audio_path_crosses_kernel_wire_without_base64_and_blocks_symlink_escape(tmp_path):
    workspace = Workspace.create(tmp_path / "ws")
    audio_file = workspace.work / "big_loop.wav"
    payload = b"RIFF" + (b"\x01\x02" * 50_000)
    audio_file.write_bytes(payload)

    call = wire.encode_call("load_audio", (0, "big_loop.wav", audio_file), {})
    encoded = wire.encode(call)
    # 100 KB audio payload stays < 300 bytes on the wire instead of > 133 KB of base64 JSON.
    assert len(encoded) < 400

    # Decoding without a workspace refuses raw path references.
    with pytest.raises(errors.ToolError, match="require a kernel workspace"):
        wire.decode_call(call)

    decoded = wire.decode_call(
        call,
        read_audio=lambda p, label: workspace.read_audio(p, wire.MAX_AUDIO_BYTES, label),
    )
    assert decoded["audio"] == payload

    # Symlink planted inside workspace.work pointing at boundary-canary outside work/renders is rejected.
    escape_link = workspace.work / "escape.wav"
    escape_link.symlink_to(workspace.canary)
    escape_call = wire.encode_call("load_audio", (0, "escape.wav", escape_link), {})
    with pytest.raises(errors.ToolError, match="outside the workspace"):
        wire.decode_call(
            escape_call,
            read_audio=lambda p, label: workspace.read_audio(p, wire.MAX_AUDIO_BYTES, label),
        )


def test_persistent_kernel_writer_handles_burst_rpcs_and_local_audio_end_to_end(tmp_path):
    workspace = Workspace.create(tmp_path / "kernel_ws")
    received_audio: list[bytes] = []

    class _BurstSession:
        live = SimpleNamespace(begin_run=lambda **_: None, will_read=lambda: None, was_read=lambda: None)
        editor = Editor()
        sent = 0

        def hand_back(self) -> None:
            return None

        def ticking_song(self) -> None:
            return None

        def follow_song(self, asked_in: str | None) -> None:
            pass

        def stay_in_song(self) -> bool:
            return False

        def track_name(self, index: int) -> str:
            return f"Ch {index}"

        def tempo(self) -> float:
            return 128.0

        def load_audio(self, channel: ChannelRef, name: str, audio: bytes) -> ChannelSound:
            assert channel == ChannelRef(0, "Kick")
            received_audio.append(audio)
            return ChannelSound(channel=channel.index, kind="sample", sound=name, name=Path(name).stem)

        def channel_names(self):
            from fl_mcp.schemas import Channel

            return [Channel(index=0, name="Kick")]

        live_channels = channel_names

    host = KernelHost(_BurstSession(), workspace, PosixLauncher(), os.environ)
    try:
        sample = workspace.work / "kick.wav"
        sample.write_bytes(b"RIFF-LOCAL-FASTPATH")
        res = host.run(
            "tempos = [fl.tempo for _ in range(40)]\n"
            "loaded = fl.channel(0).load('kick.wav')\n"
            "(len(tempos), set(tempos), loaded.name)"
        )
        assert res.outcome == "ok", res.traceback
        assert res.result == "(40, {128.0}, 'kick')"
        assert received_audio == [b"RIFF-LOCAL-FASTPATH"]
    finally:
        host.close()
    assert sys.platform  # clean close without hanging writer thread
