"""Live controls: tempo, channel levels, transport, plugin params.

One backend per call, readback results, and the unsafe-at-current-time
refusal is retryable - never a fallthrough (addenda A6/A11).
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

import flpkit
import pytest
from session_fakes import (
    HELLO,
    NOW,
    RENDER_SPAN,
    FakeControl,
    FakeSpool,
    arrangement,
    live_untargeted_bridge,
    make_session,
    rewrites,
    snapshot_answer,
)

from fl_mcp import errors, sdk
from fl_mcp.kernel import wire
from fl_mcp.kernel.host import KernelHost
from fl_mcp.kernel.launch import PosixLauncher, Workspace
from fl_mcp.schemas import ControlResponse, MixerEffect, PluginParamModel, PluginParamSpec, RenderReceipt
from fl_mcp.session import WriteRejected, controls
from fl_mcp.session import facade as facade_mod

pytestmark = pytest.mark.usefixtures("known_install")


UNSAFE = ControlResponse(id=1, ok=False, err="Operation unsafe at current time (mid-cycle)")


# --- set_tempo ---------------------------------------------------------------


def test_set_tempo_live_returns_the_readback_not_the_request():
    control = FakeControl(
        hello=HELLO,
        handlers={
            "mixer.setCurrentTempo": lambda args: True,
            "mixer.getCurrentTempo": lambda args: 128500,  # BPM x 1000, clamped by FL
        },
    )
    session, _ = make_session(control=control)

    assert session.set_tempo(130.0) == 128.5
    assert ("mixer.setCurrentTempo", [130.0, 1]) in control.calls


def test_render_wav_refuses_when_the_live_bridge_is_unavailable(monkeypatch, tmp_path, caplog):
    live_untargeted_bridge(monkeypatch, tmp_path)
    control = FakeControl(hello=HELLO, handlers=arrangement())
    session, _ = make_session(control=control, clock=lambda: NOW + 3600)  # it has not ticked for an hour

    with caplog.at_level("WARNING"), pytest.raises(errors.ToolError, match="nothing was recorded") as refused:
        session.render_wav(tmp_path / "mix.wav")
    assert refused.value.category == "render_failed"
    assert any("Bridge is not live" in r.message for r in caplog.records)
    # The common cause on a user's machine is FL showing another song (2026-10-26 box run).
    assert "FL Studio is not ready yet" in refused.value.message
    assert "close any window FL Studio is showing" in refused.value.fix


def test_render_waits_for_an_in_flight_write_then_proceeds(monkeypatch, tmp_path):
    """A render serializes behind the write whose saved state it needs."""
    live_untargeted_bridge(monkeypatch, tmp_path)
    session, _ = make_session(control=FakeControl(hello=HELLO), project=tmp_path / "agent.flp")
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    entered_render = threading.Event()
    rendered: list[Path] = []
    render_errors: list[Exception] = []

    def write() -> None:
        with session._write_guard("write_notes"):
            started.set()
            assert release.wait(timeout=1)
        finished.set()

    worker = threading.Thread(target=write)
    worker.start()
    assert started.wait(timeout=1)
    monkeypatch.setattr(
        controls,
        "render_wav",
        lambda _session, output, **options: entered_render.set() or RenderReceipt(path=output, span=RENDER_SPAN),
    )

    def render() -> None:
        try:
            rendered.append(session.render_wav(tmp_path / "mix.wav"))
        except Exception as exc:  # pragma: no cover - failure is asserted below
            render_errors.append(exc)

    renderer = threading.Thread(target=render)
    renderer.start()
    assert not entered_render.wait(timeout=0.05), "render ran before the active write finished"
    release.set()
    # The fake Bridge rewrites its heartbeat on every tick: a busy disk makes that slow.
    worker.join(timeout=30)
    renderer.join(timeout=30)
    assert finished.is_set()
    assert not renderer.is_alive()
    assert render_errors == []
    assert [receipt.path for receipt in rendered] == [tmp_path / "mix.wav"]


def test_render_refusal_after_bounded_wait_names_the_remaining_write(monkeypatch, tmp_path):
    """A stuck write remains retryable without leaving render blocked forever."""
    session, _ = make_session(control=FakeControl(hello=HELLO), project=tmp_path / "agent.flp")
    started = threading.Event()
    release = threading.Event()

    def write() -> None:
        with session._write_guard("write_notes"):
            started.set()
            assert release.wait(timeout=1)

    worker = threading.Thread(target=write)
    worker.start()
    assert started.wait(timeout=1)
    monkeypatch.setattr(facade_mod, "RENDER_IN_FLIGHT_WRITE_WAIT_SECONDS", 0.01)

    with pytest.raises(errors.ConcurrentWrite) as excinfo:
        session.render_wav(tmp_path / "mix.wav")

    release.set()
    worker.join(timeout=1)
    assert excinfo.value.retryable is True
    assert "write_notes" in excinfo.value.message
    assert "Retry in 0.01 seconds" in excinfo.value.fix


def test_live_render_verification_failure_is_a_tool_error_not_a_type_error(monkeypatch, tmp_path):
    """A failed capture must preserve its render_failed category and recovery hint."""
    live_untargeted_bridge(monkeypatch, tmp_path)
    captured = tmp_path / "capture.wav"
    captured.write_bytes(b"RIFF" + b"\0" * 44)
    transport = FakeSpool()
    # FakeSpool needs spool-shaped receipts; isolate the only behavior this
    # test is proving instead of coupling it to transport internals.
    from fl_mcp.schemas import SpoolResponse

    transport.responses = {
        "capture_start": SpoolResponse(
            id=1, ok=True, path=str(captured), frames_requested=100, sample_rate=44100
        ),
        "capture_stop": SpoolResponse(
            id=2,
            ok=True,
            path=str(captured),
            frames_written=100,
            frames_requested=100,
            sample_rate=44100,
            drop_count=1,
        ),
    }
    control = FakeControl(
        hello=HELLO,
        handlers={
            **arrangement(),
            "transport.setSongPos": lambda args: None,
            "transport.start": lambda args: None,
            "transport.stop": lambda args: None,
        },
    )
    session, _ = make_session(control=control, transport=transport)
    monkeypatch.setattr(controls, "heartbeat_live", lambda heartbeat: True)
    monkeypatch.setattr(controls.time, "sleep", lambda seconds: None)

    with pytest.raises(errors.ToolError) as excinfo:
        session.render_wav(tmp_path / "mix.wav")
    assert excinfo.value.category == "render_failed"


def _verified_live_render(monkeypatch, tmp_path, stop):
    """Set up a verified capture so stop acknowledgement is the only variable."""
    from fl_mcp.schemas import SpoolResponse

    captured = tmp_path / "capture.wav"
    captured.write_bytes(b"RIFF" + b"\0" * 45)
    transport = FakeSpool(
        responses={
            "capture_start": SpoolResponse(
                id=1, ok=True, path=str(captured), frames_requested=100, sample_rate=44100
            ),
            "capture_stop": SpoolResponse(
                id=2, ok=True, path=str(captured), frames_written=100, sample_rate=44100
            ),
        }
    )
    control = FakeControl(
        hello=HELLO,
        handlers={
            "transport.setSongPos": lambda args: None,
            "transport.start": lambda args: None,
            # ``stop`` answers the stops after playing; the one before it always lands.
            "transport.stop": lambda args: stop(args) if ("transport.start", []) in control.calls else None,
        },
    )
    session, _ = make_session(control=control, transport=transport, project=tmp_path / "live.flp")
    session.project.write_bytes(b"FLhd")
    monkeypatch.setattr(controls.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(controls.audio, "wav_format", lambda path: (100, 44100))
    monkeypatch.setattr(controls.audio, "integrated_lufs", lambda path: -12.0)
    session.take_control("render_wav")
    return session, control


def test_live_render_resends_an_unacknowledged_stop_once_fl_answers(monkeypatch, tmp_path):
    """Regression: a slow first stop acknowledgement cannot discard a verified WAV; the
    stop is sent again after FL answers a ping (playback.stop)."""
    stops = 0

    def stop(args):
        nonlocal stops
        stops += 1
        if stops == 1:
            raise errors.control_plane_unavailable("transport.stop", 8.0)

    session, control = _verified_live_render(monkeypatch, tmp_path, stop)

    assert controls._live_render(session, tmp_path / "mix.wav", 1.0) == (tmp_path / "mix.wav", False)
    ops = [op for op, _ in control.calls]
    first = ops.index("transport.stop", ops.index("transport.start"))
    assert ops.count("transport.stop") == 3 and "ping" in ops[first:ops.index("transport.stop", first + 1)]
    assert [op for op, _ in session.transport.sent] == ["capture_stop", "capture_start", "capture_stop"]


def test_a_render_whose_stop_fl_never_confirms_says_fl_may_still_be_playing(monkeypatch, tmp_path):
    session, _ = _verified_live_render(
        monkeypatch,
        tmp_path,
        lambda args: (_ for _ in ()).throw(errors.control_plane_unavailable("transport.stop", 8.0)),
    )

    with pytest.raises(errors.ToolError, match="may still be playing"):
        controls._live_render(session, tmp_path / "mix.wav", 1.0)
    assert [op for op, _ in session.transport.sent] == ["capture_stop", "capture_start", "capture_stop"]
    assert not (tmp_path / "mix.wav").exists()


def test_a_render_stops_a_playing_song_before_the_bridge_is_armed(monkeypatch, tmp_path):
    """#486: transport.start pauses a playing song, and the Bridge records from the next start."""
    session, control = _verified_live_render(monkeypatch, tmp_path, lambda args: None)
    armed_after: list[str] = []
    send = session.transport.send

    def noted(cmd, **kwargs):
        if cmd == "capture_start":
            armed_after.extend(op for op, _ in control.calls)
        return send(cmd, **kwargs)

    session.transport.send = noted
    controls._live_render(session, tmp_path / "mix.wav", 1.0)

    assert "transport.stop" in armed_after and "transport.start" not in armed_after


