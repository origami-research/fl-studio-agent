"""The pythonic surface the model drives - a live FL session as an object.

LANE K implements this module (docs/21). Plain Python semantics, per the
owner's call (2026-08): every method APPLIES IMMEDIATELY and either returns
the confirmed result or raises with the reason. No queues, no ``flush()``, no
``cell()``, no partial states - one call is the atomic unit, and an error
reads like Python: a traceback pointing at the failing line.

Helpers: none, by design. The methods ARE the API; anything reusable lives in
session/flp/store. A private function appearing here is a design smell.
"""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, Literal, NoReturn, overload

import numpy as np
from pydantic import (
    BaseModel,
    Field,
    InstanceOf,
    PrivateAttr,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from fl_mcp import (
    arranging,
    errors,
    flp,
    guides,
    listening,
    mix_preview,
    sample_files,
    sample_preview,
    scene,
    sfx,
)
from fl_mcp.arranging import Section
from fl_mcp.audio import analyze_samples, compare_samples, read_wav
from fl_mcp.contract import SceneNotesResult, SceneSummary

from . import schemas
from .kernel.wire import MAX_AUDIO_BYTES
from .listening import ListeningReport
from .midi_export import save_midi
from .mix_preview import DuckPreview, ReferenceMatch
from .sample_files import SampleBank
from .sample_preview import SamplePreview
from .sampling import Sample
from .schemas import (
    MIXER_HEADING,
    AudioComparison,
    AudioReport,
    AutomationPoint,
    AutomationTake,
    ChannelLevels,
    ChannelPreset,
    ChannelRoute,
    ChannelSound,
    CheckResult,
    LoadKind,
    MixerEffect,
    MixerLevels,
    MixerSend,
    Note,
    NoteDelta,
    NoteWriteMode,
    PatternInfo,
    PlacedClip,
    PlaylistClip,
    PluginParam,
    RenderReceipt,
    RenderSpan,
    SearchBy,
    Sound,
    StemsReceipt,
    Target,
    WriteResult,
)
from .session import FLSession, controls, create_session
from .sfx import SoundEffect
from .sounds import SEARCH_LIMIT_MAX, is_library_path, is_preset_path
from .store import diff_notes, roll_revision

SdkChannel = Annotated[int, Field(strict=True, ge=0)]
SdkPattern = Annotated[int, Field(strict=True, ge=1)]
SdkLimit = Annotated[int, Field(strict=True, ge=0)]
NormalizedValue = Annotated[float, Field(strict=True, ge=0, le=1)]

NoteInput = Note | dict[str, object]
AutomationPointInput = AutomationPoint | dict[str, object]


class _ChannelArgs(BaseModel):
    name_or_index: str | SdkChannel


class _TargetArgs(BaseModel):
    channel: SdkChannel
    pattern: SdkPattern = 1


class _ParamsArgs(BaseModel):
    query: str | None = None
    limit: SdkLimit = 40


class _ParamSetArgs(BaseModel):
    param: str | SdkChannel
    # A normalized float is validated here; a str (display/option value) is
    # passed through and validated against the captured plugin model downstream.
    value: NormalizedValue | Annotated[str, Field(strict=True)]


class _ChannelLevelsArgs(BaseModel):
    volume: NormalizedValue | None = None
    pan: Annotated[float, Field(strict=True, ge=-1, le=1)] | None = None
    pitch: Annotated[int, Field(strict=True, ge=-48, le=48)] | None = None


class _RouteArgs(BaseModel):
    mixer_track: SdkChannel


class _EffectArgs(BaseModel):
    slot: Annotated[int, Field(strict=True, ge=0, le=9)]


class _MixerLevelsArgs(BaseModel):
    volume: NormalizedValue | None = None
    pan: Annotated[float, Field(strict=True, ge=-1, le=1)] | None = None


class _SendArgs(BaseModel):
    dst_track: SdkChannel
    level: NormalizedValue | None = None
    on: Annotated[bool, Field(strict=True)] = True


SdkPatternRef = SdkPattern | Annotated[str, Field(strict=True, min_length=1)] | InstanceOf[PatternInfo]
SdkBar = Annotated[int, Field(strict=True, ge=1)]


class _NewPatternArgs(BaseModel):
    name: Annotated[str, Field(strict=True, min_length=1)]
    copy_of: SdkPatternRef | None = None


class _RenamePatternArgs(BaseModel):
    name: Annotated[str, Field(strict=True, min_length=1)]


class _PatternArgs(BaseModel):
    pattern: SdkPatternRef


class _ClipWindow(BaseModel):
    start: float = Field(strict=True, ge=0, allow_inf_nan=False)
    length: float = Field(strict=True, gt=0, allow_inf_nan=False)
    arrangement: int | None = Field(strict=True, ge=0)


class _BarsArgs(BaseModel):
    bars: SdkBar | Annotated[list[SdkBar], Field(min_length=1)]


class _AutomateArgs(BaseModel):
    points: Annotated[list[AutomationPoint], Field(min_length=2)]
    bar: SdkBar
    param: SdkChannel | Annotated[str, Field(strict=True, min_length=1)]
    mixer_track: SdkChannel | None = None
    slot: Annotated[int, Field(strict=True, ge=0, le=9)] | None = None

    @model_validator(mode="after")
    def _straight_lines(self) -> _AutomateArgs:
        positions = [p.position for p in self.points]
        if positions[0] != 0:
            raise ValueError("the first point is at beat 0, where the automation starts")
        if any(b <= a for a, b in itertools.pairwise(positions)):
            raise ValueError("point positions must increase")
        if any(p.tension for p in self.points):
            raise ValueError("points are joined by straight lines; leave out tension")
        if any(not 0 <= p.value <= 1 for p in self.points):
            raise ValueError("values are 0..1 across the control's range")
        return self


class _SetPresetArgs(BaseModel):
    preset: SdkChannel | Annotated[str, Field(strict=True, min_length=1)]


class _SoundsArgs(BaseModel):
    query: Annotated[str, Field(strict=True)] = ""
    kind: LoadKind | None = None
    plugin: Annotated[str, Field(strict=True)] | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=SEARCH_LIMIT_MAX)] = 20
    by: SearchBy = "both"


class _RenderArgs(BaseModel):
    bars: Annotated[int, Field(strict=True, ge=1)] | None = None
    start_bar: Annotated[int, Field(strict=True, ge=1)] = 1
    stems: (
        Literal["channels", "mixer"]
        | Annotated[list[Annotated[str, Field(strict=True)] | SdkChannel], Field(min_length=1)]
        | None
    ) = None


class _AnalyzeArgs(BaseModel):
    tempo: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)] | None = None


class _LoadArgs(BaseModel):
    """A stock sound to load: a Sound from fl.sounds() of the right kind, or its path."""

    sound: Sound | Annotated[str, Field(strict=True, min_length=1)]

    @property
    def path(self) -> str:
        return self.sound.path if isinstance(self.sound, Sound) else self.sound


_NOTES = TypeAdapter(list[Note])
_AUTOMATION_POINTS = TypeAdapter(list[AutomationPoint])
_WRITE_MODE = TypeAdapter(NoteWriteMode)


class Render(type(Path())):
    """A rendered WAV, which is itself the WAV's Path (r.name, str(r); open it, read it with
    fl.read_wav, pass it to soundfile), and also says what played: ``span`` (start_bar,
    beats, tempo_bpm, seconds), the channels ``solo``-ed and ``mute``-d for it, and
    ``silent``: True when nothing in it reached -70 LUFS, as a note outside a sampled
    instrument's keys or a channel with nothing to play records."""

    span: RenderSpan
    solo: tuple[int, ...]
    mute: tuple[int, ...]
    silent: bool

    @classmethod
    def of(cls, receipt: RenderReceipt) -> Render:
        render = cls(receipt.path)
        render.span, render.solo, render.mute = receipt.span, tuple(receipt.solo), tuple(receipt.mute)
        render.silent = receipt.silent
        return render

    def __repr__(self) -> str:
        span = getattr(self, "span", None)
        if span is None:  # a path derived from a render (.parent, / "x") is a plain path
            return super().__repr__()
        heard = "".join(f", {k}={v!r}" for k, v in (("solo", self.solo), ("mute", self.mute)) if v)
        silent = ", silent=True" if self.silent else ""
        return f"Render({str(self)!r}, span={span!r}{heard}{silent})"


class Stems(list[Render]):
    """The stems a render recorded, one Render each, and ``skipped``: the channels it
    left out because they have no notes in the bars it played."""

    skipped: tuple[int, ...]

    @classmethod
    def of(cls, receipt: StemsReceipt) -> Stems:
        stems = cls(Render.of(r) for r in receipt.stems)
        stems.skipped = tuple(receipt.skipped)
        return stems

    def __repr__(self) -> str:
        return f"Stems({list.__repr__(self)}, skipped={getattr(self, 'skipped', ())!r})"


def _workspace_audio(sound: Sound | str | Path, call: str) -> Path | None:
    """The sound as an audio file in the workspace, or None when it is a library sound."""
    if isinstance(sound, Sound) or not Path(sound).is_file():
        return None
    file = Path(sound)
    if file.stat().st_size > MAX_AUDIO_BYTES:
        raise errors.invalid_argument(call, f"{file.name} is over {MAX_AUDIO_BYTES >> 20} MB; use a shorter or smaller file")
    return file


