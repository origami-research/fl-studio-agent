"""Reads and the doctor report: snapshot, channel_names, doctor."""

from __future__ import annotations

import logging
import os
import subprocess
import time
from collections.abc import Callable
from importlib.machinery import PathFinder
from pathlib import Path
from typing import TYPE_CHECKING

from fl_mcp import errors, flp, profile
from fl_mcp.contract import FLLicense
from fl_mcp.controller_version import CONTROLLER_BUILD
from fl_mcp.core.carriers import spool
from fl_mcp.fl import bridge as plugins
from fl_mcp.fl import device_plan
from fl_mcp.fl.paths import InvalidPreferences, fl_user_data_dir, log_dir, matches_fl_app
from fl_mcp.fl.process import (
    ProcessListUnreadable,
    fl_pids,
    fl_process_running,
    known_fl_pids,
    pid_alive,
    running_fl_app,
)
from fl_mcp.schemas import (
    BRIDGE_PROTO,
    BridgeInstall,
    Channel,
    DoctorReport,
    EditorReport,
    MixerEffect,
    MixerSend,
    MixerTrack,
    PatternInfo,
    PlaneStatus,
    SessionState,
)

from . import attach, controls, editor
from .detect import (
    BRIDGE_HEARTBEAT_FRESH_SECONDS,
    Heartbeat,
    bridge_report,
    heartbeat_live,
    newest_report,
)
from .songfile import SongFile

if TYPE_CHECKING:
    from .facade import FLSession

log = logging.getLogger(__name__)

# state.snapshot arrives as ~10 chunked SysEx frames (measured ~4.8KB on a
# 5-channel/18-track project, addendum A5); give bigger projects headroom.
SNAPSHOT_TIMEOUT_SECONDS = 10.0

# Allow a normal hot-plug (~2s) and a retry at either diagnostic probe.
# Only an operation waiting for FL to boot needs two minutes.
DOCTOR_RECYCLE_SECONDS = 6.0


def channel_names(session: FLSession) -> list[Channel]:
    """The channels names resolve against (``fl.channel`` and every SDK method that
    takes a channel) and the labels results use: the snapshot's, live from FL. FL
    renames channels itself (loading a sample or a preset, stepping a preset, a
    person renaming one), and the saved song keeps the names it was saved with, so
    the saved song is never read for them. A channel FL never named reads
    ``Channel <index>``."""
    return described(session, named_channels(session.snapshot().channels))


def named_channels(channels: list[Channel]) -> list[Channel]:
    return [
        channel if channel.name else channel.model_copy(update={"name": f"Channel {channel.index}"})
        for channel in channels
    ]


def described(session: FLSession, channels: list[Channel]) -> list[Channel]:
    """``channels`` with what the project's notes say each is for (docs/07)."""
    guide = project_guide(session, [c.name for c in channels])
    return with_project_guide(channels, guide)


def with_project_guide(channels: list[Channel], guide: flp.ProjectGuide) -> list[Channel]:
    return [c.model_copy(update={"about": guide.about.get(c.name)}) for c in channels]


def project_guide(session: FLSession, names: list[str]) -> flp.ProjectGuide:
    """The project's notes (FL's Project info), read from the song FL opened: FL cannot
    report them, and nothing in a session changes them."""
    try:
        session.song("the project's notes")
        return flp.project_guide(session.project, names)
    except (errors.NotePlaneUnavailable, OSError, flp.FlpError) as exc:  # help, not state: a read without them stands
        log.info("no project notes: %s", exc)
        return flp.ProjectGuide()


def tempo(session: FLSession) -> float:
    """FL's tempo now - THE tempo read behind fl.tempo and fl.scene(). Live only: the
    saved song keeps the tempo it was saved with (a trial FL never saves), so when FL
    does not answer this raises rather than reading it."""
    return controls._live_int(session, "mixer.getCurrentTempo") / 1000.0


