"""The single seam every lane codes against. Every type is FIRM:
unions resolve at construction, invariants live in the fields, and a dict
exists only at the MCP boundary via ``.model_dump()``.

This file is IMPLEMENTED, not a stub - it is the contract the lanes share.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, NamedTuple, TypedDict, TypeGuard

from pydantic import (
    BaseModel,
    Field,
    PlainSerializer,
    PlainValidator,
    PrivateAttr,
    StrictInt,
    field_validator,
    model_validator,
)

from fl_mcp import __version__
from fl_mcp.clock import now
from fl_mcp.pitch import parse_key

if TYPE_CHECKING:
    from flpkit.formats.notes import Note as NoteRecord

SCHEMA_VERSION = 2
# What a song-changing Bridge command means, and the ``proto=`` a Bridge reports. Raise it with
# ``kMutationProto`` when that meaning changes: an older half then refuses instead of editing wrongly.
# 5: add_notes only adds, load_in_channel carries a whole roll to replace or clear one, and every
# Bridge file is in <FLMCP>/<FL process id>/. 6: an edit runs only when the controller script asks for
# it by its text's hash, on the target the script has just checked, and a score names its bytes' hash.
# 7: the Bridge counts FL's saves, which the script needs before it overwrites notes.
BRIDGE_PROTO = 7
# The first release that speaks BRIDGE_PROTO; an engine pinned below it cannot work with this Bridge.
# Raise the two together (fl/client_pins.py reads it).
BRIDGE_PROTO_SINCE = "0.1.53"

NoteWriteMode = Literal["merge", "replace"]  # THE mode type - validated once, at a boundary




class LocalAudioPath(str):
    """A workspace audio file path carried across the kernel wire without base64."""


def _audio_bytes(value: object) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, Path):
        return LocalAudioPath(value)  # type: ignore[return-value]
    if isinstance(value, dict) and set(value) == {"path"} and isinstance(value["path"], str) and value["path"]:
        return LocalAudioPath(value["path"])  # type: ignore[return-value]
    if isinstance(value, str):
        try:
            return base64.b64decode(value, validate=True)
        except binascii.Error as exc:
            raise ValueError("audio must be base64") from exc
    raise ValueError("audio must be bytes")


def _serialize_audio(value: bytes | LocalAudioPath) -> str | dict[str, str]:
    if isinstance(value, LocalAudioPath):
        return {"path": str(value)}
    return base64.b64encode(value).decode("ascii")


# An audio file's bytes, carried as base64 or a confined workspace path in JSON (the run kernel's wire) and as bytes in Python.
AudioBytes = Annotated[
    bytes,
    PlainValidator(_audio_bytes),
    PlainSerializer(_serialize_audio, when_used="json"),
]

class NoteSource(NamedTuple):
    pattern: int
    channel: int
    index: int
    original: Note
    revision: str


class Note(BaseModel):
    """One note: ``key`` a MIDI number (C4 = 60 = middle C; a name such as "F#3" is
    accepted), ``start`` and ``length`` in beats from the pattern's start, ``velocity``
    0..1, ``pan`` 0..1 (0.5 is the centre) and ``color`` FL's note color group 0..15.

    Arguments go by position or name in that order, so ``Note(60, 0, 1, 0.8)`` and
    ``Note(key="C4", start=0, length=1, velocity=0.8)`` are the same note.
    """

    key: int = Field(ge=0, le=127)
    start: float = Field(ge=0)  # beats from pattern start
    # beats; 0 is FL's own step note (a step-sequencer hit plays its sample through):
    # FL's demos and users' projects are full of them (flpkit 8b65d9a), and reads must
    # return them as FL has them. A merge writes a 0 as one tick.
    length: float = Field(ge=0, le=1024)
    velocity: float = Field(default=0.8, ge=0, le=1)
    pan: float = Field(default=0.5, ge=0, le=1)
    color: int = Field(default=0, ge=0, le=15)

    # Local to the SDK. A copy (including theory.transpose) carries its source
    # through edits, without adding a field to read results or action logs.
    _source: NoteSource | None = PrivateAttr(default=None)
    # Local to the server: FL's whole record of a note it read (flp.tool_note), which a
    # replace writes back. None: a new note, which gets FL's defaults.
    _record: NoteRecord | None = PrivateAttr(default=None)

    def __eq__(self, other: object) -> bool:
        # Compare musical fields, independent of the original roll or write metadata.
        return isinstance(other, Note) and all(getattr(self, k) == getattr(other, k) for k in Note.model_fields)

    def __init__(self, /, *args: Any, **fields: Any) -> None:
        # Models write Note(60, 0, 1, 0.8) first; pydantic alone takes names only.
        order = tuple(type(self).model_fields)
        if len(args) > len(order):
            raise TypeError(f"Note takes at most {len(order)} positional arguments ({', '.join(order)}), got {len(args)}")
        for name, value in zip(order, args, strict=False):
            if name in fields:
                raise TypeError(f"Note got {name} both by position and by name")
            fields[name] = value
        super().__init__(**fields)

    @field_validator("key", mode="before")
    @classmethod
    def _resolve_key(cls, value: object) -> int:
        return parse_key(value)

    def canonical(self) -> dict[str, Any]:
        """Normalized form; the only basis for hashing and the action log."""
        return {
            "key": self.key,
            "start": round(self.start, 6),
            "length": round(self.length, 6),
            "velocity": round(self.velocity, 4),
            "pan": round(self.pan, 4),
            "color": self.color,
        }


class EditedNote(Note):
    """On a replace call only, identify the original record in this same roll."""

    index: int = Field(ge=0)
    original: Note


# One occupied piano roll on the kernel wire, in (pattern, channel) order.
PianoRoll = tuple[int, int, list[Note]]


class Target(BaseModel):
    """A pattern/channel coordinate. Firmly ints: channel names and the
    "current" default are resolved AT THE TOOL BOUNDARY (server/sdk), never
    carried as a union or a -1 sentinel into the core."""

    pattern: int = Field(ge=1)
    channel: int = Field(ge=0)


class SavedSong(TypedDict):
    """The file FL has open, at a moment when it held everything FL had."""

    saved: Literal[True]
    path: str  # absolute
    size: int
    modified_ns: int


class NoteMove(BaseModel):
    """A note paired across a diff as dragged rather than delete+insert."""

    from_: Note = Field(alias="from")
    to: Note
    confidence: float = Field(gt=0, le=1)

    model_config = {"populate_by_name": True}


class NoteDelta(BaseModel):
    """The structured change one write made - the unit of history."""

    added: list[Note] = Field(default_factory=list)
    removed: list[Note] = Field(default_factory=list)
    moved: list[NoteMove] = Field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.added or self.removed or self.moved)


class RenderSpan(BaseModel):
    """How long a render played, read from FL live just before the recording.

    ``source`` is what FL plays in its current loop mode: the playlist
    (``"song"``) or the selected pattern (``"pattern"``, numbered by
    ``pattern``). The render played ``beats`` beats, ``bars`` bars from bar
    ``start_bar`` (``start_beat`` beats in), at ``tempo_bpm``, FL's live tempo. ``seconds`` is the
    time played; the capture adds a 0.5 s tail after it. The tempo is the one
    at render time, so a song that automates its tempo is captured at that
    tempo's length.
    """

    source: Literal["song", "pattern"]
    pattern: int | None = None
    start_bar: int = Field(default=1, ge=1)
    bars: int = Field(ge=1)
    start_beat: float = Field(default=0, ge=0)
    beats: float = Field(gt=0)
    tempo_bpm: float = Field(gt=0)
    seconds: float = Field(gt=0)


class RenderReceipt(BaseModel):
    """What render_wav confirmed: the verified Bridge capture, the live span it recorded,
    and the channels soloed or muted for it."""

    path: Path
    span: RenderSpan
    solo: list[int] = Field(default_factory=list)
    mute: list[int] = Field(default_factory=list)
    # Nothing in it reached the -70 LUFS gate (audio.SILENCE_LUFS): what a range, a solo or
    # a stem may record, and the model should know before measuring it.
    silent: bool = False


class StemsReceipt(BaseModel):
    """What render_stems confirmed: one verified render per stem, and the channels it
    ``skipped`` because they have no notes (or audio clip) in the bars it played."""

    stems: list[RenderReceipt]
    skipped: list[int] = Field(default_factory=list)


class WriteResult(BaseModel):
    """What one note write left in FL: the result of Track.write and Pattern.clear.

    FL acknowledged the edit. A licensed FL then saved the song, and the notes were
    read back from its file, unless FL was not seen to write the file it has open.
    ``total`` is how many notes the track's pattern holds after the write. It is None
    only for a merge onto a track whose earlier notes fl could not read. A write that
    FL refused or did not acknowledge raises instead of returning this.
    """

    wrote: int = Field(ge=0)  # notes this call wrote; 0 for a clear
    track: str
    pattern: int = Field(ge=1)
    mode: NoteWriteMode
    total: int | None = Field(ge=0)  # notes on this track in this pattern now


# A check plays a short span; past this a render is the right tool.
CHECK_MAX_BARS = 8


class ChannelCheck(BaseModel):
    """Whether one channel made sound during fl.meters(), from FL's mixer meters.

    ``sounded`` is None only when the channel plays straight into the master,
    where its sound cannot be told apart from the rest of the mix.
    ``peak_dbfs`` is the loudest level its mixer track reached (None: silence,
    or not measurable on its own).
    ``reason`` says why it was silent when FL shows why, or how it was measured.
    """

    channel: int
    name: str
    sounded: bool | None
    peak_dbfs: float | None
    mixer_track: int
    reason: str | None = None


class CheckResult(BaseModel):
    """What fl.meters() heard: each channel, the master's peak, and a summary line."""

    start_bar: int
    bars: int
    seconds: float
    master_peak_dbfs: float | None
    channels: list[ChannelCheck]
    summary: str