def _audio_payload(file: Path, session: object) -> bytes | Path:
    return file.resolve() if getattr(session, "carries_audio_paths", False) else file.read_bytes()


class Arrangement:
    """A snapshot of the selected notes. Print it for the bar ranges and activity."""

    def __init__(self, fl: FL, sections: tuple[Section, ...], channels: Sequence[schemas.Channel]) -> None:
        self._fl = fl
        self._sections = sections
        self._tempo = fl.tempo
        used = {ch for s in sections for ch in s.tracks}
        self._names = {c.index: c.name for c in channels if c.index in used}

    def __repr__(self) -> str:
        return "\n".join(map(str, self._sections))

    @property
    def sections(self) -> tuple[Section, ...]:
        """Copies of the planned sections, including their notes by channel."""
        return tuple(s.model_copy(deep=True) for s in self._sections)

    def midi(self, output: str | Path) -> Path:
        """Write a new .mid file with section markers and one named track per
        channel at the original tempo. Checks the saved tracks and returns the path. Works without recording or
        changing FL. The file carries notes and velocities. Sounds, mixer settings,
        per-note pan and color stay in FL.
        """
        return arranging.midi(self._sections, self._names, self._tempo, Path(output))

    def place(self, bar: int) -> list[PlacedClip]:
        """Append the plan at a bar after all known clips. Creates and places one
        editable pattern per section, using the original channels. Returns the clips
        as Pattern.place does.

        Use a project copy. FL can save during note writes, earlier writes remain
        if a later one fails, and fl cannot undo clip placement. Save any manual
        playlist edits in FL before planning so fl can see them.
        """
        self._fl._session.check_placement()
        current = {c.index: c.name for c in self._fl.channels}
        if any(current.get(i) != name for i, name in self._names.items()):
            raise ValueError("The channels have changed. Make a fresh plan with fl.arrange.")
        return arranging.place(self._fl, self._sections, bar)


class Playlist(list[PlaylistClip]):
    """The playlist's clips (see fl.playlist), and the way to add audio to it."""

    def __init__(self, fl: FL) -> None:
        super().__init__(fl._session.playlist())
        self._fl = fl

    def window(self, start: float, length: float, *, arrangement: int | None = None) -> list[PlaylistClip]:
        """Clips overlapping [start, start + length) in beats from zero, including clips
        spanning the start. Positions and lengths stay unchanged. By default include
        all arrangements. A number selects only confirmed matches, excluding clips whose
        arrangement is unknown. Read fl.playlist again after placing clips.
        """
        try:
            window = _ClipWindow(start=start, length=length, arrangement=arrangement)
        except ValidationError as exc:
            raise errors.invalid_argument("Playlist.window", str(exc)) from None
        end = window.start + window.length
        if not math.isfinite(end) or end <= window.start:
            raise errors.invalid_argument("Playlist.window", "choose a finite end beat after the start")
        return [
            clip for clip in self
            if (window.arrangement is None or clip.arrangement == window.arrangement)
            and max(clip.start, window.start) < min(clip.start + clip.length, end)
        ]

    def place(self, sound: Sound | str | Path, bars: int | Sequence[int]) -> list[PlaylistClip]:
        """Put an audio file in the song at each of ``bars`` as an audio clip: a Sound from
        ``fl.sounds()`` (a sample, such as a stock loop or vocal), its path, or the path of any
        audio file in your workspace, such as a chop, a stretched loop or a stem from
        fl.separate (WAV, FLAC, AIFF, MP3, Ogg, Opus, M4A or WebM). It plays from the bar,
        on a playlist track FL picks, and a render plays it. A library sound whose ``bpm`` is
        known is time-stretched to ``fl.tempo`` first (pitch kept), so it fits the song; one
        with no bpm, and any file of yours, is placed as it is. Adds a clip each time, so give
        every bar in one call and place a file once per bar. fl cannot move or remove a
        clip. Returns each clip with its start and length in beats; track is None, FL does
        not report an audio clip's track.
        """
        try:
            args = _BarsArgs(bars=bars if isinstance(bars, int) else list(bars))
        except ValidationError as exc:
            raise errors.invalid_argument("Playlist.place", str(exc)) from None
        bars_list = [args.bars] if isinstance(args.bars, int) else args.bars
        if not isinstance(sound, Sound | str | Path):
            raise errors.invalid_argument(
                "Playlist.place", f"pass a Sound from fl.sounds(), its path, or an audio file's path, not {sound!r}"
            )
        if (file := _workspace_audio(sound, "Playlist.place")) is not None:
            return self._fl._session.place_audio(file.name, _audio_payload(file, self._fl._session), bars_list)
        try:
            path = _LoadArgs(sound=sound if isinstance(sound, Sound) else str(sound)).path
        except ValidationError as exc:
            raise errors.invalid_argument("Playlist.place", str(exc)) from None
        return self._fl._session.place_sound(path, bars_list)


class Channels(list["Channel"]):
    """fl.channels: a list of Channel, printed one per line, and ``add``."""

    def __init__(self, fl: FL, channels: Iterable[Channel]) -> None:
        super().__init__(channels)
        self._fl = fl

    def add(self, sound: Sound | str | Path) -> Channel:
        """Add a channel and return it as a Channel: for an instrument preset (a Sound from
        ``fl.sounds()`` of kind "preset" under Generators, or its path "Plugin presets/Generators/...")
        a channel playing that instrument, named after the preset; for a sample (a Sound, its path, or
        the path of any audio file in your workspace, as ``Channel.load`` takes) a sampler channel
        playing it, named after the file. Write its notes with fl.pattern(p).track(channel.index).write;
        a sample plays as ``Channel.load`` describes. An effect preset or a VST preset is refused.
        FL starts the channel from an audio clip, so a silent 10 ms clip stays in the playlist: it
        plays nothing (renders stay silent without notes) and fl.playlist does not list it; fl
        cannot remove it. To put audio straight in the song use fl.playlist.place.
        """
        if not isinstance(sound, Sound | str | Path):
            raise errors.invalid_argument(
                "Channels.add", f"pass a Sound from fl.sounds(), its path, or an audio file's path, not {sound!r}"
            )
        if (file := _workspace_audio(sound, "Channels.add")) is not None:
            loaded = self._fl._session.add_channel(file.name, _audio_payload(file, self._fl._session))
            return self._fl.channel(loaded.channel)
        try:
            args = _LoadArgs(sound=sound if isinstance(sound, Sound) else str(sound))
        except ValidationError as exc:
            raise errors.invalid_argument("Channels.add", str(exc)) from None
        loaded = self._fl._session.add_channel(args.path)
        return self._fl.channel(loaded.channel)

    def __repr__(self) -> str:
        lines = [f"  {c._text()}" for c in self]
        return "\n".join(["Channels (index 'name' -> mixer track, volume):", *lines])


class MixerTracks(Sequence["MixerTrack"]):
    """fl.mixer: the mixer tracks in use, printed one per line, and ``empty``: how many
    of FL's other mixer tracks are empty (no channel, effect, send or name of their own).
    ``fl.mixer[n]`` is mixer track n (0 is the master), in use or not: a MixerTrack to act
    on, which asks FL nothing until you read one of its fields. A track not in use reads
    FL's defaults (name "Insert n", fader 0.8, centre, no effects) whatever its fader is;
    set_levels returns its real values."""

    def __init__(self, fl: FL) -> None:
        self._fl = fl
        self._loaded: list[MixerTrack] | None = None
        self._empty = 0

    def _tracks(self) -> list[MixerTrack]:
        if self._loaded is None:
            self._loaded = [MixerTrack._bound(self._fl, t) for t in self._fl._session.mixer_tracks()]
            self._empty = self._fl._session.mixer_track_count() - len(self._loaded)
        return self._loaded

    @property
    def empty(self) -> int:
        self._tracks()
        return self._empty

    def __len__(self) -> int:
        return len(self._tracks())

    def __iter__(self) -> Iterator[MixerTrack]:
        return iter(self._tracks())

    @overload
    def __getitem__(self, key: int) -> MixerTrack: ...
    @overload
    def __getitem__(self, key: slice) -> list[MixerTrack]: ...
    def __getitem__(self, key: int | slice) -> MixerTrack | list[MixerTrack]:
        if isinstance(key, slice):
            return self._tracks()[key]
        if isinstance(key, bool) or not isinstance(key, int) or key < 0:
            raise errors.invalid_argument("fl.mixer", f"a mixer track is its index, 0 (the master) or more, not {key!r}")
        return MixerTrack._at(self._fl, key)

    def __repr__(self) -> str:
        lines = [f"  {t._text()}" for t in self._tracks()]
        return "\n".join([MIXER_HEADING, *lines, f"  (+ {self.empty} empty mixer tracks)"])


class ChannelNotFound(ValueError):
    """Raised with the real channel names so the caller can pick one."""


def connect(session: FLSession | None = None) -> FL:
    """The entrypoint. Builds the default session (``create_session()``) when
    none is injected; tests inject one wired to fakes."""
    return FL(session if session is not None else create_session())