def mixer_tracks(session: FLSession) -> list[MixerTrack]:
    """The controller's ``state.mixer``: the tracks in use, their effects and sends."""
    rows = session.link.call("state.mixer", timeout=SNAPSHOT_TIMEOUT_SECONDS)
    session._mixer_track_total = None
    try:
        return [
            MixerTrack(
                index=t["idx"],
                name=t["name"],
                volume=float(t["vol"]),
                pan=float(t["pan"]),
                muted=bool(t["muted"]),
                solo=bool(t["solo"]),
                effects=[MixerEffect(mixer_track=t["idx"], slot=slot, plugin=name) for slot, name in t["effects"]],
                sends=[MixerSend(source=t["idx"], target=target, on=True, level=float(level)) for target, level in t["sends"]],
            )
            for t in rows
        ]
    except (KeyError, TypeError, ValueError) as exc:
        raise errors.fl_api_error("state.mixer", f"malformed mixer payload ({exc!r})") from exc


def mixer_track_count(session: FLSession) -> int:
    """How many tracks FL's mixer has, the master included: fl.mixer counts the empty ones."""
    if session._mixer_track_total is None:
        session._mixer_track_total = controls._live_int(session, "mixer.trackCount")
    return session._mixer_track_total


def patterns(session: FLSession) -> list[PatternInfo]:
    """FL's patterns that hold something, plus the selected one: number, name, and length
    (16th steps, four to a beat). patternCount counts only patterns that are not empty
    (box run 2026-11-03: 0 on a fresh song, 1 once pattern 1 had notes), and they need not
    be numbered from 1, so the numbers are found by skipping empty ones."""
    payload = session.link.call("state.patterns", timeout=SNAPSHOT_TIMEOUT_SECONDS)
    try:
        return [
            PatternInfo(
                number=int(row["number"]),
                name=str(row["name"]),
                beats=float(row["length_beats"]),
            )
            for row in payload["patterns"]
        ]
    except (KeyError, TypeError, ValueError) as exc:
        raise errors.fl_api_error("state.patterns", f"malformed patterns payload ({exc!r})") from exc


def snapshot(session: FLSession) -> SessionState:
    """ONE composite ``state.snapshot`` round trip (chunked response; v1's transport
    silently dropped it, Lane W fixed the routing - addendum A5). Live only: when FL
    does not answer (a dialog open, FL still starting or frozen) this raises. The
    saved song is never read in its place, because it is not what FL has now (a trial
    FL never saves, so it is always the song FL opened), and a read that mixed the
    two would present it as current."""
    if session._ensure_hello() is None:
        raise session.link.not_answering("state.snapshot", SNAPSHOT_TIMEOUT_SECONDS, "nothing could be read")
    snap = session.link.call("state.snapshot", timeout=SNAPSHOT_TIMEOUT_SECONDS)
    try:
        return SessionState.from_wire(snap)
    except (KeyError, TypeError, ValueError) as exc:
        raise errors.fl_api_error("state.snapshot", f"malformed snapshot payload ({exc!r})") from exc


def editor_report(session: FLSession) -> EditorReport:
    """Which engine edits the FL Studio of this session. ``idle`` is FL's own word that it runs no more edits of any,
    or that FL has closed. An engine that ended without a word leaves its number in FL: it is taken back here, which
    changes nothing in the song."""
    unknown, idle = EditorReport(state="unknown"), EditorReport(state="idle")
    try:
        pid, running = session.link.controlled_pid(), known_fl_pids()
        if running is not None and pid not in running:
            return unknown if pid is None and running else idle
        if pid is None:
            return unknown
        if (holder := editor.now(pid)) is not None:
            return holder
        said = session.link.ask()
        if said is None or said.script_build != CONTROLLER_BUILD or said.fl_pid != pid:
            return unknown
        # Who has that number had the lock before FL had the number, so a free lock now says that it has let go.
        if (holder := editor.now(pid)) is not None:
            return holder
        session.link.set_hold(said.hold, None)  # refused when an engine has begun since FL gave that number
        # Last, so that they tell also of an engine that began and ended in the meantime.
        if attach.still_adding(session, pid) or controls.still_saving(session, pid):
            return unknown
    except Exception as exc:  # noqa: BLE001 - a probe that fails says nothing, and nothing is not idle
        log.warning("FL did not say whether every edit is over: %r", exc)
        return unknown
    return idle


