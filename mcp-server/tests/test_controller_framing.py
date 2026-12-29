"""Pure-Python tests for device_FLMCP.py's framing and dispatch logic.

This is the only part of the controller script we can verify without a
running FL Studio.
"""

from itertools import product
from types import SimpleNamespace

import pytest

from fl_mcp.fl_scripts import device_FLMCP as flmcp

EDITOR = "e" * 32  # the hold whose edits FL runs in these tests
ASK_SAVES = flmcp._ask_saves  # the script's own; the tests below replace it


def quiet_history(**also):
    """FL's ``general`` module while nothing changes its undo history."""
    return SimpleNamespace(
        getUndoHistoryPos=lambda: 0, getUndoHistoryCount=lambda: 0, getUndoHistoryLast=lambda: 0,
        getChangedFlag=lambda: 0, **also,
    )


@pytest.fixture(autouse=True)
def nothing_edited(monkeypatch):
    monkeypatch.setattr(flmcp, "_hold", EDITOR)
    monkeypatch.setattr(flmcp, "general", quiet_history())
    monkeypatch.setattr(flmcp, "_ask_saves", lambda: [1, 0])
    monkeypatch.setattr(flmcp, "_read_steps", lambda: (1, []))


def edit(req_id, op, args, **more):
    """A request for an edit as the engine that is the editor sends it."""
    return {"id": req_id, "op": "ctl.bound", "args": [flmcp._INSTANCE, EDITOR, op, args]} | more


# --- frame encode/decode ---------------------------------------------------


def test_encode_decode_round_trip_request():
    payload = {"id": 421, "op": "mixer.setTrackVolume", "args": [4, 0.85], "kwargs": {}}
    frame = flmcp.encode_frame(flmcp.TYPE_REQUEST, payload)
    assert frame[0] == 0xF0 and frame[-1] == 0xF7
    assert tuple(frame[1:4]) == flmcp.MAGIC
    assert all(b <= 0x7F for b in frame[1:-1]), "every byte between F0 and F7 must be 7-bit"
    assert flmcp.decode_frame(frame) == (flmcp.TYPE_REQUEST, payload)


def test_encode_decode_round_trip_response_error():
    payload = {"id": 421, "ok": False, "err": "TypeError: bad arg", "trace": "..."}
    frame = flmcp.encode_frame(flmcp.TYPE_RESPONSE, payload)
    assert flmcp.decode_frame(frame) == (flmcp.TYPE_RESPONSE, payload)


def test_decode_ignores_foreign_sysex():
    foreign = bytes([0xF0, 0x00, 0x20, 0x29, 0x02, 0x01, 0xF7])  # unrelated mfr ID
    assert flmcp.decode_frame(foreign) is None


def test_decode_ignores_non_sysex_bytes():
    assert flmcp.decode_frame([1, 2, 3]) is None


def test_decode_rejects_version_mismatch():
    frame = bytearray(flmcp.encode_frame(flmcp.TYPE_REQUEST, {"id": 1, "op": "ping"}))
    frame[4] = 0x99
    with pytest.raises(flmcp.FrameError, match="version"):
        flmcp.decode_frame(bytes(frame))


def test_decode_rejects_malformed_payload():
    header = bytes([0xF0, *flmcp.MAGIC, flmcp.PROTO_VER, flmcp.TYPE_REQUEST])
    frame = header + b"not-valid-base64!!" + bytes([0xF7])
    with pytest.raises(flmcp.FrameError, match="malformed payload"):
        flmcp.decode_frame(frame)


def test_decode_rejects_non_object_payload():
    frame = flmcp.encode_frame(flmcp.TYPE_REQUEST, [1, 2, 3])
    with pytest.raises(flmcp.FrameError, match="not a JSON object"):
        flmcp.decode_frame(frame)


# --- chunking / reassembly --------------------------------------------------


def test_small_message_is_a_single_frame():
    payload = {"id": 1, "ok": True, "ret": None}
    frames = flmcp.encode_message(flmcp.TYPE_RESPONSE, payload)
    assert len(frames) == 1
    assert flmcp.decode_frame(frames[0]) == (flmcp.TYPE_RESPONSE, payload)


def test_large_message_chunks_and_reassembles():
    payload = {
        "id": 99,
        "ok": True,
        "ret": {"params": [{"idx": i, "name": f"param_{i}", "value": 0.5} for i in range(80)]},
    }
    frames = flmcp.encode_message(flmcp.TYPE_RESPONSE, payload)
    assert len(frames) > 1
    assert all(len(f) <= flmcp.MAX_FRAME_BYTES for f in frames)

    reassembler = flmcp.Reassembler()
    result = None
    for f in frames:
        frame_type, chunk_payload = flmcp.decode_frame(f)
        assert frame_type == flmcp.TYPE_CHUNK
        result = reassembler.feed(frame_type, chunk_payload)
    assert result == payload


def test_reassembler_tolerates_out_of_order_chunks():
    payload = {"id": 7, "data": "x" * 2000}
    frames = flmcp.encode_message(flmcp.TYPE_EVENT, payload, msg_id=7)
    assert len(frames) > 1
    decoded = [flmcp.decode_frame(f) for f in frames]

    reassembler = flmcp.Reassembler()
    result = None
    for frame_type, chunk_payload in reversed(decoded):
        result = reassembler.feed(frame_type, chunk_payload)
    assert result == payload