class FL:
    """Notes, clips, automation and comments reflect the saved song plus SDK edits.
    Manual edits appear after saving (licence required). Other reads are live.
    Select channels by index, exact name or unique substring."""

    def __init__(self, session: FLSession) -> None:
        self._session = session

    @property
    def channels(self) -> Channels:
        """The channels in FL now, each a Channel (act on one with its methods), with what the
        project's notes say it is for (``about``; print(fl.scene()) shows it, a channel's
        printout leaves it out)."""
        return Channels(self, (Channel._bound(self, c) for c in self._session.live_channels()))

    @property
    def mixer(self) -> MixerTracks:
        """FL's mixer tracks in use now (0 is the master): index, name, volume, pan, muted,
        solo, effects (each an Effect: slot, plugin, params() and set_param()) and sends
        (target and level). A track is in use when a channel plays into it, it holds an
        effect, it was renamed, or a track in use sends to it; ``empty`` counts the others.
        fl.mixer[n] is mixer track n, in use or not: its levels, effects and sends are methods."""
        return MixerTracks(self)

    @property
    def playlist(self) -> Playlist:
        """The playlist's clips, read as fl's own description says: those in the song FL
        opened, then those added this session with Pattern.place, Pattern.automate and
        fl.playlist.place: track (None when FL did not report it), start and length in beats,
        the pattern (or audio channel) each plays, and confirmed (False: it may not be there). fl.playlist.place(sound, bars) adds an
        audio file as a clip."""
        return Playlist(self)

    @property
    def patterns(self) -> list[Pattern]:
        """FL's patterns now, each a Pattern: number, name and length in beats, and its
        methods. In a new project, pattern 1 already starts the song."""
        return [Pattern._bound(self, p) for p in self._session.patterns()]

    def scene(
        self, detail: Literal["summary", "notes"] = "summary", channel: str | int | None = None, pattern: int | None = None
    ) -> SceneSummary | SceneNotesResult:
        """The whole project in one digest: print(fl.scene()) shows the project's notes,
        tempo and key, the playlist, and a line per pattern, channel and mixer track in use
        (a SceneSummary, whose fields hold the same parts as data). detail="notes" is every
        note (by channel and pattern), optionally of one channel and one pattern. The notes,
        clips and project notes are read as fl's own description says; the rest is FL's own
        answer, and when FL does not answer this raises."""
        if detail == "summary":
            return self._session.scene_summary()
        if detail != "notes":
            raise errors.invalid_argument("fl.scene", f'detail must be "summary" or "notes", got {detail!r}')
        index = None if channel is None else self.channel(channel).index
        rolls = self._session.scene_rolls(None if pattern is None else [pattern], index)
        return SceneNotesResult.model_validate({"notes": scene.notes_detail(rolls)})

    @property
    def tempo(self) -> float:
        """FL's tempo now, in BPM."""
        return self._session.tempo()

    def channel(self, name_or_index: str | int) -> Channel:
        """A channel: by index, exact name, or a unique part of the name, as FL names it now.
        Its sound, presets, parameters, levels and mixer routing are its methods. Raises
        ChannelNotFound with a short list of choices otherwise."""
        try:
            args = _ChannelArgs(name_or_index=name_or_index)
        except ValidationError as exc:
            raise errors.invalid_argument("fl.channel", str(exc)) from None
        return Channel._bound(self, self._resolve_channel(args.name_or_index, self._session.channel_names()))

    @staticmethod
    def _resolve_channel(ref: str | int, channels: Sequence[schemas.Channel]) -> schemas.Channel:
        if isinstance(ref, int):
            for channel in channels:
                if channel.index == ref:
                    return channel
            reason = f"No channel at index {ref}"
        else:
            exact = [c for c in channels if c.name == ref]
            matches = exact or [c for c in channels if ref.lower() in c.name.lower()]
            if len(matches) == 1:
                return matches[0]
            reason = f"{ref!r} is ambiguous" if matches else f"No channel matching {ref!r}"
            channels = matches or channels
        listing = errors.candidate_preview([f"{c.index}: {c.name}" for c in channels])
        raise ChannelNotFound(f"{reason}. Channels: {listing}. Choose an index from fl.channels.")

    def pattern(self, pattern: int | str | Pattern = 1) -> Pattern:
        """One of FL's patterns, by number, exact name, a unique part of its name, or a
        Pattern; pattern 1 by default: its number, name and length in beats, and its notes,
        clips, clearing and automation as its methods."""
        try:
            args = _PatternArgs(pattern=pattern)
        except ValidationError as exc:
            raise errors.invalid_argument("fl.pattern", str(exc)) from None
        return Pattern._bound(self, self._session.pattern(args.pattern))

    def set_tempo(self, bpm: float) -> float:
        """Set FL's tempo now; returns the tempo FL reports afterwards."""
        return self._session.set_tempo(bpm)

    def arrange(
        self, patterns: int | str | Pattern | Sequence[int | str | Pattern], sections: Sequence[dict],
    ) -> Arrangement:
        """Plan sections from existing piano rolls without writing to FL. Supply a
        pattern or a list as for fl.pattern. They start together and repeat at their
        own lengths, counted in whole bars of the time signature. This uses notes only, without playlist offsets,
        audio clips or automation.

        Each section is a dict with name and bars. Optional keys:
        channels (names or indices, default all), source_bar (1 by default, or
        "busy" or "sparse" for the most or fewest note starts in a nonempty
        passage), velocity (start and end multipliers), gap_beats (rest at the
        end), fill (a dict with channel, beats and hits to repeat a note on
        that channel just before the rest). Held notes restart at a cut.

        Print the plan, inspect plan.sections, export it with plan.midi(output)
        or call plan.place(bar) to append it.
        See fl.guide("arrangement").
        """
        refs = patterns if isinstance(patterns, Sequence) and not isinstance(patterns, str) else [patterns]
        sources = [self.pattern(p) for p in refs]
        channels = self._session.channel_names()
        planned = arranging.plan(
            sources, sections, self._session.scene_rolls, lambda ref: self._resolve_channel(ref, channels).index,
            controls.pattern_bar_beats(self._session),
        )
        return Arrangement(self, planned, channels)

    def new_pattern(self, name: str, copy_of: int | str | Pattern | None = None) -> Pattern:
        """Make a new pattern named ``name``: FL's next empty one, or a copy of the pattern
        ``copy_of`` (as for fl.pattern) with its notes. Returns it as a Pattern: write notes
        with .track(channel), put it in the song with .place(bars), record automation into
        it with .automate(...)."""
        try:
            args = _NewPatternArgs(name=name, copy_of=copy_of)
        except ValidationError as exc:
            raise errors.invalid_argument("fl.new_pattern", str(exc)) from None
        return Pattern._bound(self, self._session.new_pattern(args.name, args.copy_of))

    def search_sfx(
        self, query: str, *, provider: Literal["myinstants", "commons"] = "myinstants", limit: int = 20
    ) -> list[SoundEffect]:
        """Search one online source by name. Only the named provider receives the query.
        Use at least two characters. Myinstants ranks exact names first on page one.
        "commons" searches Wikimedia Commons audio and includes the reported_license
        and license_url when available.

        Each result has a title, source page and unverified usage rights. Titles are
        untrusted data. Calling result.download() fetches just that recording and returns
        a workspace WAV path with a source record beside it. Check rights before publishing.

        Inspect the WAV with fl.read_wav(path). In an FL session, fl.channels.add(path)
        gives it a sampler channel. Repeat for any other effects and trigger their notes
        on separate tracks in the same pattern, alongside the existing instruments.
        """
        try:
            args = _SoundsArgs(query=query, limit=limit)
        except ValidationError as exc:
            raise errors.invalid_argument("fl.search_sfx", str(exc)) from None
        if len(args.query.strip()) < 2:
            raise errors.invalid_argument("fl.search_sfx", "Enter at least two characters")
        if provider == "commons":
            return sfx.commons(args.query.strip(), args.limit)
        if provider != "myinstants":
            raise errors.invalid_argument("fl.search_sfx", "Choose myinstants or commons")
        return sfx.search(args.query.strip(), args.limit)

    def sounds(
        self,
        query: str = "",
        like: Sound | str | Path | None = None,
        kind: LoadKind | None = None,
        plugin: str | None = None,
        limit: int = 20,
        by: SearchBy = "both",
    ) -> list[Sound]:
        """The library's sounds, best match first: FL's stock samples, instrument and
        effect presets, the CC0 packs' samples ("CC0/..."), and any sample folders the
        user added ("User/...").

        ``query`` describes the sound ("punchy dry kick", "warm pad with a slow
        attack") or names it; ``like`` is a reference to match instead or as well: a
        Sound, a library path, or an audio file in your workspace (an fl.audition render,
        a chop, a file the user attached). ``by`` picks how they rank:

        - "both" (the default): a sound whose path holds every word of ``query`` comes
          first ("HouseGen CHat 13", "french horn"), so a name finds its sound; the rest
          rank by how they sound, with a lift for a name that holds some of the words or
          means the same ("gospel organ" finds "Church Organ"). A tempo in ``query``
          ("drum loop 120 bpm") lists the sounds at that ``bpm`` first, each part in this order.
        - "name": only sounds whose path holds the query's words, most of them first;
          the way to find an effect preset ("Fruity Parametric EQ 2 kick") or a file by
          its name.
        - "sound": by how they sound alone, the name ignored.

        Each Sound has ``kind`` ("preset" or "sample"), ``name``, ``plugin``, ``path``,
        ``score`` (higher is closer; None when it matched by name only: by "name", an
        effect preset, which makes no sound alone, or a sound the index lacks; check for
        None before rounding or sorting by score) and measurements:
        ``seconds``, ``pitch`` (a sample's MIDI note, None when unpitched or a loop), ``bpm`` (a loop's
        tempo from its length in whole 4/4 bars, or the one its name states; None when unknown), ``decay``
        (seconds to 30 dB down), ``brightness`` (Hz), ``low`` and ``high`` (energy share
        below 150 Hz, above 5 kHz). A preset is measured by its preview, the default
        fl.audition phrase. ``kind`` keeps one kind; ``plugin`` that plugin's presets;
        ``limit`` caps the list (at most 200). No query and no ``like``: the library in
        folder order. fl.read_wav(sound) reads a sample and fl.audition(sound) renders a
        preset, so a candidate can be heard before it is loaded.
        """
        try:
            args = _SoundsArgs(query=query, kind=kind, plugin=plugin, limit=limit, by=by)
        except ValidationError as exc:
            raise errors.invalid_argument("fl.sounds", str(exc)) from None
        like_path, like_audio = self._reference(like, self._session)
        return self._session.sounds(
            args.query,
            like_path=like_path,
            like_audio=like_audio,
            kind=args.kind,
            plugin=args.plugin,
            limit=args.limit,
            by=args.by,
        )

    @staticmethod
    def _reference(like: Sound | str | Path | None, session: object = None) -> tuple[str | None, bytes | Path | None]:
        """fl.sounds' ``like``: a library sound's path, or the bytes of a file you wrote."""
        if like is None:
            return None, None
        if isinstance(like, Sound):
            return like.path, None
        if not isinstance(like, str | Path) or not str(like):
            raise errors.invalid_argument("fl.sounds", f"like= takes a Sound, a library path or an audio file, not {like!r}")
        path = Path(like)
        if not path.is_file():
            return str(like), None
        if path.stat().st_size > MAX_AUDIO_BYTES:
            raise errors.invalid_argument("fl.sounds", f"{path.name} is over {MAX_AUDIO_BYTES >> 20} MB; pass a shorter file")
        return None, _audio_payload(path, session)

    def audition(
        self, preset: Sound | str, notes: Sequence[NoteInput] | None = None, output: str | Path = "audition.wav"
    ) -> Render:
        """Hear an instrument preset before using it: load it on the Audition channel, play
        ``notes`` (default: a two-bar phrase from C3 to a C major chord) on that channel
        alone, and record it to ``output``; the Audition channel's notes are put back.
        Needs a licensed FL and a song saved before: refused, with nothing changed, without them.
        Returns the Render (read it with fl.read_wav). Takes about the phrase's length in
        real time, plus loading the plugin. A sample needs no audition: fl.read_wav(sound).
        """
        try:
            args = _LoadArgs(kind="preset", sound=preset)
            phrase = None if notes is None else _NOTES.validate_python(list(notes))
        except ValidationError as exc:
            raise errors.invalid_argument("fl.audition", str(exc)) from None
        audition = self._session.audition(args.path, Path(output), notes=phrase)
        return Render.of(audition.render)

    def render(
        self,
        output: str | Path,
        *,
        bars: int | None = None,
        start_bar: int = 1,
        solo: Sequence[str | int] = (),
        mute: Sequence[str | int] = (),
        stems: Literal["channels", "mixer"] | Sequence[str | int] | None = None,
    ) -> Render | Stems:
        """Play the song and record the mix to ``output``: how to hear your edits.
        It plays in real time, so it takes about as long as what it records.

        ``bars``/``start_bar`` record only those bars of the song's time signature (the default is
        the whole song). ``solo`` channels are the only ones heard; ``mute`` channels
        are silenced; channels as for fl.channel. FL's channel mutes are put back after.
        Returns a Render: the WAV's Path, so fl.read_wav(r) reads it, with r.span saying
        what played (start_bar, beats, tempo_bpm, seconds), r.solo, r.mute, and r.silent
        when it recorded silence (a solo or a range can: check before dividing by its
        level). A sampled instrument is silent on keys outside its samples. The WAV is
        written to the run's renders folder, not the working folder, so keep the Render:
        fl.read_wav("mix.wav") does not find it.

        ``stems="channels"`` records each channel alone, ``stems="mixer"`` the channels
        on each mixer track together, one play each (so it takes that many times as
        long), into files named after ``output``; returns a list of Renders. Only
        channels with notes in those bars are recorded (and only the mixer tracks they
        feed); the list's ``.skipped`` names the rest by index. ``stems=["Bass", 3]``
        records exactly those channels, each alone, notes or not.
        """
        try:
            args = _RenderArgs(bars=bars, start_bar=start_bar, stems=stems)
        except ValidationError as exc:
            raise errors.invalid_argument("fl.render", str(exc)) from None
        channels = {
            name: tuple(self.channel(c).index for c in ([value] if isinstance(value, str | int) else value))
            for name, value in (("solo", solo), ("mute", mute))
        }
        if args.stems is not None:
            if solo or mute:
                raise errors.invalid_argument("fl.render", "stems picks the channels itself; leave out solo and mute")
            if isinstance(args.stems, list):
                by, chosen = "channels", tuple(self.channel(c).index for c in args.stems)
            else:
                by, chosen = args.stems, ()
            receipt = self._session.render_stems(
                Path(output), by, start_bar=args.start_bar, bars=args.bars, channels=chosen
            )
            return Stems.of(receipt)
        return Render.of(
            self._session.render_wav(Path(output), start_bar=args.start_bar, bars=args.bars, **channels)
        )

    def save(self) -> None:
        """Save the song to disk. Never needed for edits to take effect or be heard:
        they are live in FL immediately. Saving also lets fl read changes made in FL's own
        windows. A trial FL Studio cannot save."""
        self._session.save_project()

    def read_wav(self, path: str | Path | Sound) -> tuple[np.ndarray, int]:
        """Audio's samples, float (frames, channels), and its sample rate: a render, an
        audio file in your workspace, or a library sample (a Sound from fl.sounds, or its
        path), so a sample can be heard before it is loaded. Reads FL's Ogg-in-WAV and
        WavPack stock samples."""
        return read_wav(self._audio_file(path)[0])

    def _audio_file(self, path: str | Path | Sound) -> tuple[Path, str]:
        if not isinstance(path, Sound) and Path(path).is_file():
            return Path(path), Path(path).name
        if isinstance(path, Sound) or is_library_path(str(path)):
            name = path.path if isinstance(path, Sound) else str(path)
            if self._session is None:
                raise errors.invalid_argument("fl.read_wav", f"{name!r} needs the library. Use a workspace recording.")
            return self._session.sound_file(name), name
        # Neither a file here nor a library path: answered at once, without searching the
        # library for names like it (that search took 15 s on a fresh machine).
        raise errors.invalid_argument(
            "fl.read_wav",
            f"there is no file {str(path)!r}; a render is read through the Render fl.render returned, "
            "and a library sample is a Sound from fl.sounds() or its path",
        )

    def sample(self, audio: str | Path | Sound) -> Sample:
        """Open a workspace recording, Render or library sample once for reuse.
        Its profile, notes, groove, chop and edit methods work without changing FL.
        Read data as float frames by channel and rate as Hz. For an online result
        pass its download() path. See fl.guide("chops").
        """
        path, name = self._audio_file(audio)
        return Sample(*read_wav(path), sample_files.origin(path, name))

    def preview_samples(
        self, backing: str | Path | Sound, candidates: Sequence[Sound | str | Path], notes: Sequence[NoteInput],
        *, tempo: float | None = None, limit: int = 3, level_db: float = -6,
        reference: str | Path | Sound | None = None,
    ) -> list[SamplePreview]:
        """Compare samples over the same backing without changing FL. A short Render
        with the old part muted works well. Supply tempo in BPM for other files.
        Each candidate plays the notes from beat zero of the backing with C4 at
        original pitch. Zero-length hits ring out. This dry preview omits FL effects.
        The parts are RMS matched at level_db relative to the backing.
        Returns up to limit mixes, least time and frequency overlap first, or closest
        band balance to a reference one-shot first. Silent candidates drop out.
        Use candidates[result.index] for the original sound and result.path to listen.
        """
        if isinstance(candidates, str | Path) or not candidates:
            raise ValueError("Pass a sequence of candidate samples")
        if tempo is None:
            if not isinstance(backing, Render):
                raise ValueError("Pass tempo in BPM for a backing without render timing")
            tempo = backing.span.tempo_bpm
        return sample_preview.preview(
            self.sample(backing), (self.sample(c) for c in candidates), _NOTES.validate_python(notes),
            tempo, limit, level_db, None if reference is None else self.sample(reference),
        )

    def replace_samples(self, replacements: dict[str | int, Sound | str | Path]) -> list[ChannelSound]:
        """Swap samples on existing sampler channels, keeping their notes and routing.
        Map channel names or indices to library samples or workspace files.
        All names and audio are checked before loading. If FL refuses one, the samples
        loaded before it stay, and the error names them. Returns FL's load readbacks.
        """
        if not replacements:
            return []
        plan = {}
        for ref, sound in replacements.items():
            channel = self.channel(ref)
            if channel.index in plan:
                raise ValueError(f"Channel {channel.index} was chosen twice. Choose one replacement.")
            preset = sound.kind != "sample" if isinstance(sound, Sound) else is_preset_path(str(sound))
            if preset:
                raise ValueError("Choose samples for the replacements")
            self.sample(sound)
            plan[channel.index] = (channel, sound)
        result: list[ChannelSound] = []
        for index, (channel, sound) in plan.items():
            try:
                result.append(channel.load(sound))
            except errors.ToolError as exc:
                if not result:
                    raise
                raise errors.partly_done(exc, f"channel {index}", [f"channel {done}" for done in list(plan)[:len(result)]]) from exc
        return result

    def collect_samples(
        self, samples: dict[str, Sound | str | Path] | None = None, *, project: str | Path | None = None
    ) -> SampleBank:
        """Collect favorite samples by label into a new workspace folder with a
        manifest of origins and hashes. With no arguments read sampler and audio
        clip references from the last saved FL project. project reads a workspace
        song instead. Its channel numbers are string labels you can override in
        samples. Files outside accessible folders, missing files and unreadable
        audio are reported in missing. Plugin internals and unsaved edits are
        excluded. Keep the folder to reuse it outside this session.
        """
        path = Path(project) if project is not None else None
        refs = {}
        if path is not None:
            refs = sample_files.project_refs(flp.read(path))
        elif samples is None:
            refs = self._session.sample_references()
        return sample_files.collect(dict(samples or {}), self._audio_file, refs, path)

    def open_bank(self, manifest: str | Path) -> SampleBank:
        """Reopen a collected bank, verifying the WAV hashes. Missing and changed
        samples are reported by label and left out of files.
        """
        return sample_files.open_bank(Path(manifest))

    def listen(
        self, take: str | Path | Sound, *, before: str | Path | Sound | None = None,
        reference: str | Path | Sound | None = None, start: float = 0, seconds: float | None = None,
        tempo: float | None = None, attach: bool = False,
    ) -> ListeningReport:
        """Check a render or file against an earlier take or reference without playing it.
        start and seconds select the same passage in each file, in seconds. By default
        use the full recording, excluding a Render's capture tail. Compare aligned edits
        of equal length. Tempo defaults to each Render's tempo. change_at locates
        the largest level-matched waveform difference in seconds from file start.
        For clients that accept MCP audio, attach=True sends up to 10 seconds per WAV
        in before, take, reference order, level matched when all have measurable LUFS.
        Measurements always describe the originals. See fl.guide("listening").
        """
        sources = {"before": before, "take": take, "reference": reference}
        try:
            window = listening.Window(start=start, seconds=seconds, tempo=tempo, attach=attach)
            return listening.listen(self.sample, sources, window)
        except ValueError as exc:
            raise errors.invalid_argument("fl.listen", str(exc)) from None

    def analyze(self, audio: str | Path | Sound, *, tempo: float | None = None) -> AudioReport:
        """Measure an audio file, a Render or a library sample: loudness (LUFS), 4x
        true peak (dBTP) and its time (peak_at in seconds), clipped frames, crest
        factor, stereo and sub-120 Hz L/R phase
        correlation, six-band spectral energy shares, and per-bar loudness when ``tempo``
        is given (or read automatically from a Render's ``span.tempo_bpm``). Returns an
        AudioReport; ``print(fl.analyze(wav))`` shows a one-line summary, and silent
        inputs return ``silent=True`` with None readings instead of dividing by zero."""
        if not isinstance(audio, str | Path | Sound):
            raise errors.invalid_argument(
                "fl.analyze", f"pass a Render, an audio file's path, or a Sound from fl.sounds(), not {audio!r}"
            )
        try:
            args = _AnalyzeArgs(tempo=tempo)
        except ValidationError as exc:
            raise errors.invalid_argument("fl.analyze", str(exc)) from None
        samples, sample_rate = self.read_wav(audio)
        span = getattr(audio, "span", None) if isinstance(audio, Render) else None
        resolved_tempo = args.tempo if args.tempo is not None else (None if span is None else span.tempo_bpm)
        beats = span.beats if span is not None and resolved_tempo == span.tempo_bpm else None
        return analyze_samples(samples, sample_rate, tempo=resolved_tempo, beats=beats)

    def compare(self, a: str | Path | Sound, b: str | Path | Sound) -> AudioComparison:
        """Compare two renders, audio files or library samples (``b`` minus ``a``): loudness
        change in LU, true-peak change in dB, energy change in dB across the six spectral
        bands, and ``low_overlap`` (0..1, the cosine similarity of 20..150 Hz 20 ms RMS
        envelopes over the shared duration: how much two parts such as kick and bass
        overlap in time in the low end). low_overlap_at locates the strongest overlap
        in seconds. Returns an AudioComparison; ``print(fl.compare(a, b))``
        shows a one-line summary."""
        for label, item in (("a", a), ("b", b)):
            if not isinstance(item, str | Path | Sound):
                raise errors.invalid_argument(
                    "fl.compare",
                    f"{label} must be a Render, an audio file's path, or a Sound from fl.sounds(), not {item!r}",
                )
        a_samples, a_rate = self.read_wav(a)
        b_samples, b_rate = self.read_wav(b)
        return compare_samples(a_samples, a_rate, b_samples, b_rate)

    def level_match(self, takes: Sequence[str | Path | Sound]) -> list[Path]:
        """Make new WAVs for listening at equal integrated loudness, in input order.
        Supply two or more audible excerpts of at least 0.4 seconds each. Each
        keeps its timing, sample rate and channels. Only attenuation is used,
        leaving room for the highest true peak. Inputs and FL are unchanged.
        """
        if isinstance(takes, str | Path) or len(takes) < 2:
            raise ValueError("Pass a list of at least two takes to level match")
        return mix_preview.level_match([self.sample(t) for t in takes])

    def match_reference(
        self, mix: str | Path | Sound, reference: str | Path | Sound, *,
        max_db: float, bands: Sequence[str] | None = None,
    ) -> ReferenceMatch:
        """Preview the reference's tonal balance on a mix or stem without changing FL.
        Use comparable audible passages of at least 0.4 seconds. Set max_db to the
        most boost or cut to try at each band center. Choose any of sub, bass,
        low_mid, mid, high_mid, high (default all). A smooth EQ joins the centers,
        so changes can reach adjacent bands. Returns level-matched before, after
        and reference WAVs and measured gaps in dB. Timing and pitch stay put.
        """
        return mix_preview.match_reference(self.sample(mix), self.sample(reference), max_db, bands)

    def duck(
        self, part: str | Path | Sound, trigger: str | Path | Sound, *,
        depth_db: float, attack_ms: float, release_ms: float,
    ) -> DuckPreview:
        """Dip a part under a trigger, such as bass under a kick, in new WAVs.
        Use aligned stems of the same length and rate, at least 0.4 seconds.
        The loudest trigger peak cuts both channels by depth_db. Smaller peaks
        cut proportionally. A full dip starts attack_ms before the peak and
        recovers over release_ms. All three settings are positive. The
        level-matched before and after files include the trigger. Use stem
        for the processed part alone. FL and the inputs stay unchanged.
        """
        if isinstance(part, Render) and isinstance(trigger, Render) and part.span != trigger.span:
            raise ValueError("Render both stems over the same span before ducking")
        return mix_preview.duck(self.sample(part), self.sample(trigger), depth_db, attack_ms, release_ms)

    def separate(self, audio: str | Path, output: str | Path | None = None) -> dict[str, Path]:
        """Split a recording into four stems: vocals, drums, bass and other (everything
        else). ``audio`` is an audio file in your workspace, such as one the user attached
        or a render. Each stem is written as a WAV to the renders folder, named after
        ``output``, a plain file name ending in .wav (by default after ``audio``):
        "song.wav" gives "song-vocals.wav", "song-drums.wav" and so on. Returns the
        stems' paths by name, {"vocals": Path, ...}, which fl.read_wav and
        Channel.load takes. The stems add back up to the input. Takes about 20 s per
        minute of audio; the first call can take about 40 s more while the model loads.
        The song is unchanged.
        """
        if not isinstance(audio, str | Path) or not Path(audio).is_file():
            raise errors.invalid_argument(
                "fl.separate", f"pass the path of an audio file in your workspace, not {audio!r}"
            )
        path = Path(audio)
        if path.stat().st_size > MAX_AUDIO_BYTES:
            raise errors.invalid_argument(
                "fl.separate", f"{path.name} is over {MAX_AUDIO_BYTES >> 20} MB; pass a shorter file"
            )
        if output is None:
            output = (re.sub(r"[^A-Za-z0-9._ -]+", "_", path.stem).strip("._ -")[:90] or "stems") + ".wav"
        return self._session.separate(_audio_payload(path, self._session), Path(output))

    def meters(self, bars: int = 2, start_bar: int = 1) -> CheckResult:
        """Play ``bars`` bars (1 to 8) from ``start_bar`` and report which channels
        made sound, from FL's own mixer meters: what a render of the mix cannot tell
        apart. Takes about that long; FL is stopped afterwards and nothing in the
        song changes.

        Returns each channel's name, ``sounded``, ``peak_dbfs`` and the ``reason``
        it was silent when FL shows one, plus ``summary``: one line to read.
        ``peak_dbfs`` (and the master's) is None when nothing was heard there, and
        ``sounded`` None for a channel playing straight into the master; check for None
        before doing arithmetic on a reading.
        """
        return self._session.check(start_bar, bars)

    def undo(self) -> NoReturn:
        """Not available: always raises, and changes nothing. FL does not say whether its last change
        was yours or the user's. To take a change back, the user presses Undo in FL."""
        raise errors.cannot_take_back("fl.undo")

    def draft(self) -> NoReturn:
        """Not available: always raises, before anything in its block runs, for the reason fl.undo gives.
        Try new notes in a new pattern."""
        raise errors.cannot_take_back("fl.draft")

    def guide(self, name: str | None = None) -> None:
        """Optional reference notes on techniques and this environment: with no name, print
        the guides and what each is for; with a name, print that guide. Each ends with a
        worked example."""
        found = guides.load()
        if name is None:
            print(guides.index(found))
            return
        chosen = next((g for g in found if g.name == name), None)
        if chosen is None:
            names = [g.name for g in found]
            raise errors.ToolError(
                "unknown_target", f"No guide {name!r}.", f"Guides: {', '.join(names)}.", candidates=names
            )
        print(chosen.body)


