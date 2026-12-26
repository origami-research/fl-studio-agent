"""Offline installation evidence is repeatable, unprivileged and not a runtime profile."""

from __future__ import annotations

import hashlib
import json
import plistlib
import struct
from dataclasses import replace

import pytest
from fl_re import observe as observer
from fl_re import scrape_rtti as rtti
from fl_re.observe import ObservationError, observe

from fl_mcp.profile import FLBuild, ProfileError, packaged_profiles, parse_profile


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def mac(tmp_path):
    app = tmp_path / "制作 Private.app"
    engine = app / "Contents/Libs/FLEngine_x64.dylib"
    engine.parent.mkdir(parents=True)
    engine.write_bytes(b"fixture")
    plist = app / "Contents/Info.plist"
    plist.write_bytes(plistlib.dumps({"CFBundleShortVersionString": "26.3.7.8888"}))
    return app, engine, plist


def arm64_image(bound=113):
    """A non-executable synthetic Mach-O with all records, class tables and a dispatch guard."""
    image = bytearray(8192)
    struct.pack_into("<II", image, 0, 0xFEEDFACF, 0x0100000C)
    image[32:41] = bytes([1, 7]) + b"LongInt"
    struct.pack_into("<Q", image, 48, 32)
    for index, name in enumerate(rtti.STRUCT_NAMES):
        start = 128 + 128 * index
        tag = bytes([rtti.TK_RECORD, len(name)]) + name.encode()
        image[start : start + 2 * len(tag)] = tag * 2
        # Each synthetic record has one 4-byte field.
        table = (start + 2 * len(tag) + 7) & ~7
        struct.pack_into("<QIIQQ", image, table, start, 4, 1, 48, 0)
    for index, name in enumerate(rtti.CLASS_NAMES):
        start = 512 + 32 * index
        image[start : start + 1 + len(name)] = bytes([len(name)]) + name.encode()
        vmt = 1024 + 256 * index
        struct.pack_into("<QqQQ", image, vmt, 160, -160, 0, start)
        struct.pack_into("<Q", image, vmt + 208, (4000, 4020, 4096)[index])
    if bound is not None:
        # cmp; b.hi; adrp; add; ldrsw; br
        struct.pack_into(
            "<6I",
            image,
            4096,
            0xF100001F | (bound << 10),
            0x54000048,
            0x90000001,
            0x91280021,
            0xB8A07820,
            0xD61F0000,
        )
    return bytes(image)


def test_explicit_bundle_cannot_inherit_live_capabilities_or_touch_the_spool(mac, monkeypatch):
    app, engine, plist = mac
    monkeypatch.setenv("FLMCP_PROFILE", str(app / "missing"))
    monkeypatch.setenv("FLMCP_SPOOL_ROOT", str(app / "spool"))
    monkeypatch.setenv("FL_APP", str(app / "other"))
    engine.write_bytes(arm64_image())
    before = {p: p.stat().st_mtime_ns for p in app.rglob("*")}
    result = observe(app)
    assert observe(app) == result
    assert before == {p: p.stat().st_mtime_ns for p in app.rglob("*")}
    assert result.engine_sha256 == digest(engine.read_bytes())
    assert result.build == FLBuild("26.3.7", 8888, "arm64")
    p = result.profile
    assert p.meta.sources == ("rtti", "vmt")
    assert p.dispatcher.handled_max_id == 113 and p.dispatcher.vmt_first_method_offset == 208
    assert p.dispatcher.unsafe and not p.dispatcher.inert_in_range
    assert not p.capabilities.pattern_targeting_live and not p.capabilities.channel_targeting_live
    assert not p.getters and not p.push_events and p.tick.mean_ms == 0
    report = result.report()
    assert report["provenance"]["field_names"] == "sdk_position_or_ordinal"
    assert "live_capabilities" in report["gaps"]
    assert app.name not in json.dumps(report, ensure_ascii=False)
    with pytest.raises(ProfileError):
        parse_profile(report)
    engine.write_bytes(arm64_image(114))
    assert observe(app).profile.dispatcher.handled_max_id == 114
    # A new plist with identical engine bytes must not acquire the previous build identity.
    plist.write_bytes(plistlib.dumps({"CFBundleShortVersionString": "26.3.7.8889"}))
    assert observe(app).build.build == 8889