def test_live_render_stops_any_leftover_capture_before_it_starts(monkeypatch, tmp_path):
    """Box take base-phonk-opus (2026-11-02): one render left the Bridge armed, and every later
    render failed "could not start recording" for seven minutes. Every render now stops the
    Bridge's capture first; with nothing armed the Bridge just says so."""
    from fl_mcp.schemas import SpoolResponse

    session, _ = _verified_live_render(monkeypatch, tmp_path, lambda args: None)
    good_stop = session.transport.responses["capture_stop"]
    session.transport.responses["capture_stop"] = [SpoolResponse(id=1, ok=False, err="no active capture"), good_stop]

    assert controls._live_render(session, tmp_path / "mix.wav", 1.0) == (tmp_path / "mix.wav", False)
    assert [op for op, _ in session.transport.sent] == ["capture_stop", "capture_start", "capture_stop"]


@pytest.mark.parametrize(("lufs", "silent"), [(-63.7, False), (-69.9, False), (-70.0, True), (-120.0, True)])
def test_one_silence_threshold_judges_every_render(monkeypatch, tmp_path, lufs, silent):
    """The audit of 0.1.14: a whole-mix render was refused as silent at -60 LUFS while
    Render.silent meant -70, so a quiet but audible mix (a solo hat measured -63.7 LUFS) was
    refused whole and accepted solo. audio.SILENCE_LUFS is the one definition for both."""
    session, _ = _verified_live_render(monkeypatch, tmp_path, lambda args: None)
    monkeypatch.setattr(controls.audio, "integrated_lufs", lambda path: lufs)

    assert controls._live_render(session, tmp_path / "solo.wav", 1.0, refuse_silence=False) == (
        tmp_path / "solo.wav", silent
    )
    if silent:
        with pytest.raises(errors.ToolError, match="recorded silence"):
            controls._live_render(session, tmp_path / "mix.wav", 1.0)
    else:
        assert controls._live_render(session, tmp_path / "mix.wav", 1.0) == (tmp_path / "mix.wav", False)


