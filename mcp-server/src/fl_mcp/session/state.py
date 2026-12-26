"""Reads and the doctor report: snapshot, channel_names, doctor."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fl_mcp import errors, flp
from fl_mcp.contract import FLLicense
from fl_mcp.controller_version import CONTROLLER_PROTOCOL_VERSION, controller_protocol_matches
from fl_mcp.core.carriers.spool import spool_roots
from fl_mcp.fl.paths import fl_user_data_dir, log_dir
from fl_mcp.fl.process import bridge_pid, fl_process_running, pid_alive
from fl_mcp.profile import installed_bridge_build
from fl_mcp.schemas import (
    BridgeInstall,
    Channel,
    DoctorReport,
    MixerEffect,
    MixerSend,
    MixerTrack,
    PatternInfo,
    PlaneStatus,
    SessionState,
)

from . import controls
from .detect import (
    BRIDGE_HEARTBEAT_FILE,
    BRIDGE_HEARTBEAT_FRESH_SECONDS,
    BRIDGE_PROTO,
    heartbeat_live,
    read_heartbeat,
)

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
    if session.project is None or not session.project.is_file():
        return flp.ProjectGuide()
    try:
        return flp.project_guide(session.project, names)
    except (OSError, flp.FlpError) as exc:  # the notes are help, not state: a read without them still stands
        log.warning("could not read the project's notes from %s: %s", session.project, exc)
        return flp.ProjectGuide()


def tempo(session: FLSession) -> float:
    """FL's tempo now - THE tempo read behind fl.tempo and fl.scene(). Live only: the
    saved song keeps the tempo it was saved with (a trial FL never saves), so when FL
    does not answer this raises rather than reading it."""
    return controls._live_int(session, "mixer.getCurrentTempo") / 1000.0


def mixer_tracks(session: FLSession) -> list[MixerTrack]:
    """The controller's ``state.mixer``: the tracks in use, their effects and sends."""
    payload = session.link.call("state.mixer", timeout=SNAPSHOT_TIMEOUT_SECONDS)
    try:
        if isinstance(payload, dict):
            rows = payload["tracks"]
            session._mixer_track_total = int(payload["total"])
        else:
            rows = payload
            session._mixer_track_total = None
    except (KeyError, TypeError, ValueError) as exc:
        raise errors.fl_api_error("state.mixer", f"malformed mixer payload ({exc!r})") from exc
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
    try:
        return _patterns_from_composite(session.link.call("state.patterns", timeout=SNAPSHOT_TIMEOUT_SECONDS))
    except errors.ToolError as exc:
        if exc.category != "fl_api_error" or (
            "has no 'state.patterns'" not in exc.message and "no handler for state.patterns" not in exc.message
        ):
            raise
    return _patterns_legacy(session)


def _patterns_from_composite(payload: Any) -> list[PatternInfo]:
    try:
        rows = payload["patterns"] if isinstance(payload, dict) else payload
        return [
            PatternInfo(
                number=int(row["number"]),
                name=str(row["name"]),
                beats=float(row["length_beats"]),
            )
            for row in rows
        ]
    except (KeyError, TypeError, ValueError) as exc:
        raise errors.fl_api_error("state.patterns", f"malformed patterns payload ({exc!r})") from exc


def _patterns_legacy(session: FLSession) -> list[PatternInfo]:
    count = controls._live_int(session, "patterns.patternCount")
    last = controls._live_int(session, "patterns.patternMax")
    selected = controls._live_int(session, "patterns.patternNumber")
    found: list[int] = []
    n = 1
    while len(found) < count and n <= last:
        if not session.link.call("patterns.isPatternDefault", [n]):
            found.append(n)
        n += 1
    numbers = set(found) | ({selected} if 1 <= selected <= last else set())
    return [
        PatternInfo(
            number=n,
            name=str(session.link.call("patterns.getPatternName", [n])),
            beats=controls._live_int(session, "patterns.getPatternLength", [n]) / controls.FL_STEPS_PER_BEAT,
        )
        for n in sorted(numbers)
    ]


