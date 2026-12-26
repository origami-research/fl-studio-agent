"""A write needs the running FL Studio's own evidence: its hello and the Bridge's check.
No version is compared with a list, on either the direct or the broker control path."""

from __future__ import annotations

import pytest
from session_fakes import BRIDGE_EPOCH, HELLO, FakeControl, make_session

from fl_mcp import errors, profile
from fl_mcp.session.detect import BRIDGE_PROTO

UNKNOWN = (99, 0, 0, 1)


@pytest.fixture(autouse=True)
def unknown_install(monkeypatch, tmp_path):
    """Nothing on this computer vouches for FL: an unreviewed build is installed."""
    monkeypatch.delenv("FLMCP_PROFILE", raising=False)
    monkeypatch.setenv("FLMCP_SPOOL_ROOT", str(tmp_path))
    monkeypatch.setattr(profile, "_spool_profile_path", lambda: None)
    monkeypatch.setattr(profile, "read_installation", lambda: profile.Installation(
        "99.0.0", 1, "arm64", engine_sha256="0" * 64, launcher_sha256=None,
    ))


def _wire(**update):
    return FakeControl(
        hello=HELLO.model_copy(update=update),
        handlers={"mixer.getCurrentTempo": lambda _: 122000, "mixer.setCurrentTempo": lambda _: True},
    )


@pytest.mark.parametrize("isolated", [False, True], ids=["direct", "broker"])
@pytest.mark.parametrize("version", [UNKNOWN, (26, 2, 3, 5893), (20, 0, 0, 1)])
def test_any_version_edits_and_saves(tmp_path, isolated, version):
    control = _wire(fl_version=version)
    session, _ = make_session(control=control, session_spool_root=tmp_path if isolated else None)
    assert session.set_tempo(122) == 122
    session.save_project()
    assert ("mixer.setCurrentTempo", [122, 1]) in control.calls
    assert ("ctl.save", []) in control.calls


@pytest.mark.parametrize("change", [
    {"fl_version": None},
    {"fl_version": (26, 1, 5, 0)},
    {"fl_version": (0, 1, 5, 5384)},
    {"fl_version": (26, -1, 5, 5384)},
    {"controller_id": None},
    {"fl_pid": None},
])
def test_first_hello_with_a_missing_or_malformed_identity_refuses(change):
    control = _wire(**change)
    session, _ = make_session(control=control)
    with pytest.raises(errors.ToolError) as refusal:
        session.set_tempo(122)
    assert refusal.value.category == "unsupported_fl_build"
    assert control.calls == []


@pytest.mark.parametrize("isolated", [False, True], ids=["direct", "broker"])
@pytest.mark.parametrize("operation", ["save", "tempo"])
@pytest.mark.parametrize("change,age,allowed", [
    ({}, 0, True),
    ({}, 3600, True),  # an unbound MIDI edit needs no live Bridge
    ({"abi": "mismatch"}, 0, False),
    ({"abi": "mismatch"}, 3600, False),  # a failed check writes once and stops ticking
    ({"abi": "probing"}, 0, False),
    ({"abi": "garbled"}, 0, False),
    ({"proto": None}, 0, False),
    ({"proto": BRIDGE_PROTO + 1}, 0, False),
    ({"proto": BRIDGE_PROTO + 1}, 3600, False),
    ({"instances": 2}, 0, True),  # the controller, not the Bridge, carries these edits
    ({"instances": 2}, 3600, True),  # a closed song's last count, beside a song with no Bridge
    ({"project_epoch": None}, 3600, True),
    ({"pid": 999}, 0, False),  # another live FL owns the Bridge
    ({"pid": 999, "abi": "mismatch"}, 3600, True),  # left behind by an FL that has since closed
    ({"pid": 999, "proto": BRIDGE_PROTO + 1}, 3600, True),
])
def test_a_failed_bridge_check_refuses_the_edit(tmp_path, isolated, operation, change, age, allowed):
    fields = {
        "pid": 413, "instances": 1, "project_epoch": BRIDGE_EPOCH, "unix_time": 10_000 - age,
        "proto": BRIDGE_PROTO, "abi": "ok", **change,
    }
    (tmp_path / "bridge_heartbeat.txt").write_text(
        "".join(f"{k}={v}\n" for k, v in fields.items() if v is not None)
    )
    control = _wire(fl_version=UNKNOWN)
    session, _ = make_session(
        control=control, session_spool_root=tmp_path if isolated else None, clock=lambda: 10_000,
    )

    def edit():
        if operation == "save":
            session.save_project()
            assert ("ctl.save", []) in control.calls
        else:
            assert session.set_tempo(122) == 122

    if allowed:
        edit()
        return
    with pytest.raises(errors.ToolError) as refusal:
        edit()
    assert refusal.value.category == "note_plane_unavailable"
    assert control.calls == []
    assert control.frames == ["ctl.hello"]


