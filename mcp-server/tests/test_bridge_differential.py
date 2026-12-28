"""Differential test across the Python/C++ seam: a spool written by the REAL
transport-over-file-carrier must be byte-consumable by the REAL bridge_core (via the
bridge_spool_cli shim, which drives bridge_core::PollOnce against the same
mock host as the C++ unit test and prints what FL would have received).

This is the seam where the two languages drift - field names, zero-padding,
nesting, unit conversion - so nothing here is faked on either side.

The release verifier builds and requires the shim. To run it locally:

    cmake -S native -B native/build -DCMAKE_BUILD_TYPE=Release
    cmake --build native/build --target bridge_spool_cli
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from fl_mcp.core import shared_file
from fl_mcp.core.carriers.spool import SpoolCarrier
from fl_mcp.core.transport import Transport
from fl_mcp.errors import ToolError
from fl_mcp.schemas import BRIDGE_PROTO, SpoolCommand

CLI = Path(
    os.environ.get(
        "FLMCP_BRIDGE_CLI",
        Path(__file__).resolve().parents[2] / "native" / "build" / "bridge_spool_cli",
    )
)

pytestmark = pytest.mark.skipif(
    not CLI.is_file(),
    reason="bridge_spool_cli not built; run "
    "`cmake --build native/build --target bridge_spool_cli`",
)

TARGET = {"pattern": 2, "channel": 3}


def drain(home: Path, *turns: int) -> list[dict]:
    """What the Bridge did: each edit in ``turns`` as FL's controller script asks for it, then its queue."""
    result = subprocess.run(
        [str(CLI), "--home", str(home), *(arg for turn in turns for arg in ("--turn", str(turn)))], capture_output=True, text=True, timeout=30, check=True
    )
    return [json.loads(line) for line in result.stdout.splitlines()]


def _mailbox(home: Path) -> tuple[Path, Transport]:
    root = home / "Documents/Image-Line/FL Studio/Settings/Piano roll scripts/FLMCP"
    root.mkdir(parents=True)  # the Bridge makes its own folder
    return root, Transport([box := SpoolCarrier(lambda: [root])], box)


def _edit(home: Path) -> tuple[Path, Transport, SpoolCommand]:
    root, spool = _mailbox(home)
    spool.bind_project("a" * 32)
    edit = spool.command("add_notes", target=TARGET, notes=[{"key": 60, "start": 0, "length": 1}])
    edit.expires_at = int(time.time()) + 60
    return root, spool, edit


def test_real_spool_is_consumed_by_bridge_core(tmp_path):
    root, spool = _mailbox(tmp_path)
    spool.bind_project("a" * 32)
    # "C4" resolves server-side; the bridge must only ever see the int.
    add = spool.command(
        "add_notes",
        target=TARGET,
        notes=[{"key": "C4", "start": 1, "length": 0.5, "velocity": 1.0, "pan": 1.0}],
        ppq=192,
    )
    unstamped = spool.command(
        "add_notes", target={"pattern": 1, "channel": 0}, notes=[{"key": 72, "start": 1, "length": 1}]
    )
    for edit in (add, unstamped):
        edit.expires_at = int(time.time()) + 60
        spool.offer(edit)
    ping = spool.send("ping")

    drained = drain(tmp_path, add.id, unstamped.id)

    # Each edit in its turn, then the queue; each ok, ops intact across the seam.
    sent = [add, unstamped, ping]
    assert [(line["id"], line["op"], line["ok"]) for line in drained] == [(cmd.id, cmd.op, True) for cmd in sent]
    by_id = {line["id"]: line for line in drained}
    lines = [by_id[cmd.id] for cmd in (add, unstamped, ping)]

    # The stamped command: FL's own pattern and channel, ppq=192 drives the tick conversion,
    # the roll is never emptied first, levels convert to FL units.
    (chord,) = lines[0]["chords"]
    assert (chord["pat_num"], chord["chan_num"]) == (-1, -1)
    assert chord["flags"] == 0
    (note,) = chord["notes"]
    assert note["note"] == 60
    assert note["position"] == 192  # 1 beat at the stamped ppq
    assert note["length"] == 96  # 0.5 beats
    # Vol is a Single on the same 0..1 scale as the wire velocity, not an
    # int 0..128: FLEngine's own record RTTI types TNoteParams @12 as Single.
    assert note["vol"] == 1.0  # velocity 1.0
    assert note["pan"] == 64  # pan 1.0 -> +64 (centre 0)

    # No ppq stamp: the bridge's last-resort default (96) places the note.
    (chord,) = lines[1]["chords"]
    assert chord["notes"][0]["position"] == 96

    # ping never reaches the host.
    assert lines[2]["chords"] == []

    # The server consumes the bridge's responses through the SAME code path the
    # session uses - proto shape verified by pydantic, not by string matching.
    for resp, cmd in [(spool.await_response(ping, timeout=1.0), ping), *((spool.receipt(e.id), e) for e in (add, unstamped))]:
        assert resp is not None and resp.ok is True
        assert (resp.id, resp.op, resp.request_id, resp.project_epoch) == (cmd.id, cmd.op, cmd.request_id, cmd.project_epoch)

    # Exactly-once: ledger holds every id, commands are tombstoned, and a
    # second turn and drain find nothing.
    assert shared_file.read_object(root / "consumed.json")["ids"] == [cmd.id for cmd in sent]
    assert shared_file.read_object(root / "commands" / f"{add.id:06d}.json") == {"consumed": True, "id": add.id}
    assert drain(tmp_path, add.id, unstamped.id) == []