def test_a_clearing_stop_that_fails_does_not_block_the_render(monkeypatch, tmp_path, caplog):
    session, _ = _verified_live_render(monkeypatch, tmp_path, lambda args: None)
    good_stop = session.transport.responses["capture_stop"]
    session.transport.responses["capture_stop"] = [errors.note_plane_unavailable(1, 2.0), good_stop]

    with caplog.at_level("WARNING"):
        assert controls._live_render(session, tmp_path / "mix.wav", 1.0) == (tmp_path / "mix.wav", False)
    assert "could not clear the Bridge's capture" in caplog.text


def test_save_project_uses_the_control_lane(monkeypatch, tmp_path):
    """Regression: liveness work must not leave ctl.save an expired timeout."""
    live_untargeted_bridge(monkeypatch, tmp_path)
    (tmp_path / "song.flp").touch()
    seen_timeouts: list[float] = []

    class TimeoutRecordingControl(FakeControl):
        def send_request(self, op, args=None, kwargs=None, timeout=2.0):
            seen_timeouts.append(timeout)
            return super().send_request(op, args, kwargs, timeout)

    control = TimeoutRecordingControl(hello=HELLO, handlers={"ctl.save": rewrites(tmp_path / "song.flp")})
    control.changed = True
    session, _ = make_session(control=control, project=tmp_path / "song.flp")

    assert session.save_project() is None
    assert ("ctl.save", [[1, 0]]) in control.calls
    assert seen_timeouts[-1] == controls.LIVE_ANSWER_SECONDS


