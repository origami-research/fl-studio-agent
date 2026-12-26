"""Data-only approvals cross the real doctor, host selection and write boundaries."""

from __future__ import annotations

import hashlib
import json
import plistlib
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from session_fakes import HELLO, FakeControl, make_session

from fl_mcp import catalog, doctor, errors, profile

MAC = "fl-26.2.2-5735-arm64.json"
WIN = "fl-26.1.6-5639-x86_64.json"
PACKAGED = profile.packaged_profiles()


def grant(template=MAC, **changes):
    meta = PACKAGED[template]["meta"]
    return {
        "template": template, "fl_version": meta["fl_version"], "fl_build": meta["fl_build"],
        "engine_sha256": meta["engine_dylib_sha256"], "launcher_sha256": meta.get("launcher_sha256"),
        "evidence_sha256": "f" * 64, **changes,
    }


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def feed(monkeypatch, tmp_path):
    key = Ed25519PrivateKey.generate()
    root = catalog.Root("https://service.invalid/catalog", key.public_key().public_bytes_raw(), 4, 30, 2, 65536)
    source = SimpleNamespace(root=root, now=1000, wire=b"", requests=0)
    monkeypatch.setattr(catalog, "time", SimpleNamespace(time=lambda: source.now))
    monkeypatch.setattr(catalog, "ROOT", root)
    monkeypatch.setattr(catalog, "app_data_root", lambda: tmp_path / "data")
    monkeypatch.setattr(profile, "_spool_profile_path", lambda: None)
    monkeypatch.delenv("FLMCP_PROFILE", raising=False)
    monkeypatch.delenv("FLMCP_SPOOL_ROOT", raising=False)

    def fetch(actual):
        assert actual == root
        source.requests += 1
        if source.wire is None:
            raise OSError("offline")
        return source.wire

    monkeypatch.setattr(catalog, "_fetch", fetch)

    def send(generation=4, approved=None, **changes):
        payload = dict(generation=generation, target_sha256=catalog.target_digest(PACKAGED),
                       approved=[grant()] if approved is None else approved, issued_at=999, expires_at=1100)
        payload.update(changes)
        # Independent publisher. Sign only ephemeral synthetic metadata.
        def encode(doc):
            return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
        signed = key.sign(b"fl-studio-agent/host-catalog/v1\0" + encode(payload))
        source.wire = encode({"snapshot": payload, "signature": signed.hex()})

    source.send = send
    send()
    return source


def test_unconfigured_build_reads_only_packaged_profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "ROOT", None)
    monkeypatch.setattr(catalog, "_fetch", lambda _: pytest.fail("unexpected network"))
    monkeypatch.setattr(catalog, "app_data_root", lambda: pytest.fail("unexpected state access"))
    assert catalog.refresh_if_due(force=True) is None
    assert catalog.current(PACKAGED) == (None, PACKAGED)


def test_doctor_fetches_once_before_creating_session(feed, monkeypatch, capsys):
    seen = []

    def start(*, prewarm):
        assert not prewarm
        seen.append(catalog.current(PACKAGED)[0])
        return SimpleNamespace(doctor=lambda: SimpleNamespace(status="ok", model_dump_json=lambda: "{}"),
                               close=lambda: None)

    monkeypatch.setattr("fl_mcp.session.create_session", start)
    assert doctor.main([]) == doctor.main(["--json"]) == 0
    assert feed.requests == 1 and seen == [4, 4]
    feed.now += 30
    feed.wire = None
    assert doctor.main([]) == 0
    assert feed.requests == 2 and seen[-1] == 4
    assert capsys.readouterr().out == "{}\n" * 3
    feed.now = 1100
    assert not profile.check_build().supported
    assert feed.requests == 2  # Live checks never fetch, even after expiry.


