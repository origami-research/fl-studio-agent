"""The controller is the last standalone commit or an unapplied managed plan."""

import base64
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from fl_mcp.controller_version import controller_script_bytes
from fl_mcp.fl import install
from fl_mcp.fl.steps import InstallStep

OLD = b'# name=FLMCP Bridge Script\nSCRIPT_VER = "0.2.11"\n'
DEFER = ["--no-clients", "--json", "--defer-controller"]
STEPS = {
    "agent_project": (install, "install_agent_project"),
    "note_script": (install, "install_note_script"),
    "midi_assignment": (install, "configure_midi"),
    "midi_ports": (install, "check_midi_ports"),
    "bridge": (install.bridge, "install_release"),
    "sound_packs": (install.sound_packs, "install"),
    "sound_search": (install.sound_search, "install"),
    "warm": (install, "warm"),
    "mcp_clients": (install, "install_mcp_clients"),
}


@pytest.fixture
def target(tmp_path, monkeypatch):
    settings = tmp_path / "制作 🎵" / "FL Studio" / "Settings"
    settings.mkdir(parents=True)
    monkeypatch.setattr(install, "fl_settings_dirs", lambda: [settings])
    monkeypatch.setattr(install, "fl_process_running", lambda: False)
    monkeypatch.setattr(install, "sys", SimpleNamespace(platform="win32"))
    for module, name in STEPS.values():
        monkeypatch.setattr(module, name, lambda: InstallStep(status="OK", detail="verified"))
    monkeypatch.setattr(install.bridge, "install_release_only", lambda: InstallStep(status="OK", detail="verified"))
    return settings / "Hardware" / "FLMCP" / "device_FLMCP.py"


def seed(target):
    target.parent.mkdir(parents=True)
    target.write_bytes(OLD)


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("fault", STEPS)
def test_failed_step_never_switches_controller(target, monkeypatch, fault, existing):
    if existing:
        seed(target)
    module, name = STEPS[fault]
    monkeypatch.setattr(module, name, lambda: InstallStep(status="FAIL", detail="failed"))
    steps = install.install_all()
    assert steps[fault].status == "FAIL"
    assert (target.read_bytes() if target.exists() else None) == (OLD if existing else None)
    assert steps["controller_script"].status != "OK"


@pytest.mark.parametrize("fault", ["agent_project", "midi_assignment", "note_script", "midi_ports", "bridge", "warm"])
@pytest.mark.parametrize("args", [[], ["--json", "--no-clients"], DEFER], ids=["standalone", "json", "deferred"])
def test_required_warning_withholds_bytes_and_exits_nonzero(target, monkeypatch, capsys, fault, args):
    seed(target)
    module, name = STEPS[fault]
    monkeypatch.setattr(module, name, lambda: InstallStep(status="WARN", detail="needs attention"))
    with pytest.raises(SystemExit) as failure:
        install.main([*args, "--no-bridge"] if args == DEFER and fault != "bridge" else args)
    assert failure.value.code == 1
    assert target.read_bytes() == OLD
    out = capsys.readouterr().out
    assert "script_base64" not in out
    if "--json" in args:
        report = json.loads(out)
        assert report[fault]["status"] == "WARN"
        assert report["controller_plan" if "--defer-controller" in args else "controller_script"]["status"] == "WARN"
    else:
        assert f"[WARN] {fault}" in out and "Not finished" in out and "Next:" not in out


@pytest.mark.parametrize("args", [[], ["--json"], DEFER], ids=["standalone", "json", "deferred"])
def test_optional_warnings_still_allow_setup(target, monkeypatch, capsys, args):
    optional = ["sound_search", "sound_packs"]
    if "--no-clients" not in args:
        optional.append("mcp_clients")
    for step in optional:
        module, name = STEPS[step]
        monkeypatch.setattr(module, name, lambda: InstallStep(status="WARN", detail="needs attention"))
    install.main(args)
    out = capsys.readouterr().out
    if "--json" in args:
        report = json.loads(out)
        assert all(report[step]["status"] == "WARN" for step in optional)
        assert report["controller_plan" if "--defer-controller" in args else "controller_script"]["status"] == "OK"
    else:
        assert all(f"[WARN] {step}" in out for step in optional)
        assert install.NEXT_STEPS in out
    if "--defer-controller" in args:
        assert not target.exists()
    else:
        assert target.read_bytes() == controller_script_bytes()


@pytest.mark.parametrize("windows", [True, False])
@pytest.mark.parametrize("original", [None, OLD, controller_script_bytes()], ids=["absent", "old", "current"])
def test_managed_plan_never_installs_the_controller(target, monkeypatch, capsys, windows, original):
    if original is not None:
        seed(target)
        target.write_bytes(original)
        before = target.stat()
    args = [*DEFER]
    if windows:
        args.append("--no-bridge")
        monkeypatch.setattr(install.bridge, "install_release", lambda: pytest.fail("touched Program Files"))
    else:
        monkeypatch.setattr(install.sys, "platform", "darwin")
    monkeypatch.setattr(install, "install_mcp_clients", lambda: pytest.fail("changed clients"))
    install.main(args)
    report = json.loads(capsys.readouterr().out)
    assert "controller_script" not in report
    assert ("bridge" in report) != windows
    assert ("midi_ports" in report) == windows
    plan = report["controller_plan"]
    assert set(plan) == {"status", "detail", "path", "sha256", "previous_sha256", "script_base64"}
    assert plan["status"] == "OK" and plan["detail"]
    assert Path(plan["path"]) == target
    assert base64.b64decode(plan["script_base64"], validate=True) == controller_script_bytes()
    assert plan["sha256"] == hashlib.sha256(controller_script_bytes()).hexdigest()
    if original is None:
        assert plan["previous_sha256"] is None
        assert not target.parent.parent.exists()
    else:
        assert plan["previous_sha256"] == hashlib.sha256(original).hexdigest()
        assert target.read_bytes() == original
        assert target.stat().st_mtime_ns == before.st_mtime_ns


