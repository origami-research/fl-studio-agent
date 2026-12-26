"""What the engine did during one tool call, as sentences a person can read.

Every tool result carries ``actions``: one past-tense sentence per change FL
confirmed or measurement the engine took during the call, in order, so a UI
can show "what the assistant did". Sentences are built from what each call
returned (FL's values, per docs/27), never from what was asked for. A call
that raised adds nothing, and so does a read.

``ActionLog.called`` is the one entry point for FL calls: the run kernel host
records every call a cell makes over the wire, and the check and render
tools record their own call the same way, so a check reads the same from
either path.

Only changes in a row merge, so the list keeps FL's order and every sentence
is true of the state it describes: three or more changes of one kind in a row
become one sentence listing every item ("Set volume on 5 tracks: kick 0.60,
..."), repeated undos become "Undid 4 actions in FL", and an identical
sentence repeated in a row is counted. Changes are told apart by what they
touch (channel and pattern), never by a name two channels may share.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from fl_mcp.schemas import (
    Audition,
    AutomationTake,
    ChannelLevels,
    ChannelPreset,
    ChannelRef,
    ChannelRoute,
    ChannelSound,
    CheckResult,
    MixerLevels,
    MixerSend,
    PatternInfo,
    PlacedClip,
    PlaylistClip,
    PluginParam,
    RenderReceipt,
    StemsReceipt,
    WriteResult,
)

log = logging.getLogger(__name__)

# Sentences are complete: the UI shows one line and expands it on click. This
# cap only stops a pathological one (thousands of tracks, a runaway name).
MAX_CHARS = 2000
# A call lists at most this many actions, then "and N more actions": a cell can
# loop on fl calls for as long as it likes (their time is not charged to it).
MAX_ACTIONS = 200
# This many changes of one kind in a row read as one sentence.
GROUP_AT = 3


@dataclass(frozen=True)
class _Kind:
    """How one kind of change reads alone and grouped."""

    one: Callable[[str, Any], str]  # the sentence for one target and its value
    many: str  # the grouped sentence's lead: {n} counts targets, {tracks} the tracks they are on
    item: Callable[[str, Any], str]  # one target inside the grouped sentence
    adds: bool = False  # repeated changes to one target add up (merged notes) instead of the last standing
    group_at: int = GROUP_AT


@dataclass(frozen=True)
class _Entry:
    sentence: str
    kind: _Kind | None = None
    key: tuple[Any, ...] = ()  # entries with the same key in a row group together
    target: tuple[Any, ...] = ()  # what the change is to, e.g. (channel, pattern)
    label: str = ""  # how the target reads
    value: Any = None
    track: int | None = None  # the channel it is on, for counting and telling equal names apart


class _Run:
    """Entries in a row that read as one: one kind of change, or one repeated sentence."""

    def __init__(self, entry: _Entry) -> None:
        self.entry = entry
        self.count = 1
        self.first = [entry]  # enough to list a run too short to group
        self.values: dict[tuple[Any, ...], tuple[str, Any, int | None]] = {
            entry.target: (entry.label, entry.value, entry.track)
        }

    def takes(self, entry: _Entry) -> bool:
        if self.entry.kind is None:
            return entry.kind is None and entry.sentence == self.entry.sentence
        return entry.kind is not None and entry.key == self.entry.key

    def add(self, entry: _Entry) -> None:
        self.count += 1
        if len(self.first) < GROUP_AT:
            self.first.append(entry)
        kind = self.entry.kind
        if kind is None:
            return
        previous = self.values.get(entry.target)
        value = previous[1] + entry.value if kind.adds and previous is not None else entry.value
        self.values[entry.target] = (entry.label, value, entry.track)

    def sentences(self) -> list[str]:
        kind = self.entry.kind
        if kind is None:
            return [self.entry.sentence + (f" ({self.count} times)" if self.count > 1 else "")]
        if self.count < kind.group_at:
            return [entry.sentence for entry in self.first]
        if len(self.values) == 1:
            ((label, value, _),) = self.values.values()
            return [kind.one(label, value)]
        labels = [label for label, _, _ in self.values.values()]
        items = [
            kind.item(label if labels.count(label) == 1 else f"{label} (channel {track})", value)
            for label, value, track in self.values.values()
        ]
        tracks = _count(len({track for _, _, track in self.values.values()}), "track")
        return [kind.many.format(n=len(self.values), tracks=tracks) + ": " + ", ".join(items)]


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _level(value: float) -> str:
    return f"{value:.2f}"


def _bpm(value: float) -> str:
    return f"{round(value, 3):g}"


def _where(insert: int) -> str:
    return "the master" if insert == 0 else f"mixer track {insert}"


_MERGED = _Kind(
    one=lambda t, v: f"Wrote {_count(v, 'note')} to {t}",
    many="Wrote notes to {tracks}",
    item=lambda t, v: f"{t} ({v})",
    adds=True,
)
_REPLACED = _Kind(
    one=lambda t, v: f"Replaced the notes on {t} ({_count(v, 'note')})",
    many="Replaced the notes on {tracks}",
    item=lambda t, v: f"{t} ({v})",
)
_CLEARED = _Kind(
    one=lambda t, v: f"Cleared the notes on {t}",
    many="Cleared the notes on {tracks}",
    item=lambda t, v: t,
)
_VOLUME = _Kind(
    one=lambda t, v: f"Set {t} volume to {v}", many="Set volume on {tracks}", item=lambda t, v: f"{t} {v}"
)
_PAN = _Kind(one=lambda t, v: f"Set {t} pan to {v}", many="Set pan on {tracks}", item=lambda t, v: f"{t} {v}")
_PITCH = _Kind(
    one=lambda t, v: f"Set {t} pitch to {v} semitones", many="Set pitch on {tracks}", item=lambda t, v: f"{t} {v}"
)
_TEMPO = _Kind(one=lambda t, v: f"Set tempo to {v} BPM", many="Set tempo", item=lambda t, v: v)
_UNDO = _Kind(
    one=lambda t, v: "Undid the last action in FL" if v == 1 else f"Undid {v} actions in FL",
    many="Undid",
    item=lambda t, v: t,
    adds=True,
    group_at=2,
)


def _param_kind(track: str) -> _Kind:
    return _Kind(
        one=lambda t, v: f"Set {track} {t} to {v}",
        many=f"Set {{n}} parameters on {track}",
        item=lambda t, v: f"{t} {v}",
    )


def _effect_param_kind(effect: str) -> _Kind:
    return _Kind(
        one=lambda t, v: f"Set {t} to {v} on {effect}",
        many=f"Set {{n}} parameters on {effect}",
        item=lambda t, v: f"{t} {v}",
    )


class ActionLog:
    """The actions of one tool call, in the order FL confirmed them."""

    def __init__(self, track_name: Callable[[int], str] | None = None) -> None:
        self._track_name = track_name or (lambda channel: f"Channel {channel}")
        self._names: dict[int, str] = {}
        self._runs: list[_Run] = []
        self._more = 0  # actions past MAX_ACTIONS, only counted

    def called(self, method: str, kwargs: Mapping[str, Any], value: Any) -> None:
        """Record an FL session call that returned. Never raises: FL already has
        the change, so a sentence that cannot be written is logged, not turned
        into an error for a call that succeeded."""
        if method not in _CALLS:
            return
        self._describe(method, kwargs, value)

    def sentences(self) -> list[str]:
        out = [_fit(sentence) for run in self._runs for sentence in run.sentences()]
        more = self._more + max(0, len(out) - MAX_ACTIONS)
        out = out[:MAX_ACTIONS]
        if more:
            out.append(f"and {_count(more, 'more action')}")
        return out

    def _describe(self, method: str, kwargs: Mapping[str, Any], value: Any) -> None:
        try:
            entries = _CALLS[method](self, kwargs, value)
        except Exception:
            log.exception("could not describe the %s call for the tool result's actions", method)
            return
        for entry in entries:
            self._add(entry)

    def _add(self, entry: _Entry) -> None:
        if self._more:  # past the cap, so the last listed run is no longer the latest
            self._more += 1
        elif self._runs and self._runs[-1].takes(entry):
            self._runs[-1].add(entry)
        elif len(self._runs) < MAX_ACTIONS:
            self._runs.append(_Run(entry))
        else:
            self._more += 1

    # -- one describer per FL session call that changes or measures something ----

    def _name(self, channel: int) -> str:
        if channel not in self._names:
            self._names[channel] = self._track_name(channel)
        return self._names[channel]

    def _write(self, kwargs: Mapping[str, Any], result: WriteResult) -> list[_Entry]:
        track = kwargs["target"].channel
        target = (track, result.pattern)
        label = result.track if result.pattern == 1 else f"{result.track} in pattern {result.pattern}"
        if result.mode == "merge":
            kind, value = _MERGED, result.wrote
        elif result.wrote == result.total == 0:
            return [_Entry(_CLEARED.one(label, None), _CLEARED, ("clear",), target, label, None, track)]
        else:  # FL's count afterwards, which is what the track now has
            kind, value = _REPLACED, result.wrote if result.total is None else result.total
        return [_Entry(kind.one(label, value), kind, ("notes", result.mode), target, label, value, track)]

    def _levels(self, kwargs: Mapping[str, Any], result: ChannelLevels) -> list[_Entry]:
        channel = result.channel
        track = self._name(channel)
        pitch = f"{result.pitch_semitones:+d}" if result.pitch_semitones else "0"
        fields = (
            ("volume", _VOLUME, _level(result.volume)),
            ("pan", _PAN, _level(result.pan)),
            ("pitch_semitones", _PITCH, pitch),
        )
        return [
            _Entry(kind.one(track, value), kind, (name,), (channel,), track, value, channel)
            for name, kind, value in fields
            if kwargs.get(name) is not None
        ]

    def _param(self, kwargs: Mapping[str, Any], result: PluginParam) -> list[_Entry]:
        target = kwargs["channel"]
        channel = target.index if isinstance(target, ChannelRef) else target
        track = self._name(channel)
        value = _level(result.value) if result.kind == "continuous" or not result.display else result.display
        kind = _param_kind(track)
        return [_Entry(kind.one(result.name, value), kind, ("param", channel), (result.index,), result.name, value, channel)]

    def _effect_param(self, kwargs: Mapping[str, Any], result: PluginParam) -> list[_Entry]:
        effect = kwargs["effect"]
        track, slot = effect.mixer_track, effect.slot
        value = _level(result.value) if result.kind == "continuous" or not result.display else result.display
        kind = _effect_param_kind(f"the effect in slot {slot} of {_where(track)}")
        return [_Entry(kind.one(result.name, value), kind, ("effect param", track, slot), (result.index,), result.name, value)]

    def _tempo(self, kwargs: Mapping[str, Any], bpm: float) -> list[_Entry]:
        return [_Entry(_TEMPO.one("tempo", _bpm(bpm)), _TEMPO, ("tempo",), ("tempo",), "tempo", _bpm(bpm))]

    def _route(self, kwargs: Mapping[str, Any], result: ChannelRoute) -> list[_Entry]:
        return [_Entry(f"Routed {self._name(result.channel)} to {_where(result.mixer_track)}")]

    def _send(self, kwargs: Mapping[str, Any], result: MixerSend) -> list[_Entry]:
        source, target = _where(result.source), _where(result.target)
        if not result.on:
            return [_Entry(f"Stopped sending {source} to {target}")]
        return [_Entry(f"Sent {source} to {target} at level {_level(result.level)}")]

    def _mixer_levels(self, kwargs: Mapping[str, Any], result: MixerLevels) -> list[_Entry]:
        where = _where(result.mixer_track)
        return [
            _Entry(f"Set {where}'s {name} to {_level(getattr(result, name))}")
            for name in ("volume", "pan")
            if kwargs.get(name) is not None
        ]

    def _preset(self, kwargs: Mapping[str, Any], result: ChannelPreset) -> list[_Entry]:
        # FL renames the channel to its preset, so a live name read now is the preset's.
        track = self._name(result.channel)
        where = f"channel {result.channel}" if track == result.name else track
        self._names[result.channel] = result.name
        return [_Entry(f"Loaded preset {result.name} on {where}")]

    def _add_channel(self, kwargs: Mapping[str, Any], result: ChannelSound) -> list[_Entry]:
        self._names[result.channel] = result.name
        return [_Entry(f"Added channel {result.channel} ({result.name})")]

    def _place_audio(self, kwargs: Mapping[str, Any], result: list[PlaylistClip]) -> list[_Entry]:
        entries = []
        for clip in result:
            source = f" from channel {clip.channel}" if clip.channel is not None else ""
            entries.append(_Entry(f"Placed audio{source} at beat {clip.start:g} for {clip.length:g} beats"))
        return entries

    def _load(self, kwargs: Mapping[str, Any], result: ChannelSound) -> list[_Entry]:
        # The result's name is FL's live readback, and later sentences use it.
        self._names[result.channel] = result.name
        sound = PurePosixPath(result.sound).stem
        if result.effect is not None:
            effect = result.effect
            where = _where(effect.mixer_track)
            return [_Entry(f"Added {effect.plugin} ({sound}) to {where} in effect slot {effect.slot}")]
        what = f"the sample {sound}" if result.plugin is None else f"the {result.plugin} preset {sound}"
        renamed = "" if result.name == sound else f", now named {result.name}"
        return [_Entry(f"Loaded {what} into channel {result.channel}{renamed}")]

    def _audition(self, kwargs: Mapping[str, Any], result: Audition) -> list[_Entry]:
        self._names[result.sound.channel] = result.sound.name
        preset = PurePosixPath(result.sound.sound).stem
        return [
            _Entry(
                f"Auditioned the {result.sound.plugin} preset {preset} on channel {result.sound.channel}: "
                f"rendered {self._rendered(result.render, alone=False)}; its notes were put back"
            )
        ]

    def _new_pattern(self, kwargs: Mapping[str, Any], result: PatternInfo) -> list[_Entry]:
        source = kwargs.get("copy_of")
        if isinstance(source, PatternInfo):
            source = source.number
        made = f"pattern {result.number} {result.name}"
        return [_Entry(f"Made {made}" if source is None else f"Copied pattern {source} into {made}")]

    def _clear_pattern(self, kwargs: Mapping[str, Any], result: list[WriteResult]) -> list[_Entry]:
        if not result:
            return []
        return [_Entry(f"Cleared the notes in pattern {result[0].pattern}: " + ", ".join(r.track for r in result))]

    def _rename_pattern(self, kwargs: Mapping[str, Any], result: PatternInfo) -> list[_Entry]:
        return [_Entry(f"Renamed pattern {result.number} to {result.name}")]

    def _place(self, kwargs: Mapping[str, Any], result: list[PlacedClip]) -> list[_Entry]:
        if not result:
            return []
        name = result[0].name
        entries = []
        for confirmed, message in (
            (True, f"Placed {name} in the song"),
            (False, f"FL did not confirm the placement of {name}"),
        ):
            bars = [str(c.bar) for c in result if (c.track is not None) == confirmed]
            if bars:
                where = "bar" if len(bars) == 1 else "bars"
                entries.append(_Entry(f"{message} at {where} {', '.join(bars)}"))
        return entries

    def _automate(self, kwargs: Mapping[str, Any], result: AutomationTake) -> list[_Entry]:
        last = result.bar + max(1, math.ceil(result.beats / 4 - 1e-9)) - 1
        span = f"bar {result.bar}" if last == result.bar else f"bars {result.bar}-{last}"
        return [_Entry(f"Automated {result.target} over {span} in pattern {result.pattern.number}")]

    def _check(self, kwargs: Mapping[str, Any], result: CheckResult) -> list[_Entry]:
        return [_Entry(_checked(result))]

    def _render(self, kwargs: Mapping[str, Any], receipt: RenderReceipt) -> list[_Entry]:
        silent = "; it recorded silence" if receipt.silent else ""
        return [_Entry(f"Rendered {self._rendered(receipt, bars=kwargs.get('bars'))}{silent}")]

    def _stems(self, kwargs: Mapping[str, Any], receipt: StemsReceipt) -> list[_Entry]:
        if not receipt.stems:
            return []
        each = self._rendered(receipt.stems[0], bars=kwargs.get("bars"), alone=False)
        skipped = f"; skipped {_count(len(receipt.skipped), 'channel')} with no notes" if receipt.skipped else ""
        quiet = [self._name(c) for stem in receipt.stems if stem.silent for c in stem.solo]
        silent = f"; silent: {', '.join(quiet)}" if quiet else ""
        return [_Entry(f"Rendered {_count(len(receipt.stems), 'stem')}, each {each}{skipped}{silent}")]

    def _separate(self, kwargs: Mapping[str, Any], paths: Mapping[str, Path]) -> list[_Entry]:
        names = ", ".join(path.name for path in paths.values())
        return [_Entry(f"Split audio into {_count(len(paths), 'stem')}: {names}")]

    def _rendered(self, receipt: RenderReceipt, *, bars: int | None = None, alone: bool = True) -> str:
        """What a render played: "0:34", "0:08 of bars 9-10 of pattern 1, solo Bass"."""
        span = receipt.span
        parts = [_duration(span.seconds)]
        if span.start_bar > 1 or bars is not None:
            last = span.start_bar + max(1, math.ceil(span.beats / 4 - 1e-9)) - 1
            parts.append(f"of bar {span.start_bar}" if last == span.start_bar else f"of bars {span.start_bar}-{last}")
        if span.source == "pattern" and span.pattern is not None:
            parts.append(f"of pattern {span.pattern}")
        text = " ".join(parts)
        if alone and receipt.solo:
            text += ", solo " + ", ".join(self._name(c) for c in receipt.solo)
        if alone and receipt.mute:
            text += ", muting " + ", ".join(self._name(c) for c in receipt.mute)
        return text

    def _save(self, kwargs: Mapping[str, Any], value: Any) -> list[_Entry]:
        return [_Entry("Saved the song")]

    def _undo(self, kwargs: Mapping[str, Any], value: Any) -> list[_Entry]:
        return [_Entry(_UNDO.one("", 1), _UNDO, ("undo",), ("undo",), "", 1)]


_CALLS: dict[str, Callable[[ActionLog, Mapping[str, Any], Any], list[_Entry]]] = {
    "write_notes": ActionLog._write,
    "set_channel_levels": ActionLog._levels,
    "set_plugin_param": ActionLog._param,
    "set_effect_param": ActionLog._effect_param,
    "set_tempo": ActionLog._tempo,
    "route_channel": ActionLog._route,
    "set_send": ActionLog._send,
    "set_mixer_levels": ActionLog._mixer_levels,
    "set_preset": ActionLog._preset,
    "load_sound": ActionLog._load,
    "new_pattern": ActionLog._new_pattern,
    "rename_pattern": ActionLog._rename_pattern,
    "clear_pattern": ActionLog._clear_pattern,
    "place": ActionLog._place,
    "automate": ActionLog._automate,
    "load_audio": ActionLog._load,
    "add_channel": ActionLog._add_channel,
    "place_audio": ActionLog._place_audio,
    "place_sound": ActionLog._place_audio,
    "audition": ActionLog._audition,
    "check": ActionLog._check,
    "render_wav": ActionLog._render,
    "render_stems": ActionLog._stems,
    "separate": ActionLog._separate,
    "save_project": ActionLog._save,
    "undo": ActionLog._undo,
}


def _checked(result: CheckResult) -> str:
    last = result.start_bar + result.bars - 1
    span = f"bar {result.start_bar}" if result.bars == 1 else f"bars {result.start_bar}-{last}"
    heard = sum(1 for c in result.channels if c.sounded)
    shared = sum(1 for c in result.channels if c.sounded is None)
    parts = [f"{heard} of {len(result.channels)} tracks sound"]
    if shared:
        parts.append(f"{shared} not measurable alone")
    master = result.master_peak_dbfs
    parts.append(f"master {master:.1f} dBFS" if master is not None else "master silent")
    return f"Checked {span}: " + ", ".join(parts)


def _duration(seconds: float) -> str:
    whole = round(seconds)
    return f"{whole // 60}:{whole % 60:02d}"


def _fit(sentence: str) -> str:
    return sentence if len(sentence) <= MAX_CHARS else sentence[: MAX_CHARS - 3].rstrip() + "..."