def test_reassembler_keeps_concurrent_messages_separate():
    a_frames = flmcp.encode_message(flmcp.TYPE_EVENT, {"id": 1, "data": "a" * 1000}, msg_id=1)
    b_frames = flmcp.encode_message(flmcp.TYPE_EVENT, {"id": 2, "data": "b" * 1000}, msg_id=2)
    assert len(a_frames) > 1 and len(b_frames) > 1

    reassembler = flmcp.Reassembler()
    results = {}
    for f in a_frames[:-1] + b_frames:  # interleaved; hold back a's last chunk
        frame_type, payload = flmcp.decode_frame(f)
        out = reassembler.feed(frame_type, payload)
        if out is not None:
            results[out["id"]] = out
    assert results == {2: {"id": 2, "data": "b" * 1000}}

    frame_type, payload = flmcp.decode_frame(a_frames[-1])
    out = reassembler.feed(frame_type, payload)
    results[out["id"]] = out
    assert results[1] == {"id": 1, "data": "a" * 1000}


# --- dispatch ----------------------------------------------------------------


def test_dispatch_ping():
    assert flmcp._dispatch({"id": 1, "op": "ping"}) == {"id": 1, "ok": True, "ret": "pong"}


def test_dispatch_unknown_op():
    result = flmcp._dispatch({"id": 2, "op": "nope.nothing"})
    assert result == {"id": 2, "ok": False, "err": "unknown op 'nope.nothing'"}


def test_dispatch_rejects_unwhitelisted_module():
    result = flmcp._dispatch({"id": 3, "op": "os.system", "args": ["echo hi"]})
    assert result["ok"] is False
    assert "unknown op" in result["err"]


def test_dispatch_rejects_private_names(monkeypatch):
    fake = SimpleNamespace(_secret=lambda: "should not be reachable")
    monkeypatch.setitem(flmcp.ALLOWED, "transport", fake)
    result = flmcp._dispatch({"id": 4, "op": "transport._secret"})
    assert result["ok"] is False
    assert "unknown op" in result["err"]


def test_dispatch_calls_whitelisted_function_with_positional_args(monkeypatch):
    calls = []
    fake_mixer = SimpleNamespace(setTrackVolume=lambda idx, vol: calls.append((idx, vol)))
    monkeypatch.setitem(flmcp.ALLOWED, "mixer", fake_mixer)
    result = flmcp._dispatch(edit(5, "mixer.setTrackVolume", [4, 0.85]))
    assert result == {"id": 5, "ok": True, "ret": None}
    assert calls == [(4, 0.85)]


def test_dispatch_save_uses_documented_global_transport_command(monkeypatch):
    calls = []
    fake_midi = SimpleNamespace(FPT_Save=92, PME_System=1, GT_All=2)
    fake_transport = SimpleNamespace(
        globalTransport=lambda command, value, pmeflags, flags: calls.append(
            (command, value, pmeflags, flags)
        )
        or 8
    )
    monkeypatch.setattr(flmcp, "midi", fake_midi)
    monkeypatch.setattr(flmcp, "transport", fake_transport)

    assert flmcp._dispatch({"id": 5, "op": "ctl.save"}) is None
    for seen, asked in (([1, 1], False), ([1, 0], True)):  # a save since the engine looked can be a Save As
        bound = {"id": 6, "op": "ctl.bound", "args": [flmcp._INSTANCE, EDITOR, "ctl.save", [seen]]}
        assert flmcp._dispatch(bound) == {"id": 6, "ok": True, "ret": asked}
        assert len(calls) == asked
    assert calls == [(fake_midi.FPT_Save, 1, fake_midi.PME_System, fake_midi.GT_All)]


def test_dispatch_captures_exceptions(monkeypatch):
    def boom(*a, **kw):
        raise ValueError("bad param index")

    monkeypatch.setitem(flmcp.ALLOWED, "plugins", SimpleNamespace(setParamValue=boom))
    result = flmcp._dispatch(edit(6, "plugins.setParamValue", [0.5, 999, 0]))
    assert result["ok"] is False
    assert "ValueError: bad param index" in result["err"]
    assert "trace" in result


def test_dispatch_preserves_generic_plugin_parameter_argument_order(monkeypatch):
    calls = []
    plugin_api = SimpleNamespace(setParamValue=lambda value, index, channel, slot: calls.append(
        (value, index, channel, slot)
    ))
    monkeypatch.setitem(flmcp.ALLOWED, "plugins", plugin_api)

    result = flmcp._dispatch(
        edit(7, "plugins.setParamValue", [0.5, 41, 3, -1])
    )

    assert result == {"id": 7, "ok": True, "ret": None}
    assert calls == [(0.5, 41, 3, -1)]


def test_dispatch_never_echoes_a_non_int_id():
    # ControlResponse.id is a required `int` in schemas.py - a malformed
    # request must not produce a response the server-side model rejects.
    assert flmcp._dispatch({"id": None, "op": "ping"})["id"] == flmcp.UNKNOWN_ID
    assert flmcp._dispatch({"op": "ping"})["id"] == flmcp.UNKNOWN_ID
    assert flmcp._dispatch({"id": "421", "op": "ping"})["id"] == flmcp.UNKNOWN_ID
    assert flmcp._dispatch({"id": 421, "op": "ping"})["id"] == 421


@pytest.mark.parametrize("bad_id", [None, True, 1.0, "1", [], {}, -1, -2])
def test_uncorrelatable_request_cannot_edit_the_song(monkeypatch, bad_id):
    monkeypatch.setitem(flmcp.COMPOSITE_OPS, "ctl.save", lambda *_: pytest.fail("unexpected save"))
    reply = flmcp._dispatch({"id": bad_id, "op": "ctl.bound", "args": [flmcp._INSTANCE, EDITOR, "ctl.save", []]})
    assert reply == {"id": flmcp.UNKNOWN_ID, "ok": False, "err": "invalid request id"}