def invalid_preferences(exc: InvalidPreferences) -> DoctorReport:
    """Without a unique settings root there is no safe mailbox or song to probe."""
    host = plugins.preferred_host()
    installed = host.installation if host else None
    refusal = PlaneStatus(
        connected=False, fault="probe_failed", detail=str(exc),
        fix="Check the user data folder in FL Studio's File settings, close FL Studio and run setup again.",
    )
    return DoctorReport(
        status="not_ready", fl_build_supported=installed is not None, fl_build=installed.build if installed else None,
        control_plane=refusal, note_plane=refusal, project_file=refusal, bridge=_bridge_install(host),
        sound_search="not checked", stem_split="not checked", logs=str(log_dir()),
    )


def doctor(session: FLSession, *, clock: Callable[[], float] = time.time) -> DoctorReport:
    """Typed report - control plane, note plane, project file - with a
    concrete ``fix`` string per plane that is not connected."""

    def failed_probe(plane: str, exc: Exception) -> PlaneStatus:
        detail = f"{plane} probe failed: {exc}"
        return PlaneStatus(
            connected=False,
            fault="probe_failed",
            detail=detail,
            fix=f"{detail}. Restore that component, then run fl-mcp-doctor again.",
        )

    controlled = None
    try:
        controlled = session.link.controlled_pid()
        fl_pid = bridge_report(controlled).pid
    except InvalidPreferences as exc:
        return invalid_preferences(exc)
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        fl_pid = None
        liveness_error: Exception | None = exc
    else:
        liveness_error = None
    try:
        fl_pid_alive = pid_alive(fl_pid) if fl_pid else None
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        fl_pid_alive = None
        liveness_error = liveness_error or exc
    liveness = {"fl_pid": fl_pid, "fl_pid_alive": fl_pid_alive}

    # Bind the native instance and project load before asking the controller
    # to identify itself. A later doctor cannot repoint a held session.
    host, conflict = _doctor_host(controlled)
    bridge = _bridge_install(host)
    try:
        note_plane = _note_plane_status(
            controlled, bridge_installed=bridge.installed, clock=clock,
            bind_project=None if conflict else session.transport.bind_project,
        )
    except errors.ToolError as exc:
        note_plane = PlaneStatus(connected=False, fault="song_unverified", detail=exc.message, fix=exc.fix)
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        note_plane = failed_probe("note plane", exc)

    try:
        control_plane = _control_plane_status(session, liveness, host)
        if liveness_error is not None:
            control_plane = failed_probe("bridge PID liveness", liveness_error)
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        control_plane = failed_probe("control plane", exc)

    # The first hello can identify a process that was unknown before the probe.
    if control_plane.connected and control_plane.fl_pid and control_plane.fl_pid != controlled:
        host, conflict = _doctor_host(control_plane.fl_pid)
        bridge = _bridge_install(host)
    if conflict:
        control_plane = note_plane = PlaneStatus(
            connected=False, fault="another_fl", detail="Could not match the open FL Studio to one installation.",
            fix="Close extra instances and open the intended FL Studio. Check FL_APP if set.",
        )

    # After FL opens another song the last one's heartbeat file still names a running FL, and
    # a Bridge from an older release reports where this server does not look. Only the mixer
    # tells a Bridge that is in this song from one that never was.
    if note_plane.fault == "bridge_unloaded" or (control_plane.connected and note_plane.fault == "bridge_stalled"):
        note_plane = _place_bridge(session, note_plane, readable=control_plane.connected)

    # The running FL Studio speaks for itself; the installed one answers while FL is closed.
    # Neither is compared with a list: finding no FL Studio at all is the only refusal.
    running = session.link.fl_version if control_plane.connected else None
    installed = host.installation if host else None
    build = running[3] if running else installed.build if installed and installed.build > 0 else None
    supported = conflict or running is not None or installed is not None
    if not supported:
        note_plane = PlaneStatus(
            connected=False,
            detail="No FL Studio could be read: none has answered and no installation was found.",
            fix="Install or open FL Studio. For a custom location, set FL_APP to FL Studio's app "
            "or FL64.exe, then re-check.",
        )

    # Desktop must identify a live song before selecting its file. A matching
    # PID alone is insufficient: confirm_host also pins the current load ID.
    project_session = None
    live = control_plane.connected and note_plane.connected and fl_pid_alive is not False
    if live:
        try:
            binding = session.link.project_session(note_plane.fl_pid, session.transport.project_epoch)
            if binding is None:
                live = False
                note_plane = PlaneStatus(
                    connected=False,
                    fault="song_unverified",
                    detail="The Bridge and MIDI controller could not identify one FL Studio session.",
                    fix="Close extra FL Studio instances, then reconnect to the intended song.",
                )
            elif session.fl_license is not FLLicense.TRIAL:
                project_session = binding
        except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
            control_plane = failed_probe("project session", exc)
            live = False
    # The open song's file is reported on its own: a song FL has never saved can still be
    # edited and heard, so having no file does not make the engine not ready.
    try:
        if live:
            session.learn_song_file()
            session.look()
        project_file = control_plane if conflict else _project_file_status(session)
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        project_file = failed_probe("project file", exc)
    search, stems = _audio_status()
    return DoctorReport(
        status="ok" if live else "not_ready",
        fl_build_supported=supported,
        fl_build=build,
        fl_license="trial" if not conflict and session.link.trial_observed else None,
        project_session=project_session,
        editor=editor_report(session),
        control_plane=control_plane,
        note_plane=note_plane,
        project_file=project_file,
        bridge=bridge,
        sound_search=search,
        stem_split=stems,
        logs=str(log_dir()),
    )


