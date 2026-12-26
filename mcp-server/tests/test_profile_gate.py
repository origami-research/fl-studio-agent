"""Profile checks precede writes on both the direct and broker control paths."""

from __future__ import annotations

import hashlib
import json
import plistlib

import pytest
from session_fakes import HELLO, NOTES, TARGET, FakeControl, make_session

from fl_mcp import errors, profile


@pytest.mark.parametrize("isolated", [False, True], ids=["direct", "broker"])
@pytest.mark.parametrize("case", [
    "same", "reverse", "changed", "removed", "missing", "appeared", "override",
    "startup-race", "wrong-digest", "offline-profile", "invalid", "repaired", "replaced-engine",
    "same-stamp-rewrite", "removed-engine", "missing-engine", "mismatched-engine", "altered-facts",
])
def test_mac_build_is_bound_before_the_first_write(tmp_path, monkeypatch, isolated, case):
    app = tmp_path / "Studio 音.app"
    plist = app / "Contents" / "Info.plist"
    monkeypatch.setenv("FL_APP", str(app))
    monkeypatch.delenv("FLMCP_PROFILE", raising=False)
    monkeypatch.delenv("FLMCP_SPOOL_ROOT", raising=False)
    monkeypatch.setattr(profile.sys, "platform", "darwin")
    monkeypatch.setattr(profile, "_arch", lambda: "arm64")
    monkeypatch.setattr(profile.flpaths, "fl_settings_dirs", lambda: [])
    if isolated:
        monkeypatch.setenv("FLMCP_SPOOL_ROOT", str(tmp_path))

    library = app / "Contents/Libs/FLEngine_x64.dylib"
    packaged = profile.packaged_profiles()
    for doc in packaged.values():
        meta = doc["meta"]
        if meta["arch"] == "arm64":
            meta["engine_dylib_sha256"] = hashlib.sha256(str(meta["fl_build"]).encode()).hexdigest()
    monkeypatch.setattr(profile, "packaged_profiles", lambda: json.loads(json.dumps(packaged)))

    def install(version):
        library.parent.mkdir(parents=True, exist_ok=True)
        if case != "missing-engine":
            library.write_bytes(b"5735" if case == "mismatched-engine" else version.rpartition(".")[2].encode())
        plist.write_bytes(plistlib.dumps({"CFBundleShortVersionString": version}))

    older, newer = "26.1.5.5384", "26.2.2.5735"
    if case == "repaired":
        install("99.0.0.1")
    elif case not in {"missing", "appeared"}:
        install(newer if case == "reverse" else older)
    if case in {"override", "wrong-digest", "altered-facts"}:
        docs = profile.packaged_profiles()
        override = docs["fl-26.2.2-5735-arm64.json" if case == "override" else "fl-26.1.5-5384-arm64.json"]
        if case == "wrong-digest":
            override["meta"]["engine_dylib_sha256"] = "0" * 64
        if case == "altered-facts":
            override["dispatcher"]["handled_max_id"] += 1
        path = tmp_path / "override.json"
        path.write_text(json.dumps(override))
        monkeypatch.setenv("FLMCP_PROFILE", str(path))
    if case == "startup-race":
        original = profile.detect_fl_version

        def switch_during_load():
            result = original()
            install(newer)
            return result

        monkeypatch.setattr(profile, "detect_fl_version", switch_during_load)
    if case == "same-stamp-rewrite":
        # Model a filesystem whose timestamp granularity hides an in-place change.
        stat_file = profile._file_stamp
        stamp = stat_file(library)
        monkeypatch.setattr(profile, "_file_stamp", lambda path: stamp if path == library else stat_file(path))

    wire = FakeControl(
        hello=HELLO,
        handlers={"mixer.getCurrentTempo": lambda _: 122000, "mixer.setCurrentTempo": lambda _: True},
    )
    session, _ = make_session(
        control=wire, session_spool_root=tmp_path if isolated else None,
        profile=profile.BUILTIN_FALLBACK if case == "offline-profile" else None,
    )
    if case == "same":
        assert session.set_tempo(122) == 122
        assert ("mixer.setCurrentTempo", [122, 1]) in wire.calls
        return
    if case in {"appeared", "missing"}:
        assert session.profile is profile.BUILTIN_FALLBACK
    if case in {"reverse", "appeared", "repaired"}:
        install(older)
    elif case == "changed":
        install(newer)
    elif case == "removed":
        app.rename(tmp_path / "removed")
    elif case in {"replaced-engine", "same-stamp-rewrite"}:
        library.write_bytes(b"9999")
    elif case == "removed-engine":
        library.unlink()
    elif case == "invalid":
        plist.write_bytes(b"invalid")
    with pytest.raises(errors.ToolError) as refused:
        session.set_tempo(122)
    assert refused.value.category == "unsupported_fl_build"
    assert wire.calls == []


