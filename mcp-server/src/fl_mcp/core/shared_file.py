"""Files that two programs share: the Bridge, FL's controller and other copies of this server.

Windows refuses to open a file while it is being replaced, and to replace it while it is open,
so both are tried again. A missing file is None. A file that cannot be read or understood
raises Unreadable: "could not tell" is never taken as "nothing there".
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO, TypeVar

from fl_mcp.errors import ToolError

# Windows refused a reader for 11 ms at most while the Bridge replaced its heartbeat.
BUSY_SECONDS = 0.5
# How long one writer waits for another to finish changing the same file.
LOCK_SECONDS = 5.0
_RETRY_SECONDS = 0.005

_T = TypeVar("_T")


class Unreadable(ToolError):
    """A shared file is there but cannot be read, understood or changed."""

    def __init__(self, path: Path, reason: object) -> None:
        super().__init__(
            "internal_error",
            f"Could not use {path}: {reason}. Nothing was assumed about what it holds.",
            "Try again. If an edit was running, check what changed before repeating it. "
            "If this stays, close FL Studio and delete that file.",
        )


def _while_busy(path: Path, call: Callable[[], _T]) -> _T:
    deadline = None
    while True:
        try:
            return call()
        except PermissionError as exc:
            deadline = deadline or time.monotonic() + BUSY_SECONDS
            if time.monotonic() >= deadline:
                raise Unreadable(path, exc.strerror) from exc
            time.sleep(_RETRY_SECONDS)


def read_text(path: Path) -> str | None:
    try:
        return _while_busy(path, lambda: path.read_text(encoding="utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, UnicodeError) as exc:
        raise Unreadable(path, exc) from exc


def read_object(path: Path) -> dict[str, Any] | None:
    text = read_text(path)
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise Unreadable(path, exc) from exc
    if not isinstance(value, dict):
        raise Unreadable(path, "it does not hold a JSON object")
    return value


def write_text(path: Path, text: str) -> None:
    """Replace the whole file at once, so a reader never sees part of it. Only its owner may read it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        _while_busy(path, lambda: temporary.replace(path))
    finally:
        temporary.unlink(missing_ok=True)


def write_object(path: Path, value: dict[str, Any]) -> None:
    write_text(path, json.dumps(value, indent=2) + "\n")


def remove(path: Path) -> None:
    _while_busy(path, lambda: path.unlink(missing_ok=True))


def claim(lease: BinaryIO) -> bool:
    """Hold a stable sibling file until close. The shared file itself is replaced."""
    try:
        if sys.platform == "win32":
            import msvcrt

            lease.seek(0)
            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


@contextlib.contextmanager
def locked(path: Path) -> Iterator[None]:
    """One writer at a time, across threads and processes, for a read-then-replace of ``path``."""
    deadline = time.monotonic() + LOCK_SECONDS
    with path.with_name(path.name + ".lock").open("a+b") as lease:
        while not claim(lease):
            if time.monotonic() >= deadline:
                raise Unreadable(path, "another program kept it locked")
            time.sleep(_RETRY_SECONDS)
        yield