def _audio_status() -> tuple[str, str]:
    # A managed import hook can wait for an optional library to be unpacked.
    # Doctor and checkpoint verification run before that worker can start.
    # Query published paths only. Actual tool calls still use the import hook.
    try:
        if PathFinder.find_spec("onnxruntime") is None:
            return "by name only: onnxruntime is not ready", "unavailable: onnxruntime is not ready"
        return _sound_search(), _stem_split()
    except Exception as exc:  # noqa: BLE001 - optional inventory cannot veto a connection
        return f"sound search probe failed: {exc}", f"unavailable: {exc}"


def _sound_search() -> str:
    """How fl.sounds ranks on this machine; a failed probe is reported, not raised."""
    from fl_mcp import sounds

    try:
        return sounds.search_mode(sounds.library())
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        return f"sound search probe failed: {exc}"


def _stem_split() -> str:
    """Whether fl.separate can split audio on this machine."""
    from fl_mcp import stem_model
    from fl_mcp.fl.paths import sound_search_dir

    problem = stem_model.model(sound_search_dir()).unavailable()
    return "ready" if problem is None else f"unavailable: {problem}"


def _doctor_host(pid: int | None) -> tuple[profile.Host | None, bool]:
    """Select the disk evidence and say whether the live probes belong to a different host."""
    explicit = os.environ.get("FL_APP")
    chosen = profile.inspect_host(Path(explicit)) if explicit else None
    if pid is None:
        pids = known_fl_pids() or []
        if len(pids) > 1:
            return chosen, True
        pid = pids[0] if pids else None
    if pid is not None:
        try:
            app = running_fl_app(pid)
            if chosen:
                return chosen, not matches_fl_app(app)
            return profile.inspect_host(app), False
        except (OSError, subprocess.SubprocessError, IndexError, RuntimeError):
            # A live controller can still prove a build. Never pair it with another app's files.
            return chosen, chosen is not None
    if chosen:
        return chosen, False
    return plugins.preferred_host(), False


def _bridge_install(host: profile.Host | None) -> BridgeInstall:
    """Presence and source of the selected host's Bridge, independent of live readiness."""
    if host is None or host.error:
        return BridgeInstall(installed=False, path="unknown")
    try:
        plugins.checked_plugin_dir(host.app)
        return plugins.installed(host.app)
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        return BridgeInstall(installed=False, path="unknown", source=f"probe failed: {exc}")


