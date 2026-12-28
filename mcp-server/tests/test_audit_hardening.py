"""Regression tests for engine, kernel, carrier, and observer audit fixes."""

from __future__ import annotations

import io
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from pydantic import ValidationError
from session_fakes import mailbox

from fl_mcp.core.carriers.broker_client import BrokerControl
from fl_mcp.errors import ToolError
from fl_mcp.fl import process as fl_process
from fl_mcp.fl_scripts import device_FLMCP
from fl_mcp.fl_scripts.flmcp_codec import TYPE_CHUNK, FrameError, Reassembler
from fl_mcp.kernel.display import ShownImage, image_size
from fl_mcp.kernel.launch import Workspace
from fl_mcp.kernel.null_device import share_null_device
from fl_mcp.kernel.seatbelt import build_profile
from fl_mcp.schemas import Note, Target
from fl_mcp.store import diff_notes


def test_launch_wait_and_broker_client_read_the_pid_from_one_heartbeat(tmp_path: Path) -> None:
    (mailbox(tmp_path, os.getpid()) / "bridge_heartbeat.txt").write_text(f"tick=12\npid={os.getpid()}\nproto=5\nunix_time={int(time.time())}\n", encoding="utf-8")
    assert fl_process.wait_for_bridge_pid(tmp_path, None, time.monotonic() + 1) == os.getpid()
    broker = BrokerControl(tmp_path, endpoint=tmp_path / "control-broker.json")
    assert broker.target_pid() == os.getpid()


def test_jpeg_image_size_handles_fill_bytes_and_shown_image_blocks_header_mismatch() -> None:
    img = Image.new("RGB", (24, 16), (40, 80, 120))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    raw = buf.getvalue()
    # Inject valid ITU T.81 0xFF fill bytes after SOI (FF D8 -> FF D8 FF FF ...)
    padded = raw[:2] + b"\xff\xff" + raw[2:]
    assert image_size("jpeg", padded) == (24, 16)
    shown = ShownImage(format="jpeg", width=24, height=16, data=padded)
    assert shown.width == 24 and shown.height == 16

    # Reject zero-length invalid JPEG segment (length < 2) without looping
    assert image_size("jpeg", b"\xff\xd8\xff\xe0\x00\x00" + b"\x00" * 16) is None

    # Craft a parser-differential attempt: declared 24x16 must match Pillow's decoded header
    with pytest.raises(ValidationError):
        ShownImage(format="jpeg", width=1, height=1, data=padded)


def test_reassembler_rejects_malformed_chunks_and_caps_pending_buffers() -> None:
    reasm = Reassembler()
    with pytest.raises(FrameError):
        reasm.feed(TYPE_CHUNK, {"id": 1, "seq": 3, "of": 2, "data": "AAAA"})
    with pytest.raises(FrameError):
        reasm.feed(TYPE_CHUNK, {"id": 1, "seq": -1, "of": 2, "data": "AAAA"})
    with pytest.raises(FrameError):
        reasm.feed(TYPE_CHUNK, {"id": 1})

    for msg_id in range(Reassembler.MAX_PENDING + 10):
        assert reasm.feed(TYPE_CHUNK, {"id": msg_id, "seq": 0, "of": 2, "data": "AAAA"}) is None
    assert len(reasm._pending) <= Reassembler.MAX_PENDING


def test_controller_drops_expired_deferred_ops(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(device_FLMCP, "_now", lambda: 100.0)
    monkeypatch.setattr(device_FLMCP, "_resolve_fn", lambda _op: (lambda: calls.append("ran")))
    device_FLMCP._deferred_ops[:] = [
        {"message": {"op": "transport.start", "wait": 2.0}, "req_id": 9, "ticks": 0, "arrived": 90.0}
    ]
    try:
        device_FLMCP._retry_deferred_ops()
        assert calls == []
        assert device_FLMCP._deferred_ops == []
    finally:
        device_FLMCP._deferred_ops.clear()


def test_diff_notes_preserves_duplicate_note_multisets() -> None:
    n = Note(key=60, start=0.0, length=1.0, velocity=0.8, pan=0.0, color=3)
    delta_removed = diff_notes([n, n], [n])
    assert len(delta_removed.removed) == 1
    assert delta_removed.added == []
    assert delta_removed.moved == []

    delta_added = diff_notes([n], [n, n])
    assert len(delta_added.added) == 1
    assert delta_added.removed == []


def test_seatbelt_profile_denies_homebrew_etc_and_dotenv(tmp_path: Path) -> None:
    ws = Workspace(tmp_path)
    ws.work.mkdir(parents=True, exist_ok=True)
    ws.renders.mkdir(parents=True, exist_ok=True)
    prof = build_profile(ws, runtime=())
    param_values = {val for _, val in prof.params}
    assert "/opt/homebrew/etc" in param_values
    assert "/usr/local/etc" in param_values
    assert r'(deny file-read* (regex #"/\.env(\.[^/]+)?$"))' in prof.text


def test_share_null_device_creates_readable_empty_standin(tmp_path: Path) -> None:
    import os as real_os

    fake_os = SimpleNamespace(
        path=real_os.path,
        makedirs=real_os.makedirs,
        open=real_os.open,
        close=real_os.close,
        O_WRONLY=real_os.O_WRONLY,
        O_CREAT=real_os.O_CREAT,
        O_TRUNC=real_os.O_TRUNC,
        O_RDWR=real_os.O_RDWR,
        O_EXCL=real_os.O_EXCL,
        O_BINARY=getattr(real_os, "O_BINARY", 0),
        O_TEMPORARY=getattr(real_os, "O_TEMPORARY", 0),
        O_NOINHERIT=getattr(real_os, "O_NOINHERIT", 0),
        devnull="/dev/null",
    )
    fake_subproc = SimpleNamespace(Popen=SimpleNamespace())
    share_null_device(fake_os, fake_subproc, str(tmp_path / "null_dir"))  # type: ignore[arg-type]
    assert Path(fake_os.devnull).is_file()
    assert Path(fake_os.devnull).read_bytes() == b""
    assert Target(pattern=1, channel=0).pattern == 1
    err = ToolError("audio_stream_unavailable", "No stream.", "Use fl.render() instead.")
    assert err.category == "audio_stream_unavailable"