def test_save_project_retries_a_busy_control_wire(monkeypatch, tmp_path):
    live_untargeted_bridge(monkeypatch, tmp_path)
    (tmp_path / "song.flp").touch()
    attempts = 0

    def save(args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise errors.control_plane_busy("ctl.save", 8.0)
        rewrites(tmp_path / "song.flp")(args)

    control = FakeControl(hello=HELLO, handlers={"ctl.save": save})
    control.changed = True
    session, _ = make_session(control=control, project=tmp_path / "song.flp")

    assert session.save_project() is None
    assert attempts == 2


def test_save_project_requires_control_plane():
    session, _ = make_session()

    with pytest.raises(errors.ToolError) as excinfo:
        session.save_project()
    assert excinfo.value.category == "control_plane_unavailable"
    assert excinfo.value.message == "FL Studio did not answer in time."


def test_set_tempo_live_unconfirmed_raises():
    control = FakeControl(
        hello=HELLO,
        handlers={
            "mixer.setCurrentTempo": lambda args: True,
            "mixer.getCurrentTempo": lambda args: ControlResponse(id=1, ok=False, err="no"),
        },
    )
    session, _ = make_session(control=control)

    with pytest.raises(WriteRejected, match="did not report it back"):
        session.set_tempo(130.0)


@pytest.mark.parametrize("control", [None, FakeControl(hello=None)])
def test_set_tempo_never_rewrites_the_song_when_fl_does_not_answer(monkeypatch, tmp_path, control):
    """Until 0.1.15 a tempo FL did not answer was written into the saved song and FL was
    killed and reopened on it, losing FL's unsaved work (a dialog open was enough). Now it
    is FL's answer or an error, like every other control."""
    monkeypatch.setattr(flpkit, "set_tempo", lambda *a: pytest.fail("must not rewrite the saved song"))
    session, _ = make_session(control=control, project=tmp_path / "agent.flp")

    with pytest.raises(errors.ToolError) as raised:
        session.set_tempo(137.0)
    assert raised.value.category == "control_plane_unavailable"


def test_set_tempo_unsafe_refusal_never_falls_through(monkeypatch, tmp_path):
    """FL refuses writes while it warms up (A6). Editing the song's file instead
    here would rebuild the v1 cascade bug."""
    monkeypatch.setattr(flpkit, "set_tempo", lambda *a: pytest.fail("must not fall through to the file backend"))
    control = FakeControl(
        hello=HELLO,
        handlers={"mixer.getCurrentTempo": lambda args: 120000, "mixer.setCurrentTempo": lambda args: UNSAFE},
    )
    session, _ = make_session(control=control, project=tmp_path / "agent.flp")

    with pytest.raises(errors.ToolError) as excinfo:
        session.set_tempo(130.0)
    assert excinfo.value.category == "operation_unsafe"
    assert excinfo.value.retryable is True


# --- set_channel_levels ------------------------------------------------------


def test_levels_live_all_fields_with_readback():
    control = FakeControl(
        hello=HELLO,
        handlers={
            "channels.setChannelVolume": lambda args: True,
            "channels.setChannelPan": lambda args: True,
            "channels.setChannelPitch": lambda args: True,
            "channels.getChannelVolume": lambda args: 0.5,
            "channels.getChannelPan": lambda args: -0.25,
            "channels.getChannelPitch": lambda args: 12.0,
        },
    )
    session, _ = make_session(control=control)

    levels = session.set_channel_levels(2, volume=0.6, pan=-0.3, pitch_semitones=12)

    # The result is FL's readback, not an echo of the request.
    assert (levels.volume, levels.pan, levels.pitch_semitones) == (0.5, -0.25, 12)
    assert ("channels.setChannelPitch", [2, 12, 1, 0, 1]) in control.calls


def test_levels_live_partial_failure_raises_and_never_falls_through(monkeypatch, tmp_path):
    """The v1 bug this lane exists to fix: volume lands live, pan fails, and the
    fallback reloads FL from the file - silently discarding the volume. v2
    raises instead, naming what was kept."""
    monkeypatch.setattr(
        flpkit,
        "set_channel_levels",
        lambda *a, **k: pytest.fail("must not fall through to the file backend"),
    )
    control = FakeControl(
        hello=HELLO,
        handlers={
            "channels.getChannelVolume": lambda args: 0.8,
            "channels.getChannelPan": lambda args: 0.0,
            "channels.setChannelVolume": lambda args: True,
        },
    )
    session, _ = make_session(control=control, project=tmp_path / "agent.flp")

    with pytest.raises(errors.ToolError, match="kept: volume") as failure:
        session.set_channel_levels(2, volume=0.6, pan=-0.3)
    assert not failure.value.retryable and failure.value.fix.startswith(errors.STOP)

    control.handlers["channels.setChannelPan"] = lambda args: UNSAFE
    with pytest.raises(errors.ToolError, match="kept: volume") as busy:
        session.set_channel_levels(2, volume=0.6, pan=-0.3)
    assert not busy.value.retryable, "asking for the whole call again would set the volume twice"
    assert "Leave out what is already changed." in busy.value.fix


def test_levels_never_rewrite_the_song_when_fl_does_not_answer(monkeypatch, tmp_path):
    """As for the tempo: FL's answer or an error, never the saved song rewritten and FL reopened."""
    monkeypatch.setattr(flpkit, "set_channel_levels", lambda *a, **k: pytest.fail("must not rewrite the saved song"))
    session, _ = make_session(project=tmp_path / "agent.flp")

    with pytest.raises(errors.ToolError) as raised:
        session.set_channel_levels(2, volume=0.6, pan=-0.3)
    assert raised.value.category == "control_plane_unavailable"


def test_levels_require_at_least_one_field():
    session, _ = make_session(control=FakeControl(hello=HELLO))
    with pytest.raises(ValueError, match="nothing to change"):
        session.set_channel_levels(2)


# --- plugin parameters (live-only; E2-verified ops) --------------------------


def _param_control(values: dict[int, float] | None = None) -> FakeControl:
    """A generator with three params, mirroring the real wire ops."""
    state = values if values is not None else {0: 0.8, 1: 1.0, 2: 0.75}
    names = {0: "Main - Master level", 1: "Main - Master LFO level", 2: "Main - Master pitch"}
    quantum = 1 / 64  # FL quantizes to the control's grid (E2: 0.42 -> 0.41875)

    def set_value(args):
        value, index, _ch, _slot, _pickup, _global = args
        state[index] = round(value / quantum) * quantum
        return None

    return FakeControl(
        hello=HELLO,
        handlers={
            "plugins.getParamCount": lambda args: len(state),
            "plugins.getPluginName": lambda args: "Test Synth",
            "plugins.getParamName": lambda args: names[args[0]],
            "plugins.getParamValue": lambda args: state[args[0]],
            "plugins.setParamValue": set_value,
        },
    )


def test_plugin_params_lists_and_filters():
    session, _ = make_session(control=_param_control())

    all_params = session.plugin_params(0)
    assert [(p.index, p.name) for p in all_params] == [
        (0, "Main - Master level"),
        (1, "Main - Master LFO level"),
        (2, "Main - Master pitch"),
    ]
    lfo = session.plugin_params(0, query="lfo")
    assert [p.index for p in lfo] == [1]
    assert session.plugin_params(0, limit=2) == all_params[:2]


def test_plugin_params_reads_every_parameter_in_one_round_trip():
    """A params() listing costs one controller request, not three per parameter."""
    control = _param_control()
    session, _ = make_session(control=control)
    before = len(control.calls)

    session.plugin_params(0, query="master", limit=50)

    sent = [op for op, _ in control.calls[before:]]
    assert sent.count("state.plugin_params") == 1
    assert not {"plugins.getParamName", "plugins.getParamValue"} & set(sent)


@pytest.mark.parametrize("row", [
    [0, "Cutoff", 0.2], [True, "Master", 0.2, None], [3, "Master", 0.2, None],
    [1, "Another name", 0.2, None], [1, "Master", float("nan"), None],
])
def test_bad_parameter_search_never_supplies_a_write_target(row):
    control = _param_control()
    control.handlers["state.plugin_params"] = lambda _: [row]
    session, _ = make_session(control=control)
    with pytest.raises(errors.ToolError, match="parameter"):
        session.set_plugin_param(0, "Master", 0.5)
    assert not any(op == "plugins.setParamValue" for op, _ in control.calls)


@pytest.mark.parametrize("before", [True, False])
def test_unnormalized_plugin_value_cannot_be_undo_or_confirmation(before):
    control = _param_control()
    values = iter([True] if before else [0.5, float("nan")])
    control.handlers["plugins.getParamValue"] = lambda _: next(values)
    session, _ = make_session(control=control)
    with pytest.raises(errors.ToolError, match="invalid value"):
        session.set_plugin_param(0, 0, 0.5)
    assert [op for op, _ in control.calls].count("plugins.setParamValue") == (0 if before else 1)


def test_set_plugin_param_returns_quantized_readback():
    session, _ = make_session(control=_param_control())

    confirmed = session.set_plugin_param(0, 0, 0.42)
    assert confirmed.name == "Main - Master level"
    assert confirmed.value == pytest.approx(0.421875)  # the grid, not the echo


def test_set_plugin_param_uses_the_index_advertised_by_params_on_the_generic_wire():
    control = _param_control()
    session, _ = make_session(control=control)

    param = session.plugin_params(0, query="pitch")[0]
    confirmed = session.set_plugin_param(0, param.index, 0.5)

    assert confirmed.index == param.index == 2
    assert ("plugins.setParamValue", [0.5, 2, 0, -1, 0, 1]) in control.calls


def _effect_control() -> FakeControl:
    """The same plugin as an effect in slot 0 of mixer track 17, the only effect in the mixer."""
    control = _param_control()
    control.handlers.update({
        "mixer.trackCount": lambda args: 127,
        "mixer.isTrackPluginValid": lambda args: int(tuple(args) == (17, 0)),
        # FL's own text for a value, which some plugins give (live: Fruity Limiter "-35.4dB")
        "plugins.getParamValueString": lambda args: "-35.4dB" if args[0] == 2 else "",
    })
    return control


@pytest.mark.parametrize("action", ["list", "index", "name"])
def test_replaced_plugin_invalidates_the_effect_handle(action):
    control = _effect_control()
    session, _ = make_session(control=control)
    effect = sdk.FL(session).mixer[17].effect(0)
    control.handlers["plugins.getPluginName"] = lambda args: "Another plugin"
    with pytest.raises(errors.ToolError, match="Another plugin"):
        if action == "list":
            effect.params()
        else:
            effect.set_param(2 if action == "index" else "pitch", 0.5)
    assert not [op for op, _ in control.calls if op == "plugins.setParamValue"]


def test_missing_plugin_identity_cannot_be_replaced_with_a_guess():
    control = _effect_control()
    session, _ = make_session(control=control)
    effect = sdk.FL(session).mixer[17].effect(0)
    with pytest.raises(ValueError, match="frozen"):
        effect.plugin = "Another plugin"
    control.handlers["plugins.getPluginName"] = lambda args: " "
    with pytest.raises(errors.ToolError, match="no plugin name"):
        effect.set_param(0, 0.25)
    assert not [op for op, _ in control.calls if op == "plugins.setParamValue"]


def test_plugin_swap_during_value_lookup_stops_the_wire_write():
    control = _effect_control()
    session, _ = make_session(control=control)
    effect = sdk.FL(session).mixer[17].effect(0)
    call = wire.encode_call("set_effect_param", (effect, 2, 0.5), {})
    args = wire.decode_call(wire.parse_from_kernel(wire.encode(call)))

    def swap(_):
        control.handlers["plugins.getPluginName"] = lambda args: "New occupant"
        return 0.2

    control.handlers["plugins.getParamValue"] = swap
    with pytest.raises(errors.ToolError, match="New occupant"):
        session.set_effect_param(**args)
    assert not [op for op, _ in control.calls if op == "plugins.setParamValue"]


def test_an_effects_parameters_read_and_set_through_its_mixer_slot():
    """A sidechain limiter is tuned through FL's documented plugin calls with the mixer
    track and slot in place of the channel and -1 (live: Fruity Limiter, 18 params)."""
    control = _effect_control()
    session, _ = make_session(control=control)

    effect = session.effect(17, 0)
    assert [p.name for p in session.effect_params(effect, query="lfo")] == ["Main - Master LFO level"]
    confirmed = session.set_effect_param(effect, "pitch", 0.5)

    assert (confirmed.index, confirmed.value, confirmed.display) == (2, 0.5, "-35.4dB")
    assert [p.display for p in session.effect_params(effect)] == ["0.8", "1", "-35.4dB"], "FL's text, else the number"
    assert ("plugins.setParamValue", [0.5, 2, 17, 0, 0, 1]) in control.calls
    assert ("plugins.getParamValue", [2, 17, 0, 1]) in control.calls, "read back from the effect, not a channel"


@pytest.mark.parametrize(
    ("track", "slot", "words"),
    [(17, 3, "mixer track 17 has no effect in slot 3"), (200, 0, "does not exist"), (17, 10, "slots are 0 to 9")],
)
def test_a_slot_without_an_effect_is_refused_before_fl_is_asked_for_its_parameters(track, slot, words):
    control = _effect_control()
    session, _ = make_session(control=control)

    effect = MixerEffect(mixer_track=track, slot=slot, plugin="Test Synth")
    for call in (lambda: session.effect_params(effect), lambda: session.set_effect_param(effect, 0, 0.5)):
        with pytest.raises(errors.ToolError, match=words) as raised:
            call()
        assert raised.value.category == "invalid_argument"
    assert not [op for op, _ in control.calls if op.startswith("plugins.")]


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.plugin_params(3),
        lambda s: s.set_plugin_param(3, "cutoff", 0.5),
        lambda s: s.set_plugin_param(3, 0, 0.5),
    ],
)
def test_a_sampler_channel_has_no_parameters_and_says_so(call):
    """Live: FL answers every plugins.* call on a sampler with "Plugin not valid". Thirteen
    of 28 showcase runs (2026-11-15) asked a drum sampler for its parameters and got that
    as an FL failure; it is the channel's kind, so the error names it and what to use."""
    control = FakeControl(
        hello=HELLO,
        handlers={
            "channels.getChannelName": lambda args: "Hat",
            "plugins.getParamCount": lambda args: ControlResponse(id=1, ok=False, err="RuntimeError: Plugin not valid"),
        },
    )
    session, _ = make_session(control=control)

    with pytest.raises(errors.ToolError) as raised:
        call(session)
    assert raised.value.category == "invalid_argument"
    assert raised.value.message == "Hat is a sampler channel, not a plugin, so it has no parameters."
    assert "set_levels" in raised.value.fix and "effect" in raised.value.fix
    assert not [op for op, _ in control.calls if op == "plugins.setParamValue"]


