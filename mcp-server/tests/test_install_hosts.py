"""Exercise standalone setup and Desktop re-planning with disposable FL trees."""

import base64
import hashlib
import json
import plistlib
from pathlib import Path

import pytest
from test_install_bridge import Release
from test_install_midi import IL, _FakeRegistry

from fl_mcp import profile
from fl_mcp.fl import bridge, install, paths

REAL_REGISTRY = install.CurrentUserRegistry


@pytest.fixture
def studio(tmp_path, monkeypatch):
    home = tmp_path / "user"
    programs = tmp_path / "Program Files"
    applications = home / "Applications"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(paths, "SYSTEM_APPLICATIONS", tmp_path / "Applications")
    monkeypatch.setenv("PROGRAMFILES", str(programs))
    monkeypatch.delenv("FL_APP", raising=False)
    monkeypatch.setattr(install, "fl_process_running", lambda: False)
    monkeypatch.setattr(bridge, "fl_process_running", lambda: False)
    monkeypatch.setattr(bridge.subprocess, "run", lambda *a, **kw: None)
    monkeypatch.setattr(profile, "_arch", lambda: "arm64")
    monkeypatch.setattr(profile, "_windows_version", lambda path: path.read_text())
    monkeypatch.setattr(install, "check_midi_ports", lambda: install.InstallStep(status="OK", detail="open"))
    registry = _FakeRegistry()
    monkeypatch.setattr(install, "CurrentUserRegistry", lambda: registry)
    custom = home / "My music"
    monkeypatch.setattr(paths, "_windows_registry_user_data_dir", lambda: custom if paths.sys.platform == "win32" else None)
    settings = custom / "FL Studio/Settings"
    settings.mkdir(parents=True)
    (home / "Documents/Image-Line/FL Studio/Settings").mkdir(parents=True)
    reg = paths.reg_xml_path()
    reg.parent.mkdir(parents=True)
    monkeypatch.setattr(bridge.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("network access"))

    def create(platform, builds, majors):
        monkeypatch.setattr(paths.sys, "platform", platform)
        apps = []
        for name, version in builds:
            if platform == "win32":
                app = programs / "Image-Line" / name / "FL64.exe"
                app.parent.mkdir(parents=True)
                app.write_text(version)
                app.with_name("FLEngine_x64.dll").write_bytes(b"engine")
            else:
                app = applications / f"{name}.app"
                contents = app / "Contents"
                (contents / "Libs").mkdir(parents=True)
                (contents / "Libs/FLEngine_x64.dylib").write_bytes(b"engine")
                (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": version}))
            paths.bridge_plugin_dir(app).parent.mkdir(parents=True)
            apps.append(app)
        for major in majors:
            registry.keys[rf"{IL}\FL Studio {major}\General"] = {"Keep": "mine"}
        keys = "".join(f'<Key Name="FL Studio {major}"/>' for major in majors)
        reg.write_text(f'<XMLReg><Key Name="Image-Line">{keys}<Key Name="Shared"><Key Name="Paths">'
                       f'<Value Name="Shared data" Type="2">{custom}/</Value></Key></Key></Key></XMLReg>')
        return apps

    return create, registry, reg, settings


BUILDS = [
    ("FL Studio 2025", "25.2.5.5319"),
    ("FL Studio 2026", "26.2.3.5893"),
    ("FL Studio Preview", "41.3.2.7111"),
    ("FL Studio 26.1", "26.1.6.5500"),
]


def test_windows_installed_majors_only(studio):
    create, registry, _, settings = studio
    create("win32", BUILDS, [25, 26, 41, 90])
    report = install.install_all(with_bridge=False, with_clients=False)
    assert report["midi_assignment"].status == "OK"
    for major in (25, 26, 41):
        root = rf"{IL}\FL Studio {major}"
        assert registry.values(root + r"\Devices\MIDI input\FLMCP Req").get("Enabled") == "1"
        assert registry.values(root + r"\General")["Keep"] == "mine"
    assert not registry.values(rf"{IL}\FL Studio 90\Devices\MIDI input\FLMCP Req")
    assert (settings / "Hardware/FLMCP/device_FLMCP.py").exists()


def listing(capsys):
    install.main(["--json", "--list-hosts"])
    return json.loads(capsys.readouterr().out)["hosts"]


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_listing_is_read_only_and_orders_actual_versions(studio, platform, monkeypatch, capsys, tmp_path):
    create, registry, reg, settings = studio
    apps = create(platform, BUILDS, [25, 26, 90])
    for module in (install, bridge):
        monkeypatch.setattr(module, "fl_process_running", lambda: pytest.fail("checked for running FL"))
    monkeypatch.setattr(install, "check_midi_ports", lambda: pytest.fail("opened MIDI"))
    plugin = paths.bridge_plugin_dir(apps[0])
    plugin.mkdir()
    (plugin / paths.bridge_binary_name()).write_bytes(b"installed")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    rows = listing(capsys)
    assert [r["app"] for r in rows] == [str(apps[i]) for i in (2, 1, 3, 0)]
    assert [r["state"] for r in rows] == ["not_initialized", "ready", "ready", "ready"]
    assert rows[-1] == {
        "app": str(apps[0]), "version": "25.2.5", "major": 25, "build": 5319,
        "host": {"engine": digest(b"engine"), "launcher": digest(b"25.2.5.5319") if platform == "win32" else None},
        "state": "ready", "bridge_sha256": digest(b"installed"),
    }
    assert rows[0]["bridge_sha256"] is None
    monkeypatch.setenv("FL_APP", str(apps[0]))
    assert listing(capsys) == [rows[-1]]
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert len(registry.keys) == 3 and not (settings / "Hardware").exists()


def test_listing_isolates_rejections_and_does_not_follow_links(studio, monkeypatch, capsys):
    create, _, reg, _ = studio
    apps = create("darwin", BUILDS, [25, 26, 41])
    apps[0].joinpath("Contents/Info.plist").write_bytes(b"bad")
    paths.bridge_plugin_dir(apps[1]).symlink_to(reg.parent, target_is_directory=True)
    off = '<Key Name="General"><Value Name="Enable MIDI output" Type="2">0</Value></Key>'
    reg.write_text(reg.read_text().replace('<Key Name="FL Studio 41"/>', f'<Key Name="FL Studio 41">{off}</Key>'))
    rows = listing(capsys)
    assert [r["state"] for r in rows] == ["midi_disabled", "linked", "ready", "unreadable"]
    assert all(rows[-1][k] is None for k in ("version", "build", "major", "host"))
    monkeypatch.setenv("FL_APP", str(apps[3]))
    reg.write_text(reg.read_text().replace('<Key Name="FL Studio 26"/>', '<Key Name="FL Studio 26"/>' * 2))
    assert listing(capsys)[0]["state"] == "invalid_preferences"


def test_no_hosts_and_bad_listing_flags(studio, capsys):
    studio[0]("darwin", [], [90])
    assert listing(capsys) == []
    for flags in ([], ["--json", "--no-bridge"], ["--json", "--bundle", "media"], ["--json", "--plan-devices"]):
        with pytest.raises(SystemExit, match="2"):
            install.main(["--list-hosts", *flags])


def test_serial_desktop_plans_resnapshot_the_shared_file(studio, monkeypatch, capsys, tmp_path):
    create, _, reg, settings = studio
    apps = create("darwin", BUILDS, [25, 26, 41, 90])
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    for name, data in Release({bridge.RELEASE_ASSETS["darwin"]: b"asset"}).files.items():
        (bundle / name).write_bytes(data)
    for index in (1, 0, 3):
        monkeypatch.setenv("FL_APP", str(apps[index]))
        before = reg.read_bytes()
        install.main(["--json", "--plan-devices", "--bundle", str(bundle)])
        report = json.loads(capsys.readouterr().out)
        devices = report["devices"]
        assert devices["build"] == int(BUILDS[index][1].split(".")[-1])
        assert devices["host"] == listing(capsys)[0]["host"]
        assert Path(devices["library"]).parent == paths.bridge_plugin_dir(apps[index])
        assert "client_engines" in report and Path(report["controller_plan"]["path"]).is_relative_to(settings)
        midi = devices["files"]["midi"]
        assert midi["previous"] == digest(before) and reg.read_bytes() == before
        after = base64.b64decode(midi["data"])
        assert (after == before) == (index == 3)
        reg.write_bytes(after)  # Desktop commits the pending plan before requesting another one.
    assert all(install._reg_xml_state(reg.read_text(), major) == "ok" for major in (25, 26))
    assert all(install._reg_xml_state(reg.read_text(), major) == "stale" for major in (41, 90))


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_standalone_installs_each_bridge_and_commits_shared_resources_once(
    studio, platform, monkeypatch, capsys, tmp_path,
):
    create, registry, reg, settings = studio
    apps = create(platform, BUILDS, [25, 26, 41, 90])
    original = reg.read_bytes()
    release = Release({bridge.RELEASE_ASSETS[platform]: b"asset"})
    monkeypatch.setattr(bridge, "fetch", release)
    writes = []
    write = registry.set_values

    def record(key, values):
        writes.append(key)
        write(key, values)

    monkeypatch.setattr(registry, "set_values", record)
    for attempt in range(2):
        install.main(["--json", "--no-clients"])
        report = json.loads(capsys.readouterr().out)
        assert all(report[k]["status"] == "OK" for k in ("bridge", "controller_script", "midi_assignment"))
        assert (settings / "Hardware/FLMCP/device_FLMCP.py").exists()
        assert not (Path.home() / "Documents/Image-Line/FL Studio/Settings/Hardware").exists()
        assert len(release.fetched) == 2 + attempt
        for app in apps:
            directory = paths.bridge_plugin_dir(app)
            assert (directory / paths.bridge_binary_name()).read_bytes() == b"asset"
            assert (directory / profile.BRIDGE_BUILD_RECORD).read_text().strip() == profile.require_installation(app).label()
        if platform == "darwin":
            assert all(install._reg_xml_state(reg.read_text(), major) == "ok" for major in (25, 26, 41))
            assert '<Key Name="FL Studio 90"/>' in reg.read_text()
            assert reg.with_name("reg.xml.bak").read_bytes() == original
        else:
            assert len(writes) == len(set(writes)) == 3 * (len(install.WINDOWS_ASSIGNMENT) + len(install.FL_OPTIONS))


@pytest.mark.parametrize("platform", ["darwin", "win32"])
@pytest.mark.parametrize("majors,opened", [([26], [26]), ([25, 26], [25]), ([25, 26], [26]), ([25, 26], [25, 26])])
@pytest.mark.parametrize("with_bridge", [False, True])
def test_plain_setup_only_changes_initialized_hosts(studio, platform, majors, opened, with_bridge, monkeypatch, capsys):
    create, registry, reg, settings = studio
    apps = create(platform, [BUILDS[m - 25] for m in majors], opened)
    script = settings / "Hardware/FLMCP/device_FLMCP.py"
    script.parent.mkdir(parents=True)
    script.write_bytes(b"previous controller")
    monkeypatch.setattr(bridge, "fetch", Release({bridge.RELEASE_ASSETS[platform]: b"new bridge"}))
    install.main(["--no-clients"] if with_bridge else ["--no-clients", "--no-bridge"])
    output = capsys.readouterr().out
    assert "Next: open your song" in output and "Next: open FLMCP Agent.flp" not in output
    assert script.read_bytes() == install.controller_script_bytes()
    for major, app in zip(majors, apps, strict=True):
        if platform == "darwin":
            assert install._reg_xml_state(reg.read_text(), major) == ("ok" if major in opened else "no_fl")
        else:
            key = rf"{IL}\FL Studio {major}"
            if major in opened:
                assert registry.values(key + r"\Devices\MIDI input\FLMCP Req")["Enabled"] == "1"
            else:
                assert all(not k.startswith(key) for k in registry.keys)
        if major not in opened:
            assert f"Skipped {app}" in output and "open this version once" in output
        plugin = paths.bridge_plugin_dir(app)
        if with_bridge and major in opened:
            assert (plugin / paths.bridge_binary_name()).read_bytes() == b"new bridge"
        else:
            assert not plugin.exists()


@pytest.mark.parametrize("platform", ["darwin", "win32"])
@pytest.mark.parametrize("single", [False, True])
def test_bad_app_does_not_redirect_setup_or_block_a_sibling(studio, platform, single, monkeypatch):
    create, registry, reg, settings = studio
    bad, *others = create(platform, BUILDS[:1 if single else 2], [25, 26])
    metadata = bad if platform == "win32" else bad / "Contents/Info.plist"
    if platform == "darwin":
        from fl_mcp.fl import process

        monkeypatch.setattr(process, "_mac_pids", lambda name: [])
        monkeypatch.setattr(install, "fl_process_running", process.fl_process_running)
    metadata.write_bytes(b"<plist><dict>")
    monkeypatch.setattr(bridge, "fetch", Release({bridge.RELEASE_ASSETS[platform]: b"asset"}))
    result = install.install_all(with_clients=False)
    assert str(bad) in result["bridge" if single else "skipped_hosts"].detail
    assert not paths.bridge_plugin_dir(bad).exists() and metadata.read_bytes() == b"<plist><dict>"
    assert install._reg_xml_state(reg.read_text(), 25) == "stale"
    assert not registry.values(rf"{IL}\FL Studio 25\Devices\MIDI input\FLMCP Req")
    if single:
        assert result["bridge"].status == "FAIL" and not (settings / "Hardware").exists()
    else:
        assert result["controller_script"].status == "OK" and bridge.installed(others[0]).installed


@pytest.mark.parametrize("platform", ["darwin", "win32"])
@pytest.mark.parametrize("fault", ["prerequisite", "second-bridge", "controller", "interrupt", "after-rename"])
def test_bridge_and_controller_recover_together(studio, platform, fault, monkeypatch):
    create, _, _, settings = studio
    apps = create(platform, BUILDS[:2], [25, 26])
    script = settings / "Hardware/FLMCP/device_FLMCP.py"
    script.parent.mkdir(parents=True)
    script.write_bytes(b"old controller")
    older, newer = [paths.bridge_plugin_dir(app) for app in apps]
    newer.mkdir()
    (newer / paths.bridge_binary_name()).write_bytes(b"old bridge")
    (newer / bridge.SOURCE_RECORD).write_bytes(b"fl-studio-agent v0.1.10 release\r\n")

    def files():
        return {p: p.read_bytes() for folder in (older, newer, script.parent) for p in folder.glob("*")}

    original = files()
    release = Release({bridge.RELEASE_ASSETS[platform]: b"new bridge"})
    monkeypatch.setattr(bridge, "fetch", release)
    replace = Path.replace

    failed_dest = older / paths.bridge_binary_name() if fault == "second-bridge" else script

    def fail(path, dest):
        if dest != failed_dest or path.read_bytes() == original.get(dest):
            return replace(path, dest)
        assert (newer / paths.bridge_binary_name()).read_bytes() == b"new bridge"
        if fault == "after-rename":
            replace(path, dest)
            raise KeyboardInterrupt
        if fault == "interrupt":
            raise KeyboardInterrupt
        raise PermissionError("locked")

    with monkeypatch.context() as patch:
        if fault == "prerequisite":
            patch.setattr(install, "warm", lambda: install.InstallStep(status="FAIL", detail="failed"))
        else:
            patch.setattr(Path, "replace", fail)
        if fault in ("interrupt", "after-rename"):
            with pytest.raises(KeyboardInterrupt):
                install.install_all(with_clients=False)
        else:
            result = install.install_all(with_clients=False)
            assert result["bridge"].status != "OK" and result["controller_script"].status != "OK"
        if fault == "prerequisite":
            assert not release.fetched
    assert files() == original
    assert install.install_all(with_clients=False)["controller_script"].status == "OK"
    assert all(bridge.installed(app).sha256 == digest(b"new bridge") for app in apps)
    assert script.read_bytes() == install.controller_script_bytes()


@pytest.mark.parametrize("with_bridge", [False, True])
def test_partial_registry_failure_names_the_version_and_retry_finishes(studio, monkeypatch, capsys, with_bridge):
    create, registry, _, settings = studio
    apps = create("win32", BUILDS[:2], [25, 26])
    monkeypatch.setattr(bridge, "fetch", Release({bridge.RELEASE_ASSETS["win32"]: b"asset"}))
    target = settings / "Hardware/FLMCP/device_FLMCP.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    write = registry.set_values

    def denied(key, values):
        if "FL Studio 26" in key:
            raise PermissionError("denied")
        write(key, values)

    flags = ["--json", "--no-clients"]
    if not with_bridge:
        flags.append("--no-bridge")
    with monkeypatch.context() as fault:
        fault.setattr(registry, "set_values", denied)
        with pytest.raises(SystemExit, match="1"):
            install.main(flags)
    result = json.loads(capsys.readouterr().out)
    assert "FL Studio 26" in result["midi_assignment"]["detail"]
    assert registry.values(rf"{IL}\FL Studio 25\Devices\MIDI input\FLMCP Req")["Enabled"] == "1"
    assert target.read_bytes() == b"old"
    assert all(not paths.bridge_plugin_dir(app).exists() for app in apps)
    install.main(flags)
    assert all(bridge.installed(app).installed == with_bridge for app in apps)
    assert registry.values(rf"{IL}\FL Studio 26\Devices\MIDI input\FLMCP Req")["Enabled"] == "1"
    assert target.read_bytes() == install.controller_script_bytes()


def test_doctor_uses_one_host_for_build_and_bridge(studio, monkeypatch):
    from session_fakes import HELLO, FakeControl, make_session

    from fl_mcp.session import state

    create, _, _, _ = studio
    apps = create("darwin", BUILDS, [25, 26, 41])
    monkeypatch.setattr(state, "fl_process_running", lambda: False)
    monkeypatch.setattr(state, "fl_pids", lambda: [])
    monkeypatch.setattr(state, "_audio_status", lambda: ("ready", "ready"))
    monkeypatch.setattr(state, "running_fl_app", lambda pid: apps[0])

    def check(index, control=None):
        session, _ = make_session(control=control)
        report = session.doctor()
        assert report.fl_build == int(BUILDS[index][1].split(".")[-1])
        assert Path(report.bridge.path).parent == paths.bridge_plugin_dir(apps[index])
        return report

    check(2)
    for index in (0, 1):
        directory = paths.bridge_plugin_dir(apps[index])
        directory.mkdir()
        (directory / paths.bridge_binary_name()).write_bytes(bytes([index]))
    assert check(1).bridge.sha256 == digest(b"\x01")
    hello = HELLO.model_copy(update={"fl_version": (25, 2, 5, 5319)})
    assert check(0, FakeControl(hello=hello)).control_plane.connected
    monkeypatch.setenv("FL_APP", str(apps[2]))
    assert not check(2).bridge.installed
    mismatch = check(2, FakeControl(hello=hello))
    assert mismatch.status == "not_ready" and mismatch.control_plane.fault == "another_fl"
    monkeypatch.delenv("FL_APP")
    monkeypatch.setattr(state, "known_fl_pids", lambda: [1, 2])
    ambiguous = make_session()[0].doctor()
    assert ambiguous.control_plane.fault == "another_fl"
    assert ambiguous.fl_build is None and ambiguous.bridge.path == "unknown"


def test_windows_serial_plans_reread_each_major_and_never_publish(studio, monkeypatch, capsys, tmp_path):
    create, registry, _, _ = studio
    apps = create("win32", BUILDS, [25, 26, 41])
    bundle = tmp_path / "media"
    bundle.mkdir()
    for name, data in Release({bridge.RELEASE_ASSETS["win32"]: b"asset"}).files.items():
        (bundle / name).write_bytes(data)
    for index in (1, 0, 3):
        monkeypatch.setenv("FL_APP", str(apps[index]))
        before = json.dumps(registry.keys)
        install.main(["--json", "--plan-devices", "--bundle", str(bundle)])
        devices = json.loads(capsys.readouterr().out)["devices"]
        assert json.dumps(registry.keys) == before
        assert devices["host"] == listing(capsys)[0]["host"]
        assert Path(devices["library"]).parent == paths.bridge_plugin_dir(apps[index])
        assert devices["registry"]
        major = BUILDS[index][1].split(".")[0]
        for row in devices["registry"]:
            assert row["key"].startswith(rf"{IL}\FL Studio {major}" + "\\")
            assert (row["before"] == row["after"]) == (index == 3)
            registry.set_values(row["key"], row["after"])


@pytest.mark.parametrize("fault", ["running", "unreadable", "linked", "missing", "ambiguous", "disabled", "custom"])
def test_no_fallback_or_controller_switch_on_rejected_host(studio, monkeypatch, capsys, fault):
    create, _, reg, settings = studio
    apps = create("darwin", BUILDS[:2], [25, 26, 90])
    key = '<Key Name="FL Studio 26"/>'
    if fault == "running":
        monkeypatch.setattr(install, "fl_process_running", lambda: True)
    elif fault == "unreadable":
        (apps[1] / "Contents/Info.plist").write_bytes(b"bad")
    elif fault == "linked":
        link = apps[1].with_name("FL Studio Other.app")
        link.symlink_to(apps[1], target_is_directory=True)
        assert listing(capsys)[-1]["state"] == "linked"
    elif fault == "missing":
        reg.write_text(reg.read_text().replace(key, ""))
    elif fault == "ambiguous":
        reg.write_text(reg.read_text().replace(key, key * 2))
    elif fault == "disabled":
        off = '<Key Name="General"><Value Name="Enable MIDI output" Type="2">0</Value></Key>'
        reg.write_text(reg.read_text().replace(key, f'<Key Name="FL Studio 26">{off}</Key>'))
    else:
        reg.write_text(reg.read_text().replace("</XMLReg>", '<Value Name="Shared data">/other</Value></XMLReg>'))
    if fault in ("linked", "missing", "disabled", "unreadable", "ambiguous"):
        monkeypatch.setenv("FL_APP", str(link if fault == "linked" else apps[1]))
    before = reg.read_bytes()
    with pytest.raises(SystemExit, match="1"):
        install.main(["--json", "--no-clients", "--no-bridge"])
    report = json.loads(capsys.readouterr().out)
    assert report["controller_script"]["status"] != "OK"
    assert reg.read_bytes() == before and not reg.with_name("reg.xml.bak").exists()
    assert not (settings / "Hardware").exists()

    if fault in ("missing", "ambiguous", "disabled", "unreadable"):
        monkeypatch.delenv("FL_APP")
        install.main(["--json", "--no-clients", "--no-bridge"])
        report = json.loads(capsys.readouterr().out)
        assert str(apps[1]) in report["skipped_hosts"]["detail"]
        assert report["controller_script"]["status"] == "OK"
        assert reg.read_text() == install._patch_reg_xml(before.decode(), 25)


def test_interrupted_bridge_install_recovers_without_overwriting_a_foreign_bridge(studio, monkeypatch):
    create, _, reg, settings = studio
    older, newer = create("darwin", BUILDS[:2], [25, 26])
    release = Release({bridge.RELEASE_ASSETS["darwin"]: b"asset"})
    monkeypatch.setattr(bridge, "fetch", release)
    library = paths.bridge_plugin_dir(older) / paths.bridge_binary_name()
    library.parent.mkdir()
    library.write_bytes(b"user build")
    before = reg.read_bytes()
    failed = install.install_all(with_clients=False)
    assert failed["bridge"].status == "FAIL" and str(older) in failed["bridge"].detail
    assert not (settings / "Hardware").exists()
    assert library.read_bytes() == b"user build"
    current = paths.bridge_plugin_dir(newer) / paths.bridge_binary_name()
    assert not current.exists()
    library.unlink()
    again = install.install_all(with_clients=False)
    assert again["controller_script"].status == "OK"
    assert library.read_bytes() == b"asset" and current.read_bytes() == b"asset"
    assert reg.with_name("reg.xml.bak").read_bytes() == before


@pytest.mark.parametrize("pinned", [False, True])
def test_any_open_mac_version_blocks_setup_even_when_pinned(studio, monkeypatch, pinned):
    from subprocess import CompletedProcess

    from fl_mcp.fl import process

    create, _, reg, settings = studio
    apps = create("darwin", BUILDS[:2], [25, 26])
    for app, name in zip(apps, ("OsxFL", "FutureFL"), strict=True):
        plist = app / "Contents/Info.plist"
        plist.write_bytes(plistlib.dumps({**plistlib.loads(plist.read_bytes()), "CFBundleExecutable": name}))
    if pinned:
        monkeypatch.setenv("FL_APP", str(apps[1]))
    seen = []

    def probe(args, **kwargs):
        assert args[:2] == ["pgrep", "-x"]
        seen.append(args[2])
        return CompletedProcess(args, 0, "413\n", "") if args[2] == "OsxFL" else CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(process.subprocess, "run", probe)
    monkeypatch.setattr(install, "fl_process_running", process.fl_process_running)
    before = reg.read_bytes()
    report = install.install_all(with_clients=False, with_bridge=False)
    assert set(seen) == {"OsxFL", "FutureFL"}
    assert report["midi_assignment"].status != "OK" and report["controller_script"].status != "OK"
    assert install.configure_midi((26,)).status != "OK"
    assert reg.read_bytes() == before and not reg.with_name("reg.xml.bak").exists()
    assert not (settings / "Hardware").exists()


def test_closed_doctor_and_plan_choose_the_same_installed_bridge(studio, monkeypatch, capsys, tmp_path):
    from session_fakes import make_session

    from fl_mcp.session import state

    create, _, _, _ = studio
    older, newer = create("darwin", BUILDS[:2], [25, 26])
    plugin = paths.bridge_plugin_dir(older)
    plugin.mkdir()
    (plugin / paths.bridge_binary_name()).write_bytes(b"asset")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    for name, data in Release({bridge.RELEASE_ASSETS["darwin"]: b"asset"}).files.items():
        (bundle / name).write_bytes(data)
    monkeypatch.setattr(state, "fl_process_running", lambda: False)
    monkeypatch.setattr(state, "fl_pids", lambda: [])
    monkeypatch.setattr(state, "_audio_status", lambda: ("ready", "ready"))
    for app in (None, newer, older):
        if app:
            monkeypatch.setenv("FL_APP", str(app))
        report = make_session()[0].doctor()
        install.main(["--json", "--plan-devices", "--bundle", str(bundle)])
        devices = json.loads(capsys.readouterr().out)["devices"]
        assert devices["build"] == report.fl_build == (5893 if app == newer else 5319)
        assert devices["library"] == report.bridge.path


@pytest.mark.parametrize(("case", "build"), [
    ("installed", 5319), ("pinned", 5893), ("unreadable", None), ("missing", None),
])
def test_connect_reports_ambiguous_settings_as_json_before_any_send(studio, monkeypatch, capsys, case, build):
    from session_fakes import HELLO, FakeControl, make_session

    from fl_mcp import doctor
    from fl_mcp.session import state

    create, _, reg, _ = studio
    apps = create("darwin", [] if case == "missing" else BUILDS[:2], [25, 26])
    if apps:
        plugin = paths.bridge_plugin_dir(apps[0])
        plugin.mkdir()
        (plugin / paths.bridge_binary_name()).write_bytes(b"asset")
    if case in ("pinned", "unreadable"):
        monkeypatch.setenv("FL_APP", str(apps[1]))
    if case == "unreadable":
        (apps[1] / "Contents/Info.plist").write_bytes(b"bad")
    reg.write_text(reg.read_text().replace("</XMLReg>", '<Value Name="Shared data">/other</Value></XMLReg>'))
    session, _ = make_session(control=FakeControl(hello=HELLO))
    monkeypatch.setattr(state, "running_fl_app", lambda pid: pytest.fail("probed an ambiguous host"))
    monkeypatch.setattr("fl_mcp.session.attach.ensure_bridge", lambda *a, **kw: pytest.fail("attempted attachment"))
    monkeypatch.setattr("fl_mcp.session.create_session", lambda **kw: session)
    monkeypatch.delenv("FLMCP_SPOOL_ROOT", raising=False)
    assert doctor.main(["--connect", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "not_ready" and not report["project_session"]
    assert report["note_plane"]["fault"] == "probe_failed"
    assert "Conflicting" in report["note_plane"]["detail"]
    assert report["fl_build_supported"] is (build is not None)
    assert report["fl_build"] == build
    assert report["bridge"]["installed"] is (case == "installed")
    if build is not None:
        with pytest.raises(SystemExit, match="1"):
            install.main(["--json", "--plan-devices"])
        assert json.loads(capsys.readouterr().out)["setup"]["code"] == "invalid_preferences"


@pytest.mark.parametrize("kind", [4, 2], ids=["REG_DWORD", "REG_EXPAND_SZ"])
def test_non_string_registry_assignment_is_never_current(studio, monkeypatch, capsys, kind):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from fl_mcp.fl.device_plan import PlanError, registry_plan

    create, registry, _, _ = studio
    create("win32", [BUILDS[1]], [26])
    for section, values in {**install.WINDOWS_ASSIGNMENT, **install.FL_OPTIONS}.items():
        registry.set_values(rf"{IL}\FL Studio 26\{section}", values)
    general = rf"{IL}\FL Studio 26\General"

    def enum(key, index):
        items = list(registry.keys[key.enter_result].items())
        if index == len(items):
            raise OSError("no more values")
        name, value = items[index]
        if name == "Enable MIDI output":
            return name, 1 if kind == 4 else "1", kind
        return name, value, 1

    winreg = SimpleNamespace(OpenKey=lambda hive, path: nullcontext(path), HKEY_CURRENT_USER=1, EnumValue=enum)
    monkeypatch.setattr(install, "winreg", winreg, raising=False)
    monkeypatch.setattr(registry, "values", REAL_REGISTRY.values.__get__(registry))
    before = json.dumps(registry.keys)
    with pytest.raises(PlanError, match="Enable MIDI output") as error:
        registry_plan(registry, 26)
    assert error.value.code == "invalid_preferences"
    assert listing(capsys)[0]["state"] == "invalid_preferences"
    assert install.configure_midi_registry(registry, (26,)).status != "OK"
    assert json.dumps(registry.keys) == before and registry.keys[general]["Keep"] == "mine"