def test_onsysex_reports_unknown_id_for_a_frame_error(monkeypatch):
    sent = []
    monkeypatch.setattr(flmcp, "_inbox", [])
    monkeypatch.setattr(flmcp, "device", SimpleNamespace(midiOutSysex=lambda frame: sent.append(frame)))
    frame = bytearray(flmcp.encode_frame(flmcp.TYPE_REQUEST, {"id": 1, "op": "ping"}))
    frame[4] = 0x99  # corrupt version byte -> unrecoverable id
    flmcp.OnSysEx(SimpleNamespace(sysex=bytes(frame)))
    assert sent == []  # answered from OnIdle, never from FL's MIDI input thread
    flmcp.OnIdle()
    assert len(sent) == 1
    frame_type, response = flmcp.decode_frame(sent[0])
    assert frame_type == flmcp.TYPE_RESPONSE
    assert response == {"id": flmcp.UNKNOWN_ID, "ok": False, "err": response["err"]}
    assert isinstance(response["id"], int)


# --- requests run and answer on FL's main thread (OnIdle), never in OnSysEx --------
# FL calls OnSysEx on its MIDI input thread. A response sent from there waited for FL's
# main thread while the main thread waited on the MIDI thread, and FL never answered again
# (#328, py-spy on a frozen FL). OnSysEx must neither send nor call FL; OnIdle does both.


def _request_frames(message):
    return [SimpleNamespace(sysex=bytes(f)) for f in flmcp.encode_message(flmcp.TYPE_REQUEST, message)]


def _responses(sent):
    reassembler, out = flmcp.Reassembler(), []
    for frame in sent:
        frame_type, payload = flmcp.decode_frame(frame)
        message = reassembler.feed(frame_type, payload)
        if message is not None:
            out.append(message)
    return out


def test_onsysex_queues_requests_without_calling_fl_or_sending(monkeypatch):
    calls, sent = [], []
    monkeypatch.setattr(flmcp, "_inbox", [])
    monkeypatch.setattr(flmcp, "device", SimpleNamespace(midiOutSysex=lambda frame: sent.append(frame)))
    monkeypatch.setitem(flmcp.ALLOWED, "mixer", SimpleNamespace(setTrackVolume=lambda *a: calls.append(a)))

    for event in _request_frames({"id": 7, "op": "ping"}) + _request_frames(
        edit(8, "mixer.setTrackVolume", [4, 0.85])
    ):
        flmcp.OnSysEx(event)

    assert calls == [] and sent == []
    flmcp.OnIdle()
    assert calls == [(4, 0.85)]
    assert _responses(sent) == [{"id": 7, "ok": True, "ret": "pong"}, {"id": 8, "ok": True, "ret": None}]


def test_a_chunked_request_runs_on_the_idle_after_its_last_chunk(monkeypatch):
    sent = []
    monkeypatch.setattr(flmcp, "_inbox", [])
    monkeypatch.setattr(flmcp, "device", SimpleNamespace(midiOutSysex=lambda frame: sent.append(frame)))
    events = _request_frames({"id": 9, "op": "ping", "args": ["x" * 2000]})
    assert len(events) > 1

    for event in events[:-1]:
        flmcp.OnSysEx(event)
    flmcp.OnIdle()
    assert sent == []
    flmcp.OnSysEx(events[-1])
    assert sent == []
    flmcp.OnIdle()
    assert _responses(sent) == [{"id": 9, "ok": True, "ret": "pong"}]


# --- OnIdle deferral for FL's "unsafe at current time" guard ----------------


def test_a_request_the_engine_stopped_waiting_for_is_dropped(monkeypatch):
    """FL skips OnIdle under a modal dialog; a change the engine already reported as
    failed must not land when OnIdle resumes (or twice, on the engine's retry)."""
    calls, sent, clock = [], [], {"now": 100.0}
    monkeypatch.setattr(flmcp, "_inbox", [])
    monkeypatch.setattr(flmcp, "_now", lambda: clock["now"])
    monkeypatch.setattr(flmcp, "device", SimpleNamespace(midiOutSysex=lambda frame: sent.append(frame)))
    monkeypatch.setitem(flmcp.ALLOWED, "mixer", SimpleNamespace(setTrackVolume=lambda *a: calls.append(a)))

    for event in _request_frames(edit(10, "mixer.setTrackVolume", [4, 0.5], wait=8.0)):
        flmcp.OnSysEx(event)
    clock["now"] = 108.5
    for event in _request_frames(edit(11, "mixer.setTrackVolume", [4, 0.6], wait=8.0)):
        flmcp.OnSysEx(event)
    flmcp.OnIdle()

    assert calls == [(4, 0.6)]
    assert _responses(sent) == [{"id": 11, "ok": True, "ret": None}]


def test_one_bad_request_does_not_stop_the_rest_of_the_idle(monkeypatch):
    sent, ticked = [], []
    monkeypatch.setattr(flmcp, "_inbox", [("run", {"id": 12, "op": "ping"}, flmcp._now())])
    monkeypatch.setattr(flmcp, "_job_tick", lambda: ticked.append(True))
    monkeypatch.setattr(flmcp, "device", SimpleNamespace(midiOutSysex=lambda frame: sent.append(frame)))
    monkeypatch.setattr(flmcp, "_dispatch", lambda message: {"id": 12, "ok": True, "ret": object()})  # not JSON
    flmcp._inbox.append(("answer", {"id": 13, "ok": True, "ret": "pong"}, flmcp._now()))

    flmcp.OnIdle()

    assert _responses(sent) == [{"id": 13, "ok": True, "ret": "pong"}]
    assert ticked == [True]