def test_an_effect_answering_plugin_not_valid_is_still_an_fl_failure():
    """Only a channel's own instrument slot means "a sampler"; a mixer effect slot that
    FL refuses is not reinterpreted."""
    control = _effect_control()
    control.handlers["plugins.getParamCount"] = lambda args: ControlResponse(
        id=1, ok=False, err="RuntimeError: Plugin not valid"
    )
    session, _ = make_session(control=control)

    with pytest.raises(errors.ToolError) as raised:
        session.effect_params(session.effect(17, 0))
    assert raised.value.category == "fl_api_error"


@pytest.mark.parametrize("index", [-1, 3, True, 1.5])
def test_set_plugin_param_rejects_indexes_not_advertised_by_params(index):
    control = _param_control()
    session, _ = make_session(control=control)

    with pytest.raises(errors.ToolError, match="index") as rejected:
        session.set_plugin_param(0, index, 0.5)
    assert rejected.value.category == "invalid_argument" and "params()" in str(rejected.value)
    assert not [call for call in control.calls if call[0] == "plugins.setParamValue"]


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), -0.1, 1.1])
def test_set_plugin_param_rejects_non_finite_or_non_numeric_values(value):
    session, _ = make_session(control=_param_control())

    with pytest.raises(errors.ToolError, match="finite normalized number"):
        session.set_plugin_param(0, 0, value)


