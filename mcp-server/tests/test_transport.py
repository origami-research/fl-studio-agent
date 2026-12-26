"""Transport: the one send path over carriers (docs/30 Surface 2).

Validated + normalized commands, race-free ids resumed past the consumer's
ledger, the per-call live-carrier pick (UDP when it pongs, the file spool
otherwise), and the #58 exactly-once invariant: a command that hops carriers
keeps its id, a command that times out never hops.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from carrier_fakes import FakeBridge
from pydantic import ValidationError

from fl_mcp.core.carriers import CarrierUnavailable
from fl_mcp.core.carriers.spool import SpoolCarrier, read_json, write_json_atomic
from fl_mcp.core.carriers.udp import UdpCarrier
from fl_mcp.core.transport import Transport
from fl_mcp.errors import ToolError

NOTE = {"key": "C4", "start": 0, "length": 1}
TARGET = {"pattern": 1, "channel": 0}


def spool_transport(tmp_path) -> tuple[Transport, Path]:
    root = tmp_path / "spoolroot"
    t = Transport([SpoolCarrier(root)], roots=[root])
    t.bind_project("a" * 32)
    return t, root


def dual_transport(bridge: FakeBridge, *, ping_timeout: float = 0.5) -> tuple[Transport, UdpCarrier, Path]:
    """The post-rewire wiring: UDP first, file spool fallback, one id space."""
    root = bridge.roots[0]
    udp = UdpCarrier(bridge.roots, ping_timeout=ping_timeout)
    t = Transport([udp, SpoolCarrier(root)], roots=[root])
    t.bind_project("a" * 32)
    return t, udp, root


def respond(root: Path, cmd_id: int, **fields) -> None:
    write_json_atomic(root / "responses" / f"{cmd_id:06d}.json", {"id": cmd_id, "ok": True, **fields})


def spooled_command(root: Path, cmd_id: int) -> dict | None:
    return read_json(root / "commands" / f"{cmd_id:06d}.json")


@pytest.fixture
def fake_bridge(tmp_path: Path):
    bridge = FakeBridge(tmp_path / "root")
    yield bridge
    bridge.close()


# -- command: validation + the one id space -------------------------------------


def test_command_is_validated_normalized_and_sequenced(tmp_path):
    t, _root = spool_transport(tmp_path)
    cmd = t.command("add_notes", target=TARGET, notes=[NOTE], mode="merge")
    assert cmd.id == 1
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


def test_first_command_resumes_after_project_binding(tmp_path, monkeypatch):
    # A doctor binds the Bridge without sending a command. Another client
    # may advance the ledger before the first real operation.
    from fl_mcp.core import transport

    scans = []
    resume = transport.resume_next_id

    def measured(roots):
        scans.append(roots)
        return resume(roots)

    monkeypatch.setattr(transport, "resume_next_id", measured)
    t, root = spool_transport(tmp_path)
    assert scans == []
    write_json_atomic(root / "consumed.json", {"ids": [41]})
    assert [t.command("ping").id for _ in range(2)] == [42, 43]
    assert scans == [[root]]


def test_ids_are_sequential_and_race_free(tmp_path):
    t, root = spool_transport(tmp_path)
    ids: list[int] = []

    def send_one() -> None:
        ids.append(t.send("ping").id)

    threads = [threading.Thread(target=send_one) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(ids) == list(range(1, 17)), "concurrent sends must never share an id"
    queue = read_json(root / "commands" / "queue.json")
    assert queue["ids"] == list(range(1, 17))


def test_restart_never_reuses_ids(tmp_path):
    t, root = spool_transport(tmp_path)
    t.send("ping")
    t.send("ping")

    assert Transport([SpoolCarrier(root)], roots=[root]).send("ping").id == 3

    # The ledger alone must also advance the counter: the consumer refuses ids
    # it has already applied, even when the server's own files are gone.
    write_json_atomic(root / "consumed.json", {"ids": [41]})
    assert Transport([SpoolCarrier(root)], roots=[root]).send("ping").id == 42


# -- request: the per-call carrier pick -----------------------------------------


def test_request_round_trips_on_the_file_carrier(tmp_path):
    t, root = spool_transport(tmp_path)
    cmd = t.command("ping")
    timer = threading.Timer(0.15, respond, args=(root, cmd.id), kwargs={"op": "ping"})
    timer.start()
    try:
        assert t.request(cmd, timeout=2.0).ok is True
    finally:
        timer.cancel()


def test_picks_udp_when_the_bridge_is_live(fake_bridge):
    t, _udp, root = dual_transport(fake_bridge)
    cmd = t.command("add_notes", target=TARGET, notes=[NOTE])
    resp = t.request(cmd, timeout=2.0)
    assert resp.ok and resp.notes_written == 1
    # The command travelled the datagram, not the mailbox.
    assert fake_bridge.received[-1]["id"] == cmd.id
    assert spooled_command(root, cmd.id) is None


def test_falls_back_to_spool_when_the_bridge_is_not_live(tmp_path):
    root = tmp_path / "root"
    t = Transport([UdpCarrier([root]), SpoolCarrier(root)], roots=[root])  # no port file
    cmd = t.send("ping")
    assert spooled_command(root, cmd.id)["op"] == "ping"
    respond(root, cmd.id, op="ping")
    assert t.await_response(cmd, timeout=1.0).ok is True


def test_repicks_per_call_when_the_bridge_dies(fake_bridge):
    t, udp, root = dual_transport(fake_bridge, ping_timeout=0.2)
    assert t.request(t.command("ping"), timeout=2.0).ok  # UDP, end to end
    fake_bridge.close()
    udp.close()  # the next call re-probes: stale port file, no pong -> spool
    cmd = t.send("ping")
    assert spooled_command(root, cmd.id)["op"] == "ping"


def test_no_live_carrier_raises_carrier_unavailable(tmp_path):
    t = Transport([UdpCarrier([tmp_path])], roots=[tmp_path])
    with pytest.raises(CarrierUnavailable, match="no live carrier"):
        t.request(t.command("ping"), timeout=1.0)


def test_await_response_for_unsent_command_raises_carrier_unavailable(tmp_path):
    t, _root = spool_transport(tmp_path)
    cmd = t.command("ping")

    with pytest.raises(CarrierUnavailable, match="was not sent"):
        t.await_response(cmd, timeout=1.0)


# -- the #58 invariant: exactly-once across carriers ----------------------------


def test_oversized_command_hops_to_spool_with_the_same_id(fake_bridge):
    # UDP refuses above the datagram ceiling at SEND time, so the command may
    # hop - and it must keep its id: the consumer's ledger is keyed by id, and
    # a fresh id here could apply the same write twice.
    t, _udp, root = dual_transport(fake_bridge)
    notes = [{"key": 60, "start": float(i), "length": 1.0} for i in range(5000)]
    cmd = t.send("add_notes", target=TARGET, notes=notes)

    assert spooled_command(root, cmd.id)["id"] == cmd.id
    assert all("id" not in received for received in fake_bridge.received)  # only is_live's ping
    respond(root, cmd.id, op="add_notes", notes_written=5000,
            request_id=cmd.request_id, project_epoch=cmd.project_epoch)
    assert t.await_response(cmd, timeout=1.0).notes_written == 5000

    # Whatever medium delivered, the one id space resumes past it.
    assert Transport([SpoolCarrier(root)], roots=[root]).send("ping").id == cmd.id + 1


@pytest.mark.parametrize("op", ["ping", "clear_notes"])
def test_a_timeout_never_hops_carriers(fake_bridge, op):
    # An unanswered datagram may still apply on a later tick (docs/22);
    # re-sending it through the mailbox could double-apply. The timeout
    # surfaces to the caller's breaker instead.
    t, _udp, root = dual_transport(fake_bridge)
    assert t.request(t.command("ping"), timeout=2.0).ok
    fake_bridge.silent = True
    cmd = t.command("ping") if op == "ping" else t.command(op, target=TARGET)
    with pytest.raises(ToolError) as excinfo:
        t.request(cmd, timeout=0.4)
    assert excinfo.value.category == "note_plane_unavailable"
    assert excinfo.value.retryable is (op == "ping")
    assert spooled_command(root, cmd.id) is None


@pytest.fixture(params=["add_notes", "clear_notes", "load_in_channel", "load_audio_clip"])
def edit(tmp_path, request):
    op = request.param
    args = {"path": str(tmp_path / "test.wav")} if op.startswith("load_") else {"target": TARGET}
    if op == "add_notes":
        args["notes"] = [NOTE]
    return op, args


def test_an_unconfirmed_spooled_edit_cannot_be_retried_blindly(tmp_path, edit):
    t, _ = spool_transport(tmp_path)
    op, args = edit
    cmd = t.send(op, **args)
    with pytest.raises(ToolError, match="may still take effect") as refused:
        t.await_response(cmd, timeout=0.01)
    assert not refused.value.retryable and "Check what changed" in refused.value.fix


def test_mutations_need_one_valid_project_and_cannot_be_downgraded(tmp_path, edit):
    t = Transport([SpoolCarrier(tmp_path)], roots=[tmp_path])
    op, args = edit
    with pytest.raises(ToolError, match="original project"):
        t.send(op, **args)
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
    assert cmd.proto == 3 and cmd.project_epoch == t.project_epoch
    assert len(cmd.request_id) == 32
    for patch in ({"proto": 2}, {"project_epoch": "a" * 32}, {"request_id": None}):
        with pytest.raises(ToolError):
            t.request(cmd.model_copy(update=patch), 0.01)
    assert spooled_command(tmp_path, cmd.id) is None


@pytest.mark.parametrize("stale", ["ping", "generic", "request", "project", "op", "uncertain", "duplicate"])
def test_other_clients_receipt_is_never_evidence_of_a_write(tmp_path, stale):
    left, root = spool_transport(tmp_path)
    right, _ = spool_transport(tmp_path)
    other = left.command("clear_notes", target=TARGET)
    cmd = right.send("clear_notes", target=TARGET)
    assert cmd.id == other.id and cmd.request_id != other.request_id
    exact = {"request_id": cmd.request_id, "op": cmd.op, "project_epoch": cmd.project_epoch}
    payload = {
        "generic": {"duplicate": True},
        "ping": {"op": "ping"},
        "request": {**exact, "request_id": other.request_id},
        "project": {**exact, "project_epoch": "c" * 32},
        "op": {**exact, "op": "add_notes"},
        "uncertain": {**exact, "ok": False, "outcome_unknown": True},
        "duplicate": {**exact, "ok": False, "duplicate": True},
    }[stale]
    respond(root, cmd.id, **payload)
    with pytest.raises(ToolError, match="outcome is unknown") as outcome:
        right.await_response(cmd, timeout=0.5)
    assert outcome.value.category == "operation_unsafe" and not outcome.value.retryable
    assert read_json(root / "commands" / "queue.json")["ids"] == []


def test_request_path_checks_receipt_even_on_a_matching_sequence(fake_bridge, monkeypatch):
    t, _, root = dual_transport(fake_bridge)
    ack = fake_bridge._ack_for
    monkeypatch.setattr(fake_bridge, "_ack_for", lambda msg: {**ack(msg), "request_id": "d" * 32})
    cmd = t.command("add_notes", target=TARGET, notes=[NOTE])
    with pytest.raises(ToolError, match="outcome is unknown"):
        t.request(cmd, timeout=1)
    assert spooled_command(root, cmd.id) is None
