"""The loopMIDI ports through Windows' MIDI calls, against a stand-in for winmm.dll. The live suite uses the real one."""

from __future__ import annotations

import ctypes
import weakref
from types import SimpleNamespace

import pytest

from fl_mcp.core.carriers import winmm, wire
from fl_mcp.errors import ToolError
from fl_mcp.fl_scripts.flmcp_codec import (
    TYPE_REQUEST,
    TYPE_RESPONSE,
    Reassembler,
    decode_frame,
    encode_message,
)
from fl_mcp.session.link import HELLO_PROBE_SECONDS

NAMES = {"Out": ["Microsoft GS Wavetable Synth", "FLMCP Req", "FLMCP Res"], "In": ["FLMCP Req", "FLMCP Res"]}
HELLO = {"script_ver": "0.2.1", "fl_ver": "Trial v26.1.6", "ppq": 96}


class FakeWinmm:
    """Fills the buffers in the order it was given them, as Windows does, and answers what the controller would."""

    def __init__(self, names=NAMES, fail=None, playing=False):
        self.names, self.fail, self.playing = names, fail, playing
        self.calls, self.free, self.answer = [], [], Reassembler()

    def __getattr__(self, name):
        def call(*args):
            self.calls.append((name, *args))
            answer = getattr(type(self), f"on_{name}", lambda *_: 0)
            return 6 if name == self.fail else answer(self, *args)
        return call

    def on_midiInGetNumDevs(self):
        return len(self.names["In"])

    def on_midiOutGetNumDevs(self):
        return len(self.names["Out"])

    def on_midiInGetDevCapsW(self, number, caps, size):
        caps._obj.name = self.names["In"][number]
        return 0

    def on_midiOutGetDevCapsW(self, number, caps, size):
        caps._obj.name = self.names["Out"][number]
        return 0

    def on_midiInOpen(self, handle, *_):
        handle._obj.value = 11
        return 0

    def on_midiOutOpen(self, handle, *_):
        handle._obj.value = 22
        return 0

    def on_midiInAddBuffer(self, handle, header, size):
        header.flags = 0
        self.free.append(header)
        return 0

    def on_midiOutLongMsg(self, handle, header, size):
        frame = ctypes.string_at(header.data, header.length)
        kind, payload = decode_frame(frame)
        assert kind in (TYPE_REQUEST, 4)
        if request := self.answer.feed(kind, payload):
            ret = HELLO if request["op"] == "ctl.hello" else request["args"]
            reply = {"id": request["id"], "ok": True, "ret": ret}
            for one in encode_message(TYPE_RESPONSE, reply):
                self.deliver(one)
        return 0

    def on_midiOutUnprepareHeader(self, handle, header, size):
        return winmm._STILL_PLAYING if self.playing else 0

    def deliver(self, frame):
        header = self.free.pop(0)
        ctypes.memmove(header.data, frame, len(frame))
        header.recorded, header.flags = len(frame), winmm._DONE

    def named(self, name):
        return [args for called, *args in self.calls if called == name]


@pytest.fixture
def windows(monkeypatch):
    opened = []

    def start(**how):
        dll = FakeWinmm(**how)
        monkeypatch.setattr(winmm, "_winmm", lambda: dll)
        opened.append(wire.windows_midi_control())
        return dll, opened[-1]

    monkeypatch.setattr(wire, "fl_pids", lambda: [])
    yield start
    for control in opened:
        control.close()


def test_replies_longer_than_every_buffer_arrive_whole(windows, monkeypatch):
    monkeypatch.setattr(winmm, "BUFFERS", 40)
    dll, control = windows()
    for size in (1, 6000, 1, 6000, 6000):  # 30 frames each: past the last buffer and round again
        assert control.send_request("echo", ["x" * size]).ret == ["x" * size]
    assert control.dropped_frames == control.orphan_replies == 0


def test_the_controller_is_asked_for_the_hello_it_sent_before_this_process_opened_the_ports(windows):
    _dll, control = windows()
    assert control.await_hello(timeout=2.0).fl_ver == "Trial v26.1.6"
    assert control.is_live()


def test_windows_is_never_asked_to_call_back(windows):
    dll, _control = windows()
    (_, number, callback, _, flags), = dll.named("midiInOpen")
    assert (number, callback, flags) == (1, 0, 0)
    assert dll.named("midiOutOpen")[0][1] == 1


def test_closing_takes_every_buffer_back_before_the_port_goes(windows):
    dll, control = windows()
    control.close()
    ends = [name for name, *_ in dll.calls if name.startswith("midiIn")][-winmm.BUFFERS - 2:]
    assert ends == ["midiInReset", *["midiInUnprepareHeader"] * winmm.BUFFERS, "midiInClose"]
    assert len(dll.named("midiOutClose")) == 1 and not control._reader.is_alive()