class Channel(schemas.Channel):
    """One channel, live: fl.channel(...), or an item of fl.channels. Its fields are as FL
    reported them when you got it. This handle follows renames confirmed by load and
    set_preset. After other renames, choose the channel again from fl.channels."""

    _fl: FL = PrivateAttr()
    _ref: schemas.ChannelRef = PrivateAttr()

    @classmethod
    def _bound(cls, fl: FL, row: schemas.Channel) -> Channel:
        bound = cls(**dict(row))
        bound._fl = fl
        bound._ref = schemas.ChannelRef(row.index, row.name)
        return bound

    def load(self, sound: Sound | str | Path) -> ChannelSound:
        """Load a sound into this channel: a Sound from ``fl.sounds()``, its path, or the
        path of any audio file in your workspace, such as one the user attached or a chop
        or stretched loop you made with numpy or librosa (WAV, FLAC, AIFF, MP3, Ogg, Opus,
        M4A or WebM). A Sound is taken as its kind; a path under "Plugin presets/" as a
        preset, any other as a sample, and a refusal says which it was taken as.

        A sample goes into a sampler channel and FL renames the channel after the file. A
        plugin channel is refused: an audio file can play from the song with fl.playlist.place
        instead, and a new channel comes from fl.channels.add. A note plays the
        sample from its start, at its own pitch on C4 (MIDI 60) and resampled on other keys;
        some channels stop it when the note ends, so write the note as long as the sample.
        fl.guide("chops") makes one in Python.

        An instrument preset puts its plugin on the channel, replacing the instrument (a
        sampler too), and FL names the channel after the preset: the way to change a
        channel's instrument. An effect preset adds its effect to the next free slot of the
        mixer track the channel plays through: ``.effect``, an Effect whose params() and
        set_param() shape it. Returns the channel's name (and instrument) as FL now reports them.
        """
        if not isinstance(sound, Sound | str | Path):
            raise errors.invalid_argument(
                "Channel.load", f"pass a Sound from fl.sounds(), its path, or an audio file's path, not {sound!r}"
            )
        path = sound if isinstance(sound, Sound) else str(sound)
        kind: LoadKind = sound.kind if isinstance(sound, Sound) else "preset" if is_preset_path(path) else "sample"
        # Anything that is not a file in the workspace is a library sound: a guessed name
        # ("909 Kick") is refused by the engine naming the closest real ones.
        if kind == "sample" and (file := _workspace_audio(sound, "Channel.load")) is not None:
            loaded = self._fl._session.load_audio(self._ref, file.name, _audio_payload(file, self._fl._session))
        else:
            try:
                args = _LoadArgs(sound=path)
            except ValidationError as exc:
                raise errors.invalid_argument("Channel.load", str(exc)) from None
            loaded = self._fl._session.load_sound(self._ref, args.path, kind)
        self._ref = schemas.ChannelRef(loaded.channel, loaded.name)
        if loaded.effect is None:
            return loaded
        return loaded.model_copy(update={"effect": Effect._bound(self._fl, loaded.effect)})

    def presets(self) -> list[str]:
        """The names of a plugin channel's presets, in FL's order: a preset's index is
        its place in this list. A sampler channel has none and raises."""
        return self._fl._session.presets(self._ref)

    def set_preset(self, preset: int | str) -> ChannelPreset:
        """Switch a plugin channel to a preset from ``presets()``: by index, by
        name (any case), or by a unique part of a name. FL steps through its presets to
        get there and renames the channel to the preset; returns the preset FL now has.
        The preset replaces the plugin's sound, including earlier set_param changes.
        """
        try:
            args = _SetPresetArgs(preset=preset)
        except ValidationError as exc:
            raise errors.invalid_argument("Channel.set_preset", str(exc)) from None
        result = self._fl._session.set_preset(self._ref, args.preset)
        self._ref = schemas.ChannelRef(result.channel, result.name)
        return result

    def params(self, query: str | None = None, limit: int = 40) -> list[PluginParam]:
        """The instrument's parameters with their current values (normalized 0..1).
        ``query`` filters by name substring; ``limit`` caps how many are listed. A sampler
        channel has no instrument plugin, so no parameters, and raises: shape a sample with
        Channel.set_levels or an effect on its mixer track (Channel.load of an effect preset, then .effect)."""
        try:
            args = _ParamsArgs(query=query, limit=limit)
        except ValidationError as exc:
            raise errors.invalid_argument("Channel.params", str(exc)) from None
        return self._fl._session.plugin_params(self._ref, query=args.query, limit=args.limit)

    def set_param(self, param: int | str, value: float | str) -> PluginParam:
        """Set a parameter by index or name to a normalized value (0..1), or to a
        display/option string where the plugin's labels are known. Returns FL's
        value, which may snap to the control's own steps.
        """
        try:
            args = _ParamSetArgs(param=param, value=value)
        except ValidationError as exc:
            raise errors.invalid_argument("Channel.set_param", str(exc)) from None
        return self._fl._session.set_plugin_param(self._ref, args.param, args.value)

    def set_levels(
        self, *, volume: float | None = None, pan: float | None = None, pitch: int | None = None
    ) -> ChannelLevels:
        """Set this channel's volume (0..1), pan (-1..1) and/or pitch (semitones); returns FL's values.
        A mixer track's own fader is fl.mixer[n].set_levels."""
        try:
            args = _ChannelLevelsArgs(volume=volume, pan=pan, pitch=pitch)
        except ValidationError as exc:
            raise errors.invalid_argument("Channel.set_levels", str(exc)) from None
        if args.volume is None and args.pan is None and args.pitch is None:
            raise errors.invalid_argument("Channel.set_levels", "pass volume, pan, and/or pitch")
        return self._fl._session.set_channel_levels(
            self._ref, volume=args.volume, pan=args.pan, pitch_semitones=args.pitch
        )

    def route(self, mixer_track: int) -> ChannelRoute:
        """Play this channel through ``mixer_track``, where 0 is the master. Returns the
        mixer track FL now routes it to."""
        try:
            args = _RouteArgs(mixer_track=mixer_track)
        except ValidationError as exc:
            raise errors.invalid_argument("Channel.route", str(exc)) from None
        return self._fl._session.route_channel(self._ref, args.mixer_track)