@pytest.mark.parametrize("reply_lost", [False, True])
def test_timeout_stops_queued_copies_without_claiming_the_edit_was_cancelled(tmp_path, reply_lost):
    """Whether FL ran before timeout is unknowable to the client. Never replay either case."""
    root, spool = _mailbox(tmp_path)
    cmd = spool.send("ping")
    filename = f"{cmd.id:06d}.json"
    if reply_lost:
        applied, = drain(tmp_path)
        assert (applied["id"], applied["op"], applied["ok"]) == (cmd.id, "ping", True)
        (root / "responses" / filename).unlink()

    with pytest.raises(ToolError, match="may still take effect") as error:
        spool.await_response(cmd, timeout=0.01)

    assert error.value.category == "note_plane_unavailable"
    assert shared_file.read_object(root / "commands" / filename) == {"consumed": True, "id": cmd.id}
    assert drain(tmp_path) == []
    ledger = shared_file.read_object(root / "consumed.json")
    if reply_lost:
        assert ledger["ids"] == [cmd.id]
    else:
        assert ledger is None


@pytest.mark.parametrize("ran", [False, True])
def test_a_withdrawn_edit_never_runs_and_one_that_ran_never_runs_again(tmp_path, ran):
    """Withdrawn before its turn, it leaves no receipt; after it, the receipt still says it ran."""
    root, spool, cmd = _edit(tmp_path)
    spool.offer(cmd)
    if ran:
        applied, = drain(tmp_path, cmd.id)
        assert (applied["id"], applied["op"], applied["ok"], len(applied["chords"])) == (cmd.id, "add_notes", True, 1)
    spool.withdraw(cmd.id)

    assert drain(tmp_path, cmd.id) == []
    assert shared_file.read_object(root / "commands" / f"{cmd.id:06d}.json") == {"consumed": True, "id": cmd.id}
    receipt = spool.receipt(cmd.id)
    assert (receipt.ok and receipt.request_id == cmd.request_id) if ran else receipt is None


@pytest.mark.parametrize("change,why", [
    ({"proto": BRIDGE_PROTO - 1}, "protocol mismatch"), ({"proto": 2}, "protocol mismatch"),
    ({"request_id": None}, "Unverified"), ({"project_epoch": "c" * 32}, "Unverified"),
    ({"expires_at": None}, "too late"), ({"expires_at": 1}, "too late"), ("queued", "only when FL's controller"),
], ids=str)
def test_the_bridge_refuses_an_edit_that_is_not_for_this_song_in_its_turn(tmp_path, change, why):
    """The queue is what the Bridge runs on its own, on whatever is selected then: an edit there is refused."""
    root, spool, cmd = _edit(tmp_path)
    if change == "queued":
        SpoolCarrier(lambda: [root]).send(cmd)
        done = drain(tmp_path)
    else:
        SpoolCarrier(lambda: [root]).offer(cmd.model_copy(update=change))
        done = drain(tmp_path, cmd.id)
    assert [(line["ok"], line["chords"]) for line in done] == [(False, [])] and why in done[0]["error"]
    assert spool.receipt(cmd.id).ok is False