@pytest.mark.parametrize("change", [{"handled_max_id": None}, {"jump_table_addr": None}, {"structs": {}}])
def test_missing_static_facts_do_not_become_defaults(mac, monkeypatch, change):
    app, engine, _ = mac
    engine.write_bytes(arm64_image())
    measured = rtti.scrape(engine)
    monkeypatch.setattr(rtti, "scrape", lambda path: replace(measured, **change))
    result = observe(app)
    assert result.profile is None and result.engine_sha256 == digest(engine.read_bytes())
    assert "dispatcher" in result.report()["gaps"]


@pytest.mark.parametrize("image", [b"junk", struct.pack(">II", 0xCAFEBABE, 1)])
def test_no_arm_slice_cannot_claim_arm64(mac, image):
    app, engine, _ = mac
    engine.write_bytes(image)
    result = observe(app)
    assert result.engine_sha256 == digest(image) and result.profile is None and result.build is None
    assert "build" in result.report()["gaps"]


def test_invalid_plist_and_replacement_during_scan_are_rejected(mac, monkeypatch):
    app, engine, plist = mac
    engine.write_bytes(arm64_image())
    scrape = rtti.scrape

    def switched(path):
        plist.write_bytes(b"moved")
        return scrape(path)

    monkeypatch.setattr(rtti, "scrape", switched)
    with pytest.raises(ObservationError, match="changed"):
        observe(app)
    with pytest.raises(ObservationError, match="version"):
        observe(app)


@pytest.fixture
def windows(tmp_path, monkeypatch):
    app = tmp_path / "FL64.exe"
    engine = tmp_path / "FLEngine_x64.dll"
    app.write_bytes(b"launcher")
    engine.write_bytes(b"engine")
    profiles = packaged_profiles()
    meta = profiles["fl-26.1.6-5639-x86_64.json"]["meta"]
    meta.update(launcher_sha256=digest(b"launcher"), engine_dylib_sha256=digest(b"engine"))
    monkeypatch.setattr(observer, "packaged_profiles", lambda: profiles)
    return app, engine


def test_known_windows_pair_has_identity_only(windows):
    app, _ = windows
    result = observe(app)
    assert result.build == FLBuild("26.1.6", 5639, "x86_64", "Windows")
    assert result.profile is None and "structs" in result.report()["gaps"]
    assert result.report()["provenance"]["build"] == "packaged_sha256_pair"


@pytest.mark.parametrize("index", [0, 1])
def test_both_windows_files_are_required_and_neither_alone_identifies_version(windows, index):
    app, engine = windows
    windows[index].write_bytes(b"changed")
    result = observe(app)
    assert result.build is None and result.profile is None
    assert result.launcher_sha256 == digest(app.read_bytes())
    assert result.engine_sha256 == digest(engine.read_bytes())
    windows[index].unlink()
    with pytest.raises(ObservationError):
        observe(app)


def test_reject_directory_redirects_and_unknown_input(mac):
    app, engine, _ = mac
    with pytest.raises(ObservationError):
        observe(engine)
    alias = app.with_name("Other.app")
    try:
        alias.symlink_to(app, target_is_directory=True)
    except OSError:
        pytest.skip("creating a directory symlink requires privileges")
    with pytest.raises(ObservationError):
        observe(alias)


def test_different_packaged_defaults_do_not_silently_depend_on_directory_order(mac, monkeypatch):
    app, engine, _ = mac
    engine.write_bytes(arm64_image())
    profiles = packaged_profiles()
    profiles["fl-26.2.2-5735-arm64.json"]["ppq"]["default"] += 1
    monkeypatch.setattr(observer, "packaged_profiles", lambda: profiles)
    with pytest.raises(ObservationError, match="common packaged"):
        observe(app)


def test_ambiguous_windows_pair_is_never_guessed(windows, monkeypatch):
    profiles = observer.packaged_profiles()
    profiles["duplicate.json"] = profiles["fl-26.1.6-5639-x86_64.json"]
    monkeypatch.setattr(observer, "packaged_profiles", lambda: profiles)
    with pytest.raises(ObservationError, match="Ambiguous"):
        observe(windows[0])
