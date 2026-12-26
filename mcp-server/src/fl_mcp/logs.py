"""The engine's log, to stderr and to a file that stays on this computer.

An MCP client may discard the server's stderr, and the broker has none, so without the file
a failure leaves nothing to debug from. Each process writes its own file: servers of several
clients run at once, and Windows cannot rotate a file another process holds open. The
engine sends the file nowhere; it can name files, channels and presets of the user's songs.
"""

from __future__ import annotations

import contextlib
import logging
import os
import platform
import sys
import time

from fl_mcp import __version__
from fl_mcp.fl.paths import log_dir
from fl_mcp.fl.process import pid_alive

log = logging.getLogger(__name__)

LEVEL_ENV = "FL_MCP_LOG"
KEEP_DAYS = 14
_FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"


def configure(process: str) -> None:
    """Send this process's log to stderr (stdout is the JSON-RPC wire) and to
    ``<process>-<start>-<pid>.log`` in ``log_dir()``, at the level $FL_MCP_LOG names, and remove
    files of ended processes last written over KEEP_DAYS ago. A folder that cannot be written leaves stderr only:
    music never waits on a log."""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    folder = log_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{process}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.log"
        handlers.append(logging.FileHandler(folder / name, encoding="utf-8"))
        unwritable = None
    except OSError as exc:
        unwritable = exc
    logging.basicConfig(
        level=os.environ.get(LEVEL_ENV, "INFO").upper(),
        format=_FORMAT,
        handlers=handlers,
        force=True,  # no prior handler may hold stdout
    )
    log.info(
        "fl-studio-agent %s %s, Python %s, %s",
        __version__, process, platform.python_version(), platform.platform(),
    )  # fmt: skip
    if unwritable is not None:
        log.warning("this log is not kept in a file: %s", unwritable)
        return
    oldest = time.time() - KEEP_DAYS * 24 * 60 * 60
    for path in folder.glob("*.log"):
        with contextlib.suppress(OSError):  # Windows: another process has it open
            pid = path.stem.rpartition("-")[2]
            if path.stat().st_mtime < oldest and not (pid.isdigit() and pid_alive(int(pid))):
                path.unlink()
