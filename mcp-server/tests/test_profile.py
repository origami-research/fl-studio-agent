"""Capability profile loader: precedence, fallback warning, drift alarm.

The loader precedence under test (docs/27 §4): FLMCP_PROFILE env >
<spool>/profile.json > packaged profile matching the installed FL version >
BUILTIN_FALLBACK with a warning naming each hardcoded fact.

Every loader test pins the environment (env var cleared, spool dirs pointed at
a tmp path, FL version detection stubbed) so the machine's real FL install and
real spool can never leak into a result.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import plistlib
from pathlib import Path

import pytest

from fl_mcp import profile as profile_mod
from fl_mcp.fl import paths as flpaths
from fl_mcp.profile import (
    BUILTIN_FALLBACK,
    BuildCheck,
    FLBuild,
    ProfileError,
    check_build,
    load_profile,
    packaged_profiles,
    parse_profile,
    profile_to_dict,
)

PACKAGED_NAME = "fl-26.1.5-5384-arm64.json"


@pytest.fixture
def packaged_doc() -> dict:
    return packaged_profiles()[PACKAGED_NAME]


@pytest.fixture
def pinned_env(monkeypatch, tmp_path):
    """No env override, no spool, no detectable FL - the machine cannot leak in."""
    monkeypatch.delenv("FLMCP_PROFILE", raising=False)
    monkeypatch.setattr(flpaths, "fl_settings_dirs", lambda: [])
    monkeypatch.setattr(profile_mod, "detect_fl_version", lambda: None)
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
    assert profile.capabilities.pattern_targeting_live is True
    assert profile.capabilities.channel_targeting_live is True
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
    monkeypatch.setattr(profile_mod, "detect_fl_version", lambda: FLBuild("26.1.5", 5384, "arm64"))
    assert load_profile().ppq_default == 222
    assert load_profile(live=True).ppq_default == packaged_doc['ppq']['default']


def test_upgrade_ignores_an_older_spool_profile(pinned_env, monkeypatch, packaged_doc):
    _write(pinned_env / "profile.json", packaged_doc)
    monkeypatch.setenv("FLMCP_SPOOL_ROOT", str(pinned_env))
    monkeypatch.setattr(profile_mod, "detect_fl_version", lambda: FLBuild("26.2.2", 5735, "arm64"))
    profile = load_profile()
    assert profile.meta.fl_build == 5735
    assert not profile.capabilities.channel_targeting_live


def test_malformed_spool_profile_falls_through(pinned_env, monkeypatch, caplog):
    settings = pinned_env / "FL Studio" / "Settings"
    path = settings / "Piano roll scripts" / "FLMCP" / "profile.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    monkeypatch.setattr(flpaths, "fl_settings_dirs", lambda: [settings])
    monkeypatch.setattr(profile_mod, "detect_fl_version", lambda: FLBuild("26.1.5", 5384, "arm64"))
    with caplog.at_level(logging.WARNING, logger="fl_mcp.profile"):
        profile = load_profile()
    assert profile.meta.sources != ("builtin-fallback",)  # reached the packaged tier
    assert any("unusable" in r.message for r in caplog.records)


def test_packaged_profile_matches_detected_version(pinned_env, monkeypatch, caplog):
    monkeypatch.setattr(profile_mod, "detect_fl_version", lambda: FLBuild("26.1.5", 5384, "arm64"))
    with caplog.at_level(logging.WARNING, logger="fl_mcp.profile"):
        profile = load_profile()
    assert profile.meta.fl_version == "26.1.5"
    assert profile.meta.fl_build == 5384
    assert profile.meta.sources == ("rtti", "vmt", "live-probe")
    assert not caplog.records  # a matching packaged profile is not a fallback


def test_unknown_fl_version_falls_back_with_named_warning(pinned_env, monkeypatch, caplog):
    monkeypatch.setattr(profile_mod, "detect_fl_version", lambda: FLBuild("99.0.0", 1, "arm64"))
    with caplog.at_level(logging.WARNING, logger="fl_mcp.profile"):
        profile = load_profile()
    assert profile is BUILTIN_FALLBACK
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


def test_profile_gate_requires_version_build_and_arch(monkeypatch):
    monkeypatch.setattr(profile_mod, "detect_fl_version", lambda: FLBuild("26.1.5", 5384, "arm64"))
    assert check_build() == BuildCheck(True, "FL 26.1.5 build 5384 (arm64)", 5384)
    monkeypatch.setattr(profile_mod, "detect_fl_version", lambda: FLBuild("26.1.5", 5384, "x86_64"))
    check = check_build()
    assert check.supported is False
    assert check.detail == "unsupported FL 26.1.5 build 5384 (x86_64)"


def test_existing_bundle_with_invalid_metadata_cannot_skip_the_gate(monkeypatch, tmp_path):
    app = tmp_path / "FL Studio.app"
    monkeypatch.setattr(profile_mod.sys, "platform", "darwin")
    monkeypatch.setenv("FL_APP", str(app))
    assert not check_build().supported
    monkeypatch.delenv("FLMCP_PROFILE", raising=False)
    monkeypatch.setenv("FLMCP_SPOOL_ROOT", str(tmp_path))
    assert load_profile() is BUILTIN_FALLBACK
    contents = app / "Contents"
    contents.mkdir(parents=True)
    assert not check_build().supported
    for invalid in (plistlib.dumps([]), plistlib.dumps({})[:-12]):
        (contents / "Info.plist").write_bytes(invalid)
        assert not check_build().supported
    for text in ("26.2.2", "26.2.2.5735.extra", "26.2.2.invalid", "unknown"):
        (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": text}))
        assert not check_build().supported


def test_packaged_gate_accepts_exactly_the_reviewed_install_identities(monkeypatch, tmp_path):
    """Exhaust every cross-product, including adjacent builds and unknown versions."""
    app = tmp_path / "FL Studio.app"
    (app / "Contents").mkdir(parents=True)
    plist = app / "Contents/Info.plist"
    monkeypatch.setenv("FL_APP", str(app))
    monkeypatch.delenv("FLMCP_PROFILE", raising=False)
    monkeypatch.setenv("FLMCP_SPOOL_ROOT", str(tmp_path))
    supported = {("26.1.5", 5384, "arm64"), ("26.2.2", 5735, "arm64")}
    all_builds = supported | {("26.1.6", 5639, "x86_64")}
    assert set(packaged_profiles()) == {f"fl-{v}-{b}-{a}.json" for v, b, a in all_builds}
    # Even an Intel Mac with matching numbers must not select the Windows ABI.
    monkeypatch.setattr(profile_mod.sys, "platform", "darwin")
    library = app / "Contents/Libs/FLEngine_x64.dylib"
    library.parent.mkdir()
    docs = packaged_profiles()
    for doc in docs.values():
        meta = doc["meta"]
        if meta["arch"] == "arm64":
            meta["engine_dylib_sha256"] = hashlib.sha256(str(meta["fl_build"]).encode()).hexdigest()
    monkeypatch.setattr(profile_mod, "packaged_profiles", lambda: docs)
    for version in ("26.1.5", "26.1.6", "26.2.2", "26.2.3"):
        for build in (5383, 5384, 5385, 5638, 5639, 5640, 5734, 5735, 5736):
            plist.write_bytes(plistlib.dumps({"CFBundleShortVersionString": f"{version}.{build}"}))
            library.write_bytes(str(build).encode())
            for arch in ("arm64", "x86_64"):
                monkeypatch.setattr(profile_mod, "_arch", lambda arch=arch: arch)
                identity = (version, build, arch)
                assert check_build().supported == (identity in supported), identity
                if identity in supported:
                    meta = load_profile().meta
                    assert (meta.fl_version, meta.fl_build, meta.arch) == identity


def test_ambiguous_packaged_build_cannot_enable_a_session(monkeypatch):
    docs = packaged_profiles()
    docs["collision"] = docs["fl-26.1.5-5384-arm64.json"]
    monkeypatch.setattr(profile_mod, "packaged_profiles", lambda: docs)
    monkeypatch.setattr(profile_mod, "detect_fl_version", lambda: FLBuild("26.1.5", 5384, "arm64"))
    assert check_build().supported is False


def test_windows_does_not_mix_revisions_during_read(tmp_path, monkeypatch):
    app = tmp_path / "FL64.exe"
    engine = tmp_path / "FLEngine_x64.dll"
    app.write_bytes(b"launcher")
    engine.write_bytes(b"engine")
    win = packaged_profiles()["fl-26.1.6-5639-x86_64.json"]
    digest = profile_mod._file_sha256
    win["meta"].update(launcher_sha256=digest(app), engine_dylib_sha256=digest(engine))
    monkeypatch.setattr(profile_mod, "packaged_profiles", lambda: {"win": win})
    assert profile_mod._windows_build(app) is not None

    def update_between_reads(file):
        if file == engine:
            app.write_bytes(b"updated launcher")
        return digest(file)

    monkeypatch.setattr(profile_mod, "_file_sha256", update_between_reads)
    assert profile_mod._windows_build(app) is None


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


def test_windows_pair_is_exact_and_cannot_select_a_mac_spool(tmp_path, monkeypatch, packaged_doc):
    app = tmp_path / "FL64.exe"
    dll = tmp_path / "FLEngine_x64.dll"
    monkeypatch.setenv("FL_APP", str(app))
    monkeypatch.setenv("FLMCP_SPOOL_ROOT", str(tmp_path))
    monkeypatch.delenv("FLMCP_PROFILE", raising=False)
    monkeypatch.setattr(profile_mod.sys, "platform", "win32")
    docs = packaged_profiles()
    windows = docs["fl-26.1.6-5639-x86_64.json"]
    profile = parse_profile(windows)
    assert parse_profile(profile_to_dict(profile)) == profile
    assert profile.meta.launcher_sha256 == "b8006e980c58b3d3a7899ab9edffa8f7701c5eed9fc0dade1899bf639d80866c"
    assert profile.meta.engine_dylib_sha256 == "bc3637c3e41694c820865e757d88a42bdc15b6db4011582a2ef8f4d1b05a2d95"
    windows["meta"]["launcher_sha256"] = hashlib.sha256(b"launcher").hexdigest()
    windows["meta"]["engine_dylib_sha256"] = hashlib.sha256(b"engine").hexdigest()
    monkeypatch.setattr(profile_mod, "packaged_profiles", lambda: docs)
    packaged_doc["meta"].update(fl_version="26.1.6", fl_build=5639, arch="x86_64")
    _write(tmp_path / "profile.json", packaged_doc)
    for launcher in (None, b"launcher", b"other"):
        for engine in (None, b"engine", b"other"):
            for path, value in ((app, launcher), (dll, engine)):
                if value is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(value)
            check = check_build()
            ok, detail = check.supported, check.detail
            if (launcher, engine) == (b"launcher", b"engine"):
                assert ok and detail == "FL 26.1.6 build 5639 (x86_64)"
                assert load_profile().meta.os == "Windows"
            else:
                assert not ok and detail.startswith("unsupported FL build")
                assert profile_mod.detect_fl_version() is None


def test_windows_read_error_does_not_mean_no_install(tmp_path, monkeypatch):
    app = tmp_path / "FL64.exe"
    app.touch()
    app.with_name("FLEngine_x64.dll").touch()
    monkeypatch.setenv("FL_APP", str(app))
    monkeypatch.setattr(profile_mod.sys, "platform", "win32")

    def unreadable(path):
        raise PermissionError

    monkeypatch.setattr(profile_mod, "_file_sha256", unreadable)
    assert check_build().supported is False


def test_builtin_fallback_matches_packaged(packaged_doc):
    """The offline baseline shares facts with the packaged profile, never its evidence."""
    packaged = parse_profile(packaged_doc)
    assert BUILTIN_FALLBACK.meta.sources == ("builtin-fallback",)
    assert packaged != BUILTIN_FALLBACK
    assert BUILTIN_FALLBACK.spool_roots == flpaths.SPOOL_SUBDIRS
    offline = dataclasses.replace(packaged.meta, sources=BUILTIN_FALLBACK.meta.sources)
    assert dataclasses.replace(packaged, meta=offline) == BUILTIN_FALLBACK


def test_offline_facts_can_never_approve_their_own_host(monkeypatch):
    meta = BUILTIN_FALLBACK.meta
    monkeypatch.setattr(profile_mod, "detect_fl_version", lambda: FLBuild(meta.fl_version, meta.fl_build, meta.arch))
    assert not check_build(BUILTIN_FALLBACK).supported
    monkeypatch.setattr(profile_mod, "packaged_profiles", lambda: {PACKAGED_NAME: profile_to_dict(BUILTIN_FALLBACK)})
    assert not check_build().supported
    assert not check_build(BUILTIN_FALLBACK).supported