@pytest.mark.parametrize(("names", "problem"), [
    (["FLMCP Request", "FLMCP Req 1"], "'FLMCP Req' is missing"), (["FLMCP Req", "FLMCP Req"], "more than once"),
])
def test_a_missing_or_ambiguous_port_is_refused(windows, names, problem):
    with pytest.raises(wire.ControlUnavailable, match=problem):
        windows(names={"Out": names, "In": ["FLMCP Res"]})


@pytest.mark.parametrize("fail", ["midiOutOpen", "midiInOpen", "midiInPrepareHeader", "midiInAddBuffer", "midiInStart"])
def test_a_port_that_does_not_open_leaves_nothing_open(monkeypatch, fail):
    dll = FakeWinmm(fail=fail)
    monkeypatch.setattr(winmm, "_winmm", lambda: dll)
    with pytest.raises(wire.ControlUnavailable, match=f"{fail} failed with Windows MIDI error 6"):
        wire.windows_midi_control()
    assert len(dll.named("midiOutClose")) == (fail != "midiOutOpen")
    assert len(dll.named("midiInClose")) == (fail not in ("midiOutOpen", "midiInOpen"))


def test_a_send_windows_never_finishes_ends_in_time(windows, monkeypatch):
    monkeypatch.setattr(winmm, "SEND_SECONDS", 0.02)
    dll, control = windows(playing=True)
    with pytest.raises(ToolError, match="failed during transmission") as refused:
        control.send_request("ping")
    assert refused.value.retryable is False
    assert len(control._ports._unsent) == 1  # Windows may still read it
    dll.playing = False
    assert control.send_request("ping").ok


@pytest.mark.parametrize("stuck", [True, False], ids=["hello", "partial edit"])
def test_transmission_spends_only_the_request_budget(windows, monkeypatch, stuck):
    dll, control = windows(playing=stuck)
    now = 0.0

    def advance(seconds):
        nonlocal now
        now += seconds

    def finish(*args):
        advance(HELLO_PROBE_SECONDS)
        return 0

    monkeypatch.setattr(winmm, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    monkeypatch.setattr(wire, "time", SimpleNamespace(monotonic=lambda: now, sleep=wire.time.sleep))
    if not stuck:
        dll.midiOutUnprepareHeader = finish
    with pytest.raises(ToolError) as failed:
        if stuck:
            control.await_hello(timeout=HELLO_PROBE_SECONDS)
        else:
            control.send_request("ctl.bound", ["x" * 900], timeout=HELLO_PROBE_SECONDS)
    assert not failed.value.retryable and not control._pending
    assert len(dll.named("midiOutLongMsg")) == 1
    assert now == pytest.approx(HELLO_PROBE_SECONDS)


@pytest.mark.parametrize("playing", [True, False], ids=["still queued", "returned before close"])
def test_closing_a_timed_out_send_keeps_the_buffer_until_windows_returns_it(monkeypatch, playing):
    dll = FakeWinmm(playing=True)
    monkeypatch.setattr(winmm, "_winmm", lambda: dll)
    monkeypatch.setattr(winmm, "SEND_SECONDS", 0)
    ports = winmm.WindowsPorts("FLMCP Req", "FLMCP Res")
    dll.midiOutClose = lambda handle: winmm._STILL_PLAYING if dll.playing else 0
    with pytest.raises(wire.PortFailed):
        ports.send(encode_message(TYPE_REQUEST, {"id": 1, "op": "ping", "args": []})[0])
    memory = weakref.ref(ports._unsent[0][1])
    dll.playing = playing
    dll.calls.clear()
    ports.close()
    del ports
    assert (memory() is not None) == playing
    assert len(dll.named("midiOutUnprepareHeader")) == 1 and not dll.named("midiOutReset")


@pytest.mark.parametrize("held", [True, False], ids=["still queued", "returned"])
def test_closing_keeps_the_input_buffers_windows_can_still_fill(monkeypatch, held):
    dll = FakeWinmm(fail="midiInUnprepareHeader" if held else None)
    monkeypatch.setattr(winmm, "_winmm", lambda: dll)
    monkeypatch.setattr(winmm, "_unreturned", [])
    ports = winmm.WindowsPorts("FLMCP Req", "FLMCP Res")
    memory = [weakref.ref(one) for _, one in ports._buffers]
    ports.close()
    del ports
    assert [one() is not None for one in memory] == [held] * winmm.BUFFERS


def test_a_port_that_goes_away_only_costs_the_replies(windows, caplog):
    dll, control = windows()
    dll.fail = "midiInAddBuffer"
    with pytest.raises(ToolError) as lost:
        control.send_request("echo", ["x" * 900], timeout=0.2)
    assert lost.value.category == "control_plane_unavailable"
    assert "reading the MIDI port failed" in caplog.text