class AudioReport(BaseModel):
    """Acoustic measurements of one render, audio file or library sample, from fl.analyze.

    ``silent`` is True when the audio has no frames, stays at or below -70.0 LUFS, or has
    peak amplitude below 1e-4; level, correlation and spectrum fields are None (``{}`` for
    ``bands``) when silent, and ``integrated_lufs`` is also None when the audio is shorter
    than 0.4 s (one ITU-R BS.1770 gating block). ``true_peak_dbtp`` is the 4x-oversampled
    peak in dBTP, ``peak_at`` its time in seconds from the start of this recording,
    ``clipped_samples`` counts raw or 4x-oversampled frames at or above 1.0,
    and ``crest_db`` is ``true_peak_dbtp`` minus RMS in dBFS. ``stereo_correlation`` and
    ``low_mono_correlation`` (below 120 Hz) are -1..1 on stereo audio and None on mono.
    ``bands`` holds energy shares summing to 1.0 across ``sub`` (0..60 Hz), ``bass``
    (60..150 Hz), ``low_mid`` (150..500 Hz), ``mid`` (500..2000 Hz), ``high_mid``
    (2000..6000 Hz) and ``high`` (6000 Hz..Nyquist). ``bars`` is per-bar K-weighted
    loudness in LUFS (None on a silent bar) for each four-beat bar when ``tempo`` is
    known, else None.
    """

    seconds: float = Field(ge=0)
    sample_rate: int = Field(gt=0)
    channels: int = Field(ge=1)
    silent: bool
    integrated_lufs: float | None = None
    true_peak_dbtp: float | None = None
    peak_at: float | None = None
    clipped_samples: int = Field(default=0, ge=0)
    crest_db: float | None = None
    stereo_correlation: float | None = None
    low_mono_correlation: float | None = None
    bands: dict[str, float] = Field(default_factory=dict)
    bars: list[float | None] | None = None

    def __str__(self) -> str:
        meta = f"{self.seconds:.2f} s ({self.sample_rate} Hz, {self.channels} ch)"
        if self.silent:
            head = ["silent", meta]
            if self.clipped_samples:
                head.insert(1, f"{self.clipped_samples} clipped")
            sections = [", ".join(head)]
        else:
            head = []
            if self.integrated_lufs is not None:
                head.append(f"{self.integrated_lufs:.1f} LUFS")
            if self.true_peak_dbtp is not None:
                where = "" if self.peak_at is None else f" at {self.peak_at:.3f}s"
                head.append(f"peak {self.true_peak_dbtp:.1f} dBTP{where}")
            if self.clipped_samples:
                head.append(f"{self.clipped_samples} clipped")
            if self.crest_db is not None:
                head.append(f"crest {self.crest_db:.1f} dB")
            if self.stereo_correlation is not None:
                low = "" if self.low_mono_correlation is None else f" (low {self.low_mono_correlation:.2f})"
                head.append(f"corr {self.stereo_correlation:.2f}{low}")
            head.append(meta)
            sections = [", ".join(head)]
            if self.bands:
                sections.append("bands " + ", ".join(f"{name} {share:.2f}" for name, share in self.bands.items()))
        if self.bars is not None:
            bars = ", ".join("silent" if level is None else f"{level:.1f}" for level in self.bars)
            sections.append(f"bars [{bars}]")
        return "; ".join(sections)

    def __repr__(self) -> str:
        return f"AudioReport({self})"