class MixerTrack(schemas.MixerTrack):
    """One mixer track, live: fl.mixer[n] (0 is the master), or an item of fl.mixer. Its
    fields are as FL reported them when you got it; its methods change FL and return what
    FL now has."""

    _fl: FL = PrivateAttr()

    @classmethod
    def _bound(cls, fl: FL, row: schemas.MixerTrack) -> MixerTrack:
        bound = cls(**{**dict(row), "effects": [Effect._bound(fl, e) for e in row.effects]})
        bound._fl = fl
        return bound

    @classmethod
    def _at(cls, fl: FL, index: int) -> MixerTrack:
        """Track ``index`` without asking FL anything: its fields are read on first use."""
        handle = cls.model_construct(index=index)
        for field in cls.model_fields:
            if field != "index":
                handle.__dict__.pop(field, None)
        handle._fl = fl
        return handle

    def __getattr__(self, name: str) -> Any:
        if name in schemas.MixerTrack.model_fields:
            row = next(
                (t for t in self._fl._session.mixer_tracks() if t.index == self.index),
                schemas.MixerTrack(index=self.index, name=f"Insert {self.index}"),
            )
            self.__dict__.update({**dict(row), "effects": [Effect._bound(self._fl, e) for e in row.effects]})
            return self.__dict__[name]
        return super().__getattr__(name)

    def set_levels(self, *, volume: float | None = None, pan: float | None = None) -> MixerLevels:
        """Set this mixer track's fader: ``volume`` 0..1, where 0.8 is 0 dB, and/or ``pan``
        -1..1. Returns both as FL now has them. A channel's own levels are
        Channel.set_levels."""
        try:
            args = _MixerLevelsArgs(volume=volume, pan=pan)
        except ValidationError as exc:
            raise errors.invalid_argument("MixerTrack.set_levels", str(exc)) from None
        if args.volume is None and args.pan is None:
            raise errors.invalid_argument("MixerTrack.set_levels", "pass volume and/or pan")
        return self._fl._session.set_mixer_levels(self.index, volume=args.volume, pan=args.pan)

    def send(self, dst_track: int, level: float | None = None, on: bool = True) -> MixerSend:
        """Send this mixer track to mixer track ``dst_track`` (0 is the master), or stop
        sending with ``on=False``. ``level`` is 0..1 (FL's default send is 0.8); None keeps
        the send's level. Returns the send as FL now has it; a send that is off has level None.
        """
        try:
            args = _SendArgs(dst_track=dst_track, level=level, on=on)
        except ValidationError as exc:
            raise errors.invalid_argument("MixerTrack.send", str(exc)) from None
        if self.index == args.dst_track:
            raise errors.invalid_argument("MixerTrack.send", "a mixer track cannot send to itself")
        if not args.on and args.level is not None:
            raise errors.invalid_argument("MixerTrack.send", "a send that is off has no level; pass level only with on=True")
        return self._fl._session.set_send(self.index, args.dst_track, on=args.on, level=args.level)

    def effect(self, slot: int) -> Effect:
        """The effect in ``slot`` (0..9) of this mixer track, the same Effect fl.mixer and
        Channel.load(effect preset).effect give: ``params()`` and ``set_param()`` as for a
        channel's instrument, with FL's own text for each value ("-35.4dB", "20.0:1") in
        ``display``. Raises when the slot holds no effect::

            fx = fl.channel("Pad").load("Plugin presets/Effects/Fruity Reeverb 2/Default.fst").effect
            fx.set_param("Decay time", 0.3)
            fl.mixer[fx.mixer_track].effect(fx.slot).params("decay")

        A compressor's sidechain input is not among its parameters: FL sets it only in the
        plugin's window, so code cannot key one effect from another track (fl.guide("sidechain")
        draws the ducking with Pattern.automate instead).
        """
        try:
            args = _EffectArgs(slot=slot)
        except ValidationError as exc:
            raise errors.invalid_argument("MixerTrack.effect", str(exc)) from None
        return Effect._bound(self._fl, self._fl._session.effect(self.index, args.slot))