def snapshot(session: FLSession) -> SessionState:
    """ONE composite ``state.snapshot`` round trip (chunked response; v1's transport
    silently dropped it, Lane W fixed the routing - addendum A5). Live only: when FL
    does not answer (a dialog open, FL still starting or frozen) this raises. The
    saved song is never read in its place, because it is not what FL has now (a trial
    FL never saves, so it is always the song FL opened), and a read that mixed the
    two would present it as current."""
    if session._ensure_hello() is None or session.control is None:
        raise session.not_answering("state.snapshot", SNAPSHOT_TIMEOUT_SECONDS, "nothing could be read")
    snap = session.link.call("state.snapshot", timeout=SNAPSHOT_TIMEOUT_SECONDS)
    try:
        return SessionState.from_wire(snap)
    except (KeyError, TypeError, ValueError) as exc:
        raise errors.fl_api_error("state.snapshot", f"malformed snapshot payload ({exc!r})") from exc


def doctor(session: FLSession, *, clock: Callable[[], float] = time.time) -> DoctorReport:
    """Typed report - control plane, note plane, project file - with a
    concrete ``fix`` string per plane that is not connected."""

    def failed_probe(plane: str, exc: Exception) -> PlaneStatus:
        detail = f"{plane} probe failed: {exc}"
        return PlaneStatus(
            connected=False,
            detail=detail,
            fix=f"{detail}. Restore that component, then run fl-mcp-doctor again.",
        )

    try:
        fl_pid = bridge_pid(session.session_spool_root) if session.session_spool_root else None
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        fl_pid = None
        liveness_error: Exception | None = exc
    else:
        liveness_error = None
    try:
        fl_pid_alive = pid_alive(fl_pid) if session.session_spool_root else None
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        fl_pid_alive = None
        liveness_error = liveness_error or exc
    liveness = {"fl_pid": fl_pid, "fl_pid_alive": fl_pid_alive}

    # Bind the native instance and project load before asking the controller
    # to identify itself. A later doctor cannot repoint a held session.
    bridge = _bridge_install()
    try:
        note_plane = _note_plane_status(
            bridge_installed=bridge.installed, clock=clock, bind_project=session.transport.bind_project,
        )
    except errors.ToolError as exc:
        note_plane = PlaneStatus(connected=False, detail=exc.message, fix=exc.fix)
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        note_plane = failed_probe("note plane", exc)

    try:
        control_plane = _control_plane_status(session, liveness)
        if liveness_error is not None:
            control_plane = failed_probe("bridge PID liveness", liveness_error)
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        control_plane = failed_probe("control plane", exc)

    check = session._current_build()
    supported, profile_detail = check.supported, check.detail
    if not supported:
        note_plane = PlaneStatus(
            connected=False,
            detail=profile_detail,
            fix="Update FL Studio Agent and restart your client. If this build is still unsupported, "
            "send the FL version, build and architecture to support. Reconfiguring MIDI won't fix it.",
        )
    installed_for = installed_bridge_build()
    if installed_for is not None and supported and installed_for != profile_detail:
        detail = f"Bridge installed for {installed_for}, running {profile_detail}"
        note_plane = PlaneStatus(
            connected=False,
            fault="bridge_mismatch",
            detail=detail,
            fix="Rerun fl-mcp-install after an FL update; if the Bridge still does not answer, "
            "build it for this FL build (SETUP.md, 'Build the Bridge yourself').",
        )

    try:
        project_file = _project_file_status(session)
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        project_file = failed_probe("project file", exc)

    # Desktop must identify a live song before selecting its file. A matching
    # PID alone is insufficient: confirm_host also pins the current load ID.
    project_session = None
    live = control_plane.connected and note_plane.connected and fl_pid_alive is not False
    if live:
        try:
            binding = session.link.project_session(note_plane.fl_pid, session.transport.project_epoch)
            if binding is None or fl_pid not in (None, note_plane.fl_pid):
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
    return DoctorReport(
        status="ok" if live and project_file.connected else "not_ready",
        fl_build_supported=supported,
        fl_build=check.build,
        fl_license="trial" if session.link.trial_observed else None,
        project_session=project_session,
        control_plane=control_plane,
        note_plane=note_plane,
        project_file=project_file,
        bridge=bridge,
        sound_search=_sound_search(),
        stem_split=_stem_split(),
        logs=str(log_dir()),
    )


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