class AudioComparison(BaseModel):
    """Acoustic difference between two renders, audio files or library samples (``b`` minus
    ``a``), from fl.compare.

    ``lufs_delta`` (in LU), ``true_peak_delta`` (in dB) and ``low_overlap`` are None when
    either input is silent (``lufs_delta`` is also None when either is shorter than 0.4 s,
    and ``low_overlap`` when their shared duration is under 20 ms). ``band_deltas_db`` is
    ``{}`` when either is silent and otherwise gives ``b - a`` band energy change in dB
    across ``sub``, ``bass``, ``low_mid``, ``mid``, ``high_mid`` and ``high``.
    ``low_overlap`` is 0..1: the cosine similarity of 20..150 Hz 20 ms RMS envelopes over
    the shared duration, measuring how much the two overlap in time in the low end.
    ``low_overlap_at`` starts the 20 ms window with the strongest joint low end, in
    seconds from the start of both files. None when no overlap was measured.
    """

    lufs_delta: float | None = None
    true_peak_delta: float | None = None
    band_deltas_db: dict[str, float] = Field(default_factory=dict)
    low_overlap: float | None = None
    low_overlap_at: float | None = None

    def __str__(self) -> str:
        head = []
        if self.lufs_delta is not None:
            head.append(f"LUFS {self.lufs_delta:+.1f} LU")
        if self.true_peak_delta is not None:
            head.append(f"peak {self.true_peak_delta:+.1f} dB")
        if self.low_overlap is not None:
            where = "" if self.low_overlap_at is None else f" strongest at {self.low_overlap_at:.3f}s"
            head.append(f"low overlap {self.low_overlap:.2f}{where}")
        sections = [", ".join(head) if head else "silent input"]
        if self.band_deltas_db:
            sections.append("bands " + ", ".join(f"{name} {delta:+.1f} dB" for name, delta in self.band_deltas_db.items()))
        return "; ".join(sections)

    def __repr__(self) -> str:
        return f"AudioComparison({self})"