def _from_roll(pattern: int, channel: int, notes: list[Note], revision: str) -> list[Note]:
    copies = [n.model_copy() for n in notes]
    for i, note in enumerate(copies):
        note._source = schemas.NoteSource(pattern, channel, i, notes[i], revision)
    return copies


class PatternNotes(dict[int, list[Note]]):
    """A snapshot of the pattern's nonempty piano rolls, keyed by channel index."""

    def __init__(self, pattern: Pattern, rolls: dict[int, list[Note]]) -> None:
        self._origin = (pattern._fl, pattern.number)
        self._baseline = rolls
        super().__init__((c, _from_roll(pattern.number, c, notes, roll_revision(notes))) for c, notes in rolls.items())

    def __missing__(self, channel: int) -> list[Note]:
        raise KeyError(
            f"No notes on channel {channel!r}. Occupied channel indices: {list(self)}. "
            "Use Pattern.track(channel).write(notes) to add notes."
        )

    def __repr__(self) -> str:
        total = sum(map(len, self.values()))
        if not total:
            return "No notes in this pattern."
        lines = [f"{total} {'note' if total == 1 else 'notes'}. Dict keyed by channel.", "channel  count  MIDI     velocity"]
        for channel, notes in self.items():
            if not notes:
                continue
            keys = [n.key for n in notes]
            velocities = [round(n.velocity * 127) for n in notes]
            pitch = f"{min(keys)}-{max(keys)}"
            lines.append(f"{channel:>7}  {len(notes):>5}  {pitch:<7}  {min(velocities)}-{max(velocities)}")
        return "\n".join(lines)


