"""FLSession, the one object everything below the SDK talks to FL through,
plus create_session(), THE factory.

Every method is a thin delegation; the behavior lives in the sibling modules
(link, notes, controls, state).
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from fl_mcp import errors, flp, scene, stem_model
from fl_mcp import sounds as stock_sounds
from fl_mcp.audio import decode_audio
from fl_mcp.audio_stream import AudioEndpoint
from fl_mcp.contract import (
    ENV_AGENT_PROJECT,
    ENV_SPOOL_ROOT,
    FLLicense,
    SceneSummary,
    fl_license_from_env,
)
from fl_mcp.core.carriers import CarrierUnavailable, spool
from fl_mcp.core.carriers.spool import SpoolCarrier, mailbox_roots
from fl_mcp.core.carriers.udp import UdpCarrier
from fl_mcp.core.transport import Transport
from fl_mcp.fl.paths import InvalidPreferences, sound_search_dir
from fl_mcp.fl.process import ProcessListUnreadable
from fl_mcp.platform import Platform, platform_for
from fl_mcp.plugin_models import load_bundled_param_models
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
    ChannelTarget,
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
    PatternTarget,
    PianoRoll,
    PlacedClip,
    PlaylistClip,
    PluginParam,
    PluginParamModel,
    RenderReceipt,
    RollCheck,
    SavedSong,
    SearchBy,
    SessionState,
    Sound,
    StemsReceipt,
    Target,
    WriteResult,
)
from fl_mcp.store import ProjectRevision, Seen, Store, roll_revision

from . import arrangement, attach, controls, loading, preview, routing, songfile, state
from . import check as check_mod
from . import notes as note_ops
from . import presets as preset_ops
from .detect import (
    BRIDGE_HEARTBEAT_FRESH_SECONDS,
    BRIDGE_PING_TIMEOUT_SECONDS,
    BridgeBreaker,
    Heartbeat,
    bridge_report,
    heartbeat_live,
)
from .editor import Editor
from .link import LIVE_ANSWER_SECONDS, ControlCarrier, ControlLink
from .live import SLOW_SAVE_DELAYS, Live, OpenFile
from .notes import NoteWriter
from .songfile import UNREPORTED, SongFile

log = logging.getLogger(__name__)

ENV_AUDIO_STREAM = "FLMCP_AUDIO_STREAM"
_AUDIO_STREAM_POLL_SECONDS = 0.1
_AUDIO_STREAM_RESPONSE_TIMEOUT_SECONDS = 2.0
# Rendering depends on saved, read-back project state. A write that is already
# landing usually finishes quickly, so wait once rather than turning that
# ordinary serialization into a failed render request.
RENDER_IN_FLIGHT_WRITE_WAIT_SECONDS = 15.0
# How long a run waits for FL to finish loading a song: FL answered nothing for 17 to 18 s on 26.1.6 and 26.2.3.
LOADING_SECONDS = 30.0


def create_session(
    *,
    plugin_param_models: tuple[PluginParamModel, ...] | None = None,
    platform: Platform | None = None,
    prewarm: bool = True,
) -> FLSession:
    """THE factory, called once at the entry point (server lifespan or
    ``sdk.connect()``). Builds the spool and the
    store; the link opens the wire when something first needs it.
    The song's file is known once its Bridge reports it (songfile.py). No lazy
    construction hidden in getters."""
    # The one host-OS read. FLSession takes its Platform by injection, so a
    # session built anywhere else never silently inherits the runner's OS.
    platform = platform or platform_for(sys.platform)
    # Likewise the one FLMCP_FL_LICENSE read: FLSession requires it injected.
    fl_license = fl_license_from_env(os.environ)
    spool_override = os.environ.get(ENV_SPOOL_ROOT)
    session_root = Path(spool_override) if spool_override else None
    host_file = os.environ.get(ENV_AGENT_PROJECT)

    # Carrier by capability (docs/26 A4, now per CALL): one Transport over the
    # UDP carrier and the file spool, best-capability first, sharing one id
    # space and one consumed-ledger - everything downstream is carrier-blind.
    mailbox = SpoolCarrier(lambda: session.mailboxes())
    session = FLSession(
        control_factory=platform.control_factory(session_root),
        transport=Transport([UdpCarrier(lambda: session.mailboxes()), mailbox], mailbox),
        store=Store(project_key="default"),
        project=None,
        host_file=Path(host_file).expanduser() if host_file else None,
        plugin_param_models=(
            load_bundled_param_models() if plugin_param_models is None else plugin_param_models
        ),
        session_spool_root=session_root,
        platform=platform,
        fl_license=fl_license,
    )
    if prewarm:
        session.prewarm()  # a live bridge is used from the first write, not the second (#93)
    return session


@dataclass(frozen=True)
class RunSong:
    """What was visible before the run waited for the kernel. None for a PID means no FL."""

    pid: int | None
    epoch: str | None
    controller_id: str | None


class FLSession:
    """Everything below the SDK talks to FL through this one object."""

    transport: Transport
    store: Store
    project: Path | None
    link: ControlLink
    breaker: BridgeBreaker
    plugin_param_models: tuple[PluginParamModel, ...]
    sent = 0  # how many calls that can change FL were let through to it

    def __init__(
        self,
        *,
        transport: Transport,
        store: Store,
        project: Path | None,
        platform: Platform,
        fl_license: FLLicense,
        control_factory: Callable[[], ControlCarrier],
        host_file: Path | None = None,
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
        self.link = ControlLink(control_factory, self._prove_song, clock=monotonic, sleep=sleep, wall=lambda: self._clock())
        # The wall clock every Bridge heartbeat freshness check reads (the
        # heartbeat stamps unix_time), injected so it is one clock, not three.
        self._clock = clock
        self.plugin_param_models = plugin_param_models
        self.transport = transport
        self.store = store
        self.breaker = BridgeBreaker(ping=self._bridge_ping, clock=clock)
        self.note_writer = NoteWriter(self)
        self.session_spool_root = session_spool_root
        self._configured_license = fl_license
        self.platform = platform
        self._write_lock = threading.Lock()
        self.editor = Editor()
        # A session has one Bridge transport.  Its staged send/await API must
        # stay one transaction at this boundary: the optional audio worker is
        # a second client of that transport, not an independent connection.
        # This keeps a lifecycle ack from competing with prewarm or a tool.
        self._transport_lock = threading.Lock()
        self._write_state_lock = threading.Lock()
        self._write_action: str | None = None
        # The one file this session's app (Desktop) keeps copies of, so the only one it may save or put back.
        # What the user chose there: it does not show that FL has the file open.
        self.host_file = host_file
        self._left: Heartbeat | None = None  # the last one of the song this session stopped following
        self._start_song(project)
        self._audio_stream_stop = threading.Event()
        self._audio_stream_thread: threading.Thread | None = None
        self._audio_endpoint: AudioEndpoint | None = None
        self._audio_bridge_pid: int | None = None

    def _start_song(self, project: Path | None, *, unread: bool = False) -> None:
        """Everything the session knows about one song, empty: at the start and when it follows
        FL to another song. ``project`` is that song's file, or None when it is not known. ``unread``: the model
        has seen another song."""
        self.project = project
        self.seen = Seen()
        # Why ``project`` is None while it is, and the file name and Bridge that answer came from.
        self.song_file = SongFile(project) if project else UNREPORTED
        self._file_name: str | None = None
        self._file_epoch: str | None = None
        self._file_saves: tuple[int, int] | None = None  # what the Bridge had seen of FL's saves by then
        self._proven: tuple[str, str | None] | None = None  # the Bridge and controller confirm_song matched
        # Clips FL added to the playlist this session (Pattern.place, Pattern.automate): FL has no
        # clip getter, so the playlist reads the song FL opened plus these.
        self._placed: list[tuple[PlacedClip, float]] = []  # each with its start in beats
        # Clips FL may have added: recorded, never seen to play, and unknown until FL saves the song,
        # each with its start in beats and the file's revision from before it.
        self._unconfirmed: list[tuple[PlacedClip, float, ProjectRevision | None]] = []
        self._audio_clips: list[PlaylistClip] = []
        self._mixer_track_total: int | None = None
        file = OpenFile(lambda: self.project, self._report, self._sleep)
        self.live = Live(self.link, self.store, file, follow=self.learn_song_file, editor=self.editor,
                         unread=unread)
        # Channel mutes a solo or mute render could not confirm it set back, by index and
        # name: the next one sets them back first (audition.py, #309).
        self.unrestored_mutes: dict[tuple[int, str], bool] = {}

    def mailboxes(self) -> list[Path]:
        return mailbox_roots(self.link.controlled_pid())

    def _report(self) -> Heartbeat:
        """The one reading of the controlled FL's Bridge that every consumer uses."""
        return bridge_report(self.link.controlled_pid(), clock=self._clock)

    def song_changed(self) -> bool | None:
        """Whether FL has loaded a song, the Bridge in it, or itself again since this session bound them.
        None when FL does not say."""
        changed = self.link.song_changed(self.link.ask())  # first: it refuses an FL that was never chosen
        return self._another_bridge() or changed

    def _another_bridge(self) -> bool:
        heartbeat = self._report()
        return heartbeat_live(heartbeat) and self.transport.project_epoch not in (None, heartbeat.project_epoch)

    def stay_in_song(self) -> bool:
        """In a run, after its first fl call: whether FL has loaded its controller script again since the last look,
        in the same song. Raises when it has another song open. An FL that does not say is asked by the call itself."""
        if self._another_bridge():
            raise errors.another_song()
        said = self.link.ask()
        if (said is not None and self.link.is_bound(said)) or not self.link.song_changed(said):
            return False
        try:
            self.link.confirm_host()
        except errors.ToolError as exc:
            raise errors.another_song() from exc
        return True

    def _prove_song(self, hello: HelloEvent) -> None:
        """Raise unless the new controller that said ``hello`` is in the same song as the one before it. Only a
        Bridge already proved to be in that song can say so: one first seen now may be in the next song."""
        if self._proven is None:
            raise errors.another_song()
        self.confirm_song(self._proven[0], hello)

    def song_at_request(self) -> RunSong | errors.ToolError:
        """Before the kernel starts. Defer any refusal until the code actually uses FL."""
        try:
            pid = self.link.controlled_pid(require_unambiguous=True)
            epoch = self._ticking_epoch(bridge_report(pid, clock=self._clock))
            load = self.link.announced_controller(pid) if pid is not None and epoch is None else None
            return RunSong(pid, epoch, load)
        except errors.ToolError as exc:
            return exc

    @staticmethod
    def _ticking_epoch(heartbeat: Heartbeat) -> str | None:
        ticking = heartbeat_live(heartbeat) and heartbeat.age <= attach.TICKING_SECONDS
        return heartbeat.project_epoch if ticking else None

    def _ticking_song(self) -> str | None:
        """The epoch of the open song's Bridge, or None when none ticks. Asks FL nothing."""
        try:
            return self._ticking_epoch(self._report())
        except ProcessListUnreadable as exc:
            log.warning("%s", exc.message)
            return None

    def confirm_song(self, epoch: str, hello: HelloEvent) -> None:
        """Prove that the Bridge with ``epoch`` and the controller that said ``hello`` are in the same
        song, once for each pair. The last song's heartbeat outlives it, so it can sit beside the next
        song's controller. FL has unloaded the last song by the time that controller answers, so only a
        Bridge in the open song ticks after it."""
        if self._proven == (epoch, hello.controller_id):
            return
        seen = heartbeat = self._report()
        for _ in range(int(BRIDGE_HEARTBEAT_FRESH_SECONDS / attach.POLL_SECONDS)):
            if not heartbeat_live(heartbeat):
                break
            if heartbeat.project_epoch != epoch:
                raise errors.another_song()
            if heartbeat.at != seen.at and heartbeat.pid == hello.fl_pid:
                self._proven = (epoch, hello.controller_id)
                return
            self._sleep(attach.POLL_SECONDS)
            heartbeat = self._report()
        raise errors.lost_song()

    def follow_song(self, requested: RunSong | errors.ToolError | None) -> None:
        """At a run's first fl call, follow a change between runs but refuse one since the request."""
        if isinstance(requested, errors.ToolError):
            raise requested
        if requested is not None and requested.pid is None:
            self.link.wire()  # raises when a port is missing, which opening FL would not cure
            raise errors.fl_not_open()
        asked_in = requested.epoch if requested else None
        bound = self.transport.project_epoch
        changed = self._song_changed_once_loaded()
        if (changed and requested and asked_in is None and self._proven is not None
                and requested.controller_id == self.link.controller_id == self._proven[1]):
            # FL can pause the Bridge while reloading the script. Only the Bridge already
            # paired with the requested controller may prove continuity after the new hello.
            asked_in = self._proven[0]
        if asked_in is not None and self._ticking_song() not in (None, asked_in):
            raise errors.another_song()
        if changed and self._proven == (asked_in, self.link.controller_id):
            # A new controller beside the bound song: its script was reloaded, or the song was loaded
            # again and that Bridge's heartbeat is left over. Only a Bridge in the open song ticks now.
            self.link.confirm_host()  # refuses, and changes nothing
            changed = False
        unproven = bound not in (None, asked_in) and (self._proven is None or self._proven[0] != bound)
        if changed or unproven:
            log.info("FL Studio opened another song or restarted; this session follows it")
            last = self._report()
            self._left = last if last.project_epoch == (bound or self._file_epoch) else None
            self.link.reconnect()
            self.transport.release_project()
            self.store.restore({})
            self._start_song(None, unread=self.live.shown)
            # The new song's Bridge first reports within a second or two of loading.
            for _ in range(int(attach.TICKING_SECONDS / attach.POLL_SECONDS)):
                if self._reported_song() is not None:
                    break
                self._sleep(attach.POLL_SECONDS)
        if asked_in is not None:
            self.transport.bind_project(asked_in)
        # Even a read can reach the next song while the previous Bridge's last report is still fresh.
        if requested is not None:
            assert requested.pid is not None  # checked before looking for a change
            hello = self.link.confirm_request(requested.pid)
            if asked_in is not None:
                self.confirm_song(asked_in, hello)
            elif requested.controller_id is None:
                # A first reply identifies what is open now, even if FL switched songs while
                # the kernel started. Only a new request can use this load as its starting point.
                raise errors.SongIdentified()
            elif hello.controller_id != requested.controller_id:
                raise errors.another_song()
        self.learn_song_file()

    def _song_changed_once_loaded(self) -> bool | None:
        """``song_changed``, asked until FL says. FL is silent while it loads a song, and so is the Bridge.
        Beside a ticking Bridge it is the ports that are silent, and waiting longer would not help."""
        started = self._monotonic()
        while True:
            loading = not self.link.stopped_answering and self._ticking_song() is None
            changed = self.song_changed()
            waited = self._monotonic() - started
            if changed is not None or waited >= (LOADING_SECONDS if loading else LIVE_ANSWER_SECONDS):
                return changed
            self._sleep(attach.POLL_SECONDS)

    def _reported_song(self) -> Heartbeat | None:
        """The heartbeat of the Bridge in the open song, when it names the song and FL is not writing it. The
        last song's heartbeat outlives it, so neither an old one nor the last one of the song just left counts."""
        heartbeat = self._report()
        named = heartbeat_live(heartbeat) and None not in (heartbeat.project_file, heartbeat.saves)
        if not named or heartbeat.age > attach.TICKING_SECONDS or self._is_left(heartbeat):
            return None
        return heartbeat

    def _is_left(self, heartbeat: Heartbeat) -> bool:
        """Whether this is the last heartbeat of the song this session stopped following."""
        return self._left is not None and (heartbeat.project_epoch, heartbeat.at) == (
            self._left.project_epoch, self._left.at)

    def learn_song_file(self) -> None:
        """Take the open song's file from what FL is seen to have open, the only way a session gets one."""
        heartbeat = self._reported_song()
        if heartbeat is None or heartbeat.project_epoch is None:
            return
        name, saves = heartbeat.project_file, heartbeat.saves
        assert name is not None and saves is not None  # _reported_song
        found = songfile.shown(name, heartbeat.song_file)
        if (found, name) == (self.song_file, self._file_name):
            self._file_saves = saves
            return
        try:
            self.confirm_song(heartbeat.project_epoch, self.link.confirm_host())
        except errors.ToolError as exc:
            log.warning("FL did not answer while its song file was looked up: %s", exc.message)
            self.project, self.song_file, self._file_name = None, UNREPORTED, None  # the next edit or read asks again
            return
        if found.path != self.project:
            self.project = found.path
            if saves[1] == 0 or saves == self._file_saves:
                # Learned late, not saved since: this session's writes are newer than the file. After a save
                # they are of an older one, so the file answers for them (notes.newer_save).
                revision = self.live.file.revision()
                self.store.restore({
                    target: (saved or revision, notes) for target, (saved, notes) in self.store.snapshot().items()
                })
        self.song_file, self._file_name = found, name
        self._file_epoch, self._file_saves = heartbeat.project_epoch, saves

    def is_song(self, key: str) -> bool:
        """Whether the open song is the one that Doctor gave this key for."""
        try:
            heartbeat = self._report()
            self.link.confirm_host()
        except errors.ToolError as exc:
            log.info("the open song could not be identified: %s", exc.message)
            return False
        return heartbeat_live(heartbeat) and self.link.project_session(heartbeat.pid, heartbeat.project_epoch) == key

    def is_host_file(self) -> bool:
        """Whether the song's file is the one this session's app means, however each spells it."""
        try:
            return self.project is not None and self.host_file is not None and self.project.samefile(self.host_file)
        except OSError:  # one of them is gone
            return False

    @property
    def control(self) -> ControlCarrier | None:
        return self.link.control

    @control.setter
    def control(self, value: ControlCarrier | None) -> None:
        self.link.control = value

    def bridge_problem(self) -> str | None:
        """Why the Bridge cannot take a command now, for the log; None when it is live and
        passes the breaker's check."""
        heartbeat = self._report()
        if not heartbeat_live(heartbeat):
            return "no live Bridge (bridge_heartbeat.txt missing, stale, or incompatible)"
        if not self.breaker.admit(heartbeat.at):
            return "the Bridge is loaded but failed its check"
        return None

    def prewarm(self) -> None:
        """Prime only the Bridge breaker. Channel selection is per operation,
        so sampling MIDI here just races port attachment and discards the answer."""
        self.bridge_problem()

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
        self.editor.release()

    def _run_audio_stream_lifecycle(self) -> None:
        while not self._audio_stream_stop.wait(_AUDIO_STREAM_POLL_SECONDS):
            try:
                self._audio_stream_pass()
            except errors.ToolError as exc:  # the next poll tries again
                log.warning("live audio stream: %s", exc.message)

    def _audio_stream_pass(self) -> None:
        """One lifecycle poll: drop a replaced Bridge's endpoint, then start one for a live Bridge."""
        heartbeat = self._report()
        pid = heartbeat.pid
        if self._audio_endpoint is not None and pid != self._audio_bridge_pid:
            self._stop_audio_stream(send_stop=False)
        live = pid is not None and heartbeat.age <= 10.0 and heartbeat.handshake_ok
        if live and self._audio_endpoint is None:
            self._start_audio_stream(pid)

    def _start_audio_stream(self, pid: int) -> None:
        root = self.session_spool_root
        if root is None:
            return
        endpoint = AudioEndpoint(root)
        try:
            endpoint.start()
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

    # -- notes ----------------------------------------------------------------

    def write_notes(
        self, target: Target, notes: list[EditedNote | Note], mode: NoteWriteMode,
        check: RollCheck = RollCheck(),
    ) -> WriteResult:
        with self._write_guard("write_notes", bridge=True):
            return self._write_roll(target, notes, mode, check)

    def _check_roll(self, target: Target, check: RollCheck, call: str) -> None:
        if check.pattern and arrangement.check_pattern(self, check.pattern) != target.pattern:
            raise errors.invalid_argument(call, "select the intended pattern again")
        if check.channel and controls.channel_index(self, check.channel) != target.channel:
            raise errors.invalid_argument(call, "select the intended channel again")

    def _write_roll(
        self, target: Target, notes: list[EditedNote | Note], mode: NoteWriteMode, check: RollCheck
    ) -> WriteResult:
        """One roll's write, inside the caller's write guard."""
        self._check_roll(target, check, "Track.write")
        # A replacement is refused if the user changed the roll since the caller read or wrote it.
        changed = mode == "merge" and self.note_writer.changed(target)
        track = check.channel.name if check.channel else self.track_name(target.channel)
        seen = self.seen.notes(target)
        merge_ppq = self.note_writer.ppq() if mode == "merge" else None
        after = self.note_writer.write(
            target, notes, mode, channel=check.channel, seen=seen, expected_revision=check.revision
        )
        if after is not None and not changed:
            known = after if merge_ppq is None else note_ops.seen_after_merge(seen or [], notes, after, merge_ppq)
            self.seen = self.seen.read(target.pattern, target.channel, {(target.pattern, target.channel): known})
        return self._write_result(track, target, mode, len(notes), after)

    def check_overwrites(self) -> None:
        """Refuse a change of several rolls that FL could not finish (notes.py ``require_saves``)."""
        with self._write_guard("check_overwrites", bridge=True):
            note_ops.require_saves(self, "none of these rolls was replaced")

    def read_song(self) -> flp.FlpProject | SongFile:
        """The open song's file parsed, or why it cannot be read: THE one way to read it. Only the file FL has
        open, as FL read or wrote it, says anything of the song."""
        if self.project is None:
            return self.song_file
        read = songfile.read(self.project)
        return read if self.live.file.is_open() else songfile.NOT_SHOWN

    def song(self, what: str = "its layout and notes") -> flp.FlpProject:
        """``read_song``, raising the reason and naming ``what`` is therefore unknown, so a failed
        read is never an empty song."""
        if self.project is not None and not self.live.file.is_open():
            self.look()  # FL may have saved the song since the last look
        read = self.read_song()
        if isinstance(read, SongFile):
            raise errors.NotePlaneUnavailable(
                f"{read.why}, so {what} are unknown.", fix=read.fix, retryable=read.action == "wait"
            )
        return read

    def read_notes(self, target: Target, check: RollCheck = RollCheck()) -> list[Note]:
        self._ready_notes()
        notes = note_ops.read_notes(self, target)
        self._check_roll(target, check, "Track.notes")
        self.seen = self.seen.read(target.pattern, target.channel, {(target.pattern, target.channel): notes})
        return notes

    def all_notes(self, project: flp.FlpProject | None = None) -> dict[tuple[int, int], list[Note]]:
        if project is None:
            self.look()
        return note_ops.all_notes(self, project)

    def _require_note_path(self) -> None:
        """Notes need a live Bridge that passes its check; the write guard has already added a missing one."""
        problem = self.bridge_problem()
        if problem is None:
            return
        log.warning("note write refused: %s", problem)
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
        with self._write_guard("render_wav", bridge=True, edits=False):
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
        with self._write_guard("render_wav", bridge=True, edits=False):
            return controls.render_stems(self, output, by, start_bar=start_bar, bars=bars, channels=channels)

    def save_project(self) -> None:
        # The Bridge names the open song. A Trial cannot save, so it gets none added for this.
        with self._write_guard("save_project", bridge=self.fl_license is not FLLicense.TRIAL, edits=False):
            note_ops.save_song(self)

    def require_saved(self) -> SavedSong:
        """The file FL has open, which holds everything FL has; raises otherwise. Without the write guard,
        which can add a Bridge."""
        if not self._write_lock.acquire(blocking=False):
            raise errors.concurrent_write("require_saved")
        try:
            self._require_write_host("require_saved")
            return note_ops.require_saved(self)
        finally:
            self._write_lock.release()

    def set_channel_levels(
        self,
        channel: ChannelTarget,
        *,
        volume: float | None = None,
        pan: float | None = None,
        pitch_semitones: int | None = None,
    ) -> ChannelLevels:
        with self._write_guard("set_channel_levels"):
            return controls.set_channel_levels(
                self, controls.channel_index(self, channel), volume=volume, pan=pan, pitch_semitones=pitch_semitones
            )

    def plugin_params(
        self,
        channel: ChannelTarget,
        *,
        query: str | None = None,
        limit: int = controls.PLUGIN_PARAMS_DEFAULT_LIMIT,
    ) -> list[PluginParam]:
        return controls.plugin_params(self, controls.channel_index(self, channel), query=query, limit=limit)

    def set_plugin_param(self, channel: ChannelTarget, param: int | str, value: float | str) -> PluginParam:
        with self._write_guard("set_plugin_param"):
            return controls.set_plugin_param(self, channel, param, value)

    def effect(self, mixer_track: int, slot: int) -> MixerEffect:
        """The effect in one mixer slot, as FL has it now (routing.effect)."""
        return routing.effect(self, "MixerTrack.effect", mixer_track, slot)

    def effect_params(
        self, effect: MixerEffect, *, query: str | None = None, limit: int = controls.PLUGIN_PARAMS_DEFAULT_LIMIT
    ) -> list[PluginParam]:
        routing.require_effect(self, effect)
        return controls.plugin_params(self, effect.mixer_track, slot=effect.slot, query=query, limit=limit)

    def set_effect_param(self, effect: MixerEffect, param: int | str, value: float | str) -> PluginParam:
        with self._write_guard("set_effect_param"):
            routing.require_effect(self, effect)
            return controls.set_plugin_param(self, effect, param, value)

    # -- routing, presets and stock sounds --------------------------------------

    def route_channel(self, channel: ChannelTarget, mixer_track: int) -> ChannelRoute:
        with self._write_guard("route_channel"):
            return routing.route_channel(self, controls.channel_index(self, channel), mixer_track)

    def set_send(self, source: int, target: int, *, on: bool = True, level: float | None = None) -> MixerSend:
        with self._write_guard("set_send"):
            return routing.set_send(self, source, target, on=on, level=level)

    def set_mixer_levels(self, track: int, *, volume: float | None = None, pan: float | None = None) -> MixerLevels:
        with self._write_guard("set_mixer_levels"):
            return routing.set_mixer_levels(self, track, volume=volume, pan=pan)

    def new_pattern(self, name: str, copy_of: PatternTarget | None = None) -> PatternInfo:
        with self._write_guard("new_pattern"):
            source = None if copy_of is None else self.pattern(copy_of)
            return arrangement.new_pattern(self, name, source)

    def pattern(self, pattern: PatternTarget) -> PatternInfo:
        """One pattern by number, exact name or a unique part of its name, read live."""
        return arrangement.pattern_info(self, arrangement.resolve_pattern(self, "fl.pattern", pattern))

    def clear_pattern(self, pattern: PatternTarget) -> list[WriteResult]:
        """Clear the notes of every track that has notes in ``pattern``, one track at a time.
        Never FL's patterns.clearPattern: it opens a modal confirm and FL stops answering
        until someone closes it (live, FL 2026, 2026-12-03)."""
        number = arrangement.resolve_pattern(self, "Pattern.clear", pattern)
        self._ready_notes()
        rolls = {c: notes for (_, c), notes in sorted(note_ops.all_notes(self, patterns={number}).items()) if notes}
        cleared = []
        with self._write_guard("clear_pattern", bridge=True):
            if len(rolls) > 1:
                note_ops.require_saves(self, f"pattern {number} was not cleared")
            for channel, notes in rolls.items():
                target = Target(pattern=number, channel=channel)
                try:
                    check = RollCheck(pattern if isinstance(pattern, PatternInfo) else None, revision=roll_revision(notes))
                    cleared.append(self._write_roll(target, [], "replace", check))
                except errors.ToolError as exc:
                    if not cleared:
                        raise
                    raise errors.ToolError(
                        exc.category,
                        f"Cleared {len(cleared)} of {len(rolls)} rolls in pattern {number} before stopping "
                        f"at channel {channel}. {exc.message}",
                        f"Read fl.pattern({number}).notes() before deciding which rolls still need clearing.",
                        candidates=exc.candidates,
                    ) from exc
        return cleared

    def rename_pattern(self, pattern: PatternTarget, name: str) -> PatternInfo:
        with self._write_guard("rename_pattern"):
            return arrangement.rename_pattern(
                self, arrangement.resolve_pattern(self, "Pattern.rename", pattern), name
            )

    def check_placement(self) -> None:
        """Check that FL can record a clip without waiting for a modal question."""
        arrangement.require_record_question_off(self.link.confirm_host().fl_version)

    def place(self, pattern: PatternTarget, bars: list[int]) -> list[PlacedClip]:
        with self._write_guard("place"):
            return arrangement.place(self, pattern, bars)

    def automate(
        self,
        points: list[AutomationPoint],
        bar: int,
        pattern: PatternTarget,
        param: int | str,
        channel: ChannelTarget | None = None,
        mixer_track: int | None = None,
        slot: int | None = None,
    ) -> AutomationTake:
        with self._write_guard("automate"):
            return arrangement.automate(self, points, bar, pattern, param, channel, mixer_track, slot)

    def first_clip_beat(self, pattern: int) -> tuple[float | None, str | None]:
        """Where the pattern's first clip that this session knows of starts, in beats (None when
        it knows of none), and why the song's own clips could not be checked (None when they were)."""
        starts = [start for c, start in self._placed if c.pattern == pattern]
        unchecked = None
        try:
            clips = scene.clips_from_project(note_ops.current_song(self, "the song's own clips"))
            starts += [c.start_beat for c in clips if c.pattern == pattern]
        except errors.NotePlaneUnavailable as exc:
            unchecked = exc.message
        if pending := [c.bar for c, _ in self.unconfirmed_clips() if c.pattern == pattern]:
            note = f"A clip of it at bar {min(pending)} was never confirmed."
            unchecked = note if unchecked is None else f"{unchecked} {note}"
        return (min(starts) if starts else None), unchecked

    def expect_clip(self, clip: PlacedClip, start: float) -> None:
        """FL is about to record ``clip``: unknown from here until it is seen to play (``record_clip``)."""
        if all((c.pattern, c.bar) != (clip.pattern, clip.bar) for c, _ in self.unconfirmed_clips()):
            self._unconfirmed.append((clip, start, self.live.file.revision()))

    def unexpect_clip(self, clip: PlacedClip) -> None:
        """FL recorded nothing, so it added no ``clip``."""
        self._unconfirmed = [entry for entry in self._unconfirmed if entry[0] is not clip]

    def unconfirmed_clips(self) -> list[tuple[PlacedClip, float]]:
        """The clips nobody can tell are there, each with its start in beats: a file FL saved since
        says which of them are."""
        if not self._unconfirmed:
            return []
        newer = note_ops.newer_save(self)
        return [(clip, start) for clip, start, before in self._unconfirmed if newer in (None, before)]

    def record_clip(self, clip: PlacedClip, start: float) -> None:
        self._unconfirmed = [e for e in self._unconfirmed if (e[0].pattern, e[0].bar) != (clip.pattern, clip.bar)]
        self._placed.append((clip, start))

    def record_audio_clip(self, clip: PlaylistClip) -> None:
        self._audio_clips.append(clip)

    def copy_pattern_notes(self, source: int, dest: int) -> None:
        """A pattern FL copied reads as the source's notes: record them for the copy."""
        try:
            rolls = note_ops.all_notes(self, patterns={source})
        except errors.NotePlaneUnavailable:
            rolls = note_ops.readable_notes(self, source)
            self.live.missed()  # FL copied notes nobody here can read
        else:
            self.live.empty.add(dest)  # every note of the copy is known
        for (_, channel), notes in rolls.items():
            if notes:
                self.store.record_write(
                    Target(pattern=dest, channel=channel), [], notes, "replace", "live", 0,
                    revision=self.live.file.revision(),
                )
        self.seen = self.seen.copied(source, dest)

    def presets(self, channel: ChannelTarget) -> list[str]:
        return preset_ops.presets(self, controls.channel_index(self, channel))

    def set_preset(self, channel: ChannelTarget, preset: int | str) -> ChannelPreset:
        with self._write_guard("set_preset"):
            return preset_ops.set_preset(self, channel, preset)

    def load_sound(self, channel: ChannelTarget, sound: str, kind: LoadKind) -> ChannelSound:
        with self._write_guard("load_sound", bridge=True):
            return loading.load_sound(self, channel, sound, kind)

    def load_audio(self, channel: ChannelTarget, name: str, audio: AudioBytes) -> ChannelSound:
        """Load an audio file's bytes (``name`` is its file name) into a sampler channel."""
        with self._write_guard("load_sound", bridge=True):
            return loading.load_audio(self, channel, name, audio)

    def add_channel(self, sound: str, audio: AudioBytes | None = None) -> ChannelSound:
        """Add a channel for a library sound, or for an audio file's bytes (``sound`` is its file name)."""
        with self._write_guard("add_channel", bridge=True):
            return loading.add_channel(self, sound, audio)

    def place_sound(self, sound: str, bars: list[int]) -> list[PlaylistClip]:
        with self._write_guard("place_sound", bridge=True):
            return loading.place_sound(self, sound, bars)

    def place_audio(self, name: str, audio: AudioBytes, bars: list[int]) -> list[PlaylistClip]:
        """Add an audio file's bytes (``name`` is its file name) to the playlist at each of ``bars``."""
        with self._write_guard("place_sound", bridge=True):
            return loading.place_audio(self, name, audio, bars)

    def audition(self, preset: str, output: Path, notes: list[Note] | None = None) -> Audition:
        """Play an instrument preset alone on the Audition channel and record it (preview.py)."""
        with self._write_guard("audition", bridge=True):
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

        self._ready_notes()
        return project_refs(self.song("its samples"), self._library())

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
        with self._write_guard("check", edits=False):
            return check_mod.check(self, start_bar, bars, sleep=self._sleep)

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
        self._ready_notes()
        return self._playlist_from_rows(scene.clips_from_project(self.song()))

    def _playlist_from_rows(self, rows: list[scene.ClipRow]) -> list[PlaylistClip]:
        opened = [
            PlaylistClip(
                track=c.track, start=c.start_beat, length=c.length_beats, pattern=c.pattern, channel=c.channel,
                arrangement=c.arrangement,
            )
            for c in rows
        ]

        def key(clip: PlaylistClip) -> tuple[int | None, int | None, float]:
            return clip.pattern, clip.channel, clip.start

        saved: dict[tuple[int | None, int | None, float], list[PlaylistClip]] = {}
        for clip in opened:
            saved.setdefault(key(clip), []).append(clip)
        added = [
            PlaylistClip(
                track=c.track, start=start, length=c.beats, pattern=c.pattern,
                arrangement=None,
            )
            for c, start in self._placed
        ]
        added.extend(self._audio_clips)
        # Each saved row accounts for one placement. Match known locations
        # before the ones FL did not report. Keep saved rows intact.
        matched = set()
        for i in sorted(range(len(added)), key=lambda i: (added[i].track is None, added[i].arrangement is None)):
            clip = added[i]
            candidates = saved.get(key(clip), [])
            for row in candidates:
                if clip.track in (None, row.track) and clip.arrangement in (None, row.arrangement):
                    candidates.remove(row)
                    matched.add(i)
                    break
        unconfirmed = [
            PlaylistClip(
                track=None, start=start, length=c.beats, pattern=c.pattern,
                arrangement=None, confirmed=False,
            )
            for c, start in self.unconfirmed_clips()
        ]
        return opened + [clip for i, clip in enumerate(added) if i not in matched] + unconfirmed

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
        self._ready_notes()
        snap = self.snapshot()
        project_state = note_ops.current_song(self, "its layout and notes")
        channels = state.named_channels(snap.channels)
        guide = self.project_guide([c.name for c in channels])
        clips = self._playlist_from_rows(scene.clips_from_project(project_state))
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
        self._ready_notes()
        rolls = note_ops.all_notes(self, patterns=None if patterns is None else set(patterns), channel=channel)
        for pattern in [None] if patterns is None else patterns:
            self.seen = self.seen.read(
                pattern, channel, {(p, c): notes for (p, c), notes in rolls.items() if pattern in (None, p)}
            )
        return [(p, c, notes) for (p, c), notes in sorted(rolls.items()) if notes]

    def need_song_file(self) -> None:
        """A read that only the song's file can answer: a song without the Bridge gets it, as for
        an edit, because only the Bridge can say which file is open."""
        if self.project is None and self._file_name is None:
            with self._write_guard("read_song", bridge=True, edits=False):
                pass

    def _ready_notes(self) -> None:
        """Before notes are read: find the song's file, and see whether FL has changed since."""
        self.need_song_file()
        self.look()

    def look(self) -> None:
        """See whether FL has changed. An fl call that is running looked when it began."""
        if self._write_lock.acquire(blocking=False):
            try:
                self.live.sync()
            finally:
                self._write_lock.release()

    def live_channels(self) -> list[Channel]:
        """FL's channels now, each with what the project's notes say it is for."""
        return state.described(self, self.snapshot().channels)

    def project_guide(self, names: list[str]) -> flp.ProjectGuide:
        return state.project_guide(self, names)

    def connect(self) -> DoctorReport:
        """Put the Bridge in the open song when it lacks one, then report like ``doctor``."""
        try:
            spool.spool_roots()  # Refuse conflicting settings even before a PID is known.
            try:
                attach.ensure_bridge(self, recycle_limit=state.DOCTOR_RECYCLE_SECONDS)
            finally:
                self.hand_back()
        except InvalidPreferences as exc:
            return state.invalid_preferences(exc)
        except errors.ToolError as exc:
            report = self.doctor()
            if report.control_plane.connected and not report.note_plane.connected:
                report.note_plane.detail, report.note_plane.fix = exc.message, exc.fix
            return report
        return self.doctor()

    def doctor(self) -> DoctorReport:
        return state.doctor(self, clock=self._clock)

    # -- internals shared by the sibling modules ------------------------------

    @property
    def fl_license(self) -> FLLicense:
        """The save policy. An observed Trial overrides even an explicit licensed setting."""
        return FLLicense.TRIAL if self.link.trial_observed else self._configured_license

    def _ensure_hello(self) -> HelloEvent | None:
        return self.link.hello()

    def take_control(self, action: str) -> None:
        """Before anything that changes FL: have it run this engine's edits and no other's, or raise with nothing
        changed."""
        self.editor.take(self.link.controlled_pid() or self.link.settled_host().fl_pid, action)
        goes_on = self.link.holds(self.editor.number)
        hello = None if goes_on else self.link.settled_host()
        if hello is not None:
            self.editor.take(hello.fl_pid, action)
        if (pid := self.link.controlled_pid()) is None or attach.still_adding(self, pid):  # this engine's own too
            raise errors.bridge_not_shown()
        # Its own last save can take a while in a large song. Another's is not waited for.
        if controls.still_saving(self, pid, SLOW_SAVE_DELAYS if goes_on else (0.0,)):
            raise errors.save_not_made()
        if hello is None:
            return
        try:
            self.link.set_hold(hello.hold, self.editor.number)
        except errors.ToolError as exc:
            raise errors.editor_unknown(action) from exc

    def hand_back(self) -> bool | None:
        """Let another engine edit. The answer is ``Live.changed_in_message``'s. FL runs no more edits of this one
        once it says so. When it does not, the number it still has tells the next engine and Doctor to ask it."""
        changed = None
        try:
            if self.link.hold is not None and (said := self.link.ask()) is not None and self.link.is_bound(said):
                if (pid := self.link.controlled_pid()) is not None:
                    controls.still_saving(self, pid, SLOW_SAVE_DELAYS)  # only this song's Bridge can show it
                changed = self.live.changed_in_message()
                self.link.set_hold(self.link.hold, None)
        except errors.ToolError as exc:
            log.warning("FL did not confirm that the edits are over: %s", exc.message)
        finally:
            self.link.hold = None
            self.editor.release()
        return changed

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

    def _require_write_host(self, action: str) -> None:
        # Observe the Bridge BEFORE the controller. A load between these two reads
        # invalidates the controller ID or the Bridge epoch at native dispatch.
        heartbeat = self._report()
        epoch = heartbeat.project_epoch if heartbeat_live(heartbeat) else None
        if epoch is not None:
            self.transport.bind_project(epoch)
        elif self.transport.project_epoch is not None:
            raise errors.lost_song()
        hello = self.link.settled_host()
        reported = heartbeat.pid == hello.fl_pid
        if reported and heartbeat.another_release:
            raise errors.bridge_from_another_release(action)
        if reported and not heartbeat.handshake_ok:
            raise errors.ToolError(
                "note_plane_unavailable",
                f"FL MCP has not passed its check of this FL Studio, so '{action}' was not run.",
                "Let FL Studio finish loading and retry. If it repeats, update FL Studio Agent "
                "and report your FL Studio version.",
            )
        if epoch is not None:
            self.confirm_song(epoch, hello)
        if self._file_name is None:
            self.learn_song_file()

    @contextmanager
    def _write_guard(self, action: str, *, bridge: bool = False, edits: bool = True) -> Iterator[None]:
        """One write at a time, by the one engine with the hold, on the confirmed song. ``bridge``: the call needs the
        Bridge. A missing one is added first. ``edits``: it changes the song for good, so not over a change the
        model has not read."""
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
            added = False
            if bridge or self.transport.project_epoch is not None:
                added = attach.ensure_bridge(self, edit=action if edits else None)
            # Check after any lock wait, before the first look at FL.
            self._require_write_host(action)
            self.take_control(action)
            self.live.look()
            if edits:
                self.live.may_edit(f"{'fl added its Bridge to the song. ' if added else ''}{action} was not run.")
            self.sent += 1
            yield
            self.live.ran()
        finally:
            with self._write_state_lock:
                self._write_action = None
            self._write_lock.release()