@pytest.mark.parametrize("fault", [
    "wrong-key", "tampered", "past", "future", "too-old", "same-generation-change", "unknown-target",
    "wrong-engine", "extra-right", "duplicate-label", "duplicate-pair", "extra-key", "duplicate-key",
    "no-windows-launcher", "mac-launcher", "expanded-template", "corrupt", "oversized", "bad-number",
])
def test_invalid_response_preserves_the_previous_record(feed, fault):
    assert catalog.refresh_if_due() is True
    previous = catalog.current(PACKAGED)
    if fault == "wrong-key":
        envelope = json.loads(feed.wire)
        envelope["signature"] = Ed25519PrivateKey.generate().sign(b"other").hex()
        feed.wire = catalog._canonical(envelope)
    elif fault == "tampered":
        feed.wire = feed.wire.replace(b"5735", b"1234")
    elif fault == "past":
        feed.send(5, expires_at=1000)
    elif fault == "future":
        feed.send(5, issued_at=1001)
    elif fault == "too-old":
        feed.send(3)
    elif fault == "same-generation-change":
        feed.send(4, [])
    elif fault == "unknown-target":
        feed.send(5, target_sha256="e" * 64)
    elif fault == "wrong-engine":
        feed.send(5, [grant(engine_sha256="1" * 64)])
    elif fault == "extra-right":
        feed.send(5, [grant(capabilities={"note_readback_live": True})])
    elif fault == "duplicate-label":
        feed.send(5, [grant(), grant()])
    elif fault == "duplicate-pair":
        feed.send(5, [grant(fl_build=5000, engine_sha256="a" * 64), grant(fl_build=5001, engine_sha256="a" * 64)])
    elif fault == "extra-key":
        feed.send(5, execute="ignored")
    elif fault == "duplicate-key":
        feed.wire = feed.wire.replace(b'"generation":4', b'"generation":8,"generation":4')
    elif fault == "no-windows-launcher":
        feed.send(5, [grant(WIN, launcher_sha256=None)])
    elif fault == "mac-launcher":
        feed.send(5, [grant(launcher_sha256="1" * 64)])
    elif fault == "expanded-template":
        feed.send(5, [grant("fl-26.1.5-5384-arm64.json", fl_build=6040, engine_sha256="6" * 64)])
    elif fault == "corrupt":
        feed.wire = b"garbage"
    elif fault == "oversized":
        feed.wire = b"[" * (feed.root.max_bytes + 1)
    elif fault == "bad-number":
        feed.send(True)
    assert catalog.refresh_if_due(force=True) is False
    assert catalog.current(PACKAGED) == previous


def mac(app, monkeypatch, *, build=6001):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(profile, "_arch", lambda: "arm64")
    monkeypatch.setenv("FL_APP", str(app))
    (app / "Contents/Libs").mkdir(parents=True)
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": f"26.2.2.{build}"}))
    library = app / "Contents/Libs/FLEngine_x64.dylib"
    library.write_bytes(b"reviewed")
    return library


@pytest.mark.parametrize("broker", [False, True])
def test_same_installation_gains_and_loses_authority_without_updating_code(feed, tmp_path, monkeypatch, broker):
    library = mac(tmp_path / "FL.app", monkeypatch)
    item = grant(fl_build=6001, engine_sha256=sha(library.read_bytes()))
    wire = FakeControl(hello=HELLO.model_copy(update={"fl_version": (26, 2, 2, 6001)}), handlers={
        "mixer.getCurrentTempo": lambda _: 122000, "mixer.setCurrentTempo": lambda _: True,
    })
    if broker:
        monkeypatch.setenv("FLMCP_SPOOL_ROOT", str(tmp_path))

    def fresh():
        return make_session(control=wire, session_spool_root=tmp_path if broker else None)[0]

    def blocked(session):
        wire.calls.clear()
        with pytest.raises(errors.ToolError) as exc:
            session.set_tempo(122)
        assert exc.value.category == "unsupported_fl_build"
        assert not wire.calls

    assert catalog.refresh_if_due() is True
    old = fresh()
    blocked(old)
    feed.send(5, [item])
    assert catalog.refresh_if_due(force=True) is True
    blocked(old)
    current = fresh()
    assert current.set_tempo(122) == 122 and wire.calls.count(("mixer.setCurrentTempo", [122, 1])) == 1
    assert profile.check_build().build == 6001
    library.write_bytes(b"replaced")
    blocked(current)
    library.write_bytes(b"reviewed")
    feed.send(6, [])
    assert catalog.refresh_if_due(force=True) is True
    blocked(current)
    feed.send(5, [item])
    assert catalog.refresh_if_due(force=True) is False
    blocked(fresh())
    assert feed.requests == 4