class PluginParam(BaseModel):
    """One plugin parameter: its index and name, its value now (normalized 0..1) and FL's
    text for it (``display``), and what kind of control it is, with its options or range
    where they are known.
    """

    index: int = Field(ge=0)
    name: str
    value: float = Field(ge=0, le=1)
    display: str
    kind: Literal["continuous", "stepped", "enum", "bool"]
    options: list[str] | None = None
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = Field(default=None, gt=0)
    unit: str | None = None


class PluginParams(list[PluginParam]):
    """A plugin's listed parameters; printed, a list that stopped at its limit says how many
    the plugin has and how to see more."""

    def __init__(self, found: Iterable[PluginParam], *, count: int, limit: int) -> None:
        super().__init__(found)
        self.count, self.limit = count, limit

    def __repr__(self) -> str:
        text = super().__repr__()
        if len(self) < self.limit or self.count <= len(self):
            return text
        return (
            f"{text}\nListed {len(self)} of the plugin's {self.count} parameters (limit={self.limit}): "
            "pass query= to filter by name, or a larger limit= to list more."
        )


class PluginParamSpec(BaseModel):
    """Static semantics for one parameter of one identified plugin.

    FL's documented ``plugins`` API deliberately exposes normalized values only;
    formatted text, ranges and option labels belong to a plugin-specific model
    captured from that plugin.  This type is the boundary for that evidence.
    """

    index: int = Field(ge=0)
    name: str
    kind: Literal["continuous", "stepped", "enum", "bool"]
    options: tuple[str, ...] | None = None
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = Field(default=None, gt=0)
    unit: str | None = None


class PluginParamModel(BaseModel):
    """An immutable per-plugin parameter model, selected by FL plugin name."""

    plugin: str
    parameters: tuple[PluginParamSpec, ...]


class ChannelLevels(BaseModel):
    """A channel's mix state, in tool units (readback, post-write)."""

    channel: int = Field(ge=0)
    volume: float = Field(ge=0, le=1)
    pan: float = Field(ge=-1, le=1)
    pitch_semitones: int = Field(ge=-48, le=48)


class ChannelRoute(BaseModel):
    """The mixer track a channel plays through, as FL reports it (0 is the master)."""

    channel: int = Field(ge=0)
    mixer_track: int = Field(ge=0)


class MixerLevels(BaseModel):
    """A mixer track's fader and pan, as FL reports them (0 is the master).

    ``volume`` is normalized 0..1, where 0.8 is 0 dB (unity); ``pan`` is -1..1, 0 centre.
    """

    mixer_track: int = Field(ge=0)
    volume: float = Field(ge=0, le=1)
    pan: float = Field(ge=-1, le=1)


class MixerSend(BaseModel):
    """A send from one mixer track to another, as FL reports it.

    ``level`` is normalized 0..1 (FL's default send is 0.8); None for a send
    that is off, which FL keeps no level for.
    """

    source: int = Field(ge=0)
    target: int = Field(ge=0)
    on: bool
    level: float | None = None


