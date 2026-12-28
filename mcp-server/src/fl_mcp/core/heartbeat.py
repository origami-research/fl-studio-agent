"""The Bridge's heartbeat file: the one reader of what the Bridge says about itself."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fl_mcp.core import shared_file
from fl_mcp.schemas import BRIDGE_PROTO, valid_project_epoch

BRIDGE_HEARTBEAT_FILE = "bridge_heartbeat.txt"
# The bridge rewrites its heartbeat every throttled tick (sub-second while FL
# is responsive). Ten seconds admits ordinary filesystem jitter while still
# refusing a bridge whose GUI-thread tick has stopped.
BRIDGE_HEARTBEAT_FRESH_SECONDS = 10.0


@dataclass(frozen=True)
class Heartbeat:
    """The bridge's recurring hello: ``unix_time=`` freshness plus what it speaks
    (docs/27 §6). Every field fails CLOSED - missing or unreadable parses as
    inf/None, never open."""

    age: float  # seconds since the bridge last ticked; inf when unknown
    at: float | None  # the unix_time stamp itself (breaker recovery compares it)
    proto: int | None
    abi: str | None
    render_rate: int | None
    streaming: int | None = None
    stream_chunks_sent: int | None = None
    stream_chunks_dropped: int | None = None
    stream_sample_rate: int | None = None
    pid: int | None = None
    instances: int | None = None
    project_epoch: str | None = None
    # The open song's file name, without folder or .flp; songfile.UNTITLED or "" when it was
    # never saved, None when the Bridge could not read it.
    project_file: str | None = None
    # The Bridge's own number and the saves it has seen, as it answers the controller too; None while FL is writing.
    saves: tuple[int, int] | None = None
    # The file FL itself read the song from or last wrote it to, with its size and time in ns then.
    song_file: Path | None = None
    song_stamp: tuple[int, int] | None = None

    @property
    def another_release(self) -> bool:
        """The Bridge names a protocol this server does not speak: only one half was updated."""
        return self.proto is not None and self.proto != BRIDGE_PROTO

    @property
    def handshake_ok(self) -> bool:
        """The Bridge speaks this server's protocol and passed its check of the running FL. A
        failed handshake writes one heartbeat and stops, so the verdict holds at any age."""
        return self.proto == BRIDGE_PROTO and self.abi == "ok"


NO_HEARTBEAT = Heartbeat(age=math.inf, at=None, proto=None, abi=None, render_rate=None)


def read_heartbeat(path: Path, *, clock: Callable[[], float] = time.time) -> Heartbeat:
    """Parse one heartbeat file. No file is no heartbeat; one that is there and cannot be
    understood raises shared_file.Unreadable. A field that is missing or garbled reads as unknown."""
    text = shared_file.read_text(path)
    if text is None:
        return NO_HEARTBEAT
    fields: dict[str, int] = {}
    abi: str | None = None
    project_epoch = None
    project_file = None
    saves = None
    song_file = None
    seen: set[str] = set()
    for line in text.split("\n"):  # splitlines() would also split at characters a file name can hold
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key in seen:
            raise shared_file.Unreadable(path, f"it says {key} twice")
        seen.add(key)
        if key == "project_epoch":
            project_epoch = value if valid_project_epoch(value) else None
            continue
        if key == "project_file":
            project_file = value
            continue
        if key == "song_file":
            song_file = Path(value) if value else None
            continue
        if key == "saves":
            saves = _saves(value)
            continue
        if key == "abi":
            abi = value if value in {"ok", "probing", "mismatch"} else None
            continue
        try:
            fields[key] = int(value)
        except ValueError:
            continue
    at = fields.get("unix_time")
    if at is None:
        raise shared_file.Unreadable(path, "it does not say when it was written")

    # A corrupt clock must not keep a dead Bridge fresh indefinitely. Use
    # the same freshness window in either direction to tolerate small skew.
    now = clock()
    if at < 0 or at > now + BRIDGE_HEARTBEAT_FRESH_SECONDS:
        return NO_HEARTBEAT

    def count(key: str) -> int | None:
        value = fields.get(key)
        return value if value is not None and value >= 0 else None

    size, modified = count("song_size"), count("song_modified_ns")
    stamp = None if size is None or modified is None else (size, modified)
    return Heartbeat(
        age=max(0.0, now - at),
        at=float(at),
        proto=fields.get("proto"),
        abi=abi,
        render_rate=fields.get("render_rate"),
        streaming=fields.get("streaming"),
        stream_chunks_sent=fields.get("stream_chunks_sent"),
        stream_chunks_dropped=fields.get("stream_chunks_dropped"),
        stream_sample_rate=fields.get("stream_sample_rate"),
        pid=count("pid") or None,
        instances=count("instances"),
        project_epoch=project_epoch,
        project_file=project_file,
        saves=saves,
        song_file=song_file if stamp else None,
        song_stamp=stamp if song_file else None,
    )


def _saves(value: str) -> tuple[int, int] | None:
    try:
        number, saves = map(int, value.split(" "))
    except ValueError:
        return None
    return number, saves