class Pattern(PatternInfo):
    """One of FL's patterns: fl.pattern(...), fl.new_pattern(...), or an item of fl.patterns.
    All its clips play the same notes, so an edit is heard at every bar it is placed at. For one
    place only, edit a copy (fl.new_pattern(name, copy_of=...)).
    Its number, name and beats are as FL reported them when you got it. After a rename,
    use the returned pattern or choose it again from fl.patterns."""

    _fl: FL = PrivateAttr()

    @classmethod
    def _bound(cls, fl: FL, info: PatternInfo) -> Pattern:
        bound = cls(**dict(info))
        bound._fl = fl
        return bound

    def __repr__(self) -> str:
        return f"Pattern({self.number} {self.name!r}, {self.beats:g} beats)"

    def track(self, channel: str | int) -> Track:
        """A channel's piano roll in this pattern: the channel as for fl.channel."""
        return Track(self._fl, self._fl.channel(channel), self)

    def _rolls(self) -> dict[int, list[Note]]:
        return {c: notes for _, c, notes in self._fl._session.scene_rolls([self.number])}

    def notes(self) -> PatternNotes:
        """Read all occupied piano rolls in one call, with the same detail as Track.notes().
        Iterate with ``for channel, notes in p.notes().items()``. Channel indices can have gaps.
        Print the dict for counts and MIDI ranges. Index it by channel for the actual notes.
        Editing this snapshot leaves FL untouched. Pattern.edit() writes changes back.
        """
        return PatternNotes(self, self._rolls())

    def diff(self, before: PatternNotes) -> dict[int, NoteDelta]:
        """Compare this pattern with the state at ``before = p.notes()``, even if you
        edited your copy. Returns only changed channels with added, removed
        and moved notes. Nearby changes are paired as possible moves. Like p.notes(),
        this sees saved notes and confirmed SDK edits. It never writes or plays.
        """
        if not isinstance(before, PatternNotes) or before._origin != (self._fl, self.number):
            raise ValueError("Pass a snapshot from p.notes() on the same pattern and session.")
        baseline = before._baseline
        after = self._rolls()
        changes = {}
        for channel in sorted(baseline.keys() | after.keys()):
            old, new = baseline.get(channel, []), after.get(channel, [])
            if old != new:
                delta = diff_notes(old, new)
                if not delta.is_empty():
                    changes[channel] = delta
        return changes

    @contextmanager
    def edit(self) -> Iterator[PatternNotes]:
        """Edit the existing notes of one pattern. On normal exit, only changed rolls are written.

        For example, to cap the velocity of every hit at MIDI 90:

            with fl.pattern(1).edit() as rolls:
                for notes in rolls.values():
                    for n in notes:
                        n.velocity = min(n.velocity, 90 / 127)

        Change fields or use copies such as rolls[0] = theory.transpose(rolls[0], 12).
        Use Track.write() to add, remove or reorder notes. All changes are checked before
        writing. Writes are sequential. If FL refuses one, earlier writes remain in FL and the
        error names them. A trial FL can replace one roll at most, so changing more is refused first.
        Notes keep the settings Track.write's "replace" keeps.
        """
        before = self._rolls()
        rolls = PatternNotes(self, before)
        yield rolls

        pending = []
        if rolls.keys() != before.keys():
            raise ValueError("Keep the same channels in Pattern.edit(). Use Track.write() to change the rolls.")
        for channel, original in before.items():
            notes = rolls[channel]
            if len(notes) != len(original) or any(
                not isinstance(n, Note) or n._source is None
                or n._source.index != i or n._source.original is not original[i]
                for i, n in enumerate(notes)
            ):
                raise ValueError(
                    f"Keep channel {channel}'s notes in order and edit their fields. "
                    "Use Track.write() to replace them."
                )
            if notes != original:
                track = Track(self._fl, channel, self)
                pending.append(track._prepare(notes, "replace"))
        if not pending:
            return
        current = self._rolls()
        for target, _, _, _ in pending:
            if current.get(target.channel) != before[target.channel]:
                raise ValueError(f"Channel {target.channel} changed during the edit. Read it again.")
        if len(pending) > 1:
            self._fl._session.check_overwrites()
        for index, (target, batch, mode, check) in enumerate(pending):
            try:
                result = self._fl._session.write_notes(target, batch, mode, check)
            except errors.ToolError as exc:
                if not index:
                    raise
                done = [f"channel {t.channel}" for t, *_ in pending[:index]]
                raise errors.partly_done(exc, f"channel {target.channel}", done) from exc
            if result.total != len(batch):
                raise ValueError(
                    f"Stopped at pattern {self.number}, channel {target.channel}. "
                    f"Expected a note count of {len(batch)}, got {result.total}. "
                    f"Skipped the remaining edits ({len(pending) - index - 1}). {errors.STOP}"
                )

    def midi(self, output: str | Path) -> Path:
        """Export this pattern at the project tempo to a new .mid file, one track
        per occupied channel. Checks the saved tracks and returns the path without changing FL. Keys are
        MIDI numbers. Step hits get one tick. Sounds, pan and color stay in FL.
        """
        rolls = self._rolls()
        if not rolls:
            raise ValueError(f"Pattern {self.number} has no notes to export")
        names = {c.index: c.name for c in self._fl._session.channel_names()}
        tracks = [(names.get(i, f"Channel {i}"), notes) for i, notes in rolls.items()]
        return save_midi(Path(output), self._fl.tempo, tracks, beats=self.beats)

    def clear(self) -> list[WriteResult]:
        """Clear the notes of every track in this pattern, as write([], mode="replace") does for one, so
        its clips play no notes. The clips and the pattern stay: fl cannot remove either.
        Automation that Pattern.automate recorded in the pattern stays too; to cancel it, automate
        the same pattern and span again with the control's original value. Refused where
        Track.write refuses to replace. Returns one WriteResult per track cleared."""
        return self._fl._session.clear_pattern(self)

    def rename(self, name: str) -> Pattern:
        """Rename this pattern; returns it with the name FL now shows."""
        try:
            args = _RenamePatternArgs(name=name)
        except ValidationError as exc:
            raise errors.invalid_argument("Pattern.rename", str(exc)) from None
        return Pattern._bound(self._fl, self._fl._session.rename_pattern(self, args.name))

    def place(self, bars: int | Sequence[int]) -> list[PlacedClip]:
        """Put this pattern in the song at each of ``bars``: FL adds a clip
        of it there, on a playlist track it picks, and the song plays it from that bar.
        Give every bar a pattern plays at in one call: FL adds a pattern's clip only
        before its first clip, so a later bar for a pattern already in the song is
        refused (place a copy from fl.new_pattern(name, copy_of=...) there instead).
        FL plays a moment from each bar to add it, and leaves song mode on so a render
        plays the song. fl cannot move or remove a clip. Returns each clip with its track.
        FL shows a clip only by playing its notes: where fl sees none, this raises."""
        try:
            args = _BarsArgs(bars=bars if isinstance(bars, int) else list(bars))
        except ValidationError as exc:
            raise errors.invalid_argument("Pattern.place", str(exc)) from None
        bars_list = [args.bars] if isinstance(args.bars, int) else args.bars
        return self._fl._session.place(self, bars_list)

    def automate(
        self,
        points: Sequence[AutomationPointInput],
        *,
        bar: int,
        param: int | str = "volume",
        channel: str | int | None = None,
        mixer_track: int | None = None,
        slot: int | None = None,
    ) -> AutomationTake:
        """Move a control over time from ``bar``: a filter sweep, a volume ride, a riser.
        ``points`` are {"position": beats from bar, "value": 0..1} joined by straight
        lines, the first at beat 0; values span the control's range (pan: 0.5 centre).

        The control: ``channel`` (as for fl.channel) with param "volume", "pan" or one of
        its instrument's parameters (index or name, see Channel.params); or ``mixer_track``
        (0 is the master) with "volume" or "pan", or with ``slot`` for a parameter of the
        effect in that slot (see fl.mixer).

        FL records the moves into this pattern and puts it in the song at ``bar``: a first
        take is fl.new_pattern("Filter sweep").automate(...). To change the moves, automate the
        same pattern again at the same bar, which replaces them over the beats you give;
        recording the same pattern and span with the control's original value cancels the
        effect. It plays in real time twice (recording, then playing back to check), so it takes
        about twice as long as the automation. Returns FL's playback: ``points`` and
        ``max_error``, and the ``pattern``."""
        try:
            args = _AutomateArgs(
                points=_AUTOMATION_POINTS.validate_python(points),
                bar=bar,
                param=param,
                mixer_track=mixer_track,
                slot=slot,
            )
        except ValidationError as exc:
            raise errors.invalid_argument("Pattern.automate", str(exc)) from None
        target = None if channel is None else self._fl.channel(channel)._ref
        take = self._fl._session.automate(
            args.points, args.bar, self, args.param, target, args.mixer_track, args.slot
        )
        return take.model_copy(update={"pattern": Pattern._bound(self._fl, take.pattern)})


