"""Capability profile loader: precedence, fallback warning, drift alarm.

The loader precedence under test (docs/27 §4): FLMCP_PROFILE env >
<spool>/profile.json > packaged profile matching the installed FL version >
BUILTIN_FALLBACK with a warning naming each hardcoded fact.

Every loader test pins the environment (env var cleared, spool dirs pointed at
a tmp path, the installed FL stubbed) so the machine's real FL install and
real spool can never leak into a result.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import plistlib
from pathlib import Path

import pytest

from fl_mcp import profile as profile_mod
from fl_mcp.fl import paths as flpaths
from fl_mcp.profile import (
    BUILTIN_FALLBACK,
    Installation,
    ProfileError,
    load_profile,
    packaged_profiles,
    parse_profile,
    profile_to_dict,
    read_installation,
    require_installation,
)

PACKAGED_NAME = "fl-26.1.5-5384-arm64.json"


def _installed(name: str = PACKAGED_NAME, **changed) -> Installation:
    """The installation a packaged profile was reviewed against."""
    meta = packaged_profiles()[name]["meta"]
    return dataclasses.replace(Installation(
        version=meta["fl_version"], build=meta["fl_build"], arch=meta["arch"], system=meta["os"].split()[0],
        engine_sha256=meta["engine_dylib_sha256"], launcher_sha256=meta.get("launcher_sha256"),
    ), **changed)


def _install(monkeypatch, installation: Installation | None) -> None:
    monkeypatch.setattr(profile_mod, "read_installation", lambda: installation)


@pytest.fixture
def packaged_doc() -> dict:
    return packaged_profiles()[PACKAGED_NAME]


@pytest.fixture
def pinned_env(monkeypatch, tmp_path):
    """No env override, no spool, no detectable FL - the machine cannot leak in."""
    monkeypatch.delenv("FLMCP_PROFILE", raising=False)
    monkeypatch.setattr(flpaths, "fl_settings_dirs", lambda: [])
    _install(monkeypatch, None)
    return tmp_path


def _write(path: Path, doc: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc))
    return path


# --- parsing -----------------------------------------------------------------


def test_packaged_profile_parses(packaged_doc):
    profile = parse_profile(packaged_doc)
    assert profile.dispatcher.handled_max_id == 109
    assert profile.dispatcher.vmt_first_method_offset == 200
    assert profile.dispatcher.host_dispatcher_addr == 0x427BC0
    assert profile.dispatcher.unsafe[94].hazard == "crashes_host"
    assert profile.dispatcher.unsafe[99].hazard == "hangs_host"
    assert profile.ppq_default == 96
    vol = next(f for f in profile.structs["TNoteParams"].fields if f.name == "Vol")
    assert (vol.offset, vol.type) == (12, "Single")
    assert profile.structs["TNotesParams"].size == 52
    assert profile.flp.event_size_overrides == {172: 1}
    assert profile.flp.playlist_stride == 88
    assert profile.fst.version_string == "11.5.5"
    assert "FPD_SetPlaying" in profile.push_events
    assert profile.spool_roots == ("Piano roll scripts/FLMCP", "Piano roll scripts")


def test_round_trip_exact():
    for name, doc in packaged_profiles().items():
        profile = parse_profile(doc)
        wire = profile_to_dict(profile)
        assert wire == doc, name
        assert parse_profile(wire) == profile, name


def test_profiles_are_frozen(packaged_doc):
    profile = parse_profile(packaged_doc)
    with pytest.raises(dataclasses.FrozenInstanceError):
        profile.ppq_default = 42
    with pytest.raises(dataclasses.FrozenInstanceError):
        profile.dispatcher.handled_max_id = 110


def test_wrong_profile_version_rejected(packaged_doc):
    doc = dict(packaged_doc, profile_version=2)
    with pytest.raises(ProfileError):
        parse_profile(doc)


def test_malformed_document_rejected():
    with pytest.raises(ProfileError):
        parse_profile({"profile_version": 1, "meta": {}})


# --- loader precedence -------------------------------------------------------


def test_env_override_wins(pinned_env, monkeypatch, packaged_doc):
    doc = json.loads(json.dumps(packaged_doc))
    doc["ppq"]["default"] = 111
    path = _write(pinned_env / "override.json", doc)
    monkeypatch.setenv("FLMCP_PROFILE", str(path))
    assert load_profile().ppq_default == 111


def test_env_override_missing_fails_loudly(pinned_env, monkeypatch):
    monkeypatch.setenv("FLMCP_PROFILE", str(pinned_env / "nope.json"))
    with pytest.raises(ProfileError):
        load_profile()


def test_spool_profile_beats_packaged(pinned_env, monkeypatch, packaged_doc):
    settings = pinned_env / "FL Studio" / "Settings"
    doc = json.loads(json.dumps(packaged_doc))
    doc["ppq"]["default"] = 222
    _write(settings / "Piano roll scripts" / "FLMCP" / "profile.json", doc)
    monkeypatch.setattr(flpaths, "fl_settings_dirs", lambda: [settings])
    _install(monkeypatch, _installed())
    assert load_profile().ppq_default == 222


def test_upgrade_ignores_an_older_spool_profile(pinned_env, monkeypatch, packaged_doc):
    _write(pinned_env / "profile.json", packaged_doc)
    monkeypatch.setenv("FLMCP_SPOOL_ROOT", str(pinned_env))
    _install(monkeypatch, _installed("fl-26.2.2-5735-arm64.json"))
    assert load_profile().meta.fl_build == 5735


def test_malformed_spool_profile_falls_through(pinned_env, monkeypatch, caplog):
    settings = pinned_env / "FL Studio" / "Settings"
    path = settings / "Piano roll scripts" / "FLMCP" / "profile.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    monkeypatch.setattr(flpaths, "fl_settings_dirs", lambda: [settings])
    _install(monkeypatch, _installed())
    with caplog.at_level(logging.WARNING, logger="fl_mcp.profile"):
        profile = load_profile()
    assert profile.meta.sources != ("builtin-fallback",)  # reached the packaged tier
    assert any("unusable" in r.message for r in caplog.records)


def test_packaged_profile_matches_detected_version(pinned_env, monkeypatch, caplog):
    _install(monkeypatch, _installed())
    with caplog.at_level(logging.WARNING, logger="fl_mcp.profile"):
        profile = load_profile()
    assert profile.meta.fl_version == "26.1.5"
    assert profile.meta.fl_build == 5384
    assert profile.meta.sources == ("rtti", "vmt", "live-probe")
    assert not caplog.records  # a matching packaged profile is not a fallback


def test_unknown_fl_version_falls_back_with_named_warning(pinned_env, monkeypatch, caplog):
    _install(monkeypatch, _installed(version="99.0.0", build=1))
    with caplog.at_level(logging.WARNING, logger="fl_mcp.profile"):
        profile = load_profile()
    assert profile == BUILTIN_FALLBACK
    text = caplog.text
    # The warning names each fact that fell back and where it is hardcoded.
    assert "dispatcher.handled_max_id" in text
    assert "fl_dispatch_ledger.h" in text
    assert "dispatcher.vmt_first_method_offset" in text
    assert "structs.TNoteParams/TNotesParams" in text
    assert "ppq.default" in text
    assert "spool_roots" in text


def test_no_fl_detected_falls_back(pinned_env, caplog):
    with caplog.at_level(logging.WARNING, logger="fl_mcp.profile"):
        assert load_profile() is BUILTIN_FALLBACK
    assert any("BUILTIN_FALLBACK" in r.message for r in caplog.records)


@pytest.mark.parametrize("changed", [
    {"version": "26.1.6"}, {"build": 5385}, {"arch": "x86_64"}, {"system": "Windows"},
    {"engine_sha256": "0" * 64}, {"launcher_sha256": "0" * 64},
])
def test_a_packaged_profile_describes_only_the_files_it_was_measured_on(pinned_env, monkeypatch, packaged_doc, changed):
    reviewed = parse_profile(packaged_doc)
    _install(monkeypatch, _installed())
    assert load_profile() == reviewed
    _install(monkeypatch, _installed(**changed))
    assert load_profile() is BUILTIN_FALLBACK


def test_ambiguous_packaged_profiles_describe_nothing(pinned_env, monkeypatch):
    docs = packaged_profiles()
    docs["collision"] = docs[PACKAGED_NAME]
    _install(monkeypatch, _installed())
    monkeypatch.setattr(profile_mod, "packaged_profiles", lambda: docs)
    assert load_profile() is BUILTIN_FALLBACK


@pytest.fixture
def mac_app(monkeypatch, tmp_path):
    app = tmp_path / "FL Studio.app"
    (app / "Contents" / "Libs").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleShortVersionString": "99.1.2.3456"}))
    (app / "Contents" / "Libs" / "FLEngine_x64.dylib").write_bytes(b"engine")
    monkeypatch.setattr(profile_mod.sys, "platform", "darwin")
    monkeypatch.setattr(profile_mod, "_arch", lambda: "arm64")
    monkeypatch.setenv("FL_APP", str(app))
    return app


@pytest.fixture
def windows_app(monkeypatch, tmp_path):
    app = tmp_path / "FL64.exe"
    app.write_bytes(b"launcher")
    app.with_name("FLEngine_x64.dll").write_bytes(b"engine")
    monkeypatch.setattr(profile_mod.sys, "platform", "win32")
    monkeypatch.setattr(profile_mod, "_windows_version", lambda path: "26.2.3.5893")
    monkeypatch.setenv("FL_APP", str(app))
    return app


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_an_unknown_mac_build_is_read(mac_app):
    installation = require_installation()
    assert installation == Installation(
        version="99.1.2", build=3456, arch="arm64", system="macOS",
        engine_sha256=_sha(b"engine"), launcher_sha256=None,
    )
    assert installation.label() == "FL 99.1.2 build 3456 (arm64)"
    assert read_installation() == installation


def test_an_unknown_windows_build_is_read(windows_app):
    assert read_installation() == Installation(
        version="26.2.3", build=5893, arch="x86_64", system="Windows",
        engine_sha256=_sha(b"engine"), launcher_sha256=_sha(b"launcher"),
    )


@pytest.mark.parametrize("platform", ["mac_app", "windows_app"])
@pytest.mark.parametrize("changed", ["engine", "launcher or plist"])
def test_files_that_change_while_read_are_not_mixed(request, monkeypatch, platform, changed):
    app = request.getfixturevalue(platform)
    if platform == "mac_app":
        engine, other = app / "Contents/Libs/FLEngine_x64.dylib", app / "Contents/Info.plist"
    else:
        engine, other = app.with_name("FLEngine_x64.dll"), app
    digest = profile_mod._file_sha256

    def update_between_reads(file):
        value = digest(file)
        if file == engine:
            target = engine if changed == "engine" else other
            target.write_bytes(target.read_bytes() + b" updated")
        return value

    monkeypatch.setattr(profile_mod, "_file_sha256", update_between_reads)
    assert read_installation() is None


@pytest.mark.parametrize("fault", ["no_app", "not_fl64"])
def test_no_fl_studio_found_says_so(windows_app, monkeypatch, fault):
    path = windows_app.with_name("missing") / "FL64.exe" if fault == "no_app" else windows_app.with_name("FLEngine_x64.dll")
    monkeypatch.setenv("FL_APP", str(path))
    with pytest.raises(OSError, match=r"No FL Studio found at .*FL_APP"):
        require_installation()
    assert read_installation() is None


@pytest.mark.parametrize("version", [None, "26.2.3", "26.2.3.x"])
def test_an_unreadable_windows_version_says_so(windows_app, monkeypatch, version):
    monkeypatch.setattr(profile_mod, "_windows_version", lambda path: version)
    with pytest.raises(OSError, match="Cannot read the FL Studio version"):
        require_installation()
    assert read_installation() is None


def test_an_unreadable_mac_version_says_so(mac_app):
    plist = mac_app / "Contents/Info.plist"
    for invalid in (plistlib.dumps([]), plistlib.dumps({})[:-12], *(
        plistlib.dumps({"CFBundleShortVersionString": text})
        for text in ("26.2.2", "26.2.2.5735.extra", "26.2.2.invalid", "unknown")
    )):
        plist.write_bytes(invalid)
        with pytest.raises(OSError, match="Cannot read the FL Studio version"):
            require_installation()
    (mac_app / "Contents/Libs/FLEngine_x64.dylib").unlink()
    with pytest.raises(OSError, match="Cannot read the FL Studio version"):
        require_installation()


def test_windows_read_error_does_not_mean_no_install(windows_app, monkeypatch):
    def unreadable(path):
        raise PermissionError

    monkeypatch.setattr(profile_mod, "_file_sha256", unreadable)
    with pytest.raises(OSError, match="Cannot read the FL Studio version"):
        require_installation()


@pytest.mark.parametrize(("signature", "expected"), [(0xFEEF04BD, "26.2.3.5893"), (0, None)])
def test_windows_version_reads_the_fixed_file_info(monkeypatch, signature, expected):
    import ctypes
    from ctypes import wintypes

    info = (wintypes.DWORD * 13)(signature, 0x00010000, (26 << 16) | 2, (3 << 16) | 5893)

    def size(path, handle):
        return ctypes.sizeof(info)

    def read(path, handle, length, block):
        return 1

    def query(block, name, pointer, length):
        assert name == "\\"
        pointer._obj.value = ctypes.addressof(info)
        length._obj.value = ctypes.sizeof(info)
        return 1

    class Api:
        GetFileVersionInfoSizeW = staticmethod(size)
        GetFileVersionInfoW = staticmethod(read)
        VerQueryValueW = staticmethod(query)

    monkeypatch.setattr(ctypes, "WinDLL", lambda name: Api, raising=False)
    assert profile_mod._windows_version(Path("FL64.exe")) == expected


@pytest.mark.platform("win32")
def test_windows_version_reads_a_real_executable():
    system = Path(os.environ["SYSTEMROOT"]) / "System32" / "kernel32.dll"
    parts = profile_mod._windows_version(system).split(".")
    assert len(parts) == 4 and int(parts[0]) >= 10


def test_every_profile_matches_the_bridges_compiled_note_layout(packaged_doc):
    baseline = parse_profile(packaged_doc)
    for name, document in packaged_profiles().items():
        actual = parse_profile(document)
        assert actual.structs == baseline.structs, name
        # native/abi/fl_host_abi.h has separate compile-time assertions for these two hosts.
        offset = 0 if actual.meta.os == "Windows" else 200
        assert actual.dispatcher.vmt_first_method_offset == offset, name
        assert actual.ppq_default == baseline.ppq_default, name
        assert actual.dispatcher.unsafe.keys() >= baseline.dispatcher.unsafe.keys(), name


def test_windows_pair_is_exact_and_cannot_select_a_mac_spool(windows_app, monkeypatch, packaged_doc):
    dll = windows_app.with_name("FLEngine_x64.dll")
    monkeypatch.setenv("FLMCP_SPOOL_ROOT", str(windows_app.parent))
    monkeypatch.delenv("FLMCP_PROFILE", raising=False)
    monkeypatch.setattr(profile_mod, "_windows_version", lambda path: "26.1.6.5639")
    docs = packaged_profiles()
    windows = docs["fl-26.1.6-5639-x86_64.json"]
    profile = parse_profile(windows)
    assert parse_profile(profile_to_dict(profile)) == profile
    assert profile.meta.launcher_sha256 == "b8006e980c58b3d3a7899ab9edffa8f7701c5eed9fc0dade1899bf639d80866c"
    assert profile.meta.engine_dylib_sha256 == "bc3637c3e41694c820865e757d88a42bdc15b6db4011582a2ef8f4d1b05a2d95"
    windows["meta"]["launcher_sha256"] = _sha(b"launcher")
    windows["meta"]["engine_dylib_sha256"] = _sha(b"engine")
    monkeypatch.setattr(profile_mod, "packaged_profiles", lambda: docs)
    packaged_doc["meta"].update(fl_version="26.1.6", fl_build=5639, arch="x86_64")
    _write(windows_app.parent / "profile.json", packaged_doc)
    for launcher in (b"launcher", b"other"):
        for engine in (b"engine", b"other"):
            windows_app.write_bytes(launcher)
            dll.write_bytes(engine)
            loaded = load_profile()
            if (launcher, engine) == (b"launcher", b"engine"):
                assert loaded == parse_profile(windows)
            else:
                assert loaded is BUILTIN_FALLBACK


def test_builtin_fallback_matches_packaged(packaged_doc):
    """The offline baseline shares facts with the packaged profile, never its evidence."""
    packaged = parse_profile(packaged_doc)
    assert BUILTIN_FALLBACK.meta.sources == ("builtin-fallback",)
    assert packaged != BUILTIN_FALLBACK
    assert BUILTIN_FALLBACK.spool_roots == flpaths.SPOOL_SUBDIRS
    offline = dataclasses.replace(packaged.meta, sources=BUILTIN_FALLBACK.meta.sources)
    assert dataclasses.replace(packaged, meta=offline) == BUILTIN_FALLBACK
