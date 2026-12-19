"""Session-local sample files. No project-supplied path grants the server a read."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath

import numpy as np
from pydantic import BaseModel

from . import flp, sounds, user_sounds
from .kernel.wire import MAX_AUDIO_BYTES
from .schemas import Sound


def folder(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix + "-", dir=Path.cwd()))


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def origin(path: Path, name: str) -> dict:
    """Only inherit a source record for the exact file it describes."""
    for record in (path.with_suffix(".json"), path.with_name("source.json")):
        if not record.is_file() or record.stat().st_size > 1 << 20:
            continue
        try:
            data = json.loads(record.read_bytes())
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict) and data.get("file") == path.name and data.get("sha256") == digest(path):
            return data
    return {"source": name}


def write(path: Path, data: np.ndarray, rate: int, source: dict) -> Path:
    """Write a new FL-loadable WAV plus the origin of the recording it came from."""
    import soundfile

    if not len(data) or not np.isfinite(data).all() or np.max(np.abs(data)) > np.finfo(np.float32).max:
        raise ValueError("Choose an audio range with finite samples and at least one frame")
    if data.size * 4 + 80 > MAX_AUDIO_BYTES:
        raise ValueError("The clip is too large to load. Choose a shorter range.")
    with path.open("xb") as stream:
        soundfile.write(stream, data, rate, subtype="FLOAT", format="WAV")
    record = {**source, "file": path.name, "sha256": digest(path)}
    if "sha256" in source:
        record.setdefault("original_sha256", source["sha256"])
    path.with_suffix(".json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return path


def project_refs(project: Path, library: sounds.Library | None = None) -> dict[int, str]:
    """Report public library names or unresolvable references. Never open a path from the FLP."""
    roots = {}
    if library is not None:
        roots = {library.stock: "", library.packs: ""}
        if library.user is not None:
            roots.update({p: f"{sounds.USER_DIR}/{name}/" for name, p in user_sounds.load_roots(library.user).items()})
    refs = {}
    for channel in flp.read(project).channels:
        if not channel.sample_path:
            continue
        ref = channel.sample_path.replace("\\", "/")
        for root, prefix in roots.items():
            if ref.startswith(root.as_posix() + "/"):
                ref = prefix + ref[len(root.as_posix()) + 1:]
                break
        if ref.startswith("%FLStudioFactoryData%/"):
            ref = ref.removeprefix("%FLStudioFactoryData%/").removeprefix("Data/").removeprefix("Patches/")
        if library is not None and not sounds.is_library_path(ref):
            ref = PurePosixPath(ref).name
        refs[channel.index] = ref
    return refs


class SampleBank(BaseModel):
    """A portable folder of WAVs. files and missing map labels to files and reasons.
    manifest is a JSON file with the labels, sources and hashes. Reopen with fl.open_bank.
    """

    manifest: Path
    files: dict[str, Path]
    missing: dict[str, str]


def open_bank(manifest: Path) -> SampleBank:
    manifest = manifest.resolve(strict=True)
    entries = json.loads(manifest.read_text(encoding="utf-8"))
    files, missing = {}, dict(entries["missing"])
    for label, item in entries["files"].items():
        name = item["file"]
        if not re.fullmatch(r"pad-\d+\.wav", name):
            raise ValueError("Expected a sample filename from a bank manifest")
        path = manifest.with_name(name)
        if path.is_symlink() or not path.is_file() or digest(path) != item["sha256"]:
            missing[label] = f"{name} missing or changed"
        else:
            files[label] = path
    return SampleBank(manifest=manifest, files=files, missing=missing)


def collect(
    items: dict[str, str | Path | Sound], resolve: Callable, refs: dict[int, str], project: Path | None
) -> SampleBank:
    from .audio import read_wav
    from .errors import ToolError

    if any(not isinstance(label, str) or not label.strip() for label in items):
        raise ValueError("Use nonempty text labels for a sample bank")
    missing, files, written = {}, {}, {}
    for index, ref in refs.items():
        label = str(index)
        if label in items:
            continue
        relative = PurePosixPath(ref)
        if ".." in relative.parts or relative.is_absolute() or ":" in ref:
            missing[label] = ref
        elif sounds.is_library_path(ref):
            items[label] = ref
        elif project is not None and (project.parent / relative).resolve().is_relative_to(project.parent.resolve()):
            items[label] = project.parent / relative
        else:
            missing[label] = ref
    directory = folder("bank")
    for label, sound in items.items():
        try:
            path, name = resolve(sound)
            if path not in written:
                data, rate = read_wav(path)
                out = write(directory / f"pad-{len(written) + 1:02d}.wav", data, rate, origin(path, name))
                written[path] = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
            files[label] = written[path]
        except (EOFError, ValueError, OSError, ToolError) as exc:
            missing[label] = str(exc)
    manifest = directory / "bank.json"
    manifest.write_text(json.dumps({"files": files, "missing": missing}, ensure_ascii=False, indent=2), encoding="utf-8")
    return open_bank(manifest)