def test_set_plugin_param_rejects_string_value_without_a_captured_model():
    # A str is a display/option value; without a captured model there is no
    # honest way to interpret it, so it is rejected before FL is asked to write.
    session, _ = make_session(control=_param_control())

    with pytest.raises(errors.ToolError, match="without quotes") as rejected:
        session.set_plugin_param(0, 0, "0.5")
    assert rejected.value.category == "invalid_argument" and not rejected.value.retryable
    assert session.set_plugin_param(0, 0, 0.5).value == 0.5


def test_kernel_recovers_on_the_same_handle_then_rejects_a_replaced_channel(tmp_path):
    control = _param_control()
    control.handlers["state.snapshot"] = lambda _: snapshot_answer(["Lead"])
    control.handlers["channels.getChannelName"] = lambda _: "Lead"
    session, _ = make_session(control=control)
    host = KernelHost(session, Workspace.create(tmp_path / "work"), PosixLauncher(), os.environ)
    try:
        bad = host.run("lead = fl.channel('Lead')\nlead.set_param(0, '0.5')")
        assert bad.outcome == "error" and not bad.actions
        assert "without quotes" in bad.traceback and "Report this" not in bad.traceback
        fixed = host.run("lead.set_param(0, 0.5).value")
        assert fixed.outcome == "ok" and fixed.result == "0.5" and len(fixed.actions) == 1
        control.handlers["channels.getChannelName"] = lambda _: "Strings"
        stale = host.run("lead.set_param(0, 0.25)")
        assert stale.outcome == "error" and not stale.actions
        assert "Strings" in stale.traceback and "fl.channels" in stale.traceback
        assert [op for op, _ in control.calls].count("plugins.setParamValue") == 1
    finally:
        host.close()


