"""User-registered external sample folders (``fl-mcp-samples``), listed under ``User/<Alias>/...``.

The configuration (``roots.json``) and incremental index (``user-index.npz``) live under
``<app_data_root>/user-sounds/``, which stays outside the ``run`` sandbox. Only each
registered external sample directory itself is granted read-only access to the sandbox
(``kernel.launch.stock_dirs``), so registering ``/``, a user's home folder, a system root,
or ``<app_data_root>`` is refused.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from fl_mcp import sound_index, sound_model
from fl_mcp.audio import read_wav
from fl_mcp.core import shared_file
from fl_mcp.fl.paths import app_data_root, sound_search_dir, user_sounds_dir
from fl_mcp.schemas import Sound

log = logging.getLogger(__name__)

USER_DIR = "User"
ROOTS_FILE = "roots.json"
USER_INDEX_FILE = "user-index.npz"
USER_SAMPLE_SUFFIXES = frozenset({".wav", ".flac", ".mp3", ".ogg", ".aiff", ".aif"})

_INVALID_ALIAS_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_WINDOWS_DEVICES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{n}" for n in range(10)), *(f"LPT{n}" for n in range(10))}
)
_SENSITIVE_HOME_DOTDIRS = frozenset({".ssh", ".gnupg", ".aws", ".kube", ".gcloud", ".azure"})
_POSIX_EXACT_SYSTEM_DIRS = frozenset(
    {
        "/",
        "/Applications",
        "/Library",
        "/System",
        "/Users",
        "/Volumes",
        "/bin",
        "/dev",
        "/etc",
        "/home",
        "/opt",
        "/private",
        "/private/etc",
        "/private/tmp",
        "/private/var",
        "/proc",
        "/root",
        "/sbin",
        "/sys",
        "/tmp",
        "/usr",
        "/var",
    }
)
_POSIX_SUBTREE_SYSTEM_DIRS = (
    "/System",
    "/bin",
    "/dev",
    "/etc",
    "/private/etc",
    "/proc",
    "/sbin",
    "/sys",
    "/usr",
)


@dataclass(frozen=True)
class _CachedRow:
    path: str
    embedding: np.ndarray  # (512,) float16
    name: np.ndarray  # (512,) float16
    embedded: bool
    size: int
    mtime_ns: int
    measures: dict[str, float | None]


def validate_alias(alias: str) -> str:
    """Validate an explicit ``--name`` alias as a clean single folder component."""
    clean = alias.strip()
    if (
        not clean
        or clean in {".", ".."}
        or ".." in clean
        or _INVALID_ALIAS_CHARS.search(clean)
        or clean.endswith(".")
        or clean.split(".")[0].upper() in _WINDOWS_DEVICES
    ):
        raise ValueError(f"invalid sample folder alias {alias!r}: use a single name without '/' or '..'")
    return clean


def default_alias(folder: Path, existing: Mapping[str, Path]) -> str:
    """Derive a clean, case-insensitively deduplicated alias from ``folder``'s basename."""
    base = _INVALID_ALIAS_CHARS.sub("-", folder.name).strip(". -")
    if not base or base in {".", ".."} or ".." in base or base.split(".")[0].upper() in _WINDOWS_DEVICES:
        base = "Samples"
    taken = {name.casefold() for name in existing}
    if base.casefold() not in taken:
        return base
    n = 2
    while f"{base}-{n}".casefold() in taken:
        n += 1
    return f"{base}-{n}"


def _resolved_if_exists(raw: str | Path) -> Path | None:
    with contextlib.suppress(OSError, RuntimeError):
        return Path(raw).expanduser().resolve()
    return None