def test_windows_new_pair_and_one_file_replacement(feed, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    launcher, engine = tmp_path / "FL64.exe", tmp_path / "FLEngine_x64.dll"
    launcher.write_bytes(b"launcher")
    engine.write_bytes(b"engine")
    monkeypatch.setenv("FL_APP", str(launcher))
    feed.send(4, [grant(WIN, fl_build=6002, launcher_sha256=sha(b"launcher"), engine_sha256=sha(b"engine"))])
    assert catalog.refresh_if_due() is True
    assert profile.check_build().supported and profile.check_build().build == 6002
    engine.write_bytes(b"other")
    assert not profile.check_build().supported


def test_change_of_policy_during_host_check_rejects_the_entire_attempt(feed, tmp_path, monkeypatch):
    library = mac(tmp_path / "FL.app", monkeypatch)
    feed.send(4, [grant(fl_build=6001, engine_sha256=sha(library.read_bytes()))])
    assert catalog.refresh_if_due()
    read = profile._file_sha256

    def revoke(path):
        feed.send(5, [])
        assert catalog.refresh_if_due(force=True)
        return read(path)

    monkeypatch.setattr(profile, "_file_sha256", revoke)
    assert not profile.check_build().supported


def test_local_catalog_is_verified_again_after_restart_and_cannot_restore_packaged_grants(feed, tmp_path):
    assert catalog.refresh_if_due()
    cache = next(tmp_path.rglob("*.db"))
    with sqlite3.connect(cache) as conn:
        conn.execute("UPDATE policy SET payload=?", (feed.wire.replace(b"5735", b"1234"),))
    assert catalog.current(PACKAGED)[1] == {}
    feed.send(5, [])
    assert catalog.refresh_if_due(force=True)
    assert catalog.current(PACKAGED) == (5, {})


@pytest.mark.parametrize("point, expected", [("before", 4), ("after", 5)])
def test_kill_during_promotion_recovers_one_complete_generation(feed, tmp_path, point, expected):
    assert catalog.refresh_if_due()
    feed.send(5, [])
    # Stop inside the production commit, directly on either side of SQLite's
    # durability boundary. The next process must see the old or the new record.
    code = """
import os, sqlite3, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from fl_mcp import catalog, profile
catalog.app_data_root = lambda: Path(sys.argv[2])
catalog.time = SimpleNamespace(time=lambda: 1000)
root = catalog.Root("unused", bytes.fromhex(sys.argv[3]), 4, 30, 2, 65536)
connect = sqlite3.connect
class Connection(sqlite3.Connection):
    def __exit__(self, typ, value, tb):
        if typ is not None:
            return super().__exit__(typ, value, tb)
        if sys.argv[4] == "after":
            super().__exit__(typ, value, tb)
        os._exit(37)
sqlite3.connect = lambda *a, **kw: connect(*a, **kw, factory=Connection)
catalog._commit(root, sys.stdin.buffer.read(), profile.packaged_profiles())
"""
    child = subprocess.run(
        [sys.executable, "-IB", "-c", code, str(Path(catalog.__file__).parents[1]),
         str(tmp_path / "data"), feed.root.public_key.hex(), point], input=feed.wire, timeout=30,
    )
    assert child.returncode == 37
    assert catalog.current(PACKAGED)[0] == expected
    assert catalog.refresh_if_due(force=True)
    assert catalog.current(PACKAGED) == (5, {})


def test_staging_a_different_target_preserves_the_installed_policy(feed, monkeypatch):
    assert catalog.refresh_if_due() is True
    original = catalog.current(PACKAGED)
    with monkeypatch.context() as stage:
        stage.setattr(catalog, "__version__", "99.0.0")
        feed.send(10, [])
        assert catalog.refresh_if_due() is True
        assert catalog.current(PACKAGED) == (10, {})
    assert catalog.current(PACKAGED) == original


def test_bootstrap_lease_survives_a_lost_download_without_freezing_future_setup(feed):
    feed.wire = None
    assert catalog.refresh_if_due() is False
    assert catalog.refresh_if_due() is None
    assert feed.requests == 1
    feed.now += feed.root.timeout_seconds
    feed.send()
    assert catalog.refresh_if_due() is True
    assert feed.requests == 2


def test_expired_policy_can_recover_before_normal_refresh_interval(feed):
    feed.send(4, expires_at=1004)
    assert catalog.refresh_if_due()
    feed.now = 1004
    assert catalog.current(PACKAGED) == (-1, {})
    feed.send(5)
    assert catalog.refresh_if_due()
    assert catalog.current(PACKAGED)[0] == 5


def test_delayed_old_response_cannot_overwrite_a_concurrent_withdrawal(feed, monkeypatch):
    def nested(root):
        feed.send(5, [])
        catalog._commit(root, feed.wire, PACKAGED)
        feed.send(4, [grant()])
        return feed.wire

    monkeypatch.setattr(catalog, "_fetch", nested)
    assert catalog.refresh_if_due() is False
    assert catalog.current(PACKAGED) == (5, {})


def test_network_client_gets_one_public_object_without_redirects_or_machine_details(monkeypatch):
    events = []

    class Connection:
        def __init__(self, host, port, timeout):
            events.append((host, port, timeout))

        def request(self, method, path):
            events.append((method, path))

        def getresponse(self):
            from io import BytesIO

            response = BytesIO(b"x" * 100)
            response.status = status
            return response

        def close(self):
            pass

    monkeypatch.setattr(catalog.http.client, "HTTPSConnection", Connection)
    root = catalog.Root("https://example.invalid/public", b"", 1, 30, 5, 9)
    status = 302
    with pytest.raises(ValueError, match="unavailable"):
        catalog._fetch(root)
    assert events == [("example.invalid", None, 5), ("GET", "/public")]
    status = 200
    assert len(catalog._fetch(root)) == root.max_bytes + 1