def _silent_controller(session: FLSession, host: profile.Host | None) -> tuple[str, str]:
    """What is known of an FL whose controller has not said hello, and the way back that fits it."""
    detail = "FL Studio is running but the controller script has not said hello"
    open_for = session.link.unanswered_for()
    if open_for is not None:
        detail += f"; FL has been open for {open_for:.0f} s"
    ready = device_plan.midi_ready(host.installation.major) if host and host.installation else None
    setup = "save the song, quit FL and run fl-mcp-install, which assigns the controller and turns on FL's MIDI output"
    if ready is False:
        return f"{detail}; FL's MIDI settings are not as setup left them", (
            "Close any dialog in FL, then check again. If it stays silent, stop and tell the user. "
            "FL's standard trial cannot open a song it saved until FL is unlocked. Quitting loses unsaved changes. "
            f"If the user decides to continue, they can {setup}, then open FL again."
        )
    fix = session.link.not_answering("ctl.hello", DOCTOR_RECYCLE_SECONDS, "it cannot be reached").fix
    if ready is None:
        return f"{detail}; FL's MIDI settings could not be read", f"{fix} If a restart does not help, {setup}."
    return detail, fix


def _control_plane_status(
    session: FLSession, liveness: dict[str, int | bool | None], host: profile.Host | None,
) -> PlaneStatus:
    try:
        # Keep the original count even when hello reopens the ports.
        dropped = session.link.wire().dropped_frames
        hello = session.link.hello(recycle_limit=DOCTOR_RECYCLE_SECONDS)
        if hello is None and session.link.port_error:
            raise session.link.port_error
    except errors.ToolError as exc:
        fault = "controller_starting" if exc.category == "control_plane_busy" else "midi_unavailable"
        return PlaneStatus(connected=False, fault=fault, detail=exc.message, fix=exc.fix, **liveness)
    if hello is not None:
        stale_controller = hello.script_build != CONTROLLER_BUILD
        if not stale_controller:
            owner = liveness["fl_pid"]
            if owner is not None and owner != hello.fl_pid:
                return PlaneStatus(
                    connected=False,
                    fault="another_fl",
                    detail="The FL Studio that answered is not the one this session's Bridge belongs to.",
                    fix="Close extra FL Studio instances, then reconnect to the intended song.",
                    **liveness,
                )
            try:
                hello = session.link.confirm_host(recycle_limit=DOCTOR_RECYCLE_SECONDS)
            except errors.ToolError as exc:
                fault = "controller_stale" if session.link.stale_controller else "controller_starting"
                return PlaneStatus(connected=False, fault=fault, detail=exc.message, fix=exc.fix, **liveness)
            if owner is None:
                # The reply names its FL even with no Bridge in the song, and proves it is running.
                liveness = {"fl_pid": hello.fl_pid, "fl_pid_alive": True}
        return PlaneStatus(
            connected=not stale_controller,
            fault="controller_stale" if stale_controller else None,
            detail=(f"{errors.STALE_CONTROLLER}; " if stale_controller else "")
            + f"controller script {hello.script_ver} on FL {hello.fl_ver}, "
            f"ppq {hello.ppq}, dropped_frames={dropped}",
            fix=errors.RESTART_FL if stale_controller else None,
            **liveness,
        )
    if dropped:
        return PlaneStatus(
            connected=False,
            fault="controller_stale",
            detail=f"ports are open and frames ARRIVE but {dropped} were dropped "
            "as malformed - a codec mismatch, not a missing connection",
            fix="Reinstall the controller script so its embedded codec matches "
            "the server (`python -m fl_mcp.fl.install`), then restart FL Studio.",
            **liveness,
        )
    try:
        running = fl_process_running()
        several = running and len(fl_pids()) > 1
    except ProcessListUnreadable as exc:
        return PlaneStatus(
            connected=False, detail=f"The controller has not said hello. {exc.message}", fix=exc.fix, **liveness
        )
    if several:
        return PlaneStatus(
            connected=False,
            fault="another_fl",
            detail="More than one FL Studio is open, so none was chosen.",
            fix="Save and close the extra FL Studio, then check the connection again.",
            **liveness,
        )
    if running:
        steps = session.link.diagnostics()
        if steps and steps[-1]["phase"] in ("settle", "verify"):
            return PlaneStatus(
                connected=False,
                fault="controller_starting",
                detail="The FLMCP controller announced itself but the live connection check did not finish.",
                fix="Close any FL Studio dialogs, let the project load, then check the connection again.",
                **liveness,
            )
        detail, fix = _silent_controller(session, host)
        return PlaneStatus(connected=False, fault="controller_silent", detail=detail, fix=fix, **liveness)
    return PlaneStatus(
        connected=False,
        fault="fl_closed",
        detail="ports are open; FL Studio is not running",
        fix="Launch FL Studio - the FLMCP controller script connects at startup.",
        **liveness,
    )