@pytest.mark.parametrize("flags", [
    [], ["--json"], ["--no-clients"], ["--json", "--no-clients", "--bridge-only"],
    ["--json", "--no-clients", "--bridge", "elsewhere"], [*DEFER],
])
def test_bad_managed_flags_never_start_setup(monkeypatch, flags):
    monkeypatch.setattr(install, "install_all", lambda *a, **k: pytest.fail("ran setup"))
    with pytest.raises(SystemExit) as refusal:
        install.main(["--defer-controller", *flags])
    assert refusal.value.code == 2


@pytest.mark.parametrize("event", ["changed", "removed", "root-changed", "opened", "io-error"])
@pytest.mark.parametrize("defer", [True, False])
def test_late_changes_cannot_authorize_a_controller(target, monkeypatch, event, defer):
    seed(target)
    other = target.parents[3] / "other" / "FL Studio" / "Settings"
    other.mkdir(parents=True)

    def during_warm():
        if event == "changed":
            target.write_bytes(b"user edit")
        elif event == "removed":
            target.unlink()
        elif event == "root-changed":
            monkeypatch.setattr(install, "fl_settings_dirs", lambda: [other])
        elif event == "opened":
            monkeypatch.setattr(install, "fl_process_running", lambda: True)
        else:
            raise OSError("disk full")
        return InstallStep(status="OK", detail="warm")

    monkeypatch.setattr(install, "warm", during_warm)
    report = install.install_all(with_clients=False, with_bridge=False, defer_controller=defer)
    result = report["controller_plan" if defer else "controller_script"]
    assert result.status != "OK" and "script_base64" not in result.model_dump()
    assert not (other / "Hardware").exists()
    assert (target.read_bytes() if target.exists() else None) == {
        "changed": b"user edit", "removed": None,
    }.get(event, OLD)


@pytest.mark.parametrize("kind", ["file", "missing", "directory", "hardlink"])
def test_unsafe_controller_targets_are_refused(target, tmp_path, kind):
    other = tmp_path / "unrelated"
    other.write_bytes(OLD)
    if kind == "directory":
        target.parent.parent.mkdir()
        target.parent.symlink_to(tmp_path, target_is_directory=True)
    else:
        target.parent.mkdir(parents=True)
        if kind == "hardlink":
            target.hardlink_to(other)
        else:
            target.symlink_to(other if kind == "file" else tmp_path / "absent")
    for defer in (True, False):
        report = install.install_all(with_clients=False, defer_controller=defer)
        assert report["controller_plan" if defer else "controller_script"].status == "FAIL"
    assert other.read_bytes() == OLD
    assert not (tmp_path / "device_FLMCP.py").exists() and not (tmp_path / "absent").exists()


def test_atomic_promotion_failure_preserves_old_controller(target, monkeypatch):
    seed(target)
    seen = []

    def locked(source, dest):
        assert Path(source).parent == target.parent and Path(source).suffix != ".py"
        assert Path(source).read_bytes() == controller_script_bytes()
        assert Path(dest) == target and target.read_bytes() == OLD
        seen.append(dest)
        raise PermissionError("file in use")

    monkeypatch.setattr(os, "replace", locked)
    report = install.install_all(with_bridge=False, with_clients=False)
    assert report["controller_script"].status == "FAIL" and seen
    assert target.read_bytes() == OLD
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("event", ["opened", "edit", "short-write", "sync-failed"])
def test_last_precommit_check_preserves_the_destination(target, monkeypatch, event):
    seed(target)

    def at_sync(fd):
        if event == "opened":
            monkeypatch.setattr(install, "fl_process_running", lambda: True)
        elif event == "edit":
            target.write_bytes(b"changed while staging")
        elif event == "short-write":
            os.ftruncate(fd, 3)
        else:
            raise OSError("write failed")

    monkeypatch.setattr(os, "fsync", at_sync)
    report = install.install_all(with_bridge=False, with_clients=False)
    assert report["controller_script"].status == "FAIL"
    assert target.read_bytes() == (b"changed while staging" if event == "edit" else OLD)
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("windows", [False, True])
def test_failed_plan_cannot_publish_and_retry_is_idempotent(target, monkeypatch, capsys, windows):
    seed(target)
    args = ["--no-clients", "--json"]
    if windows:
        args.append("--no-bridge")
    else:
        monkeypatch.setattr(install.sys, "platform", "darwin")
    with monkeypatch.context() as failed:
        failed.setattr(install, "warm", lambda: InstallStep(status="FAIL", detail="failed"))
        with pytest.raises(SystemExit) as exc:
            install.main([*args, "--defer-controller"])
        assert exc.value.code == 1
        report = json.loads(capsys.readouterr().out)
        assert report["warm"]["status"] == "FAIL" and "controller_script" not in report
        assert set(report["controller_plan"]) == {"status", "detail"}
        assert target.read_bytes() == OLD

    install.main([*args, "--defer-controller"])
    plan = json.loads(capsys.readouterr().out)["controller_plan"]
    assert target.read_bytes() == OLD
    install.main(args)
    result = json.loads(capsys.readouterr().out)
    assert result["controller_script"]["status"] == "OK" and "controller_plan" not in result
    assert target.read_bytes() == base64.b64decode(plan["script_base64"]) == controller_script_bytes()
    before = target.stat()
    install.main(args)
    assert "already current" in json.loads(capsys.readouterr().out)["controller_script"]["detail"]
    assert target.stat().st_mtime_ns == before.st_mtime_ns