class ChannelPreset(BaseModel):
    """The preset a channel's plugin now has.

    ``index`` is its place in ``Channel.presets()``; ``name`` is the
    channel's name now, which FL sets to the preset's name.
    """

    channel: int = Field(ge=0)
    index: int = Field(ge=0)
    name: str


class AutomationPoint(BaseModel):
    """One automation point, in beats and FL's normalized value scale."""

    position: float = Field(ge=0)
    value: float = Field(ge=-0.001, le=1.001)
    tension: float = Field(default=0.0, ge=-1, le=1)


FileAction = Literal["save", "wait"]


class PlaneStatus(BaseModel):
    connected: bool
    # Stable recovery choice for clients. Missing is inconclusive, never an
    # instruction to add a second Bridge to a song.
    fault: Literal[
        "fl_closed", "another_fl", "probe_failed",
        "midi_unavailable", "controller_silent", "controller_starting", "controller_stale",
        "bridge_missing", "bridge_unloaded", "bridge_stalled", "bridge_starting",
        "bridge_abi", "heartbeat_incomplete", "audio_offline", "song_unverified",
    ] | None = None
    detail: str | None = None
    fix: str | None = None
    fl_pid: int | None = None
    fl_pid_alive: bool | None = None
    # What the user can do when the open song's file is not known.
    file_action: FileAction | None = None


class BridgeInstall(BaseModel):
    """The Bridge plugin in FL's plugin folder. The engine needs it: with none installed
    and none running, the note plane is not connected and the doctor says how to install it."""

    installed: bool
    path: str
    source: str | None = None  # "fl-studio-agent vX.Y.Z release" or "local build <path>", as installed
    sha256: str | None = None
    installed_for: str | None = None  # the FL build recorded at install


class EditorReport(BaseModel):
    """Which engine edits the open FL Studio. The user, or another program, always can."""

    # idle: FL has shown that nothing an engine sent can still change the song. unknown: it has not.
    state: Literal["idle", "writing", "stopping", "unknown"]
    writer: Literal["desktop", "assistant"] | None = Field(default=None, exclude_if=lambda writer: writer is None)


class DoctorReport(BaseModel):
    # Control and notes (the Bridge included) are both required: one that is not connected
    # means the engine is not ready, never that it works partly. The song's file is not: a
    # song FL has never saved has none.
    status: Literal["ok", "not_ready"]
    engine_version: str = __version__
    fl_build_supported: bool = Field(strict=True)
    fl_build: int | None = Field(default=None, gt=0, strict=True)
    # Only evidence from the controller. No marker never proves a paid license.
    fl_license: Literal["trial"] | None = None
    # Local continuity over a single FL load. This is not a path or a save receipt.
    project_session: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # None: no copy of the engine is editing. The user, or another program, still can be.
    editor: EditorReport = EditorReport(state="unknown")
    control_plane: PlaneStatus
    note_plane: PlaneStatus
    project_file: PlaneStatus
    bridge: BridgeInstall
    # How fl.sounds ranks here: "by sound: ..." or "by name only: <why>". Not a plane: name
    # matching works without the sound model and index, so it never makes the engine not ready.
    sound_search: str
    # Whether fl.separate can split audio here: "ready" or "unavailable: <why>". Not a plane either.
    stem_split: str
    # The folder of the server's and the broker's logs, for finding out what failed earlier.
    logs: str


# -- spool wire (server <-> code inside FL) ----------------------------------


class AddNotesArgs(BaseModel):
    target: Target
    notes: list[Note] = Field(min_length=1, max_length=5000)
    # FL's live PPQ, stamped by the session. Notes travel in beats and the native Bridge has
    # no PPQ source of its own: without the stamp it falls back to 96 with a logged warning.
    ppq: int | None = Field(default=None, ge=1)


class PingArgs(BaseModel):
    pass


# The longest Bridge capture a render may request, decay tail included.
CAPTURE_MAX_SECONDS = 600.0


class CaptureStartArgs(BaseModel):
    seconds: float = Field(gt=0, le=CAPTURE_MAX_SECONDS)
    sample_rate_hint: int | None = Field(default=None, ge=8_000, le=192_000)


class CaptureStopArgs(BaseModel):
    pass


class StreamStartArgs(BaseModel):
    """Loopback UDP receiver owned by the engine for one live PCM stream."""

    port: int = Field(ge=1, le=65535)


class StreamStopArgs(BaseModel):
    pass


class LoadInChannelArgs(BaseModel):
    """One file for FL to load into its selected channels (FHD_LoadInChannel), or, as
    load_audio_clip, to add to the playlist at its selection (FHD_LoadAudioClip).

    The controller script selects the target first, and the engine reads back what FL loaded; the
    Bridge refuses a path with no file. ``hash`` is of the bytes of a score, which has to name it.
    """

    path: str = Field(min_length=1)
    hash: str | None = None