def test_dispatch_defers_unsafe_at_current_time_and_returns_no_response(monkeypatch):
    monkeypatch.setattr(flmcp, "_deferred_ops", [])
    calls = {"n": 0}

    def flaky(bpm):
        calls["n"] += 1
        raise RuntimeError("Operation unsafe at current time")

    monkeypatch.setitem(flmcp.ALLOWED, "mixer", SimpleNamespace(setCurrentTempo=flaky))
    result = flmcp._dispatch(edit(50, "mixer.setCurrentTempo", [128.0]))
    assert result is None
    assert calls["n"] == 1
    assert len(flmcp._deferred_ops) == 1
    assert flmcp._deferred_ops[0]["req_id"] == 50


def test_onidle_retries_deferred_op_until_it_lands(monkeypatch):
    monkeypatch.setattr(flmcp, "_deferred_ops", [])
    calls = {"n": 0}

    def flaky(bpm):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("Operation unsafe at current time")
        return None

    monkeypatch.setitem(flmcp.ALLOWED, "mixer", SimpleNamespace(setCurrentTempo=flaky))
    sent = []
    monkeypatch.setattr(flmcp, "device", SimpleNamespace(midiOutSysex=lambda frame: sent.append(frame)))

    assert flmcp._dispatch(edit(51, "mixer.setCurrentTempo", [128.0])) is None
    assert calls["n"] == 1

    flmcp.OnIdle()  # 2nd attempt - still unsafe
    assert calls["n"] == 2
    assert sent == []
    assert len(flmcp._deferred_ops) == 1

    flmcp.OnIdle()  # 3rd attempt - succeeds
    assert calls["n"] == 3
    assert flmcp._deferred_ops == []
    assert len(sent) == 1
    frame_type, response = flmcp.decode_frame(sent[0])
    assert frame_type == flmcp.TYPE_RESPONSE
    assert response == {"id": 51, "ok": True, "ret": None}


def test_onidle_gives_up_after_max_ticks_and_replies_with_the_error(monkeypatch):
    monkeypatch.setattr(flmcp, "_deferred_ops", [])

    def always_unsafe(*a, **kw):
        raise RuntimeError("Operation unsafe at current time: mid-cycle")

    monkeypatch.setitem(flmcp.ALLOWED, "mixer", SimpleNamespace(setCurrentTempo=always_unsafe))
    sent = []
    monkeypatch.setattr(flmcp, "device", SimpleNamespace(midiOutSysex=lambda frame: sent.append(frame)))

    assert flmcp._dispatch(edit(52, "mixer.setCurrentTempo", [128.0])) is None
    for _ in range(flmcp.DEFER_MAX_TICKS - 1):
        flmcp.OnIdle()
        assert sent == []
        assert len(flmcp._deferred_ops) == 1

    flmcp.OnIdle()  # final tick - gives up
    assert flmcp._deferred_ops == []
    assert len(sent) >= 1  # the error response carries a trace, so it may chunk

    reassembler = flmcp.Reassembler()
    response = None
    for frame in sent:
        frame_type, chunk_payload = flmcp.decode_frame(frame)
        response = reassembler.feed(frame_type, chunk_payload) or response
    assert response["id"] == 52
    assert response["ok"] is False
    assert "unsafe at current time" in response["err"]


def test_dispatch_does_not_defer_unrelated_runtime_errors(monkeypatch):
    monkeypatch.setattr(flmcp, "_deferred_ops", [])

    def boom(*a, **kw):
        raise RuntimeError("some other FL runtime error")

    monkeypatch.setitem(flmcp.ALLOWED, "mixer", SimpleNamespace(setCurrentTempo=boom))
    result = flmcp._dispatch(edit(53, "mixer.setCurrentTempo", [128.0]))
    assert result["ok"] is False
    assert "some other FL runtime error" in result["err"]
    assert flmcp._deferred_ops == []


def test_a_deferred_op_sends_no_response_until_it_lands(monkeypatch):
    monkeypatch.setattr(flmcp, "_deferred_ops", [])
    monkeypatch.setattr(flmcp, "_inbox", [])

    def flaky(*a, **kw):
        raise RuntimeError("Operation unsafe at current time")

    monkeypatch.setitem(flmcp.ALLOWED, "mixer", SimpleNamespace(setCurrentTempo=flaky))
    sent = []
    monkeypatch.setattr(flmcp, "device", SimpleNamespace(midiOutSysex=lambda frame: sent.append(frame)))
    frame = flmcp.encode_frame(
        flmcp.TYPE_REQUEST, edit(54, "mixer.setCurrentTempo", [128.0])
    )
    flmcp.OnSysEx(SimpleNamespace(sysex=frame))
    flmcp.OnIdle()
    assert sent == []
    assert len(flmcp._deferred_ops) == 1
    assert flmcp._deferred_ops[0]["req_id"] == 54


# --- composite ops -------------------------------------------------------


