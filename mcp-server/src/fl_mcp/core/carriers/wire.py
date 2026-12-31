"""The MIDI carrier: server-hosted virtual ports + SysEx correlation, the
control plane to the in-FL controller script.

The codec (framing/chunking/reassembly) is ``fl_mcp.fl_scripts.flmcp_codec``,
the frozen module the controller script embeds byte-for-byte, shipped in this
package beside that script.

NO module-level singleton: MidiControl wraps a process-unique resource
(duplicate virtual ports show FL duplicate devices and silently split
traffic), and uniqueness is owned by the ONE caller that constructs it -
``session.create_session()`` in production, the e2e fixture in tests.

Ordering rule: FL Studio starts first, then these ports hot-plug into the
running host.

This plane has its own consumer and its own id space (the controller script
correlates in memory; there is no on-disk ledger), so it satisfies the
Carrier contract directly rather than joining the spool Transport.
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Protocol

from pydantic import ValidationError

from fl_mcp.errors import (
    IF_AN_EDIT,
    ToolError,
    control_outcome_unknown,
    control_plane_busy,
    control_plane_unavailable,
    several_fl_studios,
)
from fl_mcp.fl.process import fl_pids, pid_alive
from fl_mcp.fl_scripts.flmcp_codec import (
    TYPE_CHUNK,
    TYPE_REQUEST,
    TYPE_RESPONSE,
    FrameError,
    Reassembler,
    decode_frame,
    encode_message,
)
from fl_mcp.schemas import ControlRequest, ControlResponse, HelloEvent

log = logging.getLogger(__name__)

REQ_PORT_NAME = "FLMCP Req"  # server -> FL (FL sees it as a MIDI input source)
RES_PORT_NAME = "FLMCP Res"  # FL -> server (FL sees it as a MIDI output dest)

EVENT_BUFFER_SIZE = 256
QUEUED_FRAMES = 2 * Reassembler.MAX_CHUNKS  # room for the longest reply while Python is busy elsewhere
READ_SECONDS = 0.001  # between looks at the queue while a reply is due
IDLE_SECONDS = 0.1  # and while none is


class ControlUnavailable(RuntimeError):
    """The MIDI ports could not be opened."""


class PortFailed(RuntimeError):
    """An open MIDI port refused a call."""


class Ports(Protocol):
    """An open pair of ports. ``read`` never waits, and ``close`` never waits for a message: see winmm.py."""

    def read(self) -> bytes | None: ...

    def send(self, message: bytes, deadline: float | None = None) -> None: ...

    def close(self) -> None: ...


class VirtualPorts:
    """The pair this process hosts on a Mac, through python-rtmidi. Never give rtmidi a Python callback: its
    close_port waits, holding Python's lock, for a callback that needs that lock."""

    def __init__(self, request_port: str = REQ_PORT_NAME, response_port: str = RES_PORT_NAME) -> None:
        # Imported here, not at module top, so the substitution seam tests use
        # (a fake ``rtmidi`` in sys.modules) binds at construction time, and a
        # missing dependency surfaces as ControlUnavailable - the contract -
        # rather than making this module unimportable.
        try:
            import rtmidi
        except ImportError as exc:
            raise ControlUnavailable("python-rtmidi is not installed; the MIDI control plane is unavailable") from exc

        self._error = rtmidi.RtMidiError
        self._open: list[Any] = []
        try:
            self._out = rtmidi.MidiOut()
            self._open.append(self._out)
            self._out.open_virtual_port(request_port)
            self._in = rtmidi.MidiIn(queue_size_limit=QUEUED_FRAMES)
            self._open.append(self._in)
            self._in.ignore_types(sysex=False)  # rtmidi drops SysEx by default
            self._in.open_virtual_port(response_port)
        except rtmidi.RtMidiError as exc:
            self.close()
            raise ControlUnavailable(f"could not open virtual MIDI ports: {exc}") from exc

    def read(self) -> bytes | None:
        message = self._in.get_message()
        return bytes(message[0]) if message else None

    def send(self, message: bytes, deadline: float | None = None) -> None:
        try:
            self._out.send_message(list(message))
        except self._error as exc:
            raise PortFailed(str(exc)) from exc

    def close(self) -> None:
        for port in reversed(self._open):
            # Best-effort teardown: a port that fails to close is already gone.
            with contextlib.suppress(self._error):
                port.close_port()


