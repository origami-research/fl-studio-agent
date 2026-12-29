"""Transport: the one send path over carriers (docs/30 Surface 2).

Validated + normalized commands, random ids no two clients share, the per-call live-carrier pick (UDP when it pongs, the file spool
otherwise), and the #58 exactly-once invariant: a command that hops carriers
keeps its id, a command that times out never hops. An edit of the song takes no
carrier: it waits in the mailbox until FL's controller script has the Bridge run it.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from carrier_fakes import FakeBridge
from pydantic import ValidationError
from session_fakes import HELLO, FakeControl, make_session

from fl_mcp.core import shared_file
from fl_mcp.core.carriers import CarrierUnavailable
from fl_mcp.core.carriers import udp as udp_mod
from fl_mcp.core.carriers.spool import SpoolCarrier, text_hash
from fl_mcp.core.carriers.udp import UdpCarrier
from fl_mcp.core.transport import Transport
from fl_mcp.errors import ToolError, control_plane_unavailable
from fl_mcp.schemas import BRIDGE_PROTO
from fl_mcp.session import edits

NOTE = {"key": "C4", "start": 0, "length": 1}
TARGET = {"pattern": 1, "channel": 0}


def spool_transport(tmp_path) -> tuple[Transport, Path]:
    root = tmp_path / "spoolroot"
    root.mkdir(exist_ok=True)
    t = Transport([box := SpoolCarrier(lambda: [root])], box)
    t.bind_project("a" * 32)
    return t, root


def dual_transport(bridge: FakeBridge, *, ping_timeout: float = 0.5) -> tuple[Transport, UdpCarrier, Path]:
    """The post-rewire wiring: UDP first, file spool fallback."""
    root = bridge.roots[0]
    udp = UdpCarrier(lambda: bridge.roots, ping_timeout=ping_timeout)
    t = Transport([udp, box := SpoolCarrier(lambda: [root])], box)
    t.bind_project("a" * 32)
    return t, udp, root


def respond(root: Path, cmd_id: int, **fields) -> None:
    shared_file.write_object(root / "responses" / f"{cmd_id:06d}.json", {"id": cmd_id, "ok": True, **fields})


def spooled_command(root: Path, cmd_id: int) -> dict | None:
    return shared_file.read_object(root / "commands" / f"{cmd_id:06d}.json")


@pytest.fixture
def fake_bridge(tmp_path: Path):
    bridge = FakeBridge(tmp_path / "root")
    yield bridge
    bridge.close()


# -- command: validation and ids -------------------------------------


def test_command_is_validated_and_normalized(tmp_path):
    t, _root = spool_transport(tmp_path)
    cmd = t.command("add_notes", target=TARGET, notes=[NOTE])
    # Unions resolve at the boundary: the consumer must never see "C4".
    assert cmd.args["notes"][0]["key"] == 60
    assert cmd.args["notes"][0]["velocity"] == 0.8


def test_command_rejects_bad_args_and_unknown_ops(tmp_path):
    t, root = spool_transport(tmp_path)
    with pytest.raises(ValidationError):
        t.command("add_notes", target=TARGET, notes=[])  # min_length=1
    with pytest.raises(ValueError, match="unknown spool op"):
        t.command("evil_op")
    # Nothing dispatched: a rejected command reaches no carrier.
    assert not list((root / "commands").glob("0*.json"))


def test_two_clients_on_one_mailbox_never_share_an_id(tmp_path):
    clients = [spool_transport(tmp_path), spool_transport(tmp_path)]
    ids: list[int] = []

    def send_many(client: Transport) -> None:
        ids.extend(client.send("ping").id for _ in range(20))

    threads = [threading.Thread(target=send_many, args=(client,)) for client, _ in clients]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(set(ids)) == 40
    assert all(0 < n < 2**31 for n in ids), "the Bridge holds an id in a C int"
    queue = shared_file.read_object(clients[0][1] / "commands" / "queue.json")
    assert sorted(queue["ids"]) == sorted(ids)


# -- request: the per-call carrier pick -----------------------------------------


def test_request_round_trips_on_the_file_carrier(tmp_path):
    t, root = spool_transport(tmp_path)
    cmd = t.send("ping")
    timer = threading.Timer(0.15, respond, args=(root, cmd.id), kwargs={"op": "ping"})
    timer.start()
    try:
        assert t.await_response(cmd, timeout=2.0).ok is True
    finally:
        timer.cancel()


def test_picks_udp_when_the_bridge_is_live(fake_bridge):
    t, _udp, root = dual_transport(fake_bridge)
    cmd = t.send("capture_stop")
    resp = t.await_response(cmd, timeout=2.0)
    assert resp.ok and resp.op == "capture_stop"
    # The command travelled the datagram, not the mailbox.
    assert fake_bridge.received[-1]["id"] == cmd.id
    assert spooled_command(root, cmd.id) is None


def test_falls_back_to_spool_when_the_bridge_is_not_live(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    t = Transport([UdpCarrier(lambda: [root]), box := SpoolCarrier(lambda: [root])], box)  # no port file
    cmd = t.send("ping")
    assert spooled_command(root, cmd.id)["op"] == "ping"
    respond(root, cmd.id, op="ping")
    assert t.await_response(cmd, timeout=1.0).ok is True


def test_repicks_per_call_when_the_bridge_dies(fake_bridge):
    t, udp, root = dual_transport(fake_bridge, ping_timeout=0.2)
    assert t.await_response(t.send("ping"), timeout=2.0).ok  # UDP, end to end
    fake_bridge.close()
    udp.close()  # the next call re-probes: stale port file, no pong -> spool
    cmd = t.send("ping")
    assert spooled_command(root, cmd.id)["op"] == "ping"


def test_no_live_carrier_raises_carrier_unavailable(tmp_path):
    t = Transport([UdpCarrier(lambda: [tmp_path])], SpoolCarrier(lambda: [tmp_path]))
    with pytest.raises(CarrierUnavailable, match="no live carrier"):
        t.send("ping")


def test_await_response_for_unsent_command_raises_carrier_unavailable(tmp_path):
    t, _root = spool_transport(tmp_path)
    cmd = t.command("ping")

    with pytest.raises(CarrierUnavailable, match="was not sent"):
        t.await_response(cmd, timeout=1.0)


# -- the #58 invariant: exactly-once across carriers ----------------------------


def test_oversized_command_hops_to_spool_with_the_same_id(fake_bridge, monkeypatch):
    # UDP refuses above the datagram ceiling at SEND time, so the command may
    # hop - and it must keep its id: the consumer's ledger is keyed by id, and
    # a fresh id here could run the same command twice.
    t, _udp, root = dual_transport(fake_bridge)
    monkeypatch.setattr(udp_mod, "MAX_DATAGRAM_BYTES", 10)
    cmd = t.send("capture_stop")

    assert spooled_command(root, cmd.id)["id"] == cmd.id
    assert all("id" not in received for received in fake_bridge.received)  # only is_live's ping
    respond(root, cmd.id, op="capture_stop")
    assert t.await_response(cmd, timeout=1.0).op == "capture_stop"


@pytest.mark.parametrize("op", ["ping", "capture_stop"])
def test_a_timeout_never_hops_carriers(fake_bridge, op):
    # An unanswered datagram may still apply on a later tick (docs/22);
    # re-sending it through the mailbox could double-apply. The timeout
    # surfaces to the caller's breaker instead.
    t, _udp, root = dual_transport(fake_bridge)
    assert t.await_response(t.send("ping"), timeout=2.0).ok
    fake_bridge.silent = True
    cmd = t.send(op)
    with pytest.raises(ToolError) as excinfo:
        t.await_response(cmd, timeout=0.4)
    assert excinfo.value.category == "note_plane_unavailable"
    assert spooled_command(root, cmd.id) is None


# -- edits: left in the mailbox for the controller script's turn ----------------


@pytest.fixture(params=["add_notes", "load_in_channel", "load_audio_clip"])
def edit(tmp_path, request):
    op = request.param
    args = {"path": str(tmp_path / "test.wav")} if op.startswith("load_") else {"target": TARGET}
    if op == "add_notes":
        args["notes"] = [NOTE]
    return op, args


def run_edit(t: Transport, edit, on_turn) -> tuple[edits.Edit, FakeControl]:
    """Run ``edit`` over the real mailbox; ``on_turn`` stands for FL's turn, given the command's id."""
    control = FakeControl(hello=HELLO, handlers={"ctl.edit": lambda args: on_turn(args[0])})
    session, _ = make_session(control=control, transport=t)
    op, args = edit
    session.take_control(op)
    return edits.run_edit(session, op, args, timeout=1.0), control


def test_an_edit_waits_in_the_mailbox_and_is_never_sent(fake_bridge, edit):
    """Sent, it would run whenever the Bridge got to it, on whatever the user had selected by then."""
    t, _udp, root = dual_transport(fake_bridge)
    assert t.await_response(t.send("ping"), timeout=2.0).ok  # UDP is live
    op, args = edit
    cmd = t.command(op, **args)
    held = t.offer(cmd)
    assert held == text_hash((root / "commands" / f"{cmd.id:06d}.json").read_bytes())
    assert spooled_command(root, cmd.id)["request_id"] == cmd.request_id
    assert shared_file.read_object(root / "commands" / "queue.json") is None
    with pytest.raises(ValueError, match="never send"):
        t.send(op, **args)
    assert [path.name for path in (root / "commands").iterdir()] == [f"{cmd.id:06d}.json"], "nothing was queued"
    assert not [received for received in fake_bridge.received if "id" in received and received["op"] != "ping"]


def test_an_unconfirmed_spooled_edit_cannot_be_retried_blindly(tmp_path, edit):
    """The Bridge claimed it, and nothing says FL finished: the outcome is unknown, and no copy is left to run."""
    t, root = spool_transport(tmp_path)

    def on_turn(command_id):
        cmd = spooled_command(root, command_id)
        respond(root, command_id, ok=False, outcome_unknown=True,
                **{key: cmd[key] for key in ("op", "request_id", "project_epoch")})
        raise control_plane_unavailable("ctl.edit", 1.0)

    done, control = run_edit(t, edit, on_turn)
    assert done.outcome == "unknown"
    assert [op for op, _ in control.calls].count("ctl.edit") == 1
    assert spooled_command(root, done.id) == {"consumed": True, "id": done.id}


def test_mutations_need_one_valid_project_and_cannot_be_downgraded(tmp_path, edit):
    """The Bridge refuses another protocol or an edit with no request (test_bridge_differential.py)."""
    t = Transport([box := SpoolCarrier(lambda: [tmp_path])], box)
    op, args = edit
    with pytest.raises(ToolError, match="original project"):
        t.command(op, **args)
    for bad in ("", "a" * 31, "G" * 32, "B" * 32):
        with pytest.raises(ToolError):
            t.bind_project(bad)
    assert t.project_epoch is None
    t.bind_project("b" * 32)
    t.bind_project("b" * 32)
    with pytest.raises(ToolError):
        t.bind_project("c" * 32)
    assert t.project_epoch == "b" * 32
    cmd = t.command(op, **args)
    assert cmd.proto == BRIDGE_PROTO and cmd.project_epoch == t.project_epoch
    assert len(cmd.request_id) == 32
    with pytest.raises(ValueError, match="edits nothing"):
        t.offer(t.command("ping"))
    for epoch in ("a" * 32, None):
        with pytest.raises(ToolError, match="original project"):
            t.offer(cmd.model_copy(update={"project_epoch": epoch}))
    t.release_project()
    with pytest.raises(ToolError, match="original project"):
        t.offer(cmd)
    assert spooled_command(tmp_path, cmd.id) is None


@pytest.mark.parametrize("stale", [
    "exact", "ping", "generic", "request", "project", "op", "uncertain", "duplicate", "unreadable",
])
def test_other_clients_receipt_is_never_evidence_of_a_write(tmp_path, stale):
    left, root = spool_transport(tmp_path)
    right, _ = spool_transport(tmp_path)
    other = left.command("load_audio_clip", path="/a.wav")

    def on_turn(command_id):
        cmd = spooled_command(root, command_id)
        assert cmd["request_id"] != other.request_id
        exact = {key: cmd[key] for key in ("request_id", "op", "project_epoch")}
        respond(root, command_id, **{
            "exact": exact,
            "generic": {"duplicate": True},
            "ping": {"op": "ping"},
            "request": {**exact, "request_id": other.request_id},
            "project": {**exact, "project_epoch": "c" * 32},
            "op": {**exact, "op": "add_notes"},
            "uncertain": {**exact, "ok": False, "outcome_unknown": True},
            "duplicate": {**exact, "ok": False, "duplicate": True},
            "unreadable": {"id": "none"},
        }[stale])
        return {"ran": True, "why": None}

    done, _ = run_edit(right, ("load_audio_clip", {"path": "/a.wav"}), on_turn)
    assert done.outcome == ("applied" if stale == "exact" else "unknown")
    assert spooled_command(root, done.id) == {"consumed": True, "id": done.id}


@pytest.mark.parametrize("ok, says, outcome", [
    (True, True, "applied"), (True, False, "unknown"), (True, None, "unknown"), (True, "no reply", "unknown"),
    (False, True, "none"), (False, "no reply", "none"),
])
def test_an_edit_is_applied_only_when_the_script_and_the_bridge_both_say_so(tmp_path, edit, ok, says, outcome):
    """A refusal by FL is certain from the receipt; a success is not while the script's own answer is lost or differs."""
    t, root = spool_transport(tmp_path)

    def on_turn(command_id):
        cmd = spooled_command(root, command_id)
        respond(root, command_id, ok=ok, **{key: cmd[key] for key in ("op", "request_id", "project_epoch")})
        if says == "no reply":
            raise control_plane_unavailable("ctl.edit", 1.0)
        return {"ran": says, "why": None}

    done, control = run_edit(t, edit, on_turn)
    assert done.outcome == outcome
    assert [op for op, _ in control.calls].count("ctl.edit") == 1


def test_request_path_checks_receipt_even_on_a_matching_sequence(fake_bridge):
    """With UDP live, an edit's receipt still comes from the mailbox, and must be for this very request."""
    t, _, root = dual_transport(fake_bridge)
    assert t.await_response(t.send("ping"), timeout=2.0).ok

    def on_turn(command_id):
        cmd = spooled_command(root, command_id)
        respond(root, command_id, op=cmd["op"], project_epoch=cmd["project_epoch"], request_id="d" * 32)
        return {"ran": True, "why": None}

    done, _ = run_edit(t, ("add_notes", {"target": TARGET, "notes": [NOTE]}), on_turn)
    assert done.outcome == "unknown"
    assert done.id not in [received.get("id") for received in fake_bridge.received]