def test_state_snapshot_composite_op(monkeypatch):
    monkeypatch.setattr(flmcp, "general", SimpleNamespace(getRecPPQ=lambda: 96))
    monkeypatch.setattr(
        flmcp,
        "mixer",
        SimpleNamespace(
            getCurrentTempo=lambda: 140.0,
            trackCount=lambda: 1,
            getTrackName=lambda i: "Master",
            getTrackVolume=lambda i: 0.78,
            getTrackPan=lambda i: 0.5,
            isTrackMuted=lambda i: False,
            isTrackSolo=lambda i: False,
        ),
    )
    monkeypatch.setattr(flmcp, "transport", SimpleNamespace(isPlaying=lambda: True, getSongPos=lambda: 0.0))
    monkeypatch.setattr(flmcp, "patterns", SimpleNamespace(patternNumber=lambda: 1, patternCount=lambda: 3))
    monkeypatch.setattr(
        flmcp,
        "channels",
        SimpleNamespace(
            channelCount=lambda globalCount: 1,
            getChannelName=lambda i, useGlobalIndex: "Bass",
            isChannelMuted=lambda i, useGlobalIndex: False,
            getChannelVolume=lambda i, mode, useGlobalIndex: 0.8,
            getChannelPan=lambda i, useGlobalIndex: 0.5,
            getTargetFxTrack=lambda i, useGlobalIndex: 0,
        ),
    )

    snap = flmcp._dispatch({"id": 8, "op": "state.snapshot"})
    assert snap["ok"] is True
    assert snap["ret"]["ppq"] == 96
    assert snap["ret"]["tempo"] == 140.0
    assert snap["ret"]["channels"] == [
        {"idx": 0, "name": "Bass", "muted": False, "vol": 0.8, "pan": 0.5, "target_mixer_track": 0}
    ]
    assert snap["ret"]["mixer"] == [
        {"idx": 0, "name": "Master", "vol": 0.78, "pan": 0.5, "muted": False, "solo": False}
    ]


def test_undo_probe_composite_op(monkeypatch):
    monkeypatch.setattr(
        flmcp,
        "general",
        SimpleNamespace(
            getUndoHistoryPos=lambda: 5,
            getUndoHistoryCount=lambda: 5,
            getUndoHistoryLast=lambda: 0,
            getUndoLevelHint=lambda: "1/5",
            getChangedFlag=lambda: 1,
        ),
    )
    monkeypatch.setattr(flmcp, "_edits", 0)
    monkeypatch.setattr(flmcp, "_outside", 0)
    monkeypatch.setattr(flmcp, "_seen", None)
    monkeypatch.setattr(flmcp, "_ask_saves", lambda: [7, 2])
    result = flmcp._dispatch({"id": 9, "op": "state.undo_probe"})
    assert result == {
        "id": 9,
        "ok": True,
        "ret": {"history_pos": 5, "history_count": 5, "history_last": 0, "history_hint": "1/5",
                "edits": 0, "outside": 0, "clean": False, "saves": [7, 2]},
    }


def test_only_a_change_made_between_two_turns_counts_as_made_outside_the_script(monkeypatch):
    fl = SimpleNamespace(pos=3)
    monkeypatch.setattr(flmcp, "general", SimpleNamespace(
        getUndoHistoryPos=lambda: fl.pos, getUndoHistoryCount=lambda: fl.pos, getUndoHistoryLast=lambda: 0,
        getChangedFlag=lambda: 1,
    ))
    flmcp._look()
    edits, outside = flmcp._edits, flmcp._outside
    fl.pos += 1
    flmcp.OnIdle()
    assert (flmcp._edits, flmcp._outside) == (edits + 1, outside + 1)

    flmcp._own(lambda: vars(fl).update(pos=fl.pos + 1))
    flmcp.OnIdle()
    assert (flmcp._edits, flmcp._outside) == (edits + 2, outside + 1)

    monkeypatch.setattr(flmcp, "_send_event", lambda *_: None)
    monkeypatch.setattr(flmcp, "_INSTANCE", flmcp._INSTANCE)
    flmcp.OnProjectLoad(0)
    fl.pos = 9  # the next song's own history
    flmcp.OnIdle()
    assert (flmcp._edits, flmcp._outside) == (0, 0)
    fl.pos -= 1
    flmcp.OnIdle()
    assert (flmcp._edits, flmcp._outside) == (1, 1)


@pytest.mark.parametrize("knew, says, asked", [
    ([1, 3], [1, 3], True), ([1, 3], [1, 4], False), ([1, 3], [2, 3], False), ([1, 3], None, False), (None, None, False)])
def test_fl_is_asked_to_save_only_while_no_other_save_was_made_and_a_bridge_counts(monkeypatch, knew, says, asked):
    pressed = []
    for name, value in {
        "_ask_saves": lambda: says, "midi": SimpleNamespace(FPT_Save=92, PME_System=2, GT_All=16),
        "transport": SimpleNamespace(globalTransport=lambda *given: pressed.append(given)),
    }.items():
        monkeypatch.setattr(flmcp, name, value, raising=False)
    bound = {"id": 1, "op": "ctl.bound", "args": [flmcp._INSTANCE, EDITOR, "ctl.save", [knew]]}
    assert flmcp._dispatch(bound) == {"id": 1, "ok": True, "ret": asked}
    assert pressed == [(92, 1, 2, 16)] * asked


def _mixer(monkeypatch, tracks, answer="1 0"):
    """A mixer whose tracks hold the Bridge at these (track, slot) places. Returns the places the script looked at."""
    asked = []

    def valid(track, slot):
        asked.append((track, slot))
        return (track, slot) in tracks

    monkeypatch.setattr(flmcp, "mixer", SimpleNamespace(trackCount=lambda: 3, isTrackPluginValid=valid))
    monkeypatch.setattr(flmcp, "plugins", SimpleNamespace(
        getPluginName=lambda *_: flmcp.BRIDGE_PLUGIN_NAME, getName=lambda *_: answer))
    monkeypatch.setattr(flmcp, "_bridge_at", (-1, -1))
    return asked


def test_the_bridge_is_found_again_where_it_was_and_where_the_user_moves_it(monkeypatch):
    tracks = {(0, 4)}
    asked = _mixer(monkeypatch, tracks)
    assert (flmcp._find_bridge(), len(asked)) == ((0, 4), 5)
    asked.clear()
    assert (flmcp._find_bridge(), asked) == ((0, 4), [(0, 4)])
    tracks.clear()
    tracks.add((2, 1))
    assert flmcp._find_bridge() == (2, 1)
    tracks.clear()
    with pytest.raises(ValueError, match="no mixer track holds the FL MCP plugin"):
        flmcp._find_bridge()