def test_set_plugin_param_resolves_unique_name_and_rejects_ambiguity():
    session, _ = make_session(control=_param_control())

    confirmed = session.set_plugin_param(0, "master pitch", 0.5)
    assert confirmed.index == 2

    with pytest.raises(errors.ToolError, match="ambiguous"):
        session.set_plugin_param(0, "Master", 0.5)
    with pytest.raises(errors.ToolError, match="unknown"):
        session.set_plugin_param(0, "cutoff", 0.5)


@pytest.mark.parametrize("duplicate", [8, 42])
def test_an_exact_name_repeated_after_the_first_eight_matches_is_ambiguous(duplicate):
    control = _param_control()
    names = ["Gain", *(f"Band {i} Gain" for i in range(1, duplicate)), "Gain"]
    control.handlers["plugins.getParamCount"] = lambda _: len(names)
    control.handlers["plugins.getParamName"] = lambda args: names[args[0]]
    control.handlers["plugins.getParamValue"] = lambda _: 0.5
    session, _ = make_session(control=control)
    with pytest.raises(errors.ToolError, match="ambiguous" if duplicate == 8 else "not fully listed") as caught:
        session.set_plugin_param(0, "Gain", 0.5)
    assert "index" in caught.value.fix and "0: Gain" in caught.value.fix
    if duplicate == 8:
        assert "8: Gain" in caught.value.fix
    assert not any(op == "plugins.setParamValue" for op, _ in control.calls)