# -- discovery passes (native bridge_discover.cpp dispatches wp_* by op) ------


class WpGettersArgs(BaseModel):
    pass


class WpTimingArgs(BaseModel):
    iters: int = 200


class WpSweepArgs(BaseModel):
    ids: list[int]


SpoolOp = Literal[
    "add_notes",
    "ping",
    "capture_start",
    "capture_stop",
    "stream_start",
    "stream_stop",
    "load_in_channel",
    "load_audio_clip",
    "wp_getters",
    "wp_timing",
    "wp_sweep",
]

OP_ARGS: dict[str, type[BaseModel]] = {
    "add_notes": AddNotesArgs,
    "ping": PingArgs,
    "capture_start": CaptureStartArgs,
    "capture_stop": CaptureStopArgs,
    "stream_start": StreamStartArgs,
    "stream_stop": StreamStopArgs,
    "load_in_channel": LoadInChannelArgs,
    "load_audio_clip": LoadInChannelArgs,
    "wp_getters": WpGettersArgs,
    "wp_timing": WpTimingArgs,
    "wp_sweep": WpSweepArgs,
}


def valid_project_epoch(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value) is not None


class SpoolCommand(BaseModel):
    project_epoch: str | None = None
    request_id: str | None = None
    proto: int = SCHEMA_VERSION
    id: int
    op: SpoolOp
    args: dict[str, Any]  # validated against OP_ARGS[op] at send time
    expires_at: int | None = None  # unix seconds, for an edit: the Bridge runs it no later
    ts: datetime = Field(default_factory=now)


class SpoolResponse(BaseModel):
    outcome_unknown: bool = False
    duplicate: bool = False
    project_epoch: str | None = None
    request_id: str | None = None
    id: int
    ok: bool
    op: SpoolOp | None = None
    notes_written: int | None = None
    err: str | None = None
    # The wp_* ops ack a JSON evidence object; Pass.fold reads it (docs/30
    # Surface 4). None for ops that ack without evidence (add_notes, ping).
    result: dict[str, Any] | None = None
    path: str | None = None
    frames_written: int | None = None
    frames_requested: int | None = None
    drop_count: int | None = None
    sample_rate: int | None = None


# -- control wire (server <-> controller script over SysEx) ------------------


class ControlRequest(BaseModel):
    id: int
    op: str  # dotted FL API name, e.g. "mixer.getCurrentTempo"
    args: list[Any] = Field(default_factory=list)
    kwargs: dict[str, Any] = Field(default_factory=dict)
    # Target FL process id: the shared MIDI wire broadcasts to every FL, and
    # each controller executes only the request whose pid matches its own
    # os.getpid(). None = broadcast to all (single-session dev).
    pid: int | None = None
    # How long the sender waits for the answer, in seconds: the controller drops a request
    # that waited longer for FL's main thread, so a change reported as failed never lands late.
    wait: float | None = None


class ControlResponse(BaseModel, strict=True):
    id: int
    ok: bool
    ret: Any = None
    err: str | None = None

    @model_validator(mode="after")
    def _outcome_matches_payload(self) -> ControlResponse:
        if self.ok != (self.err is None) or (not self.ok and self.ret is not None):
            raise ValueError("a failed controller call must carry an error instead of a result")
        return self


class HelloEvent(BaseModel):
    """Controller script -> server on attach."""

    script_ver: str
    script_build: str | None = None  # None: a script from before 0.1.53
    fl_ver: str
    # Older controllers must still parse so doctor can explain how to update.
    fl_version: tuple[StrictInt, StrictInt, StrictInt, StrictInt] | None = None
    fl_pid: StrictInt | None = Field(default=None, gt=0)
    controller_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    hold: str | None = None  # the number of the hold whose edits FL runs now (session/editor.py)
    loaded_for: float | None = Field(default=None, ge=0)  # seconds since FL loaded the script
    ppq: int
    tempo: float | None = None


# -- observations (FL state rendered to the model) ----------------------------


def rounded(value: float) -> str:
    """A level to two places, as a printout shows it: FL reads 0.8 back as 0.7999999998137355."""
    return f"{round(value, 2):g}"


# The heading over mixer lines, in fl.mixer's printout and in fl.scene()'s.
MIXER_HEADING = "mixer tracks in use (index 'name', volume; effects slot:plugin; sends track:level):"


