"""Signed, data-only FL host approvals. Only explicit setup and doctor probes fetch.

The release supplies the independent trust anchor. The network supplies a complete
allowlist. Each grant binds one exact installation to an existing engine adapter.
Omission withdraws a grant, including an originally packaged installation.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field

from fl_mcp import __version__
from fl_mcp.controller_version import controller_script_bytes
from fl_mcp.fl.paths import app_data_root


@dataclass(frozen=True)
class Root:
    url: str
    public_key: bytes
    minimum_generation: int
    refresh_seconds: int
    timeout_seconds: int
    max_bytes: int


# Opt-in at package build time. No trust settings from the environment, user
# profile, installer arguments, network response, or writable catalog cache.
ROOT: Root | None = None
_DOMAIN = b"fl-studio-agent/host-catalog/v1\0"
_ERRORS = (InvalidSignature, OSError, http.client.HTTPException, sqlite3.Error,
           ValueError, TypeError, RecursionError, OverflowError)
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class _Binding(_Strict):
    template: str
    fl_version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    fl_build: int = Field(gt=0, le=0xFFFFFFFF)
    engine_sha256: Digest
    launcher_sha256: Digest | None = None
    evidence_sha256: Digest


class _Snapshot(_Strict):
    generation: int = Field(gt=0, lt=2**63)
    target_sha256: Digest
    issued_at: int
    expires_at: int
    approved: list[_Binding]


class _Envelope(_Strict):
    snapshot: dict
    signature: str = Field(pattern=r"^[0-9a-f]{128}$")


def _canonical(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def target_digest(packaged: dict) -> str:
    """Bind this package version, controller and reviewed profile templates."""
    return hashlib.sha256(_canonical({
        "version": __version__,
        "controller": hashlib.sha256(controller_script_bytes()).hexdigest(),
        "templates": packaged,
    })).hexdigest()


def _project(bindings: list[_Binding], packaged: dict) -> dict:
    # Tuples are indivisible. No field in the network input describes a
    # capability, offset, command, local file, module, or executable URL.
    by_build = {}
    by_pair = {}
    approved = {}
    for name, doc in packaged.items():
        meta = doc["meta"]
        label = (meta["os"].split()[0], meta["arch"], meta["fl_version"], meta["fl_build"])
        pair = (meta["engine_dylib_sha256"], meta.get("launcher_sha256"))
        if label in by_build or pair in by_pair:
            raise ValueError("ambiguous packaged template")
        by_build[label] = name
        by_pair[pair] = label
    for grant in bindings:
        source = packaged.get(grant.template)
        if source is None:
            raise ValueError("unknown template")
        meta = source["meta"]
        windows = meta["os"] == "Windows"
        pair = (grant.engine_sha256, grant.launcher_sha256)
        label = (meta["os"].split()[0], meta["arch"], grant.fl_version, grant.fl_build)
        if windows != bool(grant.launcher_sha256) or "0" * 64 in (*pair, grant.evidence_sha256):
            raise ValueError("invalid host or evidence digest")
        if label in approved or by_pair.get(pair, label) != label:
            raise ValueError("duplicate host identity")
        by_pair[pair] = label
        if label in by_build:
            if by_build[label] != grant.template or pair != (meta["engine_dylib_sha256"], meta.get("launcher_sha256")):
                raise ValueError("conflicting packaged identity")
            approved[label] = source
            continue
        # A new identity cannot borrow a previous host's learned live calls.
        if any(source["capabilities"].values()) or source["getters"] or source["push_events"]:
            raise ValueError("template requires its own live evidence")
        bound = dict(meta, fl_version=grant.fl_version, fl_build=grant.fl_build,
                     engine_dylib_sha256=grant.engine_sha256, sources=["catalog", grant.evidence_sha256])
        if windows:
            bound["launcher_sha256"] = grant.launcher_sha256
        approved[label] = dict(source, meta=bound)
    return {"-".join(map(str, label)): doc for label, doc in approved.items()}


def _verify(root: Root, wire: bytes, packaged: dict) -> tuple[_Snapshot, dict]:
    if not isinstance(wire, bytes) or len(wire) > root.max_bytes:
        raise ValueError("invalid catalog size")
    doc = json.loads(wire.decode("utf-8"))
    if wire != _canonical(doc):
        raise ValueError("noncanonical envelope")
    env = _Envelope.model_validate(doc)
    key = Ed25519PublicKey.from_public_bytes(root.public_key)
    key.verify(bytes.fromhex(env.signature), _DOMAIN + _canonical(env.snapshot))
    snapshot = _Snapshot.model_validate(env.snapshot)
    if snapshot.target_sha256 != target_digest(packaged) or snapshot.generation < root.minimum_generation:
        raise ValueError("wrong package or obsolete generation")
    if not snapshot.issued_at <= time.time() < snapshot.expires_at:
        raise ValueError("catalog is not current")
    return snapshot, _project(snapshot.approved, packaged)


def _store(root: Root, packaged: dict, *, write: bool) -> sqlite3.Connection:
    # Checking a new engine in staging must not displace the installed one's
    # valid policy. The release key and compiled target partition trust state.
    scope = hashlib.sha256(root.public_key + bytes.fromhex(target_digest(packaged))).hexdigest()
    path = app_data_root() / "compatibility" / (scope + ".db")
    if write:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink > 1)):
        raise ValueError("untrusted catalog location")
    db = sqlite3.connect(path.as_uri() + ("?mode=rwc" if write else "?mode=rw"), uri=True)
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA synchronous=FULL")
    return db


def _policy(db: sqlite3.Connection, root: Root, packaged: dict) -> tuple[int, dict]:
    row = db.execute("SELECT generation, payload FROM policy WHERE slot=1").fetchone()
    if row and row[1]:
        try:
            snapshot, docs = _verify(root, row[1], packaged)
        except _ERRORS:
            return -1, {}
        if row[0] == snapshot.generation:
            return snapshot.generation, docs
    return -1, {}


def current(packaged: dict) -> tuple[int | None, dict]:
    """Recheck the committed signature and expiry. Never fetch on a live operation."""
    root = ROOT
    if root is None:
        return None, packaged
    try:
        with closing(_store(root, packaged, write=False)) as db:
            return _policy(db, root, packaged)
    except _ERRORS:
        return -1, {}


def _fetch(root: Root) -> bytes:
    url = urlsplit(root.url)
    if url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment:
        raise ValueError("expected a fixed HTTPS origin")
    with closing(http.client.HTTPSConnection(url.hostname, url.port, timeout=root.timeout_seconds)) as client:
        client.request("GET", url.path)
        with client.getresponse() as response:
            if response.status != 200:
                raise ValueError("catalog unavailable")
            return response.read(root.max_bytes + 1)


def _reserve(root: Root, packaged: dict, force: bool) -> bool:
    """Commit a short request lease before I/O. Parallel doctor probes share it."""
    with closing(_store(root, packaged, write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS policy(slot INTEGER PRIMARY KEY, generation INTEGER, "
                   "payload BLOB, attempted INTEGER)")
        row = db.execute("SELECT attempted FROM policy WHERE slot=1").fetchone()
        now = int(time.time())
        # Expired policy or a lost bootstrap can retry after one request lease.
        if (not force and row and 0 <= now - row[0] < root.refresh_seconds
                and (now - row[0] < root.timeout_seconds or _policy(db, root, packaged)[0] > 0)):
            return False
        db.execute("INSERT INTO policy VALUES(1, 0, NULL, ?) ON CONFLICT(slot) DO UPDATE SET attempted=?",
                   (now, now))
        return True


def _commit(root: Root, wire: bytes, packaged: dict) -> None:
    with closing(_store(root, packaged, write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        snapshot, _ = _verify(root, wire, packaged)
        previous, payload = db.execute("SELECT generation, payload FROM policy WHERE slot=1").fetchone()
        if previous > snapshot.generation or (previous == snapshot.generation and payload != wire):
            raise ValueError("catalog rollback or equivocation")
        db.execute("UPDATE policy SET generation=?, payload=? WHERE slot=1", (snapshot.generation, wire))


def refresh_if_due(*, force: bool = False) -> bool | None:
    """None when disabled or recently attempted. A failed update keeps prior signed data."""
    root = ROOT
    if root is None:
        return None
    from fl_mcp.profile import packaged_profiles

    try:
        packaged = packaged_profiles()
        if not _reserve(root, packaged, force):
            return None
        wire = _fetch(root)
        _commit(root, wire, packaged)
        with closing(_store(root, packaged, write=False)) as db:
            return (_policy(db, root, packaged)[0] > 0
                    and db.execute("SELECT payload FROM policy WHERE slot=1").fetchone() == (wire,))
    except _ERRORS:
        return False


if __name__ == "__main__":
    outcome = refresh_if_due(force=True)
    print(json.dumps({"catalog": {None: "disabled", True: "verified", False: "failed"}[outcome]}))
    raise SystemExit(0 if outcome else 1)
