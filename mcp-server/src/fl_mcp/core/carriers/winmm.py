"""The loopMIDI ports through Windows' own MIDI calls.

python-rtmidi asks Windows to call it back for each message, and its close_port then waits for a callback
that is waiting for it: the whole process stops for good. Here Windows is asked to call nothing. It fills
buffers, ``read`` looks whether the next one is full, and closing has nothing to wait for.
"""

from __future__ import annotations

import ctypes
import time
from collections.abc import Callable
from typing import Any

from fl_mcp.core.carriers.wire import ControlUnavailable, PortFailed
from fl_mcp.fl_scripts.flmcp_codec import MAX_FRAME_BYTES

BUFFERS = 1024  # frames Windows can hold while Python is busy elsewhere
SEND_SECONDS = 5.0
_DONE = 1  # MHDR_DONE: Windows is finished with this buffer
_STILL_PLAYING = 65  # MIDIERR_STILLPLAYING


class Header(ctypes.Structure):
    """MIDIHDR"""

    _layout_, _pack_ = "ms", 1
    _fields_ = (
        ("data", ctypes.c_void_p), ("length", ctypes.c_uint32), ("recorded", ctypes.c_uint32),
        ("user", ctypes.c_size_t), ("flags", ctypes.c_uint32), ("next", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t), ("offset", ctypes.c_uint32), ("more", ctypes.c_size_t * 8),
    )


class _InCaps(ctypes.Structure):
    """MIDIINCAPSW"""

    _layout_, _pack_ = "ms", 1
    _fields_ = (
        ("maker", ctypes.c_uint16), ("product", ctypes.c_uint16), ("version", ctypes.c_uint32),
        ("name", ctypes.c_wchar * 32), ("support", ctypes.c_uint32),
    )


class _OutCaps(ctypes.Structure):
    """MIDIOUTCAPSW"""

    _layout_, _pack_ = "ms", 1
    _fields_ = (
        ("maker", ctypes.c_uint16), ("product", ctypes.c_uint16), ("version", ctypes.c_uint32),
        ("name", ctypes.c_wchar * 32), ("technology", ctypes.c_uint16), ("voices", ctypes.c_uint16),
        ("notes", ctypes.c_uint16), ("channels", ctypes.c_uint16), ("support", ctypes.c_uint32),
    )


def _winmm() -> Any:
    dll = ctypes.WinDLL("winmm")
    handle, header, size = ctypes.c_void_p, ctypes.POINTER(Header), ctypes.c_uint32
    for way in ("In", "Out"):
        getattr(dll, f"midi{way}Open").argtypes = (ctypes.POINTER(handle), size, ctypes.c_size_t, ctypes.c_size_t, size)
        getattr(dll, f"midi{way}GetDevCapsW").argtypes = (ctypes.c_size_t, ctypes.c_void_p, size)
        for name in ("PrepareHeader", "UnprepareHeader"):
            getattr(dll, f"midi{way}{name}").argtypes = (handle, header, size)
        getattr(dll, f"midi{way}Close").argtypes = (handle,)
    dll.midiInAddBuffer.argtypes = dll.midiOutLongMsg.argtypes = (handle, header, size)
    dll.midiInStart.argtypes = dll.midiInReset.argtypes = (handle,)
    return dll


def _number(name: str, count: int, caps: Callable[[int, Any, int], int], kind: type[ctypes.Structure]) -> int:
    """The number of the one port that IS ``name``. Never guess between two."""
    names = []
    for number in range(count):
        found = kind()
        caps(number, ctypes.byref(found), ctypes.sizeof(found))
        names.append(found.name)
    if names.count(name) == 1:
        return names.index(name)
    problem = "is listed more than once" if name in names else "is missing"
    raise ControlUnavailable(
        f"loopMIDI port {name!r} {problem}. Run loopMIDI in this user session with exactly one "
        f"'FLMCP Req' and one 'FLMCP Res' port, then rerun fl-mcp-doctor. Available ports: {names or 'none'}."
    )