def mixer_line(
    index: int,
    name: str,
    volume: float,
    pan: float,
    flags: Sequence[str],
    effects: Sequence[tuple[int, str]],
    sends: Sequence[tuple[int, float | None]],
) -> str:
    """THE printed line of one mixer track (fl.mixer and fl.scene() both print it): levels
    rounded, ``flags`` such as "muted", effects by slot, and the sends that are on as
    track:level (a send whose level FL did not report prints its track alone)."""
    first = f"{index} {name!r}, vol {rounded(volume)}"
    if round(pan, 2):
        first += f", pan {rounded(pan)}"
    parts = [first + "".join(f", {flag}" for flag in flags)]
    if effects:
        parts.append("effects " + ", ".join(f"{slot}:{plugin}" for slot, plugin in effects))
    if sends:
        parts.append(
            "sends " + ", ".join(str(target) if level is None else f"{target}:{rounded(level)}" for target, level in sends)
        )
    return "; ".join(parts)


class ChannelRef(NamedTuple):
    """A rack position with the name the caller actually observed."""
    index: int
    name: str


ChannelTarget = int | ChannelRef


class Channel(BaseModel):
    index: int
    name: str
    volume: float = 0.78
    pan: float = 0.0
    muted: bool = False
    # The mixer track FL routes this channel to (0 is the master); live reads only.
    mixer_track: int | None = None
    # What the project's notes say this channel is for (flp.project_guide), if they say.
    about: str | None = None

    def __repr__(self) -> str:
        return f"Channel({self._text()})"

    def _text(self) -> str:
        """One line, levels rounded; ``about`` is left out (fl.scene() prints it, .about holds it)."""
        track = "" if self.mixer_track is None else f" -> {self.mixer_track}"
        pan = f", pan {rounded(self.pan)}" if round(self.pan, 2) else ""
        muted = ", muted" if self.muted else ""
        return f"{self.index} {self.name!r}{track}, vol {rounded(self.volume)}{pan}{muted}"


# What a channel can be loaded with; the library's two kinds of sound (fl_mcp.sounds).
LoadKind = Literal["preset", "sample"]
# How fl.sounds ranks: by name and sound together, by the name's words alone, or by sound alone.
SearchBy = Literal["both", "name", "sound"]


class Sound(BaseModel):
    """One sound of the library: a stock plugin preset, or a stock, CC0 pack or user
    sample, with measurements of how it sounds.

    ``score`` is how well it matches the search, by sound (higher is closer; None when
    it matched by name only: an effect preset, or no sound index here). The
    measurements are None where the index has none; a preset's are of its preview
    (fl.audition's default phrase)."""

    kind: LoadKind
    name: str
    plugin: str | None = None  # the plugin a preset is for; None for samples
    # "/"-separated: "Packs/...", "Misc/..." and "Plugin presets/..." in FL's Data/Patches folder,
    # "CC0/..." in the engine's sound folder, "User/<Alias>/..." in registered user sample folders;
    # what the loaders and read_wav take.
    path: str
    score: float | None = None
    seconds: float | None = None  # length
    pitch: float | None = None  # a sample's steady pitch as a MIDI note (60 = C4), None when unpitched
    decay: float | None = None  # seconds from its loudest moment until 30 dB quieter
    brightness: float | None = None  # spectral centroid, Hz
    low: float | None = None  # share of its energy below 150 Hz
    high: float | None = None  # share of its energy above 5 kHz
    bpm: float | None = None  # a sound's tempo: its name's, or a loop's from its length in whole bars


class MixerEffect(BaseModel):
    """An effect in one slot of a mixer track, as FL reports it (slots 0..9)."""

    model_config = {"frozen": True}

    mixer_track: int = Field(ge=0)
    slot: int = Field(ge=0)
    plugin: str


class ChannelSound(BaseModel):
    """What a channel plays after a stock sound was loaded into it, read back from FL.

    ``sound`` is the loaded sound's ``path`` (as ``fl.sounds`` lists it);
    ``name`` is the channel's name now and ``plugin`` its instrument plugin,
    None for a sampler. An effect preset leaves the instrument alone and adds
    its effect to the mixer track the channel plays through: ``effect``.
    """

    channel: int = Field(ge=0)
    kind: LoadKind
    sound: str
    name: str
    plugin: str | None = None
    effect: MixerEffect | None = None


class Audition(BaseModel):
    """fl.audition's result: the preset FL loaded on the Audition channel, and the render
    of that channel alone playing the audition's notes."""

    sound: ChannelSound
    render: RenderReceipt