def _bridge_install() -> BridgeInstall:
    """Presence and source of the Bridge in FL's plugin folder; a failed read is reported, not raised."""
    from fl_mcp.fl import bridge

    try:
        return bridge.installed()
    except Exception as exc:  # noqa: BLE001 - doctor must report failed probes
        return BridgeInstall(installed=False, path="unknown", source=f"probe failed: {exc}")


def _control_plane_status(session: FLSession, liveness: dict[str, int | bool | None]) -> PlaneStatus:
    if session.control is None:
        windows = type(session.platform).__name__ == "WindowsPlatform"
        return PlaneStatus(
            connected=False,
            detail="no MIDI control wire: python-rtmidi is missing or the MIDI ports could not be opened",
            fix=(
                "Install loopMIDI, provision 'FLMCP Req' and 'FLMCP Res', then restart the MCP server."
                if windows
                else "Install python-rtmidi (`uv pip install python-rtmidi`) and restart the MCP server."
            ),
            **liveness,
        )
    # Captured BEFORE the probe: the hello probe may recycle a silent wire,
    # and the old wire's dropped-frame count is the diagnostic.
    dropped = session.control.dropped_frames
    hello = session.link.hello(recycle_limit=DOCTOR_RECYCLE_SECONDS)
    if hello is not None:
        stale_controller = not controller_protocol_matches(hello.script_ver)
        if not stale_controller:
            try:
                hello = session.link.confirm_host(
                    session.profile.meta.fl_version, session.profile.meta.fl_build, recycle_limit=DOCTOR_RECYCLE_SECONDS,
                )
            except errors.ToolError as exc:
                return PlaneStatus(connected=False, detail=exc.message, fix=exc.fix, **liveness)
        return PlaneStatus(
            connected=not stale_controller,
            detail=(
                f"installed controller is stale vs this server "
                f"(controller {hello.script_ver}, expected {CONTROLLER_PROTOCOL_VERSION}); "
                if stale_controller
                else ""
            )
            + f"controller script {hello.script_ver} on FL {hello.fl_ver}, "
            f"ppq {hello.ppq}, dropped_frames={dropped}",
            fix=(
                "installed controller is stale vs this server - run fl-mcp-install and restart FL"
                if stale_controller
                else None
            ),
            **liveness,
        )
    if dropped:
        return PlaneStatus(
            connected=False,
            detail=f"ports are open and frames ARRIVE but {dropped} were dropped "
            "as malformed - a codec mismatch, not a missing connection",
            fix="Reinstall the controller script so its embedded codec matches "
            "the server (`python -m fl_mcp.fl.install`), then restart FL Studio.",
            **liveness,
        )
    if fl_process_running():
        steps = session.link.diagnostics()
        if steps and steps[-1]["phase"] in ("settle", "ping"):
            return PlaneStatus(
                connected=False,
                detail="The FLMCP controller announced itself but the live connection check did not finish.",
                fix="Close any FL Studio dialogs, let the project load, then check the connection again.",
                **liveness,
            )
        return PlaneStatus(
            connected=False,
            detail="FL Studio is running but the controller script has not said hello",
            fix="Close any dialog in FL (its welcome screen blocks the controller), and "
            "confirm the FLMCP controller script is assigned in FL's MIDI settings "
            "(`python -m fl_mcp.fl.install`). Ports self-heal; launch order does not matter.",
            **liveness,
        )
    return PlaneStatus(
        connected=False,
        detail="ports are open; FL Studio is not running",
        fix="Launch FL Studio - the FLMCP controller script connects at startup.",
        **liveness,
    )