def _header(size: int, data: bytes = b"") -> tuple[Header, Any]:
    memory = ctypes.create_string_buffer(data, size)
    return Header(data=ctypes.addressof(memory), length=size), memory


# A failed unprepare leaves Windows free to use both the header and its data
# even after close fails. Keep only those buffers alive for the process lifetime.
_unreturned: list[tuple[Header, Any]] = []


class WindowsPorts:
    """The request port, opened to send, and the response port, opened to read."""

    def __init__(self, request_port: str, response_port: str) -> None:
        self._mm = mm = _winmm()
        self._out, self._in = ctypes.c_void_p(), ctypes.c_void_p()
        self._buffers: list[tuple[Header, Any]] = []
        self._unsent: list[tuple[Header, Any]] = []  # Windows may still read these
        self._next = 0
        try:
            number = _number(request_port, mm.midiOutGetNumDevs(), mm.midiOutGetDevCapsW, _OutCaps)
            self._call("midiOutOpen", ctypes.byref(self._out), number, 0, 0, 0)
            number = _number(response_port, mm.midiInGetNumDevs(), mm.midiInGetDevCapsW, _InCaps)
            self._call("midiInOpen", ctypes.byref(self._in), number, 0, 0, 0)
            for _ in range(BUFFERS):
                buffer = _header(2 * MAX_FRAME_BYTES)
                self._call("midiInPrepareHeader", self._in, buffer[0], ctypes.sizeof(Header))
                self._buffers.append(buffer)
                self._call("midiInAddBuffer", self._in, buffer[0], ctypes.sizeof(Header))
            self._call("midiInStart", self._in)
        except PortFailed as exc:
            self.close()
            raise ControlUnavailable(f"could not open the loopMIDI ports: {exc}") from exc
        except ControlUnavailable:
            self.close()
            raise

    def _call(self, name: str, *args: Any) -> None:
        if code := getattr(self._mm, name)(*args):
            raise PortFailed(f"{name} failed with Windows MIDI error {code}")

    def read(self) -> bytes | None:
        """The next message, if one has arrived."""
        header, memory = self._buffers[self._next]
        if not header.flags & _DONE:
            return None
        message = memory.raw[: header.recorded]
        self._call("midiInAddBuffer", self._in, header, ctypes.sizeof(Header))
        self._next = (self._next + 1) % BUFFERS
        return message

    def send(self, message: bytes, deadline: float | None = None) -> None:
        buffer = header, _ = _header(len(message), message)
        size, until = ctypes.sizeof(Header), time.monotonic() + SEND_SECONDS
        if deadline is not None:
            until = min(until, deadline)
        self._call("midiOutPrepareHeader", self._out, header, size)
        self._unsent.append(buffer)
        self._call("midiOutLongMsg", self._out, header, size)
        while (code := self._mm.midiOutUnprepareHeader(self._out, header, size)) == _STILL_PLAYING:
            remaining = until - time.monotonic()
            if remaining <= 0:
                raise PortFailed("Windows still held the message at the send deadline")
            time.sleep(min(0.001, remaining))
        if code:
            raise PortFailed(f"midiOutUnprepareHeader failed with Windows MIDI error {code}")
        self._unsent.pop()

    def close(self) -> None:
        """Reclaim every buffer once, without waiting or resetting other MIDI output."""
        if self._in:
            self._mm.midiInReset(self._in)
            for buffer in self._buffers:
                if self._mm.midiInUnprepareHeader(self._in, buffer[0], ctypes.sizeof(Header)):
                    _unreturned.append(buffer)
            self._mm.midiInClose(self._in)
        if self._out:
            for buffer in self._unsent:
                if self._mm.midiOutUnprepareHeader(self._out, buffer[0], ctypes.sizeof(Header)):
                    _unreturned.append(buffer)
            self._mm.midiOutClose(self._out)