class MixerTrack(BaseModel):
    index: int
    name: str
    volume: float = 0.8
    pan: float = 0.0
    muted: bool = False
    solo: bool = False
    # Filled by fl.mixer (the controller's state.mixer read); the snapshot carries none.
    effects: list[MixerEffect] = Field(default_factory=list)
    sends: list[MixerSend] = Field(default_factory=list)

    def __repr__(self) -> str:
        return f"MixerTrack({self._text()})"

    def _text(self) -> str:
        """One line, as mixer_line prints it."""
        return mixer_line(
            self.index,
            self.name,
            self.volume,
            self.pan,
            [flag for flag in ("muted", "solo") if getattr(self, flag)],
            [(e.slot, e.plugin) for e in self.effects],
            [(s.target, s.level) for s in self.sends if s.on],
        )


class PatternInfo(BaseModel):
    """One of FL's patterns: its number, name and length in beats."""

    model_config = {"frozen": True}

    number: int = Field(ge=1)
    name: str
    beats: float = Field(ge=0)


PatternTarget = int | str | PatternInfo


class RollCheck(NamedTuple):
    """Observations used to choose a roll. FL compares the channel's name again in the turn of the edit."""
    pattern: PatternInfo | None = None
    channel: ChannelRef | None = None
    revision: str | None = None


class PlaylistClip(BaseModel):
    """One playlist clip: on ``track``, from ``start`` for ``length`` beats, playing
    ``pattern`` or, for an audio or automation clip, ``channel``, in FL's arrangement
    number ``arrangement``. A clip added this session has track None when FL did not
    report it, and arrangement None: FL adds it to the arrangement it shows and does
    not say which. ``confirmed`` False: fl recorded it and did not see FL play it, so
    it may not be there."""

    track: int | None
    start: float
    length: float
    pattern: int | None = None
    channel: int | None = None
    arrangement: int | None = 0
    confirmed: bool = True


class PlacedClip(BaseModel):
    """A clip placed in the playlist: ``pattern`` (and its ``name``) from ``bar``, ``beats``
    long, on the playlist ``track`` FL newly reports playing there; None when that is more
    than one track. ``unchecked``: why the song's earlier clips of this pattern could not be
    checked."""

    pattern: int = Field(ge=1)
    name: str
    bar: int = Field(ge=1)
    beats: float = Field(ge=0)
    track: int | None = None
    unchecked: str | None = None


class AutomationTake(BaseModel):
    """Automation FL recorded and played back: ``target`` moved over ``beats`` (``bars`` bars) from ``bar``,
    kept in ``pattern`` (whose clip plays it there). ``points`` are FL's own playback
    (beats from ``bar``, 0..1), ``max_error`` the furthest it played from what was asked.
    ``unchecked``: why the song's earlier clips of this pattern could not be checked."""

    target: str
    pattern: PatternInfo
    bar: int = Field(ge=1)
    bars: int = Field(ge=1)
    beats: float = Field(gt=0)
    points: list[AutomationPoint]
    max_error: float = Field(ge=0)
    unchecked: str | None = None


class SessionState(BaseModel):
    tempo_bpm: float | None = None
    ppq: int | None = None
    playing: bool = False
    # None when the live pattern is unknown - a consumer must never mistake a
    # default for a fact.
    current_pattern: int | None = None
    channels: list[Channel] = Field(default_factory=list)
    mixer: list[MixerTrack] = Field(default_factory=list)

    @classmethod
    def from_wire(cls, snap: Any) -> SessionState:
        """The live ``state.snapshot`` payload, exactly as the controller sends
        it (tempo is getCurrentTempo's BPM x 1000). Raises KeyError/TypeError/
        ValueError on a malformed payload; the session wraps that into its
        typed error."""
        return cls(
            tempo_bpm=float(snap["tempo"]) / 1000.0,
            ppq=int(snap["ppq"]),
            playing=bool(snap["playing"]),
            current_pattern=int(snap["current_pattern"]),
            channels=[
                Channel(
                    index=c["idx"],
                    name=c["name"],
                    volume=float(c["vol"]),
                    pan=float(c["pan"]),
                    muted=bool(c["muted"]),
                    mixer_track=int(c["target_mixer_track"]),
                )
                for c in snap["channels"]
            ],
            mixer=[
                MixerTrack(
                    index=t["idx"],
                    name=t["name"],
                    volume=float(t["vol"]),
                    pan=float(t["pan"]),
                    muted=bool(t["muted"]),
                    solo=bool(t.get("solo", False)),
                )
                for t in snap["mixer"]
            ],
        )


# -- history ------------------------------------------------------------------


class ActionEntry(BaseModel):
    """One applied action in the durable log."""

    ts: datetime = Field(default_factory=now)
    id: int
    op: str
    target: Target | None = None
    mode: NoteWriteMode | None = None
    backend: str | None = None
    before_hash: str | None = None
    after_hash: str | None = None
    delta: NoteDelta | None = None
    summary: str | None = None