@dataclass(slots=True)
class _Pending:
    op: str
    deadline: float | None
    ready: threading.Event = field(default_factory=threading.Event)
    reply: ControlResponse | None = None


class MidiControl:
    """Owns the virtual ports and request/response correlation, in the Carrier
    shape (send / await_response / is_live). ``send_request`` composes the two
    halves serialized - the single-writer FL model: a response is never
    mismatched to the wrong request."""

    def __init__(self, open_ports: Callable[[], Ports] = VirtualPorts, *, announces_hello: bool = True) -> None:
        # loopMIDI can deliver replies from a previous process after reopen.
        # Independent starting points avoid reusing its first request numbers.
        self._ids = itertools.count(secrets.randbits(48) + 1)
        self._call_lock = threading.Lock()  # serializes send_request round trips
        self._lock = threading.Lock()  # port writes
        self._state_lock = threading.Lock()  # pending/responses/events across the reader & worker threads
        self._pending: dict[int, _Pending] = {}
        self._closed = False
        self._due = threading.Event()  # a reply is due, or this wire closed: the reader looks at once
        self._reader = threading.Thread(target=self._read, name="fl-mcp-midi", daemon=True)
        self.orphan_replies = 0
        self.duplicate_replies = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=EVENT_BUFFER_SIZE)
        self._reassembler = Reassembler()
        self._dropped_frames = 0
        self._hello: HelloEvent | None = None
        self._hello_event = threading.Event()
        # Provisioned ports (Windows loopMIDI) exist before and after FL: the
        # controller's OnInit hello went out when FL bound them at startup,
        # usually before this process opened them, so hello must be asked for.
        self.announces_hello = announces_hello

        self._pid: int | None = None  # the FL this wire addresses
        self._ports = open_ports()
        self._reader.start()

    # -- the Carrier contract ---------------------------------------------------

    def is_live(self) -> bool:
        """A controller announced itself on these ports; without a hello the
        wire is plugged in but nobody is listening."""
        return self._hello is not None

    def hold(self, pid: int) -> None:
        """Address this FL and no other."""
        self._pid = pid

    def announced_controller(self, pid: int) -> str | None:
        """A candidate only. A fresh reply still has to name this load of the script."""
        with self._state_lock:
            hello = self._hello
            return hello.controller_id if hello is not None and hello.fl_pid == pid else None

    def target_pid(self) -> int | None:
        """A direct wire broadcasts, so it addresses one FL: the first it sent to, while that one runs."""
        if self._pid is not None and pid_alive(self._pid):
            return self._pid
        pids = fl_pids()
        return pids[0] if len(pids) == 1 else None

    def send(self, cmd: ControlRequest) -> None:
        """Frame and transmit one request, without waiting."""
        self._send(cmd, deadline=None)

    @contextlib.contextmanager
    def _sending(self, op: str, deadline: float | None) -> Iterator[None]:
        # Staged sends also use this lock. A queued call cannot reserve a
        # second timeout window or transmit once its budget is spent.
        remaining = -1.0 if deadline is None else max(0.0, deadline - time.monotonic())
        if not self._lock.acquire(timeout=remaining):
            raise control_plane_busy(op, remaining)
        try:
            yield
        finally:
            self._lock.release()

    def _send(self, cmd: ControlRequest, deadline: float | None) -> None:
        with self._sending(cmd.op, deadline):
            with self._state_lock:
                if self._closed:
                    raise control_plane_unavailable(cmd.op, 0)
                if cmd.id in self._pending:
                    raise control_plane_busy(cmd.op, 0)
                if deadline is not None:
                    cmd.wait = deadline - time.monotonic()
                    if cmd.wait <= 0:
                        raise control_plane_busy(cmd.op, 0)  # nothing sent
                self._pending[cmd.id] = _Pending(cmd.op, deadline)
            self._due.set()
            sent = False
            try:
                for frame in encode_message(TYPE_REQUEST, cmd.model_dump(), msg_id=cmd.id):
                    if deadline is not None and time.monotonic() >= deadline:
                        raise control_outcome_unknown()
                    self._ports.send(frame, deadline)
                sent = True
            except PortFailed as exc:
                raise ToolError(
                    "control_plane_unavailable", "The MIDI port failed during transmission.",
                    f"Reconnect. {IF_AN_EDIT}",
                ) from exc
            finally:
                if not sent:
                    with self._state_lock:
                        self._pending.pop(cmd.id, None)

    def await_response(self, cmd_id: int, timeout: float) -> ControlResponse:
        """A reply wins by its arrival time, even if the caller resumes late."""
        with self._state_lock:
            slot = self._pending[cmd_id]
            if slot.deadline is None:  # standalone send/await pair
                slot.deadline = time.monotonic() + timeout
        try:
            slot.ready.wait(max(0.0, slot.deadline - time.monotonic()))
        finally:
            with self._state_lock:
                self._pending.pop(cmd_id, None)
        if slot.reply is not None:
            return slot.reply
        if slot.op == "ctl.bound":  # may contain a mutation, even after disconnect
            raise control_outcome_unknown()
        if self._closed or self._hello is None:
            raise control_plane_unavailable(slot.op, timeout)
        log.warning("no response to %r within %gs after controller hello", slot.op, timeout)
        raise ToolError(
            "control_plane_unavailable",
            "FL Studio answered earlier but this request timed out.",
            f"Close any open dialog. {IF_AN_EDIT}",
        )

    # -- the serialized round trip ----------------------------------------------

    def send_request(
        self,
        op: str,
        args: list[Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        timeout: float = 2.0,
        pid: int | None = None,
    ) -> ControlResponse:
        """One correlated round trip to the controller script.

        ``pid`` addresses one FL among many on the shared broadcast wire; None
        reaches every attached controller (fine when only one is).

        The call lock is acquired with a bound, not held open: the wire is a
        single serialization point shared by every session through the broker,
        so an op that FL parks (waiting its full timeout) must not let another
        session's calls queue behind it without limit. A caller that cannot get
        the wire within its own timeout fails fast and retryably instead of
        stacking into the multi-minute hang seen in the first live match."""
        deadline = time.monotonic() + timeout
        if pid is None:
            pid = self.target_pid()
            if pid is None and len(fl_pids()) > 1:
                raise several_fl_studios()
            self._pid = pid or self._pid
            pid = self._pid
        if not self._call_lock.acquire(timeout=timeout):
            raise control_plane_busy(op, timeout)
        try:
            cmd = ControlRequest(
                id=next(self._ids), op=op, args=args or [], kwargs=kwargs or {}, pid=pid, wait=timeout
            )
            self._send(cmd, deadline)
            return self.await_response(cmd.id, timeout)
        finally:
            self._call_lock.release()

    def await_hello(self, timeout: float = 5.0) -> HelloEvent:
        """Block until the controller announces itself (virtual ports) or
        answers ``ctl.hello`` (provisioned ports); raises ToolError
        (control_plane_unavailable) on timeout."""
        hello = self._hello
        if hello is not None:
            return hello
        if not self.announces_hello:
            response = self.send_request("ctl.hello", timeout=timeout)
            if not response.ok or not isinstance(response.ret, dict):
                raise control_plane_unavailable("ctl.hello", timeout)
            try:
                self._hello = HelloEvent.model_validate(response.ret)
            except ValidationError as exc:
                raise control_plane_unavailable("ctl.hello", timeout) from exc
            self._hello_event.set()
            return self._hello
        if not self._hello_event.wait(timeout):
            raise control_plane_unavailable("hello", timeout)
        hello = self._hello
        if hello is None:  # event set but hello cleared - a real protocol bug
            raise control_plane_unavailable("hello", timeout)
        return hello

    def drain_events(self) -> list[dict[str, Any]]:
        with self._state_lock:
            events = list(self._events)
            self._events.clear()
            return events

    @property
    def dropped_frames(self) -> int:
        """Malformed frames dropped by the reader since open - surfaced
        in fl-mcp-doctor so 'every frame rejected' is diagnosable, not a mystery
        timeout."""
        return self._dropped_frames

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._hello = None
            self._hello_event.set()
            for slot in self._pending.values():
                slot.ready.set()
        self._due.set()
        self._reader.join()
        with self._lock:
            self._ports.close()

    # -- helpers ---------------------------------------------------------------

    def _read(self) -> None:
        while not self._closed:
            try:
                frame = self._ports.read()
            except PortFailed:
                log.warning("reading the MIDI port failed; replies will time out until it is reopened", exc_info=True)
                return
            if frame is not None:
                self._on_frame(frame)
            elif self._pending:
                time.sleep(READ_SECONDS)
            else:
                self._due.wait(IDLE_SECONDS)
                self._due.clear()

    def _on_frame(self, frame: bytes) -> None:
        """Malformed frames are dropped AND counted (see ``dropped_frames``)."""
        try:
            decoded = decode_frame(frame)
            if decoded is None:
                return  # not our traffic (another device sharing the port)
            frame_type, payload = decoded
            reassembled = self._reassembler.feed(frame_type, payload)
        except (FrameError, KeyError, TypeError, ValueError):
            self._dropped_frames += 1
            return
        if reassembled is None:
            return  # chunk buffered; the message is not complete yet
        if not isinstance(reassembled, dict):
            self._dropped_frames += 1
            return
        # Chunking erases the frame type (the envelope doesn't carry it), so a
        # reassembled chunk is classified by shape: the controller's responses
        # always carry "ok", its events never do. v1 routed by frame type only
        # and silently dropped every chunked inbound message - the caller saw
        # a timeout where a response had in fact arrived.
        if frame_type == TYPE_RESPONSE or (frame_type == TYPE_CHUNK and "ok" in reassembled):
            self._correlate(reassembled)
            return
        with self._state_lock:
            if self._closed:
                return
            self._events.append(reassembled)
        if reassembled.get("op") == "hello":
            try:
                hello = HelloEvent.model_validate(reassembled)
            except ValidationError:
                self._dropped_frames += 1
                return
            with self._state_lock:
                if self._closed:
                    return
                self._hello = hello
                self._hello_event.set()

    def _correlate(self, response: dict[str, Any]) -> None:
        """Match a response frame to its pending request by id."""
        received = time.monotonic()
        try:
            reply = ControlResponse.model_validate(response)
        except ValidationError:
            self._dropped_frames += 1
            return
        with self._state_lock:
            slot = self._pending.get(reply.id)
            if self._closed or slot is None or (slot.deadline is not None and received > slot.deadline):
                self.orphan_replies += 1
            elif slot.reply is not None:
                self.duplicate_replies += 1
            else:
                slot.reply = reply
                slot.ready.set()


def windows_midi_control() -> MidiControl:
    """Open the loopMIDI ports that scripts/windows/session-install.ps1 provisions.

    loopMIDI ports exist per user session while loopMIDI runs, so this must run
    in the same session as loopMIDI and FL.
    """
    from fl_mcp.core.carriers.winmm import WindowsPorts

    return MidiControl(partial(
        WindowsPorts,
        os.environ.get("FLMCP_MIDI_REQUEST_PORT", REQ_PORT_NAME),
        os.environ.get("FLMCP_MIDI_RESPONSE_PORT", RES_PORT_NAME),
    ), announces_hello=False)
