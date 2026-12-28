"""fl-mcp-install's Bridge step: the checksum-verified release download and
--bridge PATH, both placing the library where FL loads it (fl/bridge.py)."""

import base64
import hashlib
import http.client
import json
import os
import plistlib
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

from fl_mcp import profile
from fl_mcp.controller_version import controller_script_bytes
from fl_mcp.fl import bridge, device_plan, install

DYLIB = "FL MCP Bridge_x64.dylib"
ASSET = bridge.RELEASE_ASSETS["darwin"]


@pytest.fixture
def fl(tmp_path, monkeypatch):
    """A macOS FL install under tmp_path, FL closed; returns the Bridge folder."""
    effects = tmp_path / "FL Studio.app" / "Contents" / "Resources" / "FL" / "Plugins" / "Fruity" / "Effects"
    effects.mkdir(parents=True)
    monkeypatch.setattr(bridge.sys, "platform", "darwin")
    monkeypatch.setattr(bridge.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("unexpected network access"))
    monkeypatch.setattr(bridge, "fl_process_running", lambda: False)
    monkeypatch.setattr(bridge.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setenv("FL_APP", str(tmp_path / "FL Studio.app"))
    monkeypatch.setattr(bridge, "__version__", "0.1.2")
    return effects / "FL MCP Bridge"


class Release:
    """A fake GitHub release: SHA256SUMS plus assets, recording every download."""

    def __init__(self, assets: dict[str, bytes], sums: dict[str, bytes] | bytes | None = None):
        self.assets = assets
        listed = sums if sums is not None else assets
        if not isinstance(listed, bytes):
            listed = "".join(f"{hashlib.sha256(d).hexdigest()}  {n}\n" for n, d in listed.items()).encode()
        self.files = {"SHA256SUMS": listed}
        self.files.update(assets)
        self.fetched: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.fetched.append(url)
        name = url.rsplit("/", 1)[1]
        if name not in self.files:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        return self.files[name]


def release_input(asset, default):
    """A candidate replaces only the transport bytes. Never load or execute it."""
    requested = os.environ.get("FLMCP_TEST_BRIDGE")
    if not requested or Path(requested).name != asset:
        return Release({asset: default})
    source = Path(requested)
    payload = source.read_bytes()
    assert payload, "Empty Bridge candidate"
    # Use the independent release manifest, never a checksum made from this download.
    return Release({asset: payload}, source.with_name("SHA256SUMS").read_bytes())


def check_placed(path, release, asset, capsys):
    data = path.read_bytes()
    assert data == release.assets[asset]
    if Path(os.environ.get("FLMCP_TEST_BRIDGE", "")).name == asset:
        with capsys.disabled():
            print(f"Bridge readback {asset} {hashlib.sha256(data).hexdigest()}", flush=True)


def test_release_bridge_is_downloaded_verified_and_installed_from_the_matching_tag(fl):
    release = Release({ASSET: b"universal bridge"})

    step = bridge.install_release(fetch=release)

    assert step.status == "OK" and "(fl-studio-agent v0.1.2 release, installed)" in step.detail
    assert release.fetched == [f"{bridge.RELEASE_DOWNLOAD}/v0.1.2/SHA256SUMS", f"{bridge.RELEASE_DOWNLOAD}/v0.1.2/{ASSET}"]
    assert (fl / DYLIB).read_bytes() == b"universal bridge"
    assert (fl / "Plugin.nfo").read_text() == "ps_Vendorname=FL MCP\n"
    report = bridge.installed()
    assert report.installed and report.source == "fl-studio-agent v0.1.2 release"
    assert report.sha256 == hashlib.sha256(b"universal bridge").hexdigest()


def test_rerun_with_the_release_already_installed_downloads_only_the_checksums(fl):
    release = Release({ASSET: b"universal bridge"})
    bridge.install_release(fetch=release)
    release.fetched.clear()

    step = bridge.install_release(fetch=release)

    assert step.status == "OK" and "already current" in step.detail
    assert release.fetched == [f"{bridge.RELEASE_DOWNLOAD}/v0.1.2/SHA256SUMS"]


def test_a_current_bridge_reruns_without_writing_anything(fl, monkeypatch):
    """A rerun from a terminal that is not elevated (Windows Program Files is read-only
    there) must report the installed Bridge already current, not Permission denied:
    0.1.3 rewrote Plugin.nfo on every run and said "bridge needs you" (2026-10-27)."""
    release = Release({ASSET: b"universal bridge"})
    bridge.install_release(fetch=release)

    def read_only(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(self))

    record = fl / bridge.SOURCE_RECORD  # as Windows' text mode wrote it before this fix
    record.write_bytes(record.read_bytes().replace(b"\n", b"\r\n"))
    monkeypatch.setattr(bridge.Path, "write_bytes", read_only)
    monkeypatch.setattr(bridge.Path, "write_text", read_only)
    step = bridge.install_release(fetch=release)

    assert step.status == "OK" and "already current" in step.detail
    assert (fl / "Plugin.nfo").read_bytes() == b"ps_Vendorname=FL MCP\n"  # byte-identical to before


def test_a_download_that_does_not_match_the_checksum_is_never_installed(fl):
    """A corrupt or truncated download must not reach FL's plugin folder."""
    release = Release({ASSET: b"truncated"}, sums={ASSET: b"the real bridge"})

    step = bridge.install_release(fetch=release)

    assert step.status == "FAIL" and "nothing was installed" in step.detail
    assert not (fl / DYLIB).exists()


def test_no_release_or_no_network_is_advice_with_the_build_yourself_path(fl):
    def offline(url):
        raise urllib.error.URLError("no network")

    for fetch in (offline, Release({})):
        step = bridge.install_release(fetch=fetch)
        assert step.status == "WARN" and "--bridge PATH" in step.detail
    assert not fl.exists()


def test_a_local_version_suffix_maps_to_its_release_tag(monkeypatch):
    monkeypatch.setattr(bridge, "__version__", "0.1.2+g1234abc")
    assert bridge.release_tag() == "v0.1.2"


def test_running_fl_is_advice_for_the_default_install_and_a_failure_for_an_explicit_one(fl, tmp_path, monkeypatch):
    """FL holds the library open. A default install says close FL and rerun; an
    install the user asked for with --bridge exits nonzero instead."""
    monkeypatch.setattr(bridge, "fl_process_running", lambda: True)
    assert bridge.install_release(fetch=Release({ASSET: b"x"})).status == "WARN"
    built = tmp_path / DYLIB
    built.write_bytes(b"mine")
    assert bridge.install_built(built).status == "FAIL"
    assert not fl.exists()


def test_install_built_places_your_library_and_refuses_the_wrong_one(fl, tmp_path):
    built = tmp_path / "build" / DYLIB
    built.parent.mkdir()
    built.write_bytes(b"bridge v1")

    first = bridge.install_built(built)
    again = bridge.install_built(built)

    assert first.status == "OK" and "installed" in first.detail
    assert again.status == "OK" and "already current" in again.detail
    assert bridge.installed().source == f"local build {built}"
    wrong = tmp_path / "FL MCP Bridge_x64.dll"
    wrong.write_bytes(b"dll")
    assert bridge.install_built(wrong).status == "FAIL"
    assert bridge.install_built(tmp_path / "missing" / DYLIB).status == "FAIL"


def test_unsupported_os_gets_no_download(monkeypatch):
    monkeypatch.setattr(bridge.sys, "platform", "linux")
    release = Release({})
    assert bridge.install_release(fetch=release).status == "WARN"
    assert release.fetched == []


def test_install_main_routes_the_bridge_flags(mac_release, monkeypatch, tmp_path):
    from test_install_midi import FRESH

    (tmp_path / "reg.xml").write_text(FRESH)
    monkeypatch.setattr(install, "reg_xml_path", lambda: tmp_path / "reg.xml")
    calls = []
    monkeypatch.setattr(install, "install_agent_project", lambda: install.InstallStep(status="OK", detail="p"))
    monkeypatch.setattr(install, "remove_retired_script", lambda: install.InstallStep(status="OK", detail="n"))
    monkeypatch.setattr(install, "fl_settings_dirs", lambda: [tmp_path])
    monkeypatch.setattr(install, "fl_process_running", lambda: False)
    monkeypatch.setattr(install, "configure_midi", lambda majors: install.InstallStep(status="OK", detail="m"))
    monkeypatch.setattr(install.sys, "platform", "darwin")
    monkeypatch.setattr(install.bridge, "_install_release", lambda *args: calls.append("release") or install.InstallStep(status="OK", detail="r"))
    monkeypatch.setattr(install.bridge, "install_built", lambda p, **kw: calls.append(p) or install.InstallStep(status="OK", detail="b"))

    assert "bridge" in install.install_all()
    assert "bridge" not in install.install_all(with_bridge=False)
    install.install_all(tmp_path / DYLIB)

    assert calls == ["release", tmp_path / DYLIB]


def test_a_cut_connection_is_advice_not_a_traceback(fl):
    """IncompleteRead is an http.client error, not an OSError; it must still become a WARN."""
    release = Release({ASSET: b"x"})

    def cut(url):
        if url.endswith(ASSET):
            raise http.client.IncompleteRead(b"par")
        return release(url)

    step = bridge.install_release(fetch=cut)

    assert step.status == "WARN"
    assert not fl.exists()


def test_an_upgrade_swaps_the_library_whole_and_leaves_no_partial_file(fl):
    bridge.install_release(fetch=Release({ASSET: b"v1"}))
    step = bridge.install_release(fetch=Release({ASSET: b"v2"}))

    assert step.status == "OK" and "installed" in step.detail
    assert (fl / DYLIB).read_bytes() == b"v2"
    assert sorted(p.name for p in fl.iterdir()) == [DYLIB, "Plugin.nfo", bridge.SOURCE_RECORD]


def test_a_contributors_local_build_is_kept_by_a_plain_rerun(fl, tmp_path):
    built = tmp_path / DYLIB
    built.write_bytes(b"my build")
    bridge.install_built(built)

    step = bridge.install_release(fetch=Release({ASSET: b"release build"}))

    assert step.status == "OK" and "kept" in step.detail
    assert (fl / DYLIB).read_bytes() == b"my build"


def test_an_already_current_bridge_needs_no_fl_restart(fl, monkeypatch):
    release = Release({ASSET: b"bridge"})
    bridge.install_release(fetch=release)
    monkeypatch.setattr(bridge, "fl_process_running", lambda: True)

    step = bridge.install_release(fetch=release)

    assert step.status == "OK" and "already current" in step.detail


def test_the_download_is_verified_by_the_os_trust_store(monkeypatch):
    """Windows fills its root store on demand, so Python's own check failed on a fresh
    user's machine (CERTIFICATE_VERIFY_FAILED for github.com, 2026-10-26 box run) and the
    Bridge was never installed. truststore asks the OS, which fetches the missing root."""
    import truststore

    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"sums"

    def urlopen(url, *, timeout, context):
        seen.update(url=url, timeout=timeout, context=context)
        return Response()

    monkeypatch.setattr(bridge.urllib.request, "urlopen", urlopen)
    assert bridge.fetch("https://example.invalid/SHA256SUMS") == b"sums"
    assert isinstance(seen["context"], truststore.SSLContext)
    assert seen["timeout"] == bridge.DOWNLOAD_TIMEOUT_SECONDS


def test_a_bridge_left_for_the_user_is_not_reported_as_done(monkeypatch, capsys):
    """A WARN step (no Bridge: no render) must not end with "Next: open FL Studio"."""
    steps = {
        "controller_script": install.InstallStep(status="OK", detail="c"),
        "bridge": install.InstallStep(status="WARN", detail="could not download"),
    }
    monkeypatch.setattr(install, "install_all", lambda *a, **k: steps)
    with pytest.raises(SystemExit) as failure:
        install.main([])
    assert failure.value.code == 1
    out = capsys.readouterr().out
    assert "Not finished: bridge needs you" in out and "Next:" not in out

    steps["bridge"] = install.InstallStep(status="OK", detail="installed")
    install.main([])
    assert install.NEXT_STEPS in capsys.readouterr().out


@pytest.fixture
def mac_release(fl, monkeypatch):
    """Keep real installation reading inside a disposable bundle."""
    contents = Path(os.environ["FL_APP"]) / "Contents"
    (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": "26.2.2.5735"}))
    (contents / "Libs").mkdir()
    engine = contents / "Libs" / "FLEngine_x64.dylib"
    engine.write_bytes(b"fixture engine")
    monkeypatch.setattr(profile, "_arch", lambda: "arm64")
    release = release_input(ASSET, b"official")
    monkeypatch.setattr(bridge, "fetch", release)
    return release


@pytest.fixture
def bridge_only(mac_release, monkeypatch):
    """Nothing outside the Bridge step may run."""
    monkeypatch.setattr(install, "install_all", lambda *a, **kw: pytest.fail("ran full setup"))
    return mac_release


def test_bridge_only_installs_verified_release_and_nothing_else(fl, bridge_only, capsys):
    for _ in range(2):
        install.main(["--bridge-only", "--json"])
        report = json.loads(capsys.readouterr().out)
        assert set(report) == {"bridge"}
        assert report["bridge"]["status"] == "OK"
        check_placed(fl / DYLIB, bridge_only, ASSET, capsys)
    assert [url.rsplit("/", 1)[1] for url in bridge_only.fetched] == ["SHA256SUMS", ASSET, "SHA256SUMS"]


DEFER = ["--json", "--no-clients", "--defer-controller"]


@pytest.fixture
def desktop_mac(mac_release, tmp_path, monkeypatch):
    from test_install_midi import FRESH, _fake_fl

    _fake_fl(tmp_path, monkeypatch, stub_bridge=False)
    reg = install.reg_xml_path()
    reg.write_text(FRESH, encoding="utf-8")
    controller = install.fl_settings_dirs()[0] / "Hardware" / "FLMCP" / "device_FLMCP.py"
    controller.parent.mkdir(parents=True)
    controller.write_bytes(b'SCRIPT_VER = "0.2.11"\n')
    return controller


def test_desktop_setup_recovers_from_corrupt_bridge_without_switching_controller(fl, desktop_mac, mac_release, capsys):
    """Run the Desktop CLI contract with real file writes to a disposable FL tree."""
    release = mac_release
    controller = desktop_mac
    old = controller.read_bytes()
    reg = install.reg_xml_path()
    release.files[ASSET] = b"truncated"
    with pytest.raises(SystemExit) as failure:
        install.main(DEFER)
    assert failure.value.code == 1
    failed = json.loads(capsys.readouterr().out)
    assert failed["bridge"]["status"] == "FAIL"
    assert "script_base64" not in failed["controller_plan"]
    assert controller.read_bytes() == old and not (fl / DYLIB).exists()
    assigned = reg.read_bytes()
    assert b"FLMCP Req" in assigned and b"FLMCP Res" in assigned

    release.files[ASSET] = release.assets[ASSET]
    install.main(DEFER)
    steps = json.loads(capsys.readouterr().out)
    assert all(steps[key]["status"] == "OK" for key in ("midi_assignment", "bridge", "controller_plan"))
    plan = steps["controller_plan"]
    assert plan["previous_sha256"] == hashlib.sha256(old).hexdigest()
    assert base64.b64decode(plan["script_base64"], validate=True) == controller_script_bytes()
    assert controller.read_bytes() == old and reg.read_bytes() == assigned
    assert (fl / DYLIB).read_bytes() == release.assets[ASSET]


@pytest.mark.parametrize("fault", ["different_version", "different_engine", "user_bridge"])
def test_managed_repair_preserves_incoming_changes_at_the_same_path(fl, mac_release, monkeypatch, fault):
    contents = Path(os.environ["FL_APP"]) / "Contents"
    local = b"independent user build"

    def swap(url):
        if url.endswith(ASSET):
            if fault == "different_version":
                (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": "26.1.5.5384"}))
            elif fault == "different_engine":
                (contents / "Libs" / "FLEngine_x64.dylib").write_bytes(b"updated engine")
            else:
                fl.mkdir()
                (fl / DYLIB).write_bytes(local)
        return mac_release(url)

    step = bridge.install_release(swap, repair=True)
    assert step.status == "FAIL" and "changed" in step.detail
    if fault != "user_bridge":
        assert not fl.exists()
    else:
        assert (fl / DYLIB).read_bytes() == local and not (fl / bridge.SOURCE_RECORD).exists()


@pytest.mark.parametrize("fault", ["unreadable", "host_changed", "link", "readback"])
def test_managed_mac_requires_verified_bridge_before_returning_plan(
    desktop_mac, mac_release, fl, monkeypatch, capsys, fault
):
    before = desktop_mac.read_bytes()
    plist = Path(os.environ["FL_APP"]) / "Contents" / "Info.plist"

    def invalidate():
        plist.write_bytes(plistlib.dumps({"CFBundleShortVersionString": "99.0.0.1"}))

    if fault == "unreadable":
        plist.write_bytes(plistlib.dumps({"CFBundleShortVersionString": "unknown"}))
    elif fault == "readback":
        monkeypatch.setattr(bridge, "_place", lambda *a, **kw: install.InstallStep(status="OK", detail="no write"))
    else:
        def swap(url):
            if url.endswith(ASSET):
                if fault == "link":
                    fl.symlink_to(desktop_mac.parent, target_is_directory=True)
                else:
                    invalidate()
            return mac_release(url)

        monkeypatch.setattr(bridge, "fetch", swap)
    with pytest.raises(SystemExit) as exc:
        install.main(DEFER)
    assert exc.value.code == 1
    steps = json.loads(capsys.readouterr().out)
    assert steps["bridge"]["status"] == "FAIL"
    assert set(steps["controller_plan"]) == {"status", "detail"}
    assert bool(mac_release.fetched) == (fault != "unreadable")
    assert not (fl / DYLIB).exists()
    assert desktop_mac.read_bytes() == before


@pytest.mark.parametrize(
    "flags",
    [
        [],
        ["--no-bridge", "--json"],
        ["--bridge", "mine", "--json"],
        ["--no-clients", "--json"],
        ["--json", "--json"],
        ["--j"],
    ],
)
def test_bridge_only_refuses_extra_or_missing_flags(flags, fl, bridge_only):
    with pytest.raises(SystemExit) as exc:
        install.main(["--bridge-only", *flags])
    assert exc.value.code == 2
    assert not bridge_only.fetched and not fl.exists()


@pytest.mark.parametrize(
    "case",
    [
        "running",
        "missing",
        "unreadable",
        "bad_hash",
        "duplicate",
        "network",
        "local",
        "link",
        "readback",
        "late_link",
    ],
)
def test_bridge_only_fails_closed(case, fl, bridge_only, monkeypatch, capsys, tmp_path):
    if case == "running":
        monkeypatch.setattr(bridge, "fl_process_running", lambda: True)
    elif case == "missing":
        (fl.parents[6] / "Contents" / "Info.plist").unlink()
    elif case == "unreadable":
        (fl.parents[6] / "Contents" / "Libs" / "FLEngine_x64.dylib").unlink()
    elif case == "bad_hash":
        bridge_only.files[ASSET] = b"corrupt"
    elif case == "duplicate":
        bridge_only.files["SHA256SUMS"] *= 2
    elif case == "network":
        bridge_only.files.clear()
    elif case == "local":
        fl.mkdir()
        (fl / DYLIB).write_bytes(b"developer build")
        (fl / bridge.SOURCE_RECORD).write_text("local build path")
    elif case == "link":
        fl.symlink_to(tmp_path, target_is_directory=True)
    elif case == "late_link":

        def swap(url):
            if url.endswith(ASSET):
                fl.symlink_to(tmp_path, target_is_directory=True)
            return bridge_only(url)

        monkeypatch.setattr(bridge, "fetch", swap)
    else:
        monkeypatch.setattr(
            bridge, "_place", lambda *a, **kw: install.InstallStep(status="OK", detail="false success")
        )
    with pytest.raises(SystemExit) as exc:
        install.main(["--json", "--bridge-only"])
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["bridge"]["status"] == "FAIL"
    if case == "local":
        assert (fl / DYLIB).read_bytes() == b"developer build"
    else:
        assert not (fl / DYLIB).exists()


def test_an_unknown_mac_build_gets_the_bridge(fl, bridge_only, capsys):
    plist = Path(os.environ["FL_APP"]) / "Contents" / "Info.plist"
    plist.write_bytes(plistlib.dumps({"CFBundleShortVersionString": "99.0.0.1"}))
    install.main(["--json", "--bridge-only"])
    assert json.loads(capsys.readouterr().out)["bridge"]["status"] == "OK"
    check_placed(fl / DYLIB, bridge_only, ASSET, capsys)
    assert (fl / profile.BRIDGE_BUILD_RECORD).read_text() == "FL 99.0.0 build 1 (arm64)\n"


def test_windows_bridge_only_targets_detected_fl_executable(tmp_path, monkeypatch, capsys):
    executable = tmp_path / "FL64.exe"
    executable.write_bytes(b"launcher")
    engine = executable.with_name("FLEngine_x64.dll")
    engine.write_bytes(b"engine")
    monkeypatch.setattr(profile, "_windows_version", lambda path: "26.2.3.5893")
    effects = tmp_path / "Plugins" / "Fruity" / "Effects"
    effects.mkdir(parents=True)
    monkeypatch.setenv("FL_APP", str(executable))
    monkeypatch.setattr(bridge.sys, "platform", "win32")
    monkeypatch.setattr(bridge, "fl_process_running", lambda: False)
    asset = bridge.RELEASE_ASSETS["win32"]
    candidate = release_input(asset, b"dll")
    monkeypatch.setattr(bridge, "fetch", candidate)
    monkeypatch.setattr(install, "install_all", lambda *a, **kw: pytest.fail("ran full setup"))
    install.main(["--json", "--bridge-only"])
    assert json.loads(capsys.readouterr().out)["bridge"]["status"] == "OK"
    library = effects / "FL MCP Bridge" / "FL MCP Bridge_x64.dll"
    check_placed(library, candidate, asset, capsys)

    record = effects / "FL MCP Bridge" / profile.BRIDGE_BUILD_RECORD
    assert record.read_text().strip() == "FL 26.2.3 build 5893 (x86_64)"
    release = release_input(asset, b"other")

    def update_fl(url):
        engine.write_bytes(b"changed")
        return release(url)

    changed = bridge.install_release(update_fl)
    assert changed.status == "FAIL" and "changed" in changed.detail
    check_placed(library, candidate, asset, capsys)

    monkeypatch.setattr(profile, "_windows_version", lambda path: None)
    release = Release({asset: b"other"})
    monkeypatch.setattr(bridge, "fetch", release)
    for step in (bridge.install_release_only(), bridge.install_release(release)):
        assert step.status == "FAIL" and "Cannot read the FL Studio version" in step.detail
    assert not release.fetched
    check_placed(library, candidate, asset, capsys)


def test_windows_setup_returns_a_failed_step_if_fl_starts_during_download(monkeypatch, tmp_path):
    # The regular installer must return JSON even if a restart races the download.
    dest = tmp_path / "FL MCP Bridge"
    installation = profile.Installation(
        version="26.2.3", build=5893, arch="x86_64", system="Windows", engine_sha256="e", launcher_sha256="l")
    first = bridge._RepairTarget(dest, installation, bridge.BridgeInstall(installed=False, path=str(dest)))
    attempts = iter([first, ValueError("FL Studio is running")])

    def check(app=None):
        target = next(attempts)
        if isinstance(target, ValueError):
            raise target
        return target

    monkeypatch.setattr(bridge.sys, "platform", "win32")
    monkeypatch.setattr(bridge, "_repair_destination", check)
    result = bridge.install_release(Release({bridge.RELEASE_ASSETS["win32"]: b"dll"}))
    assert result.status == "FAIL" and "running" in result.detail
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(("fault", "code"), [
    ("no-settings", "fl_not_initialized"),
    ("no-reg", "fl_not_initialized"),
    ("no-fl-key", "fl_not_initialized"),
    ("invalid-xml", "invalid_preferences"),
    ("invalid-utf8", "invalid_preferences"),
    ("permission", "setup_permission"),
    ("windows-no-key", "fl_not_initialized"),
    ("windows-no-ports", "missing_midi"),
    ("running", "busy"),
])
def test_plan_reports_prerequisites_before_downloading(fault, code, desktop_mac, mac_release, monkeypatch, capsys):
    reg = install.reg_xml_path()
    if fault == "no-settings":
        monkeypatch.setattr(install, "fl_settings_dirs", lambda: [])
    elif fault == "no-reg":
        reg.unlink()
    elif fault == "no-fl-key":
        reg.write_bytes(b"<XMLReg/>")
    elif fault == "invalid-xml":
        reg.write_bytes(b"<XMLReg>")
    elif fault == "invalid-utf8":
        reg.write_bytes(b"\xff")
    elif fault == "permission":
        def denied():
            raise PermissionError("private/path")
        monkeypatch.setattr(install, "_controller_target", denied)
    elif fault.startswith("windows-"):
        from test_install_midi import _FakeRegistry

        registry = _FakeRegistry([] if fault == "windows-no-key" else [r"Software\Image-Line\FL Studio 26"])
        monkeypatch.setattr(device_plan, "sys", SimpleNamespace(platform="win32"))
        monkeypatch.setattr(install, "CurrentUserRegistry", lambda: registry)
        monkeypatch.setattr(install, "check_midi_ports", lambda: install.InstallStep(status="WARN", detail="private"))
    elif fault == "running":
        monkeypatch.setattr(install, "fl_process_running", lambda: True)
    before = reg.read_bytes() if reg.exists() else None
    with pytest.raises(SystemExit) as failure:
        install.main(["--json", "--plan-devices"])
    assert failure.value.code == 1
    assert json.loads(capsys.readouterr().out) == {"setup": {"status": "FAIL", "code": code}}
    assert not mac_release.fetched
    assert (reg.read_bytes() if reg.exists() else None) == before
    assert desktop_mac.read_bytes() == b'SCRIPT_VER = "0.2.11"\n'


@pytest.mark.parametrize("ours", [True, False], ids=["our-script", "changed-script"])
def test_managed_plan_removes_only_our_retired_script(desktop_mac, mac_release, capsys, monkeypatch, ours):
    """Copilot sets FL up through the plan, so the plan has to remove the script an earlier setup left."""
    script = install.piano_roll_scripts_dir() / install.RETIRED_SCRIPT
    script.write_bytes(b"ours" if ours else b"ours, then edited")
    monkeypatch.setattr(install, "RETIRED_SCRIPT_SHA256", hashlib.sha256(b"ours").hexdigest())
    install.main(["--json", "--plan-devices"])
    assert json.loads(capsys.readouterr().out)["retired_script"]["status"] == ("OK" if ours else "WARN")
    assert script.exists() is not ours


@pytest.mark.parametrize("fault", ["ok", "unknown-build", "corrupt", "network", "warm", "changed-fl", "changed-settings"])
def test_managed_plan_has_zero_device_writes(desktop_mac, mac_release, fl, capsys, monkeypatch, fault):
    """Even a successful plan leaves the complete device set untouched."""
    reg = install.reg_xml_path()
    note = install.piano_roll_scripts_dir() / install.RETIRED_SCRIPT
    note.write_bytes(b"my script")
    old = {p: p.read_bytes() for p in (desktop_mac, reg, note)}
    if fault == "corrupt":
        mac_release.files[ASSET] = b"corrupt"
    if fault == "network":
        mac_release.files.clear()
    if fault == "warm":
        monkeypatch.setattr(install, "warm", lambda: install.InstallStep(status="FAIL", detail="failed"))
    plist = Path(os.environ["FL_APP"]) / "Contents" / "Info.plist"
    newer = plistlib.dumps({"CFBundleShortVersionString": "26.9.9.9999"})
    if fault == "unknown-build":
        plist.write_bytes(newer)
    if fault in {"changed-fl", "changed-settings"}:
        def fetch(url):
            if fault == "changed-fl":
                plist.write_bytes(newer)
            else:
                reg.write_bytes(b"user edit")
            return mac_release(url)
        monkeypatch.setattr(bridge, "fetch", fetch)

    args = ["--json", "--plan-devices"]
    if fault in {"ok", "unknown-build"}:
        install.main(args)
    else:
        with pytest.raises(SystemExit) as failure:
            install.main(args)
        assert failure.value.code == 1
    result = json.loads(capsys.readouterr().out)
    if fault in {"ok", "unknown-build"}:
        plan = result["devices"]
        assert plan["build"] == (5735 if fault == "ok" else 9999)
        assert plan["host"] == {"engine": hashlib.sha256(b"fixture engine").hexdigest(), "launcher": None}
        assert set(plan["files"]) == {"midi", "plugin", "source", "binary", "label"}
        assert plan["files"]["midi"]["previous"] == hashlib.sha256(old[reg]).hexdigest()
        assert base64.b64decode(plan["files"]["binary"]["data"]) == mac_release.assets[ASSET]
        assert install._reg_xml_state(base64.b64decode(plan["files"]["midi"]["data"]).decode(), 26) == "ok"
        assert result["controller_plan"]["status"] == "OK"
        assert result["warm"]["status"] == "OK"
        assert {"sound_packs", "sound_search"} <= result.keys()
    else:
        code = "bridge_unavailable" if fault in {"corrupt", "network", "changed-fl"} else "incomplete_install"
        assert result == {"setup": {"status": "FAIL", "code": code}}
    if fault == "changed-settings":
        old[reg] = b"user edit"
    assert all(p.read_bytes() == data for p, data in old.items())
    assert not fl.exists() and not reg.with_name(reg.name + ".bak").exists()


@pytest.mark.parametrize("fault", ["ok", "missing", "corrupt", "duplicate", "foreign"])
def test_bundled_device_plan_never_contacts_network_or_replaces_local_bridge(
    desktop_mac, mac_release, fl, tmp_path, monkeypatch, capsys, fault,
):
    bundle = tmp_path / "Staged engine 音"
    bundle.mkdir()
    for name, data in mac_release.files.items():
        (bundle / name).write_bytes(data)
    if fault == "missing":
        (bundle / ASSET).unlink()
    if fault == "corrupt":
        (bundle / ASSET).write_bytes(b"wrong")
    if fault == "duplicate":
        (bundle / "SHA256SUMS").write_bytes(mac_release.files["SHA256SUMS"] * 2)
    if fault == "foreign":
        fl.mkdir()
        (fl / DYLIB).write_bytes(b"custom")
    for module in (install.sound_packs, install.sound_search):
        monkeypatch.setattr(module, "install", lambda: pytest.fail("network on offline setup"))
    monkeypatch.setattr(install, "warm", lambda: pytest.fail("audio compilation during device setup"))
    args = ["--json", "--plan-devices", "--bundle", str(bundle)]
    if fault == "ok":
        install.main(args)
        result = json.loads(capsys.readouterr().out)
        assert base64.b64decode(result["devices"]["files"]["binary"]["data"]) == mac_release.assets[ASSET]
        assert {"warm", "sound_packs", "sound_search"}.isdisjoint(result)
    else:
        with pytest.raises(SystemExit) as failure:
            install.main(args)
        assert failure.value.code == 1
        assert json.loads(capsys.readouterr().out)["setup"]["code"] == "bridge_unavailable"
    assert mac_release.fetched == []
    assert (fl / DYLIB).read_bytes() == b"custom" if fault == "foreign" else not fl.exists()


def test_bundle_cannot_turn_into_a_standalone_install(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "install_all", lambda *a, **kw: pytest.fail("unexpected install"))
    for args in ([], ["--json"], ["--plan-devices"], ["--json", "--plan-devices", "--no-bridge"]):
        with pytest.raises(SystemExit) as failure:
            install.main([*args, "--bundle", str(tmp_path)])
        assert failure.value.code == 2


@pytest.mark.parametrize("bundled", [True, False])
def test_device_plan_reuses_verified_bytes_but_reads_the_host_again(
    desktop_mac, mac_release, fl, tmp_path, monkeypatch, capsys, bundled,
):
    assert bridge.install_release_only().status == "OK"
    mac_release.fetched.clear()
    args = ["--json", "--plan-devices"]
    reads = []
    if bundled:
        bundle = tmp_path / "media"
        bundle.mkdir()
        for name, data in mac_release.files.items():
            (bundle / name).write_bytes(data)
        args += ["--bundle", str(bundle)]
        read = device_plan._read

        def observed(path):
            if path.parent == bundle:
                reads.append(path.name)
            return read(path)

        monkeypatch.setattr(device_plan, "_read", observed)

    library = fl / DYLIB
    verified = mac_release.assets[ASSET]
    for current in (verified, verified + b"changed"):
        # Keep the source record identical. Only an actual digest match permits reuse.
        library.write_bytes(current)
        install.main(args)
        binary = json.loads(capsys.readouterr().out)["devices"]["files"]["binary"]
        assert binary["previous"] == hashlib.sha256(current).hexdigest()
        assert base64.b64decode(binary["data"], validate=True) == verified
        assert library.read_bytes() == current
        expected = ["SHA256SUMS"] if current == verified else ["SHA256SUMS", ASSET]
        assert reads == (expected if bundled else [])
        assert [url.rsplit("/", 1)[1] for url in mac_release.fetched] == ([] if bundled else expected)
        reads.clear()
        mac_release.fetched.clear()

    library.write_bytes(verified)
    (Path(os.environ["FL_APP"]) / "Contents/Libs/FLEngine_x64.dylib").write_bytes(b"updated host")
    install.main(args)
    host = json.loads(capsys.readouterr().out)["devices"]["host"]
    assert host["engine"] == hashlib.sha256(b"updated host").hexdigest()
    assert library.read_bytes() == verified
