"""Put the FL MCP Bridge in the song FL has open: the one owner of that step.

FL adds an effect when it is asked to open a preset of it, in the process already
running, in the first free Master slot, keeping unsaved work and showing no window
(docs/research/bridge-attach-live-2026-12-26.md). A preset that arrives while a song
is loading is ignored, so the controller must answer for the song first. The computer
hands the preset over, and nothing says that FL has ignored one or can no longer take
it. So it is sent once, and until FL shows the Bridge in that song or has closed,
nobody edits (``still_adding``).
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from fl_mcp import errors
from fl_mcp.core.shared_file import claim
from fl_mcp.fl.paths import BRIDGE_NAME, app_data_root, bridge_binary_name, bridge_plugin_dir, matches_fl_app
from fl_mcp.fl.process import fl_pids, open_in_fl, running_fl_app

from . import editor
from .detect import heartbeat_live
from .routing import MIXER_SLOTS

if TYPE_CHECKING:
    from .facade import FLSession

log = logging.getLogger(__name__)

# The Bridge stamps its heartbeat every second. An older one may be left from the song before.
TICKING_SECONDS = 3.0
SHOWN_WITHIN_SECONDS = 7.0  # it connected 1 to 2 s after it was sent on FL 26.1.5, 26.1.6 and 26.2.3
POLL_SECONDS = 0.25
MASTER = 0

# FL's own plugin-database entry for the Bridge, byte for byte: it ignored presets built by hand.
PRESET = bytes.fromhex(
    "464c686406000000300002003000464c64745f000000c70731312e352e35001c01c91c46"
    "004c0020004d004300500020004200720069006400670065000000d43400000000000000"
    "000200000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000"
)


def _connected_since(session: FLSession, pid: int, moment: float) -> bool:
    heartbeat = session._report()
    return heartbeat_live(heartbeat) and heartbeat.pid == pid and (heartbeat.at or 0) >= moment


def _mixer_effects(session: FLSession) -> dict[int, list[str]]:
    rows = session.link.call("state.mixer")
    try:
        return {int(row["idx"]): [str(name) for _slot, name in row["effects"]] for row in rows}
    except (KeyError, TypeError, ValueError) as exc:
        raise errors.fl_api_error("state.mixer", f"malformed mixer payload ({exc!r})") from exc


def in_open_song(session: FLSession) -> bool:
    """Whether FL's mixer holds the Bridge. A heartbeat cannot say: the last song's outlives it."""
    return any(BRIDGE_NAME in effects for effects in _mixer_effects(session).values())


def still_adding(session: FLSession, pid: int) -> bool:
    """Whether FL can still add a Bridge that this engine or one before it handed over. FL's script cannot refuse
    it, and no time that passes shows that it will not come. Two things do: the song it was sent to has it, or that
    FL has closed. Another song says nothing, as it can have a Bridge of its own.
    Raises when FL does not say what is in the song."""
    if (sent := editor.BridgeSent.of(pid)) is None:
        return False
    hello = session.link.ask()
    if hello is None or not session.link.is_bound(hello) or hello.controller_id != sent.song:
        return True
    if not in_open_song(session):
        return True
    return not sent.done(pid)


def ensure_bridge(session: FLSession, *, edit: str | None = None, recycle_limit: float | None = None) -> bool:
    """Leave the open song with one Bridge in it, or raise with nothing added. Whether this added it.

    ``edit``: the change to the song it is needed for. When the model has not read the song as it is now, that change
    will not be made, so nothing is added for it either.

    ``recycle_limit`` bounds the wait for a silent FL. An edit waits for FL to finish starting;
    a check that is asked again every few seconds does not.

    A second Bridge is never added. One in the mixer that has reported and stopped ticking is held
    up: this returns, and the caller's own check says what is wrong. One that never reported is
    refused with the restart advice.
    """
    if session._report().age <= TICKING_SECONDS:
        return False  # one is running in FL; whether it is usable is the caller's check
    # The same FL and song this session began with; another one raises here.
    hello = session.link.confirm_host(recycle_limit=recycle_limit)
    pid = hello.fl_pid
    if in_open_song(session):
        # A Bridge reports as it loads, so one that never did cannot be reached from here.
        if session._report().at is None:
            raise errors.bridge_not_reporting()
        return False
    app = _attachment_app(pid)
    if not (bridge_plugin_dir(app) / bridge_binary_name()).is_file():
        raise errors.bridge_not_installed()
    if session.transport.project_epoch is not None:
        session.confirm_song(session.transport.project_epoch, hello)  # or the Bridge goes into another song
    session.take_control("adding the Bridge")
    with _only_one_adder(session):
        # Another client may have added it while this one waited.
        effects = _mixer_effects(session)
        if missing := not any(BRIDGE_NAME in names for names in effects.values()):
            if len(effects.get(MASTER, [])) >= MIXER_SLOTS:
                raise errors.master_full()
            session.live.look()  # first: afterwards a change made before cannot be told from the Bridge
            if edit is not None:
                session.live.may_edit(f"{edit} was not run.")
            session.live.adds_bridge()
            _add(session, app, pid)
    # The same song has a new Bridge, so its next write binds to that one.
    session.transport.release_project()
    return missing


def _attachment_app(pid: int) -> Path:
    """Check the process before entering the add transaction and again right before the send."""
    try:
        app = running_fl_app(pid)
        if matches_fl_app(app):
            return app
    except (OSError, subprocess.SubprocessError, IndexError, RuntimeError) as exc:
        raise errors.bridge_not_added() from exc
    raise errors.ToolError(
        "note_plane_unavailable", "The open FL Studio is not the one FL_APP names, so nothing was added to the song.",
        "Open the selected FL Studio or set FL_APP to the application that is running.",
    )


def _only_fl(pid: int) -> None:
    """The computer hands a preset to whichever FL it likes, so ``pid`` must be the only one."""
    running = fl_pids()
    if len(running) > 1:
        raise errors.several_fl_studios()
    if running != [pid]:
        raise errors.bridge_not_added()


def _add(session: FLSession, app: Path, pid: int) -> None:
    preset = app_data_root() / f"{BRIDGE_NAME}.fst"
    preset.parent.mkdir(parents=True, exist_ok=True)
    if not preset.is_file() or preset.read_bytes() != PRESET:
        preset.write_bytes(PRESET)
    _only_fl(pid)
    if _attachment_app(pid) != app:
        raise errors.bridge_not_added()
    sent_at = int(session._clock())
    song = session.link.controller_id  # the one that just said it has no Bridge
    assert song is not None
    sent = editor.BridgeSent(song=song)
    sent.note(pid)
    try:
        open_in_fl(app, preset)
    except OSError as exc:  # the computer did not start what hands it over
        sent.done(pid)
        raise errors.bridge_not_added() from exc
    session.sent += 1
    for _ in range(int(SHOWN_WITHIN_SECONDS / POLL_SECONDS)):
        session._sleep(POLL_SECONDS)
        if _connected_since(session, pid, sent_at):
            break
    if still_adding(session, pid):
        raise errors.bridge_not_shown()
    log.info("added the Bridge to the open song")


@contextmanager
def _only_one_adder(session: FLSession) -> Iterator[None]:
    """One client at a time across the computer, or two would each add a Bridge."""
    path = app_data_root() / "bridge-attach.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab+") as lease:
        for _ in range(int(SHOWN_WITHIN_SECONDS / POLL_SECONDS)):
            if claim(lease):
                break
            session._sleep(POLL_SECONDS)
        else:
            raise errors.bridge_not_added()
        yield