def test_plugin_param_model_enriches_all_kinds_and_sets_display_values():
    model = PluginParamModel(
        plugin="Test Synth",
        parameters=(
            PluginParamSpec(
                index=0,
                name="Main - Master level",
                kind="continuous",
                minimum=-60,
                maximum=0,
                step=0.1,
                unit="dB",
            ),
            PluginParamSpec(
                index=1,
                name="Main - Master LFO level",
                kind="stepped",
                options=("Off", "Slow", "Fast"),
            ),
            PluginParamSpec(
                index=2,
                name="Main - Master pitch",
                kind="enum",
                options=("Sine", "Saw", "Square", "Noise"),
            ),
        ),
    )
    session, _ = make_session(control=_param_control(), plugin_param_models=(model,))

    params = session.plugin_params(0)
    assert [(param.kind, param.display) for param in params] == [
        ("continuous", "-12 dB"),
        ("stepped", "Fast"),
        ("enum", "Square"),
    ]
    confirmed = session.set_plugin_param(0, "Main - Master pitch", "Noise")
    assert (confirmed.value, confirmed.display) == (1.0, "Noise")
    with pytest.raises(errors.ToolError, match="Sine, Saw, Square, Noise"):
        session.set_plugin_param(0, 2, "Triangle")


def test_set_plugin_param_resolves_a_numeric_display_string_against_its_range():
    state = {0: 0.5}

    def set_value(args):
        state[args[1]] = args[0]

    control = FakeControl(
        hello=HELLO,
        handlers={
            "plugins.getParamCount": lambda args: 1,
            "plugins.getPluginName": lambda args: "Test Synth",
            "plugins.getParamName": lambda args: "Cutoff",
            "plugins.getParamValue": lambda args: state[args[0]],
            "plugins.setParamValue": set_value,
        },
    )
    model = PluginParamModel(
        plugin="Test Synth",
        parameters=(PluginParamSpec(index=0, name="Cutoff", kind="continuous", minimum=20, maximum=1000),),
    )
    session, _ = make_session(control=control, plugin_param_models=(model,))

    session.set_plugin_param(0, "Cutoff", "440")

    assert ("plugins.setParamValue", [pytest.approx(420 / 980), 0, 0, -1, 0, 1]) in control.calls


def test_bool_param_accepts_option_and_round_trips():
    model = PluginParamModel(
        plugin="Test Synth",
        parameters=(
            PluginParamSpec(
                index=0,
                name="Main - Master level",
                kind="bool",
                options=("Off", "On"),
            ),
        ),
    )
    session, _ = make_session(control=_param_control({0: 0.0}), plugin_param_models=(model,))

    confirmed = session.set_plugin_param(0, 0, "On")
    assert (confirmed.kind, confirmed.value, confirmed.display) == ("bool", 1.0, "On")


def test_plugin_params_without_a_wire_is_an_honest_error():
    """Plugin state has no file representation - live-or-error, no fallback."""
    session, _ = make_session(control=None)
    with pytest.raises(errors.ToolError) as excinfo:
        session.plugin_params(0)
    assert excinfo.value.category == "control_plane_unavailable"


def test_a_session_tempo_fl_does_not_answer_leaves_the_song_file_alone(monkeypatch, tmp_path):
    """A live write that fails cannot turn into a hidden write to the song's file."""
    project = tmp_path / "agent.flp"
    writes: list[bool] = []
    monkeypatch.setattr(flpkit, "set_tempo", lambda *args: writes.append(True))
    session, _ = make_session(project=project, session_spool_root=tmp_path)

    with pytest.raises(errors.ToolError) as excinfo:
        session.set_tempo(140)

    assert excinfo.value.category == "control_plane_unavailable"
    assert writes == []


def test_a_params_list_that_stopped_at_its_limit_says_how_many_exist():
    """An arena run read a 40-entry list as a bug and spent three steps on it."""
    session, _ = make_session(control=_param_control())

    cut = repr(session.plugin_params(0, limit=2))
    assert cut.endswith(
        "Listed 2 of the plugin's 3 parameters (limit=2): pass query= to filter by name, or a larger limit= to list more."
    )
    assert "Listed" not in repr(session.plugin_params(0, limit=3))
    assert "Listed" not in repr(session.plugin_params(0, query="lfo", limit=2))