def validate_sample_root(
    path: Path,
    *,
    home: Path | None = None,
    app_data: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Resolve ``path`` and reject roots that would expose the OS, home profile, or engine app-data."""
    env = os.environ if environ is None else environ
    expanded = path.expanduser()
    if not expanded.exists():
        raise ValueError(f"{path} does not exist")
    if not expanded.is_dir():
        raise ValueError(f"{path} is not a directory")
    resolved = expanded.resolve()

    if resolved.parent == resolved or len(resolved.parts) <= 1:
        raise ValueError(f"refusing to register filesystem root {resolved}; choose a sample folder")

    homes: set[Path] = set()
    if home is not None:
        homes.add(home.resolve())
    else:
        if (current_home := _resolved_if_exists(Path.home())) is not None:
            homes.add(current_home)
        for key in ("HOME", "USERPROFILE"):
            if (val := env.get(key)) and (env_home := _resolved_if_exists(val)) is not None:
                homes.add(env_home)

    for h in homes:
        if resolved == h:
            raise ValueError(f"refusing to register home folder {resolved}; choose a sample folder inside it")
        if resolved in h.parents:
            raise ValueError(f"refusing to register {resolved}: it contains home folder {h}")
        if resolved.is_relative_to(h) and resolved.relative_to(h).parts[0] in _SENSITIVE_HOME_DOTDIRS:
            raise ValueError(f"refusing to register sensitive home folder {resolved}")

    ad = (app_data_root() if app_data is None else app_data).resolve()
    if resolved == ad or ad in resolved.parents:
        raise ValueError(f"refusing to register FLMCP app-data folder {resolved}")
    if resolved in ad.parents:
        raise ValueError(f"refusing to register {resolved}: it contains FLMCP app-data ({ad})")

    for key in ("APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "ProgramFiles(x86)", "PROGRAMDATA"):
        if (val := env.get(key)) and (exact := _resolved_if_exists(val)) is not None and resolved == exact:
            raise ValueError(f"refusing to register system folder {resolved}; choose a sample folder")

    for key in ("SYSTEMROOT", "WINDIR"):
        if (val := env.get(key)) and (win_dir := _resolved_if_exists(val)) is not None and (
            resolved == win_dir or resolved.is_relative_to(win_dir)
        ):
            raise ValueError(f"refusing to register Windows system folder {resolved}")

    posix_str = resolved.as_posix()
    raw_posix = expanded.as_posix().rstrip("/") or "/"
    if posix_str in _POSIX_EXACT_SYSTEM_DIRS or raw_posix in _POSIX_EXACT_SYSTEM_DIRS:
        raise ValueError(f"refusing to register system root {resolved}; choose a sample folder")
    for prefix in _POSIX_SUBTREE_SYSTEM_DIRS:
        sys_root = _resolved_if_exists(prefix)
        if posix_str == prefix or posix_str.startswith(f"{prefix}/") or (
            sys_root is not None and sys_root != Path("/") and (resolved == sys_root or resolved.is_relative_to(sys_root))
        ):
            raise ValueError(f"refusing to register system folder {resolved}")

    return resolved


def is_safe_sample_root(path: Path) -> bool:
    """Whether ``path`` is an existing, non-system, non-home sample directory safe to grant read-only."""
    try:
        validate_sample_root(path)
    except (OSError, ValueError):
        return False
    return True


def load_roots(store_dir: Path | None = None) -> dict[str, Path]:
    """Registered ``alias -> Path`` entries from ``roots.json``; no file means none are registered."""
    base = user_sounds_dir() if store_dir is None else store_dir
    roots_file = base / ROOTS_FILE
    payload = shared_file.read_object(roots_file)
    if payload is None:
        return {}
    raw = payload.get("roots")
    if not isinstance(raw, dict) or not all(isinstance(target, str) for target in raw.values()):
        raise shared_file.Unreadable(roots_file, "it does not list sample folders")
    try:
        return {validate_alias(alias): Path(target) for alias, target in sorted(raw.items())}
    except ValueError as exc:
        raise shared_file.Unreadable(roots_file, exc) from exc


def save_roots(roots: Mapping[str, Path], store_dir: Path | None = None) -> Path:
    """Atomically write ``roots.json`` under ``store_dir``."""
    base = user_sounds_dir() if store_dir is None else store_dir
    target = base / ROOTS_FILE
    shared_file.write_object(target, {"roots": {alias: str(path) for alias, path in sorted(roots.items())}})
    return target


@contextlib.contextmanager
def _edit_roots(base: Path) -> Iterator[dict[str, Path]]:
    """Keep another registration from landing between the read and the replacement."""
    base.mkdir(parents=True, exist_ok=True)
    with shared_file.locked(base / ROOTS_FILE):
        roots = load_roots(base)
        yield roots
        save_roots(roots, base)


def user_sample_dirs(store_dir: Path | None = None) -> tuple[Path, ...]:
    """Resolved directories of every safe registered user sample root, for read-only sandbox grants."""
    try:
        folders = load_roots(store_dir).values()
    except shared_file.Unreadable as exc:
        # The sandbox then grants less; listing the sounds still says why.
        log.warning("%s", exc.message)
        return ()
    seen: list[Path] = []
    for folder in folders:
        if not is_safe_sample_root(folder):
            continue
        resolved = folder.resolve()
        if resolved not in seen:
            seen.append(resolved)
    return tuple(seen)


def walk_root(alias: str, root: Path) -> list[tuple[str, Path]]:
    """Every ``("User/<Alias>/<rel_path>", file_path)`` inside ``root``, sorted and confined to ``root``."""
    if not is_safe_sample_root(root):
        return []
    root_real = root.resolve()
    found: list[tuple[str, Path]] = []
    for directory, subdirs, names in os.walk(root_real):
        subdirs[:] = sorted(d for d in subdirs if not d.startswith("."))
        for name in sorted(names):
            if name.startswith("."):
                continue
            if Path(name).suffix.lower() not in USER_SAMPLE_SUFFIXES:
                continue
            file_path = Path(directory, name)
            try:
                resolved = file_path.resolve()
            except OSError:
                continue
            if not resolved.is_file() or not resolved.is_relative_to(root_real):
                continue
            rel = file_path.relative_to(root_real).as_posix()
            found.append((f"{USER_DIR}/{alias}/{rel}", resolved))
    return found


def listing(store_dir: Path | None = None) -> tuple[Sound, ...]:
    """Every sample across registered user sample folders, in folder order."""
    out: list[Sound] = []
    for alias, root in load_roots(store_dir).items():
        for lib_path, file_path in walk_root(alias, root):
            out.append(Sound(kind="sample", name=file_path.stem, plugin=None, path=lib_path))
    return tuple(out)


def load_index(store_dir: Path | None = None) -> sound_index.SoundIndex | None:
    """Load ``user-index.npz`` from ``store_dir`` if present."""
    base = user_sounds_dir() if store_dir is None else store_dir
    return sound_index.load(base / USER_INDEX_FILE)


def _read_cache(index_path: Path) -> tuple[dict[str, _CachedRow], dict[str, Any]]:
    if not index_path.is_file():
        return {}, {}
    try:
        with np.load(index_path, allow_pickle=False) as data:
            meta = json.loads(str(data["meta"]))
            if meta.get("version") != sound_index.VERSION:
                return {}, {}
            files = set(data.files)
            paths = [str(p) for p in data["paths"]]
            n = len(paths)
            embeddings = np.asarray(data["embeddings"], dtype=np.float16)
            names = np.asarray(data["names"], dtype=np.float16)
            embedded = np.asarray(data["embedded"], dtype=bool) if "embedded" in files else np.ones(n, dtype=bool)
            sizes = np.asarray(data["sizes"], dtype=np.int64) if "sizes" in files else np.full(n, -1, dtype=np.int64)
            mtimes = (
                np.asarray(data["mtimes_ns"], dtype=np.int64)
                if "mtimes_ns" in files
                else np.full(n, -1, dtype=np.int64)
            )
            measure_arrays = {name: np.asarray(data[name], dtype=np.float32) for name in sound_index.MEASURES}
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        return {}, {}

    rows: dict[str, _CachedRow] = {}
    for i, path in enumerate(paths):
        measures = {
            name: (None if np.isnan(val := float(arr[i])) else val) for name, arr in measure_arrays.items()
        }
        rows[path] = _CachedRow(
            path=path,
            embedding=embeddings[i],
            name=names[i],
            embedded=bool(embedded[i]),
            size=int(sizes[i]),
            mtime_ns=int(mtimes[i]),
            measures=measures,
        )
    return rows, meta


def _write_cache(index_path: Path, rows: list[_CachedRow], meta: dict[str, Any]) -> None:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(rows, key=lambda r: r.path)
    if ordered:
        embeddings = np.stack([r.embedding for r in ordered]).astype(np.float16)
        names = np.stack([r.name for r in ordered]).astype(np.float16)
    else:
        embeddings = np.zeros((0, 512), dtype=np.float16)
        names = np.zeros((0, 512), dtype=np.float16)

    arrays: dict[str, np.ndarray] = {
        "paths": np.asarray([r.path for r in ordered], dtype=str),
        "embeddings": embeddings,
        "names": names,
        "embedded": np.asarray([r.embedded for r in ordered], dtype=bool),
        "sizes": np.asarray([r.size for r in ordered], dtype=np.int64),
        "mtimes_ns": np.asarray([r.mtime_ns for r in ordered], dtype=np.int64),
        "meta": np.asarray(json.dumps({"version": sound_index.VERSION, **meta}, sort_keys=True)),
    }
    for name in sound_index.MEASURES:
        vals = [r.measures.get(name) for r in ordered]
        arrays[name] = np.asarray([np.nan if v is None else v for v in vals], dtype=np.float32)

    partial = index_path.with_name(f".{index_path.name}.{os.getpid()}.partial")
    with partial.open("wb") as fh:
        np.savez_compressed(fh, **arrays)
    partial.replace(index_path)


def _prune_prefix(index_path: Path, prefix: str) -> int:
    """Drop cached rows starting with ``prefix`` without touching or re-reading other roots."""
    cache, meta = _read_cache(index_path)
    if not cache:
        return 0
    kept = [row for path, row in cache.items() if not path.startswith(prefix)]
    removed = len(cache) - len(kept)
    if removed:
        clean_meta = {k: v for k, v in meta.items() if k != "version"}
        _write_cache(index_path, kept, clean_meta)
    return removed


def _active_encoder(search_dir: Path) -> Any | None:
    enc = sound_model.encoder(search_dir)
    unavailable = getattr(enc, "unavailable", None)
    if callable(unavailable) and unavailable() is not None:
        return None
    return enc


def sync_roots(
    *,
    store_dir: Path | None = None,
    search_dir: Path | None = None,
) -> dict[str, Any]:
    """Incrementally index added/modified/deleted files across all registered user roots."""
    from fl_mcp import sounds

    base = user_sounds_dir() if store_dir is None else store_dir
    models_dir = sound_search_dir() if search_dir is None else search_dir
    roots = load_roots(base)
    index_path = base / USER_INDEX_FILE
    cache, old_meta = _read_cache(index_path)

    enc = _active_encoder(models_dir)
    model_ok = enc is not None
    if model_ok and old_meta.get("model") not in (None, sound_model.MODEL_ID):
        # Model checkpoint changed: keep measurements if unchanged, re-embed vectors.
        cache = {
            path: _CachedRow(
                path=r.path,
                embedding=np.zeros(512, dtype=np.float16),
                name=np.zeros(512, dtype=np.float16),
                embedded=False,
                size=r.size,
                mtime_ns=r.mtime_ns,
                measures=r.measures,
            )
            for path, r in cache.items()
        }

    next_rows: list[_CachedRow] = []
    seen_paths: set[str] = set()
    indexed = 0
    reused = 0
    skipped = 0

    for alias, root in roots.items():
        for lib_path, file_path in walk_root(alias, root):
            try:
                st = file_path.stat()
            except OSError:
                skipped += 1
                continue
            seen_paths.add(lib_path)
            size, mtime_ns = st.st_size, st.st_mtime_ns
            prev = cache.get(lib_path)
            if prev is not None and prev.size == size and prev.mtime_ns == mtime_ns and (prev.embedded or not model_ok):
                next_rows.append(prev)
                reused += 1
                continue

            try:
                samples, sr = read_wav(file_path)
            except (OSError, ValueError, RuntimeError):
                skipped += 1
                continue

            if prev is not None and prev.size == size and prev.mtime_ns == mtime_ns:
                measures = prev.measures
            else:
                measures = sound_index.measure(samples, sr, pitch=True)

            emb = np.zeros(512, dtype=np.float16)
            name_emb = np.zeros(512, dtype=np.float16)
            is_embedded = False
            if model_ok and enc is not None:
                try:
                    emb = np.asarray(enc.audio(samples, sr), dtype=np.float16)
                    name_emb = np.asarray(enc.text(sounds.name_text(lib_path)), dtype=np.float16)
                    is_embedded = True
                except sound_model.ModelMissing:
                    model_ok = False
                    enc = None

            next_rows.append(
                _CachedRow(
                    path=lib_path,
                    embedding=emb,
                    name=name_emb,
                    embedded=is_embedded,
                    size=size,
                    mtime_ns=mtime_ns,
                    measures=measures,
                )
            )
            indexed += 1

    removed = len(set(cache) - seen_paths)
    has_any_embedded = any(r.embedded for r in next_rows)
    meta: dict[str, Any] = {
        "model": sound_model.MODEL_ID if (model_ok or has_any_embedded) else None,
        "roots": len(roots),
    }
    _write_cache(index_path, next_rows, meta)
    return {
        "ok": True,
        "roots": len(roots),
        "total": len(next_rows),
        "indexed": indexed,
        "reused": reused,
        "removed": removed,
        "skipped": skipped,
        "mode": "sound" if model_ok else "name",
    }


def add_root(
    path: Path,
    *,
    name: str | None = None,
    index: bool = True,
    store_dir: Path | None = None,
    search_dir: Path | None = None,
) -> dict[str, Any]:
    """Register ``path`` under ``User/<Alias>/...`` and optionally sync ``user-index.npz``."""
    base = user_sounds_dir() if store_dir is None else store_dir
    resolved = validate_sample_root(path)
    with _edit_roots(base) as roots:
        existing_alias = next((k for k, v in roots.items() if _resolved_if_exists(v) == resolved), None)

        if name is not None:
            alias = validate_alias(name)
            conflict = next(
                (k for k, v in roots.items() if k.casefold() == alias.casefold() and _resolved_if_exists(v) != resolved),
                None,
            )
            if conflict is not None:
                raise ValueError(f"alias {conflict!r} is already registered to {roots[conflict]}")
            if existing_alias is not None and existing_alias != alias:
                del roots[existing_alias]
                if not index:
                    _prune_prefix(base / USER_INDEX_FILE, f"{USER_DIR}/{existing_alias}/")
        elif existing_alias is not None:
            alias = existing_alias
        else:
            alias = default_alias(resolved, roots)

        roots[alias] = resolved
    files = len(walk_root(alias, resolved))
    if not index:
        return {
            "ok": True,
            "alias": alias,
            "path": str(resolved),
            "files": files,
            "indexed": 0,
            "reused": 0,
            "removed": 0,
            "skipped": 0,
            "mode": "deferred",
        }
    synced = sync_roots(store_dir=base, search_dir=search_dir)
    return {
        "ok": True,
        "alias": alias,
        "path": str(resolved),
        "files": files,
        "indexed": synced["indexed"],
        "reused": synced["reused"],
        "removed": synced["removed"],
        "skipped": synced["skipped"],
        "mode": synced["mode"],
    }


def remove_root(
    alias_or_path: str,
    *,
    store_dir: Path | None = None,
) -> dict[str, Any]:
    """Unregister a sample root by alias or folder path and prune its rows from ``user-index.npz``."""
    base = user_sounds_dir() if store_dir is None else store_dir
    with _edit_roots(base) as roots:
        matched = next((k for k in roots if k == alias_or_path), None)
        if matched is None:
            matched = next((k for k in roots if k.casefold() == alias_or_path.casefold()), None)
        if matched is None:
            wanted_resolved = _resolved_if_exists(alias_or_path)
            for alias, root in roots.items():
                if str(root) == alias_or_path or (
                    wanted_resolved is not None and _resolved_if_exists(root) == wanted_resolved
                ):
                    matched = alias
                    break
        if matched is None:
            raise ValueError(f"no registered user sample folder matching {alias_or_path!r}")

        removed_path = roots.pop(matched)
    pruned = _prune_prefix(base / USER_INDEX_FILE, f"{USER_DIR}/{matched}/")
    return {
        "ok": True,
        "alias": matched,
        "path": str(removed_path),
        "removed": pruned,
    }


def list_roots(*, store_dir: Path | None = None) -> dict[str, Any]:
    """List every registered user sample folder and its current file and index counts."""
    base = user_sounds_dir() if store_dir is None else store_dir
    roots = load_roots(base)
    idx = load_index(base)
    entries: list[dict[str, Any]] = []
    for alias, root in roots.items():
        prefix = f"{USER_DIR}/{alias}/"
        exists = root.is_dir()
        files = len(walk_root(alias, root)) if exists else 0
        indexed_count = 0
        embedded_count = 0
        if idx is not None:
            for i, p in enumerate(idx.paths):
                if p.startswith(prefix):
                    indexed_count += 1
                    if idx.embedded is None or bool(idx.embedded[i]):
                        embedded_count += 1
        entries.append(
            {
                "alias": alias,
                "path": str(root),
                "exists": exists,
                "files": files,
                "indexed": indexed_count,
                "embedded": embedded_count,
            }
        )
    return {"ok": True, "roots": entries}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fl-mcp-samples",
        description="Register and index external user sample folders for fl.sounds (User/<Alias>/...).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", help="register a sample folder and index its audio files")
    p_add.add_argument("path", type=Path, help="sample folder to register")
    p_add.add_argument("--name", metavar="ALIAS", help="alias under User/<Alias>/... (default: folder name)")
    p_add.add_argument("--no-index", action="store_true", help="register without indexing now")
    p_add.add_argument("--json", action="store_true", help="print JSON output")

    p_remove = sub.add_parser("remove", help="unregister a sample folder by alias or path")
    p_remove.add_argument("target", metavar="ALIAS_OR_PATH", help="registered alias or folder path")
    p_remove.add_argument("--json", action="store_true", help="print JSON output")

    p_list = sub.add_parser("list", help="list registered sample folders")
    p_list.add_argument("--json", action="store_true", help="print JSON output")

    p_sync = sub.add_parser("sync", help="incrementally re-index added, modified, or deleted files")
    p_sync.add_argument("--json", action="store_true", help="print JSON output")

    args = parser.parse_args(argv)
    as_json = bool(args.json)

    try:
        if args.command == "add":
            report = add_root(args.path, name=args.name, index=not args.no_index)
            if as_json:
                print(json.dumps(report))
            elif args.no_index:
                print(f"Registered User/{report['alias']} -> {report['path']} ({report['files']} audio files; indexing skipped)")
            else:
                print(
                    f"Registered User/{report['alias']} -> {report['path']} "
                    f"({report['files']} files; {report['indexed']} indexed, {report['reused']} reused, mode: {report['mode']})"
                )
            return 0

        if args.command == "remove":
            report = remove_root(args.target)
            if as_json:
                print(json.dumps(report))
            else:
                print(f"Removed User/{report['alias']} ({report['path']}; {report['removed']} indexed entries removed)")
            return 0

        if args.command == "list":
            report = list_roots()
            if as_json:
                print(json.dumps(report))
            elif not report["roots"]:
                print("No user sample folders registered. Add one with: fl-mcp-samples add <folder>")
            else:
                for entry in report["roots"]:
                    state = "" if entry["exists"] else " [missing]"
                    print(
                        f"  User/{entry['alias']} -> {entry['path']}{state} "
                        f"({entry['files']} files, {entry['indexed']} indexed, {entry['embedded']} CLAP-embedded)"
                    )
            return 0

        else:
            report = sync_roots()
            if as_json:
                print(json.dumps(report))
            else:
                print(
                    f"Synced {report['roots']} folder(s): {report['total']} files "
                    f"({report['indexed']} indexed, {report['reused']} reused, {report['removed']} removed, "
                    f"{report['skipped']} skipped; mode: {report['mode']})"
                )
    except (OSError, ValueError, shared_file.Unreadable) as exc:
        # The mailbox recovery advice in str(Unreadable) would tell users to delete their registry.
        message = exc.message if isinstance(exc, shared_file.Unreadable) else str(exc)
        if as_json:
            print(json.dumps({"ok": False, "error": message}))
        else:
            print(f"fl-mcp-samples: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