@pytest.mark.parametrize("tracks, answer, says", [
    ({(0, 4)}, "7 2", [7, 2]), (set(), "7 2", None),
    *[({(0, 4)}, answer, None) for answer in ("", "FL MCP Bridge", "7", "7 2 1", "7 two", "7.0 2")],
])
def test_only_two_whole_numbers_say_what_was_heard(monkeypatch, tracks, answer, says):
    _mixer(monkeypatch, tracks, answer)
    assert ASK_SAVES() == says


def test_the_bridge_is_asked_only_when_a_request_needs_it(monkeypatch):
    """Looking for a missing Bridge takes ten calls a mixer track, and FL's own turns come many times a second."""
    asked = []
    monkeypatch.setattr(flmcp, "general", SimpleNamespace(
        getUndoHistoryPos=lambda: 3, getUndoHistoryCount=lambda: 3, getUndoHistoryLast=lambda: 0,
        getUndoLevelHint=lambda: "", getChangedFlag=lambda: 0))
    monkeypatch.setattr(flmcp, "_ask_saves", lambda: asked.append(1))
    flmcp.OnIdle()
    assert asked == []
    assert flmcp._undo_probe()["saves"] is None
    assert asked == [1]


def test_requests_are_answered_when_fl_fails_the_look(monkeypatch):
    served = []
    monkeypatch.setattr(flmcp, "general", SimpleNamespace(getChangedFlag=lambda: 0))
    monkeypatch.setattr(flmcp, "_serve_inbox", lambda: served.append(1))
    with pytest.raises(AttributeError):
        flmcp.OnIdle()
    assert served == [1]


def test_unknown_composite_op():
    result = flmcp._dispatch({"id": 10, "op": "state.does_not_exist"})
    assert result == {"id": 10, "ok": False, "err": "unknown composite op 'state.does_not_exist'"}


def test_set_mutes_sets_each_channel_explicitly_in_one_round_trip_and_reads_every_one_back(monkeypatch):
    muted = {0: False, 1: True, 2: False}
    sets = []

    def mute(index, value, use_global):
        sets.append((index, value))
        muted[index] = bool(value)

    monkeypatch.setattr(
        flmcp, "channels", SimpleNamespace(muteChannel=mute, isChannelMuted=lambda i, use_global: muted[i])
    )

    result = flmcp._dispatch(edit(13, "ctl.set_mutes", [[[0, 1], [1, 0]]]))

    assert result == {"id": 13, "ok": True, "ret": [[0, True], [1, False]]}
    assert sets == [(0, 1), (1, 0)] and muted[2] is False
    refused = flmcp._dispatch(edit(14, "ctl.set_mutes", [0, 1]))
    assert refused["ok"] is False and "pairs" in refused["err"]


class _FilteredRack:
    """FL's channel rack with a filter group active: without the global flag (FL API v33+
    useGlobalIndex) an index counts only the channels the group shows, so index 0 is
    whichever channel the group lists first."""

    def __init__(self, names: list[str], shown: list[int]) -> None:
        self.names, self.shown = names, shown
        self.muted = dict.fromkeys(range(len(names)), False)
        self.selected: int | None = None

    def _at(self, index: int, use_global: bool) -> int:
        return index if use_global else self.shown[index]

    def channelCount(self, globalCount=False):
        return len(self.names) if globalCount else len(self.shown)

    def getChannelName(self, index, useGlobalIndex=False):
        return self.names[self._at(index, useGlobalIndex)]

    def isChannelMuted(self, index, useGlobalIndex=False):
        return self.muted[self._at(index, useGlobalIndex)]

    def muteChannel(self, index, value=-1, useGlobalIndex=False):
        self.muted[self._at(index, useGlobalIndex)] = bool(value)

    def getChannelVolume(self, index, mode=False, useGlobalIndex=False):
        return 0.8

    def getChannelPan(self, index, useGlobalIndex=False):
        return 0.0

    def getTargetFxTrack(self, index, useGlobalIndex=False):
        return self._at(index, useGlobalIndex) + 10

    def selectOneChannel(self, index, useGlobalIndex=False):
        self.selected = self._at(index, useGlobalIndex)


def test_channels_are_fls_global_indices_whatever_filter_group_the_rack_shows(monkeypatch):
    """Lane A, 2026-11-04: with a filter group active, the controller's channel indices
    counted only that group's channels, so a write could land on the wrong channel."""
    rack = _FilteredRack(["Kick", "Snare", "Bass", "Piano"], shown=[2, 3])  # the group shows Bass, Piano
    monkeypatch.setattr(flmcp, "channels", rack)
    monkeypatch.setattr(flmcp, "general", quiet_history(getRecPPQ=lambda: 96))
    monkeypatch.setattr(flmcp, "mixer", SimpleNamespace(getCurrentTempo=lambda: 120.0, trackCount=lambda: 0))
    monkeypatch.setattr(flmcp, "transport", SimpleNamespace(isPlaying=lambda: False, getSongPos=lambda: 0.0))
    monkeypatch.setattr(flmcp, "patterns", SimpleNamespace(patternNumber=lambda: 1, patternCount=lambda: 1))

    snap = flmcp._dispatch({"id": 15, "op": "state.snapshot"})["ret"]
    assert [(c["idx"], c["name"], c["target_mixer_track"]) for c in snap["channels"]] == [
        (0, "Kick", 10), (1, "Snare", 11), (2, "Bass", 12), (3, "Piano", 13)
    ]
    monkeypatch.setattr(flmcp, "_find_bridge", lambda: (0, 8))
    monkeypatch.setattr(flmcp, "plugins", SimpleNamespace(getName=lambda *_: ""))
    target = {"pattern": None, "channel": 1, "name": None, "start": None, "saved": None}
    flmcp._dispatch(edit(16, "ctl.edit", ["a" * 32, "0" * 16, target]))
    assert rack.selected == 1  # Snare, which the group does not even show
    muted = flmcp._dispatch(edit(17, "ctl.set_mutes", [[[0, 1]]]))
    assert muted["ret"] == [[0, True]] and rack.muted == {0: True, 1: False, 2: False, 3: False}