def _note_plane_status(
    *, bridge_installed: bool, clock: Callable[[], float] = time.time,
    bind_project: Callable[[str], None] | None = None,
) -> PlaneStatus:
    # The native Bridge consumes the spool directly. The optional manual
    # piano-roll script cannot establish or invalidate a live connection.
    roots = spool_roots()
    if not roots:
        return PlaneStatus(
            connected=False,
            detail="FL Studio's settings folder was not found, so there is no spool",
            fix=f"Install FL Studio (or run it once) so {fl_user_data_dir() / 'FL Studio' / 'Settings'} exists.",
        )
    # Use one heartbeat for freshness, PID, instance count and project identity.
    now = clock()
    heartbeat, root = min(
        ((read_heartbeat(root / BRIDGE_HEARTBEAT_FILE, clock=lambda: now), root) for root in roots),
        key=lambda pair: pair[0].age,
    )
    if heartbeat.age > BRIDGE_HEARTBEAT_FRESH_SECONDS:
        if heartbeat.at is not None and pid_alive(bridge_pid(root)):
            # A failed constructor handshake writes once, before requesting idle ticks.
            if heartbeat.abi == "mismatch" or heartbeat.proto not in (None, BRIDGE_PROTO):
                return _handshake_failure()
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
                connected=False, fault="bridge_missing", detail=NOT_INSTALLED_DETAIL, fix=NOT_INSTALLED_FIX,
            )
        if fl_process_running():
            return PlaneStatus(connected=False, fault="bridge_unloaded", detail=NO_BRIDGE_DETAIL, fix=NO_BRIDGE_FIX)
        return PlaneStatus(
            connected=False,
            detail="FL MCP Bridge is installed but is not receiving a heartbeat.",
            fix="Open FL Studio and check the Bridge connection.",
        )

    pid = bridge_pid(root)
    if pid is not None and not pid_alive(pid):
        return PlaneStatus(
            connected=False,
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
    if heartbeat.abi != "ok" or heartbeat.proto != BRIDGE_PROTO:
        return _handshake_failure()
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


def _handshake_failure() -> PlaneStatus:
    return PlaneStatus(
        connected=False,
        fault="bridge_abi",
        detail="The FL MCP Bridge ABI or protocol handshake failed.",
        fix="Update FL Studio Agent. If the error persists, report your FL Studio version and build.",
    )


NOT_INSTALLED_DETAIL = "the FL MCP Bridge is not installed in FL Studio, and the engine needs it for notes and render"
NOT_INSTALLED_FIX = (
    "Close FL Studio and run `uvx --python 3.12 --from fl-studio-agent fl-mcp-install` "
    "(on Windows from a terminal opened as administrator), then open FLMCP Agent.flp in FL Studio."
)
NO_BRIDGE_DETAIL = "FL Studio is open but the installed Bridge has not answered for this song."
NO_BRIDGE_FIX = (
    "In the Mixer (F9), check the Master and other inserts for FL MCP Bridge. "
    "Only if it is absent, add it in the last free Master effect slot. "
    "Keep one instance in the song and check the connection again."
)


def _stream_detail(heartbeat: object) -> str | None:
    """Keep stream observability in doctor without changing its published shape."""
    streaming = getattr(heartbeat, "streaming", None)
    if streaming is None:
        return None
    chunks = getattr(heartbeat, "stream_chunks_sent", None)
    drops = getattr(heartbeat, "stream_chunks_dropped", None)
    rate = getattr(heartbeat, "stream_sample_rate", None)
    state = "streaming" if streaming else "not streaming"
    return f"live audio {state}; chunks={chunks or 0}, drops={drops or 0}, sample_rate={rate or 0}"


def _project_file_status(session: FLSession) -> PlaneStatus:
    if session.project is None:
        return PlaneStatus(
            connected=False,
            detail="no agent project configured (project-write backend unavailable)",
            fix="Run `python -m fl_mcp.make_agent_project`, or set FLMCP_AGENT_PROJECT "
            "to a .flp the agent may rewrite.",
        )
    if not session.project.is_file():
        return PlaneStatus(
            connected=False,
            detail=f"configured project file does not exist: {session.project}",
            fix="Create it (`python -m fl_mcp.make_agent_project`) or point "
            "FLMCP_AGENT_PROJECT at a real .flp.",
        )
    with session.project.open("rb") as project_file:
        project_file.read(1)
    return PlaneStatus(connected=True, detail=str(session.project))
