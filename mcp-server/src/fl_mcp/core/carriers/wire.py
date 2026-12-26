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
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from fl_mcp.errors import ToolError, control_outcome_unknown, control_plane_busy, control_plane_unavailable
from fl_mcp.fl.process import fl_pids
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


class ControlUnavailable(RuntimeError):
    """python-rtmidi is missing, or the virtual ports could not be opened."""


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

    def __init__(
        self,
        *,
        use_virtual_ports: bool = True,
        request_port: str = REQ_PORT_NAME,
        response_port: str = RES_PORT_NAME,
    ) -> None:
        # Resolved here, not at module top, so the substitution seam tests use
        # (a fake ``rtmidi`` in sys.modules) binds at construction time, and a
        # missing dependency surfaces as ControlUnavailable - the contract -
        # rather than making this module unimportable.
        try:
            import rtmidi
        except ImportError as exc:
            raise ControlUnavailable(
                "python-rtmidi is not installed; the MIDI control plane is unavailable"
            ) from exc

        # loopMIDI can deliver replies from a previous process after reopen.
        # Independent starting points avoid reusing its first request numbers.
        self._ids = itertools.count(secrets.randbits(48) + 1)
        self._midi_error = rtmidi.RtMidiError
        self._call_lock = threading.Lock()  # serializes send_request round trips
        self._lock = threading.Lock()  # port writes
        self._state_lock = threading.Lock()  # pending/responses/events/listeners across C callback & worker threads
        self._pending: dict[int, _Pending] = {}
        self._closed = False
        self.orphan_replies = 0
        self.duplicate_replies = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=EVENT_BUFFER_SIZE)
        self._event_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._reassembler = Reassembler()
        self._dropped_frames = 0
        self._hello: HelloEvent | None = None
        self._hello_event = threading.Event()
        # Provisioned ports (Windows loopMIDI) exist before and after FL: the
        # controller's OnInit hello went out when FL bound them at startup,
        # usually before this process opened them, so hello must be asked for.
        self.announces_hello = use_virtual_ports

        # Assigned before the open attempt so close() (also invoked by the
        # failure path below) always finds both attributes.
        self._out: Any = None
        self._in: Any = None
        try:
            self._out = rtmidi.MidiOut()
            if use_virtual_ports:
                self._out.open_virtual_port(request_port)
            else:
                self._out.open_port(_port_number(self._out, request_port), request_port)
            self._in = rtmidi.MidiIn()
            self._in.ignore_types(sysex=False)  # rtmidi drops SysEx by default
            # rtmidi invokes the callback as fn(event, user_data); the frozen
            # _on_message takes the event alone, so the extra arg is shed here.
            self._in.set_callback(lambda event, _data=None: self._on_message(event))
            if use_virtual_ports:
                self._in.open_virtual_port(response_port)
            else:
                self._in.open_port(_port_number(self._in, response_port), response_port)
        except rtmidi.RtMidiError as exc:
            self.close()
            kind = "virtual MIDI ports" if use_virtual_ports else "provisioned loopMIDI ports"
            raise ControlUnavailable(f"could not open {kind}: {exc}") from exc

    # -- the Carrier contract ---------------------------------------------------

    def is_live(self) -> bool:
        """A controller announced itself on these ports; without a hello the
        wire is plugged in but nobody is listening."""
        return self._hello is not None

    def target_pid(self) -> int | None:
        """A direct wire broadcasts. Only one FL may own its initial binding."""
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
            sent = False
            try:
                for frame in encode_message(TYPE_REQUEST, cmd.model_dump(), msg_id=cmd.id):
                    self._out.send_message(list(frame))
                sent = True
            except self._midi_error as exc:
                raise ToolError(
                    "control_plane_unavailable", "The MIDI port failed during transmission.",
                    "Reconnect and check the song before repeating any change.",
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
            "Close any open dialog and check the song before repeating a change.",
            retryable=True,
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

    def add_event_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        with self._state_lock:
            self._event_listeners.append(fn)

    def drain_events(self) -> list[dict[str, Any]]:
        with self._state_lock:
            events = list(self._events)
            self._events.clear()
            return events

    @property
    def dropped_frames(self) -> int:
        """Malformed frames swallowed by the C callback since open - surfaced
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
        with self._lock:
            for port in (self._in, self._out):
                if port is None:
                    continue
                # Best-effort teardown: a port that fails to close is already gone.
                with contextlib.suppress(Exception):
                    port.close_port()

    # -- helpers ---------------------------------------------------------------

    def _on_message(self, message: Any) -> None:
        """UGLY(U3), quarantined: runs on rtmidi's C callback thread where an
        escaping exception is undefined behavior. Malformed frames are dropped
        AND counted (see ``dropped_frames``)."""
        try:
            decoded = decode_frame(message[0])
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
            listeners = list(self._event_listeners)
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
        for fn in listeners:
            try:
                fn(reassembled)
            except Exception:  # U3: an escaping listener would cross the C boundary
                log.exception("event listener failed on %r", reassembled.get("op"))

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


def _port_number(port: Any, name: str) -> int:
    """The index of the one listed port that IS ``name``.

    RtMidi's WinMM backend (python-rtmidi 1.5.8, RtMidi.cpp getPortName)
    appends ``" <index>"`` to every port name unless built with
    RTMIDI_DO_NOT_ENSURE_UNIQUE_PORTNAMES, so loopMIDI's ``FLMCP Req`` lists
    as ``FLMCP Req 0``. Accept the exact name or that one suffix form, and
    refuse an ambiguous match rather than guess between two ports.
    """
    names = list(port.get_ports())
    suffixed = re.compile(re.escape(name) + r" \d+")
    matches = [i for i, listed in enumerate(names) if listed == name or suffixed.fullmatch(listed)]
    if len(matches) == 1:
        return matches[0]
    problem = "is missing" if not matches else "is listed more than once"
    raise ControlUnavailable(
        f"loopMIDI port {name!r} {problem}. Run loopMIDI in this user session with exactly one "
        f"'FLMCP Req' and one 'FLMCP Res' port, then rerun fl-mcp-doctor. Available ports: {names or 'none'}."
    )


def windows_midi_control() -> MidiControl:
    """Open the loopMIDI ports that scripts/windows/session-install.ps1 provisions.

    loopMIDI ports exist per user session while loopMIDI runs, so this must run
    in the same session as loopMIDI and FL.
    """
    return MidiControl(
        use_virtual_ports=False,
        request_port=os.environ.get("FLMCP_MIDI_REQUEST_PORT", REQ_PORT_NAME),
        response_port=os.environ.get("FLMCP_MIDI_RESPONSE_PORT", RES_PORT_NAME),
    )