def test_unknown_build_refuses_session_live_operations(monkeypatch, tmp_path):
    monkeypatch.setattr("fl_mcp.session.facade.check_build", lambda active: profile.BuildCheck(False, "unsupported FL 99 build 1 (arm64)"))
    session, _ = make_session(project=tmp_path / "agent.flp", session_spool_root=tmp_path)
    with pytest.raises(errors.ToolError) as excinfo:
        session.write_notes(TARGET, NOTES, "merge")
    assert excinfo.value.category == "unsupported_fl_build"
    assert "unsupported FL 99 build 1 (arm64)" in excinfo.value.message


def test_unknown_build_warns_but_development_can_continue(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr("fl_mcp.session.facade.check_build", lambda active: profile.BuildCheck(False, "unsupported FL 99 build 1 (arm64)"))
    session, _ = make_session(project=tmp_path / "agent.flp")
    assert session._initial_build.supported is False
    assert "unsupported FL 99" in caplog.text


@pytest.mark.parametrize("isolated", [False, True], ids=["direct", "broker"])
@pytest.mark.parametrize("state", ["missing", "unknown", "supported", "custom", "replaced", "removed"])
def test_windows_session_checks_the_pair_before_writing(tmp_path, monkeypatch, isolated, state):
    """An answering MIDI wire cannot vouch for the native host, even after an upgrade."""
    monkeypatch.setattr(profile.sys, "platform", "win32")
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path))
    monkeypatch.delenv("FL_APP", raising=False)
    monkeypatch.delenv("FLMCP_PROFILE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(profile.flpaths, "fl_settings_dirs", lambda: [])
    if isolated:
        monkeypatch.setenv("FLMCP_SPOOL_ROOT", str(tmp_path))
    else:
        monkeypatch.delenv("FLMCP_SPOOL_ROOT", raising=False)
    app = tmp_path / "Image-Line" / "FL Studio 2026" / "FL64.exe"
    if state == "custom":
        app = tmp_path / "Music 制作" / "FL64.exe"
        monkeypatch.setenv("FL_APP", str(app))
    engine = app.with_name("FLEngine_x64.dll")
    docs = profile.packaged_profiles()
    meta = docs["fl-26.1.6-5639-x86_64.json"]["meta"]
    meta["launcher_sha256"] = hashlib.sha256(b"launcher").hexdigest()
    meta["engine_dylib_sha256"] = hashlib.sha256(b"reviewed").hexdigest()
    monkeypatch.setattr(profile, "packaged_profiles", lambda: docs)
    if state != "missing":
        app.parent.mkdir(parents=True)
        app.write_bytes(b"launcher")
        engine.write_bytes(b"unverified" if state == "unknown" else b"reviewed")
    control = FakeControl(
        hello=HELLO.model_copy(update={"fl_version": (26, 1, 6, 5639)}),
        handlers={"mixer.getCurrentTempo": lambda _: 122000, "mixer.setCurrentTempo": lambda _: True},
    )
    session, _ = make_session(control=control, session_spool_root=tmp_path if isolated else None)
    if state in {"supported", "custom"}:
        assert session.set_tempo(122) == 122
        assert ("mixer.setCurrentTempo", [122, 1]) in control.calls
        return
    if state == "replaced":
        engine.write_bytes(b"modified")
    if state == "removed":
        app.unlink()
        engine.unlink()
    with pytest.raises(errors.ToolError) as refused:
        session.set_tempo(122)
    assert refused.value.category == "unsupported_fl_build"
    assert control.calls == []
    if isolated:
        monkeypatch.setattr("fl_mcp.session.facade.AudioEndpoint", lambda _: pytest.fail("started audio"))
        session._start_audio_stream(1234)
        assert session._audio_stream_stop.is_set()
        with pytest.raises(errors.ToolError) as refused, session.audio_stream():
            pytest.fail("streamed audio")
        assert refused.value.category == "unsupported_fl_build"


def test_rejected_session_never_prewarms_or_starts_a_stream_worker(monkeypatch, tmp_path):
    monkeypatch.setattr("fl_mcp.session.facade.check_build", lambda active: profile.BuildCheck(False, "unsupported FL build"))
    monkeypatch.setattr("fl_mcp.session.facade.detect", lambda *a, **kw: pytest.fail("prewarmed"))
    monkeypatch.setenv("FLMCP_AUDIO_STREAM", "1")
    session, _ = make_session(session_spool_root=tmp_path)
    try:
        session.prewarm()
        session.start_audio_stream_lifecycle()
        assert session._audio_stream_thread is None
    finally:
        session.close()


@pytest.mark.usefixtures("reviewed_install")
@pytest.mark.parametrize("isolated", [False, True], ids=["direct", "broker"])
@pytest.mark.parametrize("operation", ["save", "tempo"])
@pytest.mark.parametrize("change", [
    {"fl_version": (26, 9, 9, 9999)},
    {"fl_version": (26, 2, 2, 5735)},
    {"fl_version": (26, 1, 6, 5384)},
    {"fl_version": None, "fl_ver": "Producer Edition v26.9.9 [build 9999]"},
    {"controller_id": None},
    {"fl_pid": None},
    {"fl_pid": 414},
    {"controller_id": "2" * 32},
])
def test_fresh_host_required_even_after_healthy_cached_hello(tmp_path, isolated, operation, change):
    control = FakeControl(hello=HELLO)
    session, _ = make_session(control=control, session_spool_root=tmp_path if isolated else None)
    assert session._ensure_hello() is HELLO
    control.frames.clear()
    control.hello = HELLO.model_copy(update=change)
    with pytest.raises(errors.ToolError) as refusal:
        if operation == "save":
            session.save_project()
        else:
            session.set_tempo(132)
    assert refusal.value.category == "unsupported_fl_build"
    assert control.frames == ["ctl.hello"]


@pytest.mark.usefixtures("reviewed_install")
def test_unknown_version_cannot_be_rescued_by_a_matching_banner():
    hello = HELLO.model_dump(mode="json")
    hello.update(fl_version=[26, True, 5, 5384], fl_ver="Producer Edition v26.1.5 [build 5384]")
    control = FakeControl(hello=HELLO, handlers={"ctl.hello": lambda _: hello})
    session, _ = make_session(control=control)
    with pytest.raises(errors.ToolError) as refusal:
        session.save_project()
    assert refusal.value.category == "unsupported_fl_build"
    assert control.frames == ["ctl.hello"]


@pytest.mark.usefixtures("reviewed_install")
def test_doctor_refuses_the_wrong_running_build(monkeypatch, tmp_path):
    monkeypatch.setenv("FLMCP_SPOOL_ROOT", str(tmp_path))
    control = FakeControl(hello=HELLO.model_copy(update={"fl_version": (26, 2, 2, 5735)}))
    session, _ = make_session(control=control)
    report = session.doctor()
    assert report.status == "not_ready"
    assert not report.control_plane.connected
    assert "could not be verified" in report.control_plane.detail


@pytest.mark.usefixtures("reviewed_install")
def test_lost_save_response_cannot_turn_into_a_file_rewrite(tmp_path):
    def timeout(_):
        raise errors.control_plane_unavailable("ctl.save", 2)

    control = FakeControl(hello=HELLO, handlers={"ctl.save": timeout})
    session, _ = make_session(control=control, project=tmp_path / "song.flp")
    with pytest.raises(errors.ToolError) as refusal:
        session._prepare_file_write()
    assert refusal.value.category == "control_plane_unavailable"
    assert control.calls.count(("ctl.save", [])) == 1


@pytest.mark.usefixtures("reviewed_install")
def test_ordinary_hello_cannot_authorize_a_raw_save():
    control = FakeControl(hello=HELLO)
    session, _ = make_session(control=control)
    assert session._ensure_hello()
    with pytest.raises(errors.ToolError) as denied:
        session.link.command("ctl.save")
    assert denied.value.category == "unsupported_fl_build"
    assert ("ctl.save", []) not in control.calls


@pytest.mark.usefixtures("reviewed_install")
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