def test_plugin_params_reads_a_plugins_parameters_in_one_round_trip(monkeypatch):
    """params(): one request answers every parameter's name, value and display text."""
    names = ["Cutoff", "Resonance", "Cutoff env"]

    def shown(param, index, slot, flag):
        if param == 2:
            raise TypeError("this plugin gives no display text")
        return f"{param * 10}%"

    monkeypatch.setattr(
        flmcp,
        "plugins",
        SimpleNamespace(
            getParamCount=lambda index, slot, flag: len(names),
            getParamName=lambda param, index, slot, flag: names[param],
            getParamValue=lambda param, index, slot, flag: param / 4,
            getParamValueString=shown,
        ),
    )

    def ask(args):
        return flmcp._dispatch({"id": 21, "op": "state.plugin_params", "args": args})

    assert ask([3, -1, None, 500])["ret"] == [
        [0, "Cutoff", 0.0, "0%"],
        [1, "Resonance", 0.25, "10%"],
        [2, "Cutoff env", 0.5, None],
    ]
    assert [row[0] for row in ask([3, -1, "CUTOFF", 500])["ret"]] == [0, 2]
    assert [row[0] for row in ask([3, -1, None, 1])["ret"]] == [0]
    assert ask([3, -1])["ok"] is False


def test_ctl_hello_answers_the_same_fields_the_wire_pushes(monkeypatch):
    versions = (26, 1, 5, 5384, "Producer Edition")
    monkeypatch.setattr(flmcp, "ui", SimpleNamespace(getVersion=lambda mode=4: versions[mode]))
    monkeypatch.setattr(flmcp, "general", quiet_history(getRecPPQ=lambda: 96))
    monkeypatch.setattr(flmcp, "mixer", SimpleNamespace(getCurrentTempo=lambda: 120.0))
    response = flmcp._dispatch({"id": 904, "op": "ctl.hello"})
    assert response["ok"] is True
    assert set(response["ret"]) >= {"script_ver", "fl_ver", "ppq"}
    assert response["ret"]["fl_version"] == [26, 1, 5, 5384]
    assert response["ret"]["controller_id"] == flmcp._INSTANCE


def test_the_script_says_how_long_ago_fl_loaded_it_and_opening_a_song_is_no_load(monkeypatch):
    monkeypatch.setattr(flmcp, "ui", SimpleNamespace(getVersion=lambda mode=4: 26))
    monkeypatch.setattr(flmcp, "general", quiet_history(getRecPPQ=lambda: 96))
    monkeypatch.setattr(flmcp, "mixer", SimpleNamespace(getCurrentTempo=lambda: 120.0))
    monkeypatch.setattr(flmcp, "midi", SimpleNamespace(PL_Start=0, PL_LoadOk=100))
    monkeypatch.setattr(flmcp, "_send_frames", lambda *_, **__: None)
    now = flmcp._LOADED + 7.25
    monkeypatch.setattr(flmcp, "time", SimpleNamespace(monotonic=lambda: now, time=lambda: 0.0))
    flmcp.OnProjectLoad(0)
    flmcp.OnProjectLoad(100)
    assert flmcp._dispatch({"id": 1, "op": "ctl.hello"})["ret"]["loaded_for"] == pytest.approx(7.25)


def test_bound_request_only_reaches_the_controller_that_answered(monkeypatch):
    called = []
    monkeypatch.setitem(flmcp.COMPOSITE_OPS, "ctl.save", lambda *_: called.append("save"))
    request = {"id": 122, "op": "ctl.bound", "args": [flmcp._INSTANCE, EDITOR, "ctl.save", []]}
    assert flmcp._dispatch(request)["ok"]
    # Same version and PID, new controller. A pending command cannot follow it.
    monkeypatch.setattr(flmcp, "_INSTANCE", "another-instance")
    assert flmcp._dispatch(request) is None
    assert called == ["save"]