@pytest.mark.parametrize("isolated", [False, True], ids=["direct", "broker"])
@pytest.mark.parametrize("operation", ["save", "tempo"])
@pytest.mark.parametrize("change", [
    {},
    {"fl_version": (26, 9, 9, 9999)},
    {"fl_version": (26, 1, 5, 5385)},
    {"fl_version": (26, 1, 6, 5384)},
    {"fl_version": None, "fl_ver": "Producer Edition v26.9.9 [build 9999]"},
    {"controller_id": None},
    {"fl_pid": None},
    {"fl_pid": 414},
    {"controller_id": "2" * 32},
])
def test_fresh_host_required_even_after_healthy_cached_hello(tmp_path, isolated, operation, change):
    control = _wire()
    session, _ = make_session(control=control, session_spool_root=tmp_path if isolated else None)
    assert session._ensure_hello() == HELLO
    control.frames.clear()
    control.hello = HELLO.model_copy(update=change)
    if not change:
        if operation == "save":
            session.save_project()
        else:
            session.set_tempo(132)
        assert "ctl.bound" in control.frames
        return
    with pytest.raises(errors.ToolError) as refusal:
        if operation == "save":
            session.save_project()
        else:
            session.set_tempo(132)
    assert refusal.value.category == "unsupported_fl_build"
    assert control.frames == ["ctl.hello"]


def test_malformed_version_cannot_be_rescued_by_a_matching_banner():
    hello = HELLO.model_dump(mode="json")
    hello.update(fl_version=[26, True, 5, 5384], fl_ver="Producer Edition v26.1.5 [build 5384]")
    control = FakeControl(hello=HELLO, handlers={"ctl.hello": lambda _: hello})
    session, _ = make_session(control=control)
    with pytest.raises(errors.ToolError) as refusal:
        session.save_project()
    assert refusal.value.category == "unsupported_fl_build"
    assert control.frames == ["ctl.hello"]


def test_lost_save_response_cannot_turn_into_a_file_rewrite(tmp_path):
    def timeout(_):
        raise errors.control_plane_unavailable("ctl.save", 2)

    control = FakeControl(hello=HELLO, handlers={"ctl.save": timeout})
    session, _ = make_session(control=control, project=tmp_path / "song.flp")
    with pytest.raises(errors.ToolError) as refusal:
        session._prepare_file_write()
    assert refusal.value.category == "control_plane_unavailable"
    assert control.calls.count(("ctl.save", [])) == 1


def test_ordinary_hello_cannot_authorize_a_raw_save():
    control = FakeControl(hello=HELLO)
    session, _ = make_session(control=control)
    assert session._ensure_hello()
    with pytest.raises(errors.ToolError) as denied:
        session.link.command("ctl.save")
    assert denied.value.category == "unsupported_fl_build"
    assert ("ctl.save", []) not in control.calls


def test_controller_replacement_during_save_never_receives_the_mutation():
    class Restarting(FakeControl):
        def send_request(self, op, args=None, kwargs=None, timeout=2.0):
            if op == "ctl.bound" and args[1] == "ctl.save":
                self.hello = HELLO.model_copy(update={"controller_id": "2" * 32})
            return super().send_request(op, args, kwargs, timeout)

    control = Restarting(hello=HELLO)
    session, _ = make_session(control=control)
    with pytest.raises(errors.ToolError) as refused:
        session.save_project()
    assert refused.value.category == "control_plane_unavailable"
    assert ("ctl.save", []) not in control.calls