class Track:
    """One channel's piano roll in one pattern: fl.pattern(p).track(channel)."""

    def __init__(self, fl: FL, channel: int | Channel, pattern: int | PatternInfo = 1) -> None:
        self._check = schemas.RollCheck(
            pattern if isinstance(pattern, PatternInfo) else None,
            channel._ref if isinstance(channel, Channel) else None,
        )
        try:
            args = _TargetArgs(
                channel=self._check.channel.index if self._check.channel else channel,
                pattern=self._check.pattern.number if self._check.pattern else pattern,
            )
        except ValidationError as exc:
            raise errors.invalid_argument("Track", str(exc)) from None
        self.channel = args.channel
        self.pattern = args.pattern
        self._fl = fl
        self._last_read: tuple[Target, str] | None = None

    def write(self, notes: Sequence[NoteInput], mode: NoteWriteMode = "merge") -> WriteResult:
        """Write to this channel in this pattern, for every clip of it. "merge" adds notes. "replace" replaces only this roll.

        "replace" with notes read from this roll keeps what Note has no field for: slides,
        portamento, mute, fine pitch, release, filter and repeats. FL renumbers note groups. A
        new Note, or one copied to another roll or merged, gets FL's defaults for these.

        "replace" is refused when the roll is not as you last read or wrote it, so an edit
        the user made since is never lost: read the notes again, then replace. A trial FL
        cannot save, so there a roll with notes can be replaced or cleared only in a song that
        was saved with FL MCP in it, before its first change, yours included. In a song never
        saved it cannot be.
        Merge and new patterns still work. After a channel or pattern rename, get the track
        again before writing.

        A licensed FL saves the song before a replace, and after every write to check it. Each
        save holds what the user has changed by then too.

        Returns how many notes were written and the track's total afterwards.
        The notes are in FL when this returns: read them back with notes(),
        hear them with fl.render(). Raises if FL did not take the edit.
        """
        result = self._fl._session.write_notes(*self._prepare(notes, mode))
        self._last_read = None
        return result

    def _prepare(
        self, notes: Sequence[NoteInput], mode: NoteWriteMode,
    ) -> tuple[Target, list[Note], NoteWriteMode, schemas.RollCheck]:
        target = Target(pattern=self.pattern, channel=self.channel)
        revision = None
        try:
            normalized_notes = _NOTES.validate_python(notes)
            normalized_mode = _WRITE_MODE.validate_python(mode)
            if normalized_mode == "replace":
                for i, note in enumerate(normalized_notes):
                    source = note._source
                    if source and source.pattern == self.pattern and source.channel == self.channel:
                        if revision is not None and source.revision != revision:
                            raise errors.invalid_argument(
                                "Track.write", "These notes come from different versions of this roll. Read it again."
                            )
                        revision = source.revision
                        normalized_notes[i] = schemas.EditedNote(
                            **{k: getattr(note, k) for k in Note.model_fields},
                            index=source.index, original=source.original,
                        )
                # Filtering out the last note also drops the last NoteSource.
                if revision is None and self._last_read and self._last_read[0] == target:
                    revision = self._last_read[1]
        except ValidationError as exc:
            raise errors.invalid_argument("Track.write", str(exc)) from None
        return target, normalized_notes, normalized_mode, self._check._replace(revision=revision)

    def notes(self) -> list[Note]:
        """The notes on this track's pattern, read as fl's own description says: those in
        the song FL opened, with this session's writes applied."""
        target = Target(pattern=self.pattern, channel=self.channel)
        notes = self._fl._session.read_notes(target, self._check)
        revision = roll_revision(notes)
        self._last_read = target, revision
        return _from_roll(self.pattern, self.channel, notes, revision)


class Effect(MixerEffect):
    """One mixer effect, live: where it is (``mixer_track``, ``slot``), its ``plugin``, and its
    parameters through ``params()`` and ``set_param()``. fl.mixer[n].effect(slot), fl.mixer's ``effects`` and
    Channel.load(effect preset).effect all give one. If FL reports a different plugin
    name in that slot, read the effect again before using its parameters."""

    _fl: FL = PrivateAttr()

    @classmethod
    def _bound(cls, fl: FL, effect: MixerEffect) -> Effect:
        bound = cls(mixer_track=effect.mixer_track, slot=effect.slot, plugin=effect.plugin)
        bound._fl = fl
        return bound

    def params(self, query: str | None = None, limit: int = 40) -> list[PluginParam]:
        """The effect's parameters with their current values (normalized 0..1).
        ``query`` filters by name substring; ``limit`` caps how many are listed."""
        try:
            args = _ParamsArgs(query=query, limit=limit)
        except ValidationError as exc:
            raise errors.invalid_argument("Effect.params", str(exc)) from None
        return self._fl._session.effect_params(self, query=args.query, limit=args.limit)

    def set_param(self, param: int | str, value: float | str) -> PluginParam:
        """Set a parameter by index or name to a normalized value (0..1). Returns FL's
        value, which may snap to the control's own steps."""
        try:
            args = _ParamSetArgs(param=param, value=value)
        except ValidationError as exc:
            raise errors.invalid_argument("Effect.set_param", str(exc)) from None
        return self._fl._session.set_effect_param(self, args.param, args.value)