def test_saves_only_reach_the_load_that_accepted_them(monkeypatch):
    """Compare real dispatch with a small queue model for all 7**6 event histories."""
    actual = []
    monkeypatch.setattr(flmcp, "_INSTANCE", None)
    monkeypatch.setattr(flmcp, "_inbox", [])
    monkeypatch.setattr(flmcp, "_deferred_ops", [])
    monkeypatch.setattr(flmcp, "_reassembler", None)
    monkeypatch.setattr(flmcp, "_jobs", {"current": None, "last": None, "seq": 1})
    monkeypatch.setattr(flmcp, "midi", SimpleNamespace(PL_LoadOk=100))
    monkeypatch.setattr(flmcp, "_hello_fields", lambda: {})
    monkeypatch.setattr(flmcp, "_send_event", lambda *_: None)
    monkeypatch.setattr(flmcp, "_send_response", lambda *_: None)
    monkeypatch.setattr(flmcp, "os", SimpleNamespace(urandom=lambda n: generation.to_bytes(n, "big")))
    monkeypatch.setitem(flmcp.COMPOSITE_OPS, "ctl.save", lambda args, _: actual.append(args[0]))

    loads = {"start": 0, "loaded": 100, "failed": 101}
    for trace in product((*loads, "original", "current", "unbound", "idle"), repeat=6):
        generation, active = 1, True
        flmcp._INSTANCE = f"{generation:032x}"
        expected, pending = [], []
        actual.clear()
        for index, event in enumerate((*trace, "idle")):
            if event in loads:
                pending.clear()
                active = event == "loaded"
                generation += active
                flmcp.OnProjectLoad(loads[event])
                flmcp._hold = EDITOR
                assert (f"{generation:032x}" if active else None) == flmcp._INSTANCE
            elif event == "idle":
                expected.extend(pending)
                pending.clear()
                flmcp.OnIdle()
                assert actual == expected, trace
            else:
                request = {"id": index, "op": "ctl.save", "args": [index]}
                if event != "unbound":
                    target = 1 if event == "original" else generation
                    if active and target == generation:
                        pending.append(index)
                    request.update(op="ctl.bound", args=[f"{target:032x}", EDITOR, "ctl.save", [index]])
                flmcp._inbox.append(("run", request, 0))


@pytest.mark.parametrize("status", [0, 100, 101])
def test_project_change_discards_old_saves_deferred_writes_and_jobs(monkeypatch, status):
    calls = []
    monkeypatch.setattr(flmcp, "_INSTANCE", "1" * 32)
    monkeypatch.setattr(flmcp, "_inbox", [])
    monkeypatch.setattr(flmcp, "_deferred_ops", [])
    monkeypatch.setattr(flmcp, "_jobs", {"current": None, "last": None, "seq": 1})
    monkeypatch.setattr(flmcp, "midi", SimpleNamespace(PL_LoadOk=100))
    monkeypatch.setattr(flmcp, "_hello_fields", lambda: {})
    monkeypatch.setitem(flmcp.COMPOSITE_OPS, "ctl.save", lambda *_: calls.append("save"))
    monkeypatch.setattr(flmcp, "_job_step", lambda *_: calls.append("job"))

    def assign():
        calls.append("edit")
        raise RuntimeError("operation unsafe at current time")

    monkeypatch.setitem(flmcp.ALLOWED, "mixer", SimpleNamespace(setTrackVolume=assign))
    edit = {"id": 42, "op": "ctl.bound", "args": [flmcp._INSTANCE, EDITOR, "mixer.setTrackVolume", []]}
    save = {"id": 43, "op": "ctl.bound", "args": [flmcp._INSTANCE, EDITOR, "ctl.save", []]}
    assert flmcp._dispatch(edit) is None and flmcp._deferred_ops
    flmcp._jobs["current"] = {"phase": "prepare"}
    for event in _request_frames(save):
        flmcp.OnSysEx(event)
    flmcp.OnProjectLoad(status)
    flmcp.OnIdle()
    assert calls == ["edit"]
    assert not flmcp._deferred_ops and not flmcp._jobs["current"]
    assert flmcp._dispatch(save) is None
    assert calls == ["edit"]
    assert bool(flmcp._INSTANCE) == (status == 100)
    fresh = {**save, "args": [flmcp._INSTANCE, EDITOR, "ctl.save", []]}
    if status == 100:
        assert flmcp._dispatch(fresh)["err"] == flmcp.NOT_THE_EDITOR, "the last song's hold reached this one"
        flmcp._hold = EDITOR
    flmcp._dispatch(fresh)
    assert calls == (["edit", "save"] if status == 100 else ["edit"])


@pytest.mark.parametrize("lost_id", [1, 2])
def test_deferred_reply_loss_does_not_requeue_any_completed_edit(monkeypatch, lost_id):
    calls, replies, ticks = [], [], []
    monkeypatch.setattr(flmcp, "_deferred_ops", [])
    monkeypatch.setattr(flmcp, "_inbox", [])
    monkeypatch.setattr(flmcp, "_job_tick", lambda: ticks.append(1))

    def reply(response):
        replies.append(response["id"])
        if response["id"] == lost_id:
            raise RuntimeError("MIDI out disconnected")

    def applies(index):
        if not ticks:
            raise RuntimeError("Operation unsafe at current time")
        calls.append(index)

    monkeypatch.setitem(flmcp.ALLOWED, "mixer", SimpleNamespace(setTrackVolume=applies))
    monkeypatch.setattr(flmcp, "_send_response", reply)
    for index in (1, 2):
        assert flmcp._dispatch(edit(index, "mixer.setTrackVolume", [index])) is None
    for _ in range(4):
        flmcp.OnIdle()
    assert calls == replies == [1, 2]
    assert len(ticks) == 4 and not flmcp._deferred_ops


def test_deferred_retry_revalidates_original_bound_recipient(monkeypatch):
    monkeypatch.setattr(flmcp, "_deferred_ops", [])
    monkeypatch.setattr(flmcp, "_INSTANCE", "a" * 32)
    calls = []

    def edit():
        calls.append(flmcp._INSTANCE)
        raise RuntimeError("Operation unsafe at current time")

    monkeypatch.setitem(flmcp.ALLOWED, "mixer", SimpleNamespace(setTrackVolume=edit))
    assert flmcp._dispatch({"id": 1, "op": "ctl.bound", "args": ["a" * 32, EDITOR, "mixer.setTrackVolume", []]}) is None
    monkeypatch.setattr(flmcp, "_INSTANCE", "b" * 32)
    flmcp._retry_deferred_ops()
    assert calls == ["a" * 32]
    assert not flmcp._deferred_ops
