"""FLSession, the one object everything below the SDK talks to FL through,
plus create_session(), THE factory.

Every method is a thin delegation; the behavior lives in the sibling modules
(link, lifecycle, router, notes, controls, state). The division of labor is by
CAPABILITY, chosen per call from evidence (docs/27 §2) - there is no flag.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
import time
import wave
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fl_mcp import errors, flp, scene, stem_model
from fl_mcp import sounds as stock_sounds
from fl_mcp.audio import decode_audio
from fl_mcp.audio_stream import AudioChunk, AudioEndpoint
from fl_mcp.contract import (
    ENV_AGENT_PROJECT,
    ENV_SPOOL_ROOT,
    FLLicense,
    SceneSummary,
    fl_license_from_env,
)
from fl_mcp.core.carriers import CarrierUnavailable
from fl_mcp.core.carriers.broker_client import BrokerControl
from fl_mcp.core.carriers.spool import SpoolCarrier
from fl_mcp.core.carriers.udp import UdpCarrier
from fl_mcp.core.carriers.wire import ControlUnavailable
from fl_mcp.core.transport import Transport
from fl_mcp.fl.paths import primary_settings_dir, sound_search_dir
from fl_mcp.fl.process import bridge_pid
from fl_mcp.observer import Observer
from fl_mcp.ops import notes as ops_notes
from fl_mcp.platform import Platform, platform_for
from fl_mcp.plugin_models import load_bundled_param_models
from fl_mcp.profile import profile_gate
from fl_mcp.schemas import (
    AudioBytes,
    Audition,
    AutomationPoint,
    AutomationTake,
    Channel,
    ChannelLevels,
    ChannelPreset,
    ChannelRoute,
    ChannelSound,
    CheckResult,
    DoctorReport,
    EditedNote,
    HelloEvent,
    LoadKind,
    MixerEffect,
    MixerLevels,
    MixerSend,
    MixerTrack,
    Note,
    NoteWriteMode,
    PatternInfo,
    PianoRoll,
    PlacedClip,
    PlaylistClip,
    PluginParam,
    PluginParamModel,
    RenderReceipt,
    SearchBy,
    SessionState,
    Sound,
    StemsReceipt,
    Target,
    WriteResult,
)
from fl_mcp.store import Store

from . import arrangement, controls, lifecycle, loading, preview, routing, state
from . import check as check_mod
from . import notes as note_ops
from . import presets as preset_ops
from .detect import (
    BRIDGE_PING_TIMEOUT_SECONDS,
    BridgeBreaker,
    Capabilities,
    CapabilityProfileLike,
    detect,
    freshest_heartbeat,
    heartbeat_live,
    load_profile,
    read_heartbeat,
)
from .history import History
from .link import ControlCarrier, ControlLink
from .notes import BridgeLane, FileLane

log = logging.getLogger(__name__)

# The project this session may rewrite (the project-write backend's target).
ENV_PROJECT = ENV_AGENT_PROJECT
DEFAULT_PROJECT_NAME = "FLMCP Agent.flp"
ENV_AUDIO_STREAM = "FLMCP_AUDIO_STREAM"
_AUDIO_STREAM_POLL_SECONDS = 0.1
_AUDIO_STREAM_RESPONSE_TIMEOUT_SECONDS = 2.0
# Rendering depends on saved, read-back project state. A write that is already
# landing usually finishes quickly, so wait once rather than turning that
# ordinary serialization into a failed render request.
RENDER_IN_FLIGHT_WRITE_WAIT_SECONDS = 15.0


def create_session(
    *, plugin_param_models: tuple[PluginParamModel, ...] | None = None, platform: Platform | None = None
) -> FLSession:
    """THE factory, called once at the entry point (server lifespan or
    ``sdk.connect()``). Builds the wire (or None when python-rtmidi is missing
    or ports can't open - tools then degrade honestly), the spool, the store,
    and resolves the project file. No lazy construction hidden in getters."""
    # Session mode (FLMCP_SPOOL_ROOT set, e.g. an arena contestant) uses
    # BrokerControl: the machine-wide MIDI wire broadcasts pid-addressed
    # requests through one bind-wins broker.
    # The one host-OS read. FLSession takes its Platform by injection, so a
    # session built anywhere else never silently inherits the runner's OS.
    platform = platform or platform_for(sys.platform)
    # Likewise the one FLMCP_FL_LICENSE read: FLSession requires it injected.
    fl_license = fl_license_from_env(os.environ)
    spool_override = os.environ.get(ENV_SPOOL_ROOT)
    control: ControlCarrier | None
    control_factory: Callable[[], ControlCarrier]
    if spool_override:
        session_root = Path(spool_override)
        endpoint = platform.broker_endpoint()
        control = BrokerControl(session_root, endpoint)
        control_factory = lambda: BrokerControl(session_root, endpoint)  # noqa: E731 - recycle = fresh carrier, same session
    else:
        # Every reopen (hot-plug recycle, post-reload reconnect) goes through
        # the platform's wire too: Windows has provisioned ports, never virtual.
        control_factory = platform.control_factory()
        try:
            control = control_factory()
        except ControlUnavailable:
            log.exception("control wire unavailable; tools degrade to file/spool backends")
            control = None

    override = os.environ.get(ENV_PROJECT)
    if override:
        candidate = Path(override).expanduser()
        project = candidate if candidate.is_file() else None
    else:
        settings = primary_settings_dir()
        candidate = settings.parent / "Projects" / DEFAULT_PROJECT_NAME if settings is not None else None
        project = candidate if candidate is not None and candidate.is_file() else None

    # Carrier by capability (docs/26 A4, now per CALL): one Transport over the
    # UDP carrier and the file spool, best-capability first, sharing one id
    # space and one consumed-ledger - everything downstream is carrier-blind.
    session = FLSession(
        control=control,
        control_factory=control_factory,
        transport=Transport([UdpCarrier(), SpoolCarrier()]),
        store=Store(project_key=_project_key(project)),
        project=project,
        plugin_param_models=(
            load_bundled_param_models() if plugin_param_models is None else plugin_param_models
        ),
        session_spool_root=Path(spool_override) if spool_override else None,
        platform=platform,
        fl_license=fl_license,
    )
    session.prewarm()  # a live bridge is used from the first write, not the second (#93)
    return session


def _project_key(project: Path | None) -> str:
    """A filesystem-safe, stable store key for a project path.

    Single path component by construction: stem for readability plus a short
    hash of the full path for uniqueness. Passing the raw path was a live bug -
    pathlib's join replaces the base on an absolute right-hand side, pointing
    the store at the .flp file itself."""
    if project is None:
        return "default"
    digest = hashlib.sha1(str(project).encode()).hexdigest()[:8]
    return f"{project.stem}-{digest}"


class FLSession:
    """Everything below the SDK talks to FL through this one object."""

    transport: Transport
    store: Store
    project: Path | None
    link: ControlLink
    breaker: BridgeBreaker
    profile: CapabilityProfileLike
    plugin_param_models: tuple[PluginParamModel, ...]

    def __init__(
        self,
        *,
        control: ControlCarrier | None,
        transport: Transport,
        store: Store,
        project: Path | None,
        platform: Platform,
        fl_license: FLLicense,
        control_factory: Callable[[], ControlCarrier],
        profile: CapabilityProfileLike | None = None,
        plugin_param_models: tuple[PluginParamModel, ...] = (),
        session_spool_root: Path | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        # The durations the session measures (the link's retry window, how long
        # a check plays) run on ``monotonic`` and wait through ``sleep``.
        self._monotonic = monotonic
        self._sleep = sleep
        self.link = ControlLink(control, factory=control_factory, clock=monotonic, sleep=sleep)
        # The wall clock every Bridge heartbeat freshness check reads (the
        # heartbeat stamps unix_time), injected so it is one clock, not three.
        self._clock = clock
        self.plugin_param_models = plugin_param_models
        self.transport = transport
        self.store = store
        self.project = project
        self.profile = profile if profile is not None else load_profile()
        self.breaker = BridgeBreaker(ping=self._bridge_ping, clock=clock)
        self.file_lane = FileLane(self)
        self.bridge_lane = BridgeLane(self)
        self.observer = Observer(project=project)
        self.session_spool_root = session_spool_root
        self.fl_license = fl_license
        self.platform = platform
        self._profile_supported, self._profile_gate_detail = profile_gate()
        if not self._profile_supported:
            log.warning("%s", self._profile_gate_detail)
        self._write_lock = threading.Lock()
        # A session has one Bridge transport.  Its staged send/await API must
        # stay one transaction at this boundary: the optional audio worker is
        # a second client of that transport, not an independent connection.
        # This keeps a lifecycle ack from competing with prewarm or a tool.
        self._transport_lock = threading.Lock()
        self._write_state_lock = threading.Lock()
        self._write_action: str | None = None
        # Clips FL added to the playlist this session (Pattern.place, Pattern.automate): FL has no
        # clip getter, so the playlist reads the song FL opened plus these.
        self._placed: list[PlacedClip] = []
        self._audio_clips: list[PlaylistClip] = []
        self._mixer_track_total: int | None = None
        self._history = History(self.link, self._caches, self._restore_caches)
        self._audio_stream_stop = threading.Event()
        self._audio_stream_thread: threading.Thread | None = None
        self._audio_endpoint: AudioEndpoint | None = None
        self._audio_bridge_pid: int | None = None
        # Channel mutes a solo or mute render could not confirm it set back, by index and
        # name: the next one sets them back first (audition.py, #309).
        self.unrestored_mutes: dict[tuple[int, str], bool] = {}

    @property
    def control(self) -> ControlCarrier | None:
        return self.link.control

    @control.setter
    def control(self, value: ControlCarrier | None) -> None:
        self.link.control = value

    # -- the Routable surface (docs/30 Surface 3) -----------------------------

    @property
    def caps(self) -> Capabilities:
        """Fresh per-op evidence; route() consumes it once per operation."""
        return detect(self.link, self.transport, self.project, self.profile, clock=self._clock)

    def prewarm(self) -> None:
        """Close the breaker up front when the bridge is already live, so the
        FIRST note write uses the bridge instead of safely-but-needlessly the
        file lane (#93). Non-blocking by construction: detect() only touches
        the wire when a fresh heartbeat says the bridge is up, so an offline
        session never waits."""
        caps = self.caps
        if caps.bridge_live:
            self.breaker.admit(caps.bridge_heartbeat_at)

    def start_audio_stream_lifecycle(self) -> None:
        """Publish session audio once a live Bridge is ready, when enabled."""
        if os.environ.get(ENV_AUDIO_STREAM) != "1" or self.session_spool_root is None:
            return
        if self._audio_stream_thread is not None:
            return
        self._audio_stream_thread = threading.Thread(
            target=self._run_audio_stream_lifecycle, name="fl-mcp-audio-lifecycle", daemon=True
        )
        self._audio_stream_thread.start()

    def close(self) -> None:
        """Stop session-owned services before closing the control connection."""
        self._audio_stream_stop.set()
        if self._audio_stream_thread is not None:
            self._audio_stream_thread.join(timeout=_AUDIO_STREAM_RESPONSE_TIMEOUT_SECONDS + 1)
        self._stop_audio_stream()
        self.link.close()

    def _run_audio_stream_lifecycle(self) -> None:
        while not self._audio_stream_stop.wait(_AUDIO_STREAM_POLL_SECONDS):
            self._audio_stream_pass()

    def _audio_stream_pass(self) -> None:
        """One lifecycle poll: drop a replaced Bridge's endpoint, then start one for a live Bridge."""
        root = self.session_spool_root
        if root is None:
            return
        heartbeat = read_heartbeat(root / "bridge_heartbeat.txt", clock=self._clock)
        pid = bridge_pid(root)
        if self._audio_endpoint is not None and pid != self._audio_bridge_pid:
            self._stop_audio_stream(send_stop=False)
        live = pid is not None and heartbeat.age <= 10.0 and heartbeat.proto == 2 and heartbeat.abi == "ok"
        if live and self._audio_endpoint is None:
            self._start_audio_stream(pid)

    def _start_audio_stream(self, pid: int) -> None:
        root = self.session_spool_root
        if root is None:
            return
        endpoint = AudioEndpoint(root)
        try:
            endpoint.start(publish=False)
            with self._transport_use():
                command = self.transport.send("stream_start", port=endpoint.udp_port)
                response = self.transport.await_response(command, timeout=_AUDIO_STREAM_RESPONSE_TIMEOUT_SECONDS)
            if not response.ok:
                endpoint.close()
                log.info("live audio stream start refused: %s", response.err or "Bridge refused stream_start")
                return
            if self._audio_stream_stop.is_set():
                endpoint.close()
                return
            endpoint.publish(response.sample_rate or 44_100)
            self._audio_endpoint = endpoint
            self._audio_bridge_pid = pid
            log.info("live audio stream published for Bridge pid %d", pid)
        except Exception:
            endpoint.close()
            log.info("live audio stream start deferred", exc_info=True)

    def _stop_audio_stream(self, *, send_stop: bool = True) -> None:
        endpoint, self._audio_endpoint = self._audio_endpoint, None
        self._audio_bridge_pid = None
        if endpoint is None:
            return
        if send_stop:
            try:
                with self._transport_use():
                    command = self.transport.send("stream_stop")
                    self.transport.await_response(command, timeout=_AUDIO_STREAM_RESPONSE_TIMEOUT_SECONDS)
            except Exception:
                log.info("live audio stream stop was not acknowledged", exc_info=True)
        endpoint.close()

    @property
    def lanes(self) -> tuple[BridgeLane, FileLane]:
        """Best-capability first: the live bridge, then the file lane."""
        return (self.bridge_lane, self.file_lane)

    # -- notes ----------------------------------------------------------------

    def write_notes(self, target: Target, notes: list[EditedNote | Note], mode: NoteWriteMode) -> WriteResult:
        with self._write_guard("write_notes"):
            self._require_note_path()
            # The concurrency rule (docs/27 §5): never clobber a mid-edit user
            # note. Merge writes are purely additive, so they skip the guard.
            if mode != "merge":
                self.observer.guard_write(target)
            track = self.track_name(target.channel)
            after = ops_notes.write_notes(self, target, notes, mode)
            return self._write_result(track, target, mode, len(notes), after)

    def clear_notes(self, target: Target) -> WriteResult:
        with self._write_guard("clear_notes"):
            self._require_note_path()
            self.observer.guard_write(target)
            track = self.track_name(target.channel)
            return self._write_result(track, target, "replace", 0, ops_notes.clear_notes(self, target))

    def read_notes(self, target: Target) -> list[Note]:
        return note_ops.read_notes(self, target)

    def all_notes(self, project: flp.FlpProject | None = None) -> dict[tuple[int, int], list[Note]]:
        return note_ops.all_notes(self, project)

    def _require_note_path(self) -> None:
        """Notes need a live Bridge. Without one FL is not on the agent project (or
        has no Bridge installed), and the old file fallback saved whatever song was
        open, then killed and relaunched FL for every write."""
        if heartbeat_live(freshest_heartbeat(clock=self._clock)):
            return
        log.warning("note write refused: no live Bridge (bridge_heartbeat.txt missing, stale, or incompatible)")
        note_ops.refuse_if_bridge_stalled(self)
        raise errors.fl_not_prepared("note_plane_unavailable", "these notes were not written")

    def track_name(self, channel: int) -> str:
        """The channel's name for results and actions. A write resolves it BEFORE
        writing so nothing can fail after FL applied it. A label is not worth
        refusing a live write over: an unreadable song or a busy FL labels by index."""
        try:
            channels = state.named_channels(self.snapshot().channels)
        except (flp.FlpError, OSError, errors.ToolError):
            log.exception("could not read channel names for a label")
            channels = []
        return next((c.name for c in channels if c.index == channel), f"Channel {channel}")

    @staticmethod
    def _write_result(
        track: str, target: Target, mode: NoteWriteMode, wrote: int, after: list[Note] | None
    ) -> WriteResult:
        return WriteResult(
            wrote=wrote,
            track=track,
            pattern=target.pattern,
            mode=mode,
            total=None if after is None else len(after),
        )

    # -- controls -------------------------------------------------------------

    def set_tempo(self, bpm: float) -> float:
        with self._write_guard("set_tempo"):
            return controls.set_tempo(self, bpm)

    def render_wav(
        self,
        output: Path,
        start_bar: int = 1,
        bars: int | None = None,
        solo: tuple[int, ...] = (),
        mute: tuple[int, ...] = (),
    ) -> RenderReceipt:
        with self._write_guard("render_wav"):
            return controls.render_wav(self, output, start_bar=start_bar, bars=bars, solo=solo, mute=mute)

    def render_stems(
        self,
        output: Path,
        by: str,
        start_bar: int = 1,
        bars: int | None = None,
        channels: tuple[int, ...] = (),
    ) -> StemsReceipt:
        """One play per stem, the whole set under one write guard, like one render."""
        with self._write_guard("render_wav"):
            return controls.render_stems(self, output, by, start_bar=start_bar, bars=bars, channels=channels)

    @contextmanager
    def audio_stream(self) -> Iterator[Iterator[AudioChunk]]:
        """Yield live master-mix chunks; every gap remains visible in metadata."""
        if self.session_spool_root is None:
            raise errors.ToolError(
                "audio_stream_unavailable",
                "Live audio streaming is only available during a match.",
                "Use fl.render() to record the mix instead.",
            )
        endpoint = AudioEndpoint(self.session_spool_root)
        endpoint.start(publish=False)
        with self._transport_use():
            command = self.transport.send("stream_start", port=endpoint.udp_port)
            response = self.transport.await_response(command, timeout=5)
        if not response.ok:
            endpoint.close()
            raise errors.ToolError(
                "audio_stream_unavailable",
                "FL Studio could not start streaming audio.",
                "Wait a moment and retry, or use fl.render() to record the mix.",
                retryable=True,
            )
        endpoint.publish(response.sample_rate or 44_100)
        try:
            yield endpoint.chunks()
        finally:
            try:
                with self._transport_use():
                    command = self.transport.send("stream_stop")
                    self.transport.await_response(command, timeout=5)
            finally:
                endpoint.close()

    def listen(self, seconds: float, output: Path) -> Path:
        """Record the live master mix for ``seconds`` without touching transport.

        Playback is the user's (or another agent's): this only starts/stops the
        Bridge stream and writes what arrives to ``output`` under the spool's
        captures folder (a bare file name) or at ``output`` as given.
        """
        if seconds <= 0:
            raise errors.ToolError(
                "invalid_argument",
                f"seconds must be positive, got {seconds}",
                "Pass a positive number of seconds to record.",
            )
        with self._write_guard("listen"):
            if output.is_absolute():
                path = output
            elif self.session_spool_root is None:
                raise errors.ToolError(
                    "audio_stream_unavailable",
                    "Live audio streaming is only available during a match.",
                    "Use fl.render() to record the mix instead.",
                )
            else:
                path = self.session_spool_root / "captures" / (output.name or "listen.wav")
            path.parent.mkdir(parents=True, exist_ok=True)
            chunks: list[AudioChunk] = []
            first: AudioChunk | None = None
            deadline = time.monotonic() + seconds
            with self.audio_stream() as live:
                for chunk in live:
                    first = first or chunk
                    chunks.append(chunk)
                    if time.monotonic() >= deadline:
                        break
            if first is None:
                raise errors.ToolError(
                    "audio_stream_unavailable",
                    f"No audio chunks arrived within {seconds:g}s.",
                    "Press play in FL Studio (stream loaded on its Master) and retry.",
                    retryable=True,
                )
            with wave.open(str(path), "wb") as wav:
                wav.setnchannels(first.channels)
                wav.setsampwidth(2)
                wav.setframerate(first.sample_rate)
                for chunk in chunks:
                    wav.writeframes(chunk.pcm)
            return path

    def save_project(self) -> int | None:
        with self._write_guard("save_project"):
            return controls.save_project(self)

    def attach_project(self, project: Path) -> Path:
        """Point note/clip reads at another song file, without touching FL.

        The session's project is captured at connect time
        (``FLMCP_AGENT_PROJECT`` or the default template project), so opening a
        different song in FL leaves reads describing the old file. Validate
        the new file first (the session is unchanged on any failure), then
        swap it in and drop this session's written-notes overlay, placed-clip
        records and observer baseline, which all described the old song.
        Live lanes (channels, tempo, renders) are unaffected: they read FL,
        not the file."""
        project = Path(project).expanduser()
        if not project.is_file():
            raise errors.invalid_argument(
                "fl.attach_project",
                f"{project}: no such file; the session still reads {self.project}",
            )
        try:
            parsed = flp.read(project)
        except (flp.FlpError, OSError) as exc:
            raise errors.invalid_argument(
                "fl.attach_project",
                f"{project}: not a readable FL project ({exc}); the session is unchanged",
            ) from None
        if not parsed.ppq:
            raise errors.invalid_argument(
                "fl.attach_project",
                f"{project}: readable but has no PPQ; the session is unchanged",
            )
        with self._write_guard("attach_project"):
            self.project = project
            self.store.restore({})
            self.observer = Observer(project=project)
            self._placed.clear()
            self._audio_clips.clear()
            self._mixer_track_total = None
        return project

    def set_channel_levels(
        self,
        channel: int,
        *,
        volume: float | None = None,
        pan: float | None = None,
        pitch_semitones: int | None = None,
    ) -> ChannelLevels:
        with self._write_guard("set_channel_levels"):
            return controls.set_channel_levels(
                self, channel, volume=volume, pan=pan, pitch_semitones=pitch_semitones
            )

    def plugin_params(
        self,
        channel: int,
        *,
        query: str | None = None,
        limit: int = controls.PLUGIN_PARAMS_DEFAULT_LIMIT,
    ) -> list[PluginParam]:
        return controls.plugin_params(self, channel, query=query, limit=limit)

    def set_plugin_param(self, channel: int, param: int | str, value: float | str) -> PluginParam:
        with self._write_guard("set_plugin_param"):
            return controls.set_plugin_param(self, channel, param, value)

    def effect(self, mixer_track: int, slot: int) -> MixerEffect:
        """The effect in one mixer slot, as FL has it now (routing.effect)."""
        return routing.effect(self, "MixerTrack.effect", mixer_track, slot)

    def effect_params(
        self, mixer_track: int, slot: int, *, query: str | None = None, limit: int = controls.PLUGIN_PARAMS_DEFAULT_LIMIT
    ) -> list[PluginParam]:
        routing.require_effect(self, "MixerTrack.effect", mixer_track, slot)
        return controls.plugin_params(self, mixer_track, slot=slot, query=query, limit=limit)

    def set_effect_param(self, mixer_track: int, slot: int, param: int | str, value: float | str) -> PluginParam:
        with self._write_guard("set_effect_param"):
            routing.require_effect(self, "MixerTrack.effect", mixer_track, slot)
            return controls.set_plugin_param(self, mixer_track, param, value, slot=slot)

    # -- routing, presets and stock sounds --------------------------------------

    def route_channel(self, channel: int, mixer_track: int) -> ChannelRoute:
        with self._write_guard("route_channel"):
            return routing.route_channel(self, channel, mixer_track)

    def set_send(self, source: int, target: int, *, on: bool = True, level: float | None = None) -> MixerSend:
        with self._write_guard("set_send"):
            return routing.set_send(self, source, target, on=on, level=level)

    def set_mixer_levels(self, track: int, *, volume: float | None = None, pan: float | None = None) -> MixerLevels:
        with self._write_guard("set_mixer_levels"):
            return routing.set_mixer_levels(self, track, volume=volume, pan=pan)

    def new_pattern(self, name: str, copy_of: int | str | None = None) -> PatternInfo:
        with self._write_guard("new_pattern"):
            source = None if copy_of is None else arrangement.resolve_pattern(self, "fl.new_pattern", copy_of)
            return arrangement.new_pattern(self, name, source)

    def pattern(self, pattern: int | str) -> PatternInfo:
        """One pattern by number, exact name or a unique part of its name, read live."""
        return arrangement.pattern_info(self, arrangement.resolve_pattern(self, "fl.pattern", pattern))

    def clear_pattern(self, pattern: int | str) -> list[WriteResult]:
        """Clear the notes of every track that has notes in ``pattern``, one track at a time.
        Never FL's patterns.clearPattern: it opens a modal confirm and FL stops answering
        until someone closes it (live, FL 2026, 2026-12-03)."""
        number = arrangement.resolve_pattern(self, "Pattern.clear", pattern)
        holding = sorted(channel for (at, channel), notes in self.all_notes().items() if at == number and notes)
        return [self.clear_notes(Target(pattern=number, channel=channel)) for channel in holding]

    def rename_pattern(self, pattern: int | str, name: str) -> PatternInfo:
        with self._write_guard("rename_pattern"):
            return arrangement.rename_pattern(
                self, arrangement.resolve_pattern(self, "Pattern.rename", pattern), name
            )

    def check_placement(self) -> None:
        """Check that FL can record a clip without waiting for a modal question."""
        arrangement.require_record_question_off()

    def place(self, pattern: int | str, bars: list[int]) -> list[PlacedClip]:
        with self._write_guard("place"):
            number = arrangement.resolve_pattern(self, "Pattern.place", pattern)
            return arrangement.place(self, number, bars)

    def automate(
        self,
        points: list[AutomationPoint],
        bar: int,
        pattern: int | str,
        param: int | str,
        channel: int | None = None,
        mixer_track: int | None = None,
        slot: int | None = None,
    ) -> AutomationTake:
        with self._write_guard("automate"):
            target, label = arrangement.automation_target(
                self, channel=channel, mixer_track=mixer_track, slot=slot, param=param
            )
            number = arrangement.resolve_pattern(self, "Pattern.automate", pattern)
            return arrangement.automate(self, target, label, points, bar, number)

    def first_clip_beat(self, pattern: int) -> float | None:
        """Where the pattern's first clip that this session knows of starts, in beats: in the
        song FL opened, or added since. None when it has none."""
        starts = [(c.bar - 1) * controls.BEATS_PER_BAR for c in self._placed if c.pattern == pattern]
        if self.project is not None and self.project.is_file():
            starts += [c.start_beat for c in scene.read_clips(self.project) if c.pattern == pattern]
        return min(starts) if starts else None

    def record_clip(self, clip: PlacedClip) -> None:
        self._placed.append(clip)

    def record_audio_clip(self, clip: PlaylistClip) -> None:
        self._audio_clips.append(clip)

    def copy_pattern_notes(self, source: int, dest: int) -> None:
        """A pattern FL copied reads as the source's notes: record them for the copy."""
        for (pattern, channel), notes in self.all_notes().items():
            if pattern == source and notes:
                self.store.record_write(Target(pattern=dest, channel=channel), [], notes, "replace", "live", 0)

    def presets(self, channel: int) -> list[str]:
        return preset_ops.presets(self, channel)

    def set_preset(self, channel: int, preset: int | str) -> ChannelPreset:
        with self._write_guard("set_preset"):
            return preset_ops.set_preset(self, channel, preset)

    def load_sound(self, channel: int, sound: str, kind: LoadKind) -> ChannelSound:
        with self._write_guard("load_sound"):
            return loading.load_sound(self, channel, sound, kind)

    def load_audio(self, channel: int, name: str, audio: AudioBytes) -> ChannelSound:
        """Load an audio file's bytes (``name`` is its file name) into a sampler channel."""
        with self._write_guard("load_sound"):
            return loading.load_audio(self, channel, name, audio)

    def add_channel(self, sound: str, audio: AudioBytes | None = None) -> ChannelSound:
        """Add a channel for a library sound, or for an audio file's bytes (``sound`` is its file name)."""
        with self._write_guard("add_channel"):
            return loading.add_channel(self, sound, audio)

    def place_sound(self, sound: str, bars: list[int]) -> list[PlaylistClip]:
        with self._write_guard("place_sound"):
            return loading.place_sound(self, sound, bars)

    def place_audio(self, name: str, audio: AudioBytes, bars: list[int]) -> list[PlaylistClip]:
        """Add an audio file's bytes (``name`` is its file name) to the playlist at each of ``bars``."""
        with self._write_guard("place_sound"):
            return loading.place_audio(self, name, audio, bars)

    def audition(self, preset: str, output: Path, notes: list[Note] | None = None) -> Audition:
        """Play an instrument preset alone on the Audition channel and record it (preview.py)."""
        with self._write_guard("audition"):
            return preview.audition(self, preset, notes, output)

    def sounds(
        self,
        query: str = "",
        *,
        like_path: str | None = None,
        like_audio: AudioBytes | None = None,
        kind: LoadKind | None = None,
        plugin: str | None = None,
        limit: int = 20,
        by: SearchBy = "both",
    ) -> list[Sound]:
        """Search the sound library by name and/or sound (fl_mcp.sounds): by words, and/or like a library
        sound (``like_path``) or an audio file the kernel read (``like_audio``). The search
        and the sound model run here, where the index is; the kernel reads the files
        themselves (sound_file)."""
        lib = self._library()
        try:
            like = None
            if like_path is not None or like_audio is not None:
                audio = None if like_audio is None else decode_audio(like_audio)
                like = stock_sounds.reference_embedding(lib, like_path, audio)
            return stock_sounds.search(
                lib, query, like=like, kind=kind, plugin=plugin, limit=limit, exclude=like_path, by=by
            )
        except ValueError as exc:
            raise errors.invalid_argument("fl.sounds", str(exc)) from None

    def separate(self, audio: AudioBytes, output: Path) -> dict[str, Path]:
        """Split an audio file the kernel read into stems, one WAV each named after
        ``output`` (stem_model.py). The model runs here, where it is installed; FL is not
        involved."""
        model = stem_model.model(sound_search_dir())
        if (problem := model.unavailable()) is not None:
            raise errors.ToolError(
                "unknown_target",
                f"Stem separation is not available on this computer: {problem}.",
                "Ask the user to run fl-mcp-install, which downloads the model.",
            )
        try:
            samples, rate = decode_audio(audio)
            paths = {stem: output.with_name(f"{output.stem}-{stem}.wav") for stem in stem_model.STEMS}
            stem_model.write(samples, rate, model, paths)
        except ValueError as exc:
            raise errors.invalid_argument("fl.separate", str(exc)) from None
        return paths

    def sample_references(self) -> dict[int, str]:
        """Saved channel references as logical library names or unresolved basenames."""
        from fl_mcp.sample_files import project_refs

        return project_refs(self._scene_project(), self._library())

    def sound_file(self, sound: str) -> Path:
        """The file of a library sample or preset (a path from fl.sounds), for the run kernel
        to read: FL's stock folder and the CC0 packs are readable to it and nothing else of
        FL's install or the engine's data (docs/38)."""
        lib = self._library()
        kind = "preset" if sound.replace("\\", "/").startswith(stock_sounds.PRESETS_DIR + "/") else "sample"
        try:
            return stock_sounds.resolve(lib, sound, kind).resolve()
        except ValueError as exc:
            raise errors.invalid_argument("fl.read_wav", str(exc)) from None

    @staticmethod
    def _library() -> stock_sounds.Library:
        lib = stock_sounds.library()
        if not lib.stock.is_dir():
            raise errors.stock_sounds_missing(lib.stock)
        return lib

    # -- transport ------------------------------------------------------------

    def check(self, start_bar: int = 1, bars: int = 2) -> CheckResult:
        """Play a short span and report which channels sounded (session/check.py)."""
        with self._write_guard("check"):
            return check_mod.check(self, start_bar, bars, clock=self._monotonic, sleep=self._sleep)

    def undo(self, to: int | None = None) -> int:
        """Take back fl's last change to the song, or every change after the mark ``to``
        (``undo_mark``), through FL's own undo (history.py). Returns how many calls it took back."""
        with self._write_guard("undo", record=False):
            return self._history.undo(to)

    def undo_mark(self) -> int:
        """Where FL's undo history is now, for ``undo(to=...)``."""
        return self._history.mark()

    def _caches(self) -> tuple[Any, list[PlacedClip], list[PlaylistClip]]:
        return self.store.snapshot(), list(self._placed), list(self._audio_clips)

    def _restore_caches(self, caches: tuple[Any, list[PlacedClip], list[PlaylistClip]]) -> None:
        notes, self._placed, self._audio_clips = caches
        self.store.restore(notes)

    # -- reads ----------------------------------------------------------------

    def snapshot(self) -> SessionState:
        return state.snapshot(self)

    def tempo(self) -> float:
        return state.tempo(self)

    def channel_names(self) -> list[Channel]:
        return state.channel_names(self)

    def mixer_tracks(self) -> list[MixerTrack]:
        """The mixer tracks in use, with effects and sends: one controller round trip."""
        return state.mixer_tracks(self)

    def mixer_track_count(self) -> int:
        """How many tracks FL's mixer has, the master included."""
        return state.mixer_track_count(self)

    def playlist(self) -> list[PlaylistClip]:
        """The playlist's clips in the song FL opened, then the clips added this session.
        A file read on purpose: FL cannot report its playlist's clips, so the song FL
        opened is the only record of them (an added clip's track is None when FL did not
        report it)."""
        return self._playlist_from_rows(scene.read_clips(self._scene_project()))

    def _playlist_from_rows(self, rows: list[scene.ClipRow]) -> list[PlaylistClip]:
        opened = [
            PlaylistClip(
                track=c.track, start=c.start_beat, length=c.length_beats, pattern=c.pattern, channel=c.channel,
                arrangement=c.arrangement,
            )
            for c in rows
        ]
        known = {(c.pattern, c.start) for c in opened}
        added = [
            PlaylistClip(
                track=c.track, start=(c.bar - 1) * controls.BEATS_PER_BAR, length=c.beats, pattern=c.pattern,
                arrangement=None,
            )
            for c in self._placed
        ]
        # A save of FL's song holds the added clips too; list each clip once.
        return opened + [c for c in added if (c.pattern, c.start) not in known] + self._audio_clips

    def patterns(self) -> list[PatternInfo]:
        """FL's patterns now, read live."""
        return state.patterns(self)

    def scene_summary(self) -> SceneSummary:
        """fl.scene(): the whole project in one digest, from the same reads as fl.channels,
        fl.patterns, fl.playlist and fl.mixer, plus the notes and the automation.

        What FL reports (channels, patterns, mixer, tempo) is read live, and when FL does
        not answer the scene raises: it never fills a part in from the saved song, which
        is not what FL has now (a trial FL never saves, so it is always the song FL
        opened). What FL cannot report at all (the notes nobody wrote this session, the
        playlist's clips, the automation clips, the project's notes) comes from the song
        FL opened, with this session's edits; those reads are labelled where they happen."""
        project = self._scene_project()
        project_state = flp.read(project)
        snap = self.snapshot()
        channels = state.named_channels(snap.channels)
        guide = self.project_guide([c.name for c in channels])
        clips = (
            self._playlist_from_rows(scene.clips_from_project(project_state))
            if hasattr(self, "_placed")
            else self.playlist()
        )
        return SceneSummary.model_validate(
            scene.summarize(
                scene.rows_from_notes(self.all_notes(project_state)),
                state.with_project_guide(channels, guide),
                patterns=self.patterns(),
                clips=clips,
                mixer=self.mixer_tracks(),
                automations=scene.automations_from_project(project_state),
                tempo=snap.tempo_bpm,
                project_notes=guide.notes,
            )
        )

    def scene_rolls(
        self, patterns: list[int] | None = None, channel: int | None = None
    ) -> list[PianoRoll]:
        """Exact occupied rolls, grouped by pattern and channel for the kernel."""
        self._scene_project()
        rolls = note_ops.all_notes(self, patterns=None if patterns is None else set(patterns), channel=channel)
        return [(p, c, notes) for (p, c), notes in sorted(rolls.items()) if notes]

    def _scene_project(self) -> Path:
        """The song's layout (playlist, notes nobody wrote this session) is read from the
        project FL opened; without one the scene is unknown, never guessed."""
        if self.project is None or not self.project.is_file():
            log.warning("the scene needs the agent project file; none is configured")
            raise errors.ToolError(
                "invalid_argument",
                "The song's layout cannot be read in this session.",
                'Read a track\'s notes with run: fl.pattern().track("Bass").notes().',
            )
        return self.project

    def not_answering(self, op: str, timeout: float, unchanged: str) -> errors.ToolError:
        """THE error for a live op FL did not take: frozen (#290) or not answering yet."""
        if self.link.stopped_answering:
            return errors.fl_stopped_answering(unchanged)
        return errors.control_plane_unavailable(op, timeout)

    def live_channels(self) -> list[Channel]:
        """FL's channels now, each with what the project's notes say it is for."""
        return state.described(self, self.snapshot().channels)

    def project_guide(self, names: list[str]) -> flp.ProjectGuide:
        return state.project_guide(self, names)

    def doctor(self) -> DoctorReport:
        return state.doctor(self)

    # -- internals shared by the sibling modules ------------------------------

    def _ensure_hello(self) -> HelloEvent | None:
        return self.link.hello()

    def _reload_fl(self) -> None:
        self._require_file_lane()
        lifecycle.reload_fl(self.project, self.link)

    def _require_file_lane(self) -> None:
        """Refuse before mutating a project FL cannot be made to reopen: a trial
        FL cannot reopen saved projects, and a session FL has no in-place reload."""
        if self.fl_license is FLLicense.TRIAL:
            raise errors.fl_trial_unsupported("this edit (it rewrites the saved song)")
        if self.session_spool_root is not None:
            raise errors.file_lane_requires_reload()

    def _prepare_file_write(self) -> None:
        """Save live FL state before a project-file mutation can reload it.

        Saving after a .flp mutation is unsafe: FL's in-memory project can
        overwrite that mutation.
        """
        self._require_file_lane()
        if self.control is None or self._ensure_hello() is None:
            return
        try:
            controls.save_project(self)
        except errors.ToolError as exc:
            if exc.category != "control_plane_unavailable":
                raise

    def _bridge_ping(self) -> bool:
        """The breaker's gate: one stateless spool round trip proving the
        bridge's pumps run (a heartbeat alone cannot - R4 B2-7)."""
        try:
            with self._transport_use():
                cmd = self.transport.send("ping")
                return self.transport.await_response(cmd, timeout=BRIDGE_PING_TIMEOUT_SECONDS).ok
        except (errors.ToolError, CarrierUnavailable):
            return False

    @contextmanager
    def _transport_use(self) -> Iterator[None]:
        """Keep a session command's send and wait halves together.

        Transport intentionally exposes staged calls for callers that need the
        command id.  At the session boundary, however, a background lifecycle
        and an MCP request share one Bridge, so neither may interleave those
        halves.  The carrier still correlates by id; this lock also prevents
        concurrent socket receive loops during startup.
        """
        with self._transport_lock:
            yield

    @contextmanager
    def _write_guard(self, action: str, *, record: bool = True) -> Iterator[None]:
        if self.session_spool_root is not None and not self._profile_supported:
            raise errors.ToolError(
                "unsupported_fl_build",
                f"Live operation '{action}' refused: {self._profile_gate_detail}",
                "Run the capture command on this FL install, ship its reviewed profile, then retry.",
            )
        if not self._write_lock.acquire(blocking=False):
            with self._write_state_lock:
                remaining_action = self._write_action or "another FL MCP write"
            if action != "render_wav" or not self._write_lock.acquire(
                timeout=RENDER_IN_FLIGHT_WRITE_WAIT_SECONDS
            ):
                if action == "render_wav":
                    with self._write_state_lock:
                        remaining_action = self._write_action or remaining_action
                    raise errors.concurrent_write_wait_expired(
                        action, remaining_action, RENDER_IN_FLIGHT_WRITE_WAIT_SECONDS
                    )
                raise errors.concurrent_write(action)
        with self._write_state_lock:
            self._write_action = action
        try:
            if record:
                with self._history.record(action):
                    yield
            else:
                yield
        finally:
            with self._write_state_lock:
                self._write_action = None
            self._write_lock.release()