def _note_plane_status(
    controlled: int | None, *, bridge_installed: bool, clock: Callable[[], float] = time.time,
    bind_project: Callable[[str], None] | None = None,
) -> PlaneStatus:
    # The native Bridge consumes the spool directly.
    if not spool.spool_roots():
        return PlaneStatus(
            connected=False,
            fault="fl_closed",
            detail="FL Studio's settings folder was not found, so there is no spool",
            fix=f"Install FL Studio (or run it once) so {fl_user_data_dir() / 'FL Studio' / 'Settings'} exists.",
        )
    # Use one heartbeat for freshness, PID, instance count and project identity.
    now = clock()
    heartbeat, root = newest_report(controlled, clock=lambda: now)
    if heartbeat.age > BRIDGE_HEARTBEAT_FRESH_SECONDS:
        if heartbeat.at is not None and pid_alive(heartbeat.pid):
            # A failed constructor handshake writes once, before requesting idle ticks.
            if heartbeat.abi == "mismatch" or heartbeat.another_release:
                return _handshake_failure(heartbeat)
            detail = (
                f"The FL MCP Bridge is loaded but has not ticked for {int(heartbeat.age)} s: "
                "FL's GUI thread is not pumping."
            )
            return PlaneStatus(
                connected=False,
                fault="bridge_stalled",
                detail=detail,
                fix=(
                    f"{detail} On macOS this happens while the screen is locked; "
                    "unlock the Mac, or bring FL out of a modal dialog."
                ),
            )
        if not bridge_installed:
            return PlaneStatus(
                connected=False, fault="bridge_missing", detail=NOT_INSTALLED_DETAIL, fix=errors.REINSTALL,
            )
        try:
            running = fl_process_running()
        except ProcessListUnreadable as exc:
            return PlaneStatus(
                connected=False, detail=f"The Bridge is installed but sends no heartbeat. {exc.message}", fix=exc.fix
            )
        if running and controlled is None and len(known_fl_pids() or ()) > 1:
            return PlaneStatus(
                connected=False,
                fault="another_fl",
                detail="More than one FL Studio is open, so none was chosen.",
                fix="Save and close the extra FL Studio, then check the connection again.",
            )
        if running:
            return PlaneStatus(connected=False, fault="bridge_unloaded", detail=NO_BRIDGE_DETAIL, fix=NO_BRIDGE_FIX)
        return PlaneStatus(
            connected=False,
            fault="fl_closed",
            detail="FL MCP Bridge is installed but is not receiving a heartbeat.",
            fix="Open FL Studio. The Bridge is added to the open song before the next edit.",
        )

    pid = heartbeat.pid
    if pid is not None and not pid_alive(pid):
        return PlaneStatus(
            connected=False,
            fault="fl_closed",
            detail="The FL Studio process that reported this Bridge has stopped.",
            fix="Check that FL Studio is open and the Bridge is loaded, then re-check the connection.",
        )
    if heartbeat.abi == "probing" and heartbeat.proto == BRIDGE_PROTO:
        return PlaneStatus(
            connected=False,
            fault="bridge_starting",
            detail="The FL MCP Bridge is starting.",
            fix="Wait for FL Studio to finish loading, then re-check the connection.",
        )
    # A fresh file alone does not establish protocol compatibility or audio.
    if not heartbeat.handshake_ok:
        return _handshake_failure(heartbeat)
    if heartbeat.render_rate is None:
        return PlaneStatus(
            connected=False,
            fault="heartbeat_incomplete",
            detail="The FL MCP Bridge did not report its audio render rate.",
            fix="Re-check the connection. If the rate is still missing, update the FL MCP Bridge.",
        )
    if heartbeat.render_rate <= 0:
        return PlaneStatus(
            connected=False,
            fault="audio_offline",
            detail="FL's audio engine is not running (no output device?).",
            fix="Select an output device in FL Studio, check that it plays sound, then re-check the connection.",
        )
    if not heartbeat_live(heartbeat) or heartbeat.pid != pid:
        return PlaneStatus(
            connected=False,
            fault="song_unverified",
            detail="The Bridge did not identify a single current project.",
            fix="Update the Bridge, restart FL Studio and keep one Bridge instance loaded in the song.",
        )
    if bind_project is not None:
        assert heartbeat.project_epoch is not None
        bind_project(heartbeat.project_epoch)
    stream = _stream_detail(heartbeat)
    return PlaneStatus(
        connected=True,
        detail=f"spool at {root}" + (f"; {stream}" if stream else ""),
        fl_pid=pid,
    )


def _place_bridge(session: FLSession, silent: PlaneStatus, *, readable: bool) -> PlaneStatus:
    """What a Bridge that does not tick means, given whether the open song's mixer holds one."""
    unreported = silent.fault == "bridge_unloaded"
    in_song = None
    if readable:
        try:
            in_song = attach.in_open_song(session)
        except errors.ToolError as exc:
            log.warning("could not read the mixer to place the Bridge: %s", exc.message)
    if in_song is None:
        if not unreported:
            return silent  # it has reported from this FL, so its own advice stands
        return PlaneStatus(
            connected=False,
            detail="The FL MCP Bridge has not reported, and whether it is in the open song is unknown: "
            "FL's mixer could not be read.",
            fix="Fix the control connection, then check again.",
        )
    if not in_song:
        return PlaneStatus(connected=False, fault="bridge_unloaded", detail=NO_BRIDGE_DETAIL, fix=NO_BRIDGE_FIX)
    if not unreported:
        return silent
    refusal = errors.bridge_not_reporting()  # what the next edit says
    return PlaneStatus(connected=False, fault="bridge_stalled", detail=refusal.message, fix=refusal.fix)


def _handshake_failure(heartbeat: Heartbeat) -> PlaneStatus:
    if heartbeat.another_release:
        return PlaneStatus(connected=False, fault="bridge_abi", detail=errors.BRIDGE_MISMATCH + ".", fix=errors.RESTART_FL)
    return PlaneStatus(
        connected=False,
        fault="bridge_abi",
        detail="The FL MCP Bridge ABI handshake failed.",
        fix="Update FL Studio Agent. If the error persists, report your FL Studio version and build.",
    )


NOT_INSTALLED_DETAIL = "the FL MCP Bridge is not installed in FL Studio, and the engine needs it for notes and render"
NO_BRIDGE_DETAIL = "The song open in FL Studio does not have the FL MCP Bridge yet."
NO_BRIDGE_FIX = "Nothing to do by hand: it is added to the open song before the next edit."


def _stream_detail(heartbeat: Heartbeat) -> str | None:
    """Keep stream observability in doctor without changing its published shape."""
    if heartbeat.streaming is None:
        return None
    state = "streaming" if heartbeat.streaming else "not streaming"
    return (
        f"live audio {state}; chunks={heartbeat.stream_chunks_sent or 0}, "
        f"drops={heartbeat.stream_chunks_dropped or 0}, sample_rate={heartbeat.stream_sample_rate or 0}"
    )


def _project_file_status(session: FLSession) -> PlaneStatus:
    read = session.read_song()
    if isinstance(read, SongFile):
        where = "" if session.project is None else f"{session.project}: "
        return PlaneStatus(connected=False, detail=f"{where}{read.why}.", fix=read.user_fix, file_action=read.action)
    return PlaneStatus(connected=True, detail=str(session.project))
