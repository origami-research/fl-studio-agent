"""Live arrangement: patterns, their clips in the playlist, and a control's moves over time.

FL's controller API has no call that adds a playlist clip or an automation point: every
name in FL 2026's playlist, patterns and arrangement modules was listed live (API 45), and
none places, moves or removes a clip. FL's documented recording does both. While FL records
in song mode it keeps a control's moves in the selected pattern, and it adds that pattern's
clip in the playlist where playback started (FL manual, "Mouse & Controller Recording" and
"Note / MIDI Recording"). The controller runs one recording job on OnIdle (``ctl.record``,
``ctl.job``); this module asks for it and reads FL back.

A placement records the Bridge's mix level at its current value: FL keeps a clip only when
something was recorded, and the Bridge passes audio through unchanged, so its mix level is
an inert control. Live behaviour and its limits:
docs/research/arrangement-automation-live-2026-11-09.md.
"""

from __future__ import annotations

import itertools
import logging
import sys
import xml.etree.ElementTree as ET
from typing import TYPE_CHECKING

from fl_mcp import budget, errors
from fl_mcp.errors import WriteRejected
from fl_mcp.schemas import (
    AutomationPoint,
    AutomationTake,
    ChannelTarget,
    MixerEffect,
    PatternInfo,
    PatternTarget,
    PlacedClip,
)

from . import jobs, routing
from . import notes as note_ops
from .controls import (
    FL_STEPS_PER_BEAT,
    GENERATOR_SLOT,
    _live_int,
    _live_read,
    _live_write,
    bar_count,
    bar_start,
    channel_index,
    check_effect,
    check_name,
    resolve_param,
)

if TYPE_CHECKING:
    from .facade import FLSession

log = logging.getLogger(__name__)

# FL's patterns.findFirstNextEmptyPat flag: select the next empty pattern without asking
# for a name (IL API stubs, midi.FFNEP_DontPromptName).
FFNEP_DONT_PROMPT_NAME = 2
# The longest pattern name FL shows in full; a longer one is refused before anything changes.
PATTERN_NAME_MAX = 64
# A placement records for one beat, so FL keeps the marker however its playback starts.
PLACE_BEATS = 1
# FL records once per OnIdle tick and plays a recorded value until the next one, so a played
# back value is the line asked for somewhere within one recording step of where it is read,
# to this much (live: within 0.005 on a 2-bar ramp). Read against the exact position, a dip
# on each kick was 0.55 off where the line falls steeply (fl-mcp-03, 2026-11-10). The first
# sample of a span can still hold the value recorded there before.
AUTOMATION_TOLERANCE = 0.03
SKIP_FIRST_TICKS = 1
# The automation a take reports: FL's played-back values, thinned to this many points.
REPORTED_POINTS = 17
# FL asks "What would you like to record?" before it records unless this setting is 1
# (under FL Studio <N> in the Windows registry or macOS reg.xml).
RECORD_QUESTION_SETTING = "PopupRec"

# What the controller records or samples: {"kind": "channel" | "mixer" | "effect", ...}.
ControlTarget = dict[str, object]


def _bar_of(session: FLSession, beat: float) -> str:
    """A start in beats as the bar it falls in, with the beat when it is not a bar's first."""
    bar = bar_count(session, beat + 1 / _live_int(session, "general.getRecPPQ"))
    within = beat - bar_start(session, bar)
    return f"{bar}" if within == 0 else f"{bar} (beat {within + 1:g})"


def pattern_info(session: FLSession, number: int) -> PatternInfo:
    return PatternInfo(
        number=number,
        name=str(_live_read(session, "patterns.getPatternName", [number])),
        beats=_live_int(session, "patterns.getPatternLength", [number]) / FL_STEPS_PER_BEAT,
    )


def check_pattern(session: FLSession, pattern: PatternInfo) -> int:
    actual = _live_read(session, "patterns.getPatternName", [pattern.number])
    check_name(f"Pattern {pattern.number}", pattern.name, actual, "fl.patterns")
    return pattern.number


def resolve_pattern(session: FLSession, call: str, pattern: PatternTarget) -> int:
    """A pattern by number, exact name or a unique part of its name, as FL names it now."""
    if isinstance(pattern, PatternInfo):
        return check_pattern(session, pattern)
    if isinstance(pattern, int):
        last = _live_int(session, "patterns.patternMax")
        if 1 <= pattern <= last:
            return pattern
        raise errors.invalid_argument(call, f"pattern {pattern} does not exist; FL has patterns 1 to {last}")
    known = session.patterns()
    exact = [p for p in known if p.name == pattern]
    partial = [p for p in known if pattern.lower() in p.name.lower()]
    chosen = exact if len(exact) == 1 else partial
    if len(chosen) == 1:
        return chosen[0].number
    listing = [f"{p.number}: {p.name}" for p in chosen or known]
    raise errors.unknown_target("pattern", pattern, listing)


def _check_name(call: str, name: str) -> str:
    name = name.strip()
    if not name or len(name) > PATTERN_NAME_MAX:
        raise errors.invalid_argument(call, f"a pattern name is 1 to {PATTERN_NAME_MAX} characters")
    return name


def _rename(session: FLSession, number: int, name: str) -> PatternInfo:
    session.live.renames()
    _live_write(session, "patterns.setPatternName", [number, name])
    info = pattern_info(session, number)
    if info.name != name:
        raise WriteRejected(f"FL Studio named pattern {number} {info.name!r}, not {name!r}.", fix="Rename it again.")
    return info


def new_pattern(session: FLSession, name: str, copy_of: PatternInfo | None = None) -> PatternInfo:
    """A new pattern: FL's next empty one, named ``name``, holding a copy of ``copy_of``."""
    name = _check_name("fl.new_pattern", name)
    _live_write(session, "patterns.findFirstNextEmptyPat", [FFNEP_DONT_PROMPT_NAME])
    number = _live_int(session, "patterns.patternNumber")
    if not _live_read(session, "patterns.isPatternDefault", [number]):
        raise WriteRejected(f"FL Studio selected pattern {number}, which is not empty.", fix="Try again.")
    if copy_of is not None:
        source = check_pattern(session, copy_of)
        _live_write(session, "patterns.clonePattern", [source, number])
        copied = pattern_info(session, number)
        if _live_read(session, "patterns.isPatternDefault", [number]) or copied.beats != copy_of.beats:
            raise WriteRejected(
                f"FL Studio did not confirm copying pattern {source} into pattern {number}.",
                fix="Check fl.patterns and the destination notes before making another copy.", retryable=False,
            )
        session.copy_pattern_notes(source, number)
    else:
        session.live.empty.add(number)  # before the name makes FL stop calling it empty
    return _rename(session, number, name)


def rename_pattern(session: FLSession, number: int, name: str) -> PatternInfo:
    name = _check_name("Pattern.rename", name)
    return _rename(session, number, name)


# -- recording jobs ---------------------------------------------------------------


def require_record_question_off(version: tuple[int, int, int, int]) -> None:
    """Refuse before the FL Studio of ``version`` would ask what to record: the question is modal, so a
    recording started while it is on waits for a person (and froze FL when asked from a MIDI call)."""
    if sys.platform not in ("win32", "darwin"):
        return
    from fl_mcp.fl.install import fl_settings

    section = "RMC" if version[0] >= 26 else "DSTITF"  # FL 2026 moved the answer
    try:
        settings = fl_settings(section, version[0])
    except (OSError, ET.ParseError) as exc:
        raise errors.ToolError(
            "fl_api_error",
            f"FL Studio's settings could not be read, so it is unknown whether it would ask what to record: {exc}",
            "Check that FL Studio's settings can be read, then try again.",
        ) from exc
    if settings.get(RECORD_QUESTION_SETTING) == "1":
        return
    raise errors.ToolError(
        "fl_api_error",
        "FL Studio asks what to record each time it records, and placing clips and automation records.",
        "Ask the user to press Record in FL Studio once, choose 'Notes and automation' and tick "
        "'Don't show this in the future', then stop FL and try again.",
    )


def _unconfirmed(detail: str) -> WriteRejected:
    return WriteRejected(detail, fix="Check FL for partial changes before repeating the job.", retryable=False)


def _run_job(session: FLSession, spec: dict[str, object], seconds: float, what: str) -> dict[str, object]:
    """One recording or playback, followed to its end; a failure raises with FL's reason."""
    status = jobs.run(session, spec, seconds, what, _unconfirmed)
    if status["phase"] == "failed":
        raise _unconfirmed(f"FL Studio stopped {what}: {status.get('error')}.")
    if spec["mode"] == "record":
        events = status.get("events")
        if type(events) is not int or events < 0:
            raise _unconfirmed(f"FL Studio returned no valid event count after {what}.")
    return status


def _seconds(beats: float, session: FLSession) -> float:
    tempo = session.tempo()
    return beats * 60.0 / tempo


def _listening(session: FLSession, pattern: PatternInfo, ppq: int) -> tuple[int, int]:
    """Where in a clip of ``pattern`` to listen for it, in ticks: from, and for how long. FL reports
    a clip's track only while one of its notes sounds (live: from a quarter beat before a drum hit
    to a tenth of a beat after it), so half a beat around the first note is enough. Notes nobody here
    knows can be anywhere, so the whole clip is played then. Playback must end inside the clip,
    which can be the song's last."""
    into, beats = 0.0, pattern.beats
    try:
        rolls = note_ops.all_notes(session, patterns={pattern.number})
    except errors.NotePlaneUnavailable as exc:
        log.info("listening to all of pattern %d for its clip: %s", pattern.number, exc.message)
    else:
        into, beats = min((n.start for roll in rolls.values() for n in roll), default=0.0) - 0.25, 0.5
    start = max(2, round(min(into, pattern.beats - 0.5) * ppq))
    return start, max(1, min(round(beats * ppq), round(pattern.beats * ppq) - start))


def _active_tracks(session: FLSession, start: int, length: int, ppq: int) -> set[int]:
    """The playlist tracks FL reports playing a clip in these ticks: FL answers only while it
    plays, and only for clips of notes (live)."""
    spec = {"mode": "play", "start": start, "length": length, "tracks": True}
    status = _run_job(session, spec, _seconds(length / ppq, session), "reading the playlist")
    tracks = status.get("tracks")
    if not isinstance(tracks, list) or any(type(t) is not int or t < 1 for t in tracks):
        raise placement_failed([], "FL Studio did not report valid playlist tracks during playback.")
    return set(tracks)


def placement_failed(recorded: list[int], problem: str) -> WriteRejected:
    """Never invite replay of a batch that may already have changed the playlist."""
    receipt = f"Already attempted bars {', '.join(map(str, recorded))}. " if recorded else ""
    return WriteRejected(
        receipt + problem, fix="Check fl.playlist and FL for partial changes before placing any missing clips.",
        retryable=False,
    )


def place(session: FLSession, pattern: PatternTarget, bars: list[int]) -> list[PlacedClip]:
    """Add a clip of ``pattern`` at each of ``bars``; FL picks each clip's track.

    FL adds a pattern's clip while recording only where no clip of that pattern starts at
    or before the recording (live: 11 of 11 added, 4 of 4 after an earlier clip not), so a pattern's clips go
    in from the last bar back, and a bar after one of its existing clips is refused."""
    number = resolve_pattern(session, "Pattern.place", pattern)
    session.check_placement()
    info = pattern_info(session, number)
    first, unchecked = session.first_clip_beat(number)
    starts = {bar: bar_start(session, bar) for bar in bars}
    for bar in bars:
        if first is not None and starts[bar] >= first:
            raise errors.ToolError(
                "invalid_argument",
                f"The first clip of pattern {number} ({info.name}) may already be at bar {_bar_of(session, first)}. "
                f"FL adds a pattern's clip only before its first one, so it cannot add one at bar {bar}.",
                f"Check fl.playlist. For a separate copy use fl.new_pattern({info.name + ' 2'!r}, copy_of={number}).",
            )
    ppq = _live_int(session, "general.getRecPPQ")
    into, length = _listening(session, info, ppq)
    placed: list[PlacedClip] = []
    try:
        for bar in sorted(set(bars), reverse=True):
            start = round(starts[bar] * ppq)
            before = _active_tracks(session, start + into, length, ppq)
            spec = {
                "mode": "record", "pattern": number, "start": start, "length": PLACE_BEATS * ppq,
                "target": {"kind": "bridge"}, "marker": info.name,
            }
            check_pattern(session, pattern if isinstance(pattern, PatternInfo) else info)
            clip = PlacedClip(pattern=number, name=info.name, bar=bar, beats=info.beats, unchecked=unchecked)
            session.expect_clip(clip, starts[bar])
            status = _run_job(session, spec, _seconds(PLACE_BEATS, session), f"placing {info.name} at bar {bar}")
            if not status["events"]:
                session.unexpect_clip(clip)
                raise WriteRejected(
                    f"FL Studio recorded nothing at bar {bar}, so it added no clip of {info.name} there.",
                    fix="Place it again.",
                )
            new = _active_tracks(session, start + into, length, ppq) - before
            if not new:  # FL reports a clip only by playing its notes
                raise WriteRejected(
                    f"FL Studio played no new clip of {info.name} at bar {bar}, so it is not confirmed there.",
                    fix="Check that Automation is ticked in FL's recording filter (right-click Record) and "
                    "that the pattern has notes. fl.playlist lists it with confirmed=False.",
                    retryable=False,
                )
            clip.track = new.pop() if len(new) == 1 else None
            session.record_clip(clip, starts[bar])
            placed.append(clip)
    except errors.ToolError as exc:
        if not placed:
            raise
        raise placement_failed([c.bar for c in placed], f"Stopped at bar {bar}. {exc.message}") from exc
    return sorted(placed, key=lambda c: c.bar)


def _sampled_error(
    rows: list[list[float]], start: int, length: int, ppq: int, points: list[AutomationPoint], gaps: list[int]
) -> float:
    """How far FL's playback is from the line: each value against the line's range within one
    recording step of where it was read. ``gaps`` are the widest steps (ticks) the recording
    took in each of equal spans of the take; a read uses its span's and its neighbours'."""
    worst = 0.0
    for tick, value in rows[SKIP_FIRST_TICKS:]:
        beat = (tick - start) / ppq
        step = _local_gap(gaps, tick - start, length) / ppq
        low, high = _line_range(points, beat - step, beat + step)
        worst = max(worst, low - value, value - high)
    return worst


def _local_gap(gaps: list[int], offset: int, length: int) -> int:
    """The recording step around ``offset``: its span's and its neighbours'. A span no tick
    ended in (spans shorter than a step) holds the step that ended next, after it."""
    if not gaps:
        return 0
    span = min(len(gaps) - 1, max(0, offset * len(gaps) // max(1, length)))
    after = next((g for g in gaps[span + 1 :] if g), 0)
    before = next((g for g in reversed(gaps[:span]) if g), 0)
    return max(gaps[span], after, before)


def _line_range(points: list[AutomationPoint], first: float, last: float) -> tuple[float, float]:
    """The lowest and highest value of the line between two beats."""
    values = [_value_at(points, first), _value_at(points, last)]
    values += [p.value for p in points if first < p.position < last]
    return min(values), max(values)


def _value_at(points: list[AutomationPoint], beat: float) -> float:
    if beat <= points[0].position:
        return points[0].value
    for a, b in itertools.pairwise(points):
        if beat <= b.position:
            return a.value + (b.value - a.value) * (beat - a.position) / max(1e-9, b.position - a.position)
    return points[-1].value


def _thin(rows: list[list[float]], start: int, ppq: int) -> list[AutomationPoint]:
    step = max(1, (len(rows) - 1) // (REPORTED_POINTS - 1)) if rows else 1
    kept = rows[::step]
    if rows and kept[-1] is not rows[-1]:
        kept.append(rows[-1])
    return [
        AutomationPoint(position=round((t - start) / ppq, 3), value=round(min(1.0, max(0.0, v)), 4)) for t, v in kept
    ]


def automate(
    session: FLSession,
    points: list[AutomationPoint],
    bar: int,
    pattern: PatternTarget,
    param: int | str,
    channel: ChannelTarget | None,
    mixer_track: int | None,
    slot: int | None,
) -> AutomationTake:
    """Record ``points`` (beats from ``bar``, 0..1) into a pattern at ``bar`` and play them back.

    FL keeps recorded moves in the pattern, and a later recording over the same span of the
    pattern replaces them there (live). The take reads FL's own playback of the control."""
    number = resolve_pattern(session, "Pattern.automate", pattern)
    target, label, effect = automation_target(
        session, channel=channel, mixer_track=mixer_track, slot=slot, param=param
    )
    session.check_placement()
    beats = points[-1].position
    seconds = _seconds(beats, session)
    # It plays twice (recording, then playing back to check); refused before it adds a pattern.
    budget.require(2 * seconds, f"Automating {label}", "automate fewer beats at a time")
    ppq = _live_int(session, "general.getRecPPQ")
    start_beat = bar_start(session, bar)
    start = round(start_beat * ppq)
    first, unchecked = session.first_clip_beat(number)
    if first is not None and first != start_beat:
        raise errors.ToolError(
            "invalid_argument",
            f"Pattern {number} starts at bar {_bar_of(session, first)}, not bar {bar}.",
            "Automate it where its first clip starts, or record into a new pattern from fl.new_pattern(name).",
        )
    spec = {
        "mode": "record", "pattern": number, "start": start, "length": round(beats * ppq),
        "target": target, "points": [[round(p.position * ppq), p.value] for p in points],
        "marker": label,
    }
    if isinstance(pattern, PatternInfo):
        check_pattern(session, pattern)
    if effect is not None:
        check_effect(session, effect)
    if channel is not None:
        channel_index(session, channel)
    expected = None
    if first is None:  # the recording adds the pattern's clip
        name = pattern_info(session, number).name
        expected = PlacedClip(pattern=number, name=name, bar=bar, beats=beats)
        session.expect_clip(expected, start_beat)
    recorded = _run_job(session, spec, seconds, f"recording the automation of {label}")
    if not recorded["events"]:
        if expected is not None:
            session.unexpect_clip(expected)
        raise WriteRejected(f"FL Studio recorded none of the automation of {label}.", fix="Automate it again.")
    played = _run_job(
        session,
        {"mode": "play", "start": start, "length": round(beats * ppq), "target": target},
        seconds,
        f"playing back the automation of {label}",
    )
    rows = [list(r) for r in played.get("rows") or []]
    if len(rows) <= SKIP_FIRST_TICKS:
        raise WriteRejected(f"FL Studio played none of the automation of {label} back.", fix="Automate it again.")
    gaps = [int(g) for g in recorded.get("gaps") or []]
    worst = _sampled_error(rows, start, round(beats * ppq), ppq, points, gaps)
    if worst > AUTOMATION_TOLERANCE:
        raise WriteRejected(
            f"FL Studio plays the automation of {label} back up to {worst:.2f} away from the values asked for.",
            fix="Check that Automation is ticked in FL's recording filter (right-click Record), then automate again.",
        )
    if session.first_clip_beat(number)[0] is None:  # FL played it back, so its clip is in the song
        info = pattern_info(session, number)
        clip = PlacedClip(pattern=number, name=info.name, bar=bar, beats=info.beats, track=None)
        session.record_clip(clip, start_beat)
    return AutomationTake(
        target=label,
        pattern=pattern_info(session, number),
        bar=bar,
        bars=bar_count(session, start_beat + beats) - bar + 1,
        beats=beats,
        points=_thin(rows, start, ppq),
        max_error=round(worst, 4),
        unchecked=unchecked,
    )


def automation_target(
    session: FLSession,
    *,
    channel: ChannelTarget | None,
    mixer_track: int | None,
    slot: int | None,
    param: int | str,
) -> tuple[ControlTarget, str, MixerEffect | None]:
    """The controller's description of a control and a label for it, checked against FL."""
    call = "Pattern.automate"
    if (channel is None) == (mixer_track is None):
        raise errors.invalid_argument(call, "pass exactly one of channel and mixer_track")
    if channel is not None:
        name = session.track_name(channel) if isinstance(channel, int) else channel.name
        channel = channel_index(session, channel)
        if slot is not None:
            raise errors.invalid_argument(call, "slot is for a mixer track's effect; leave it out for a channel")
        if param in ("volume", "pan"):
            return {"kind": "channel", "channel": channel, "param": param}, f"{name} {param}", None
        index, pname = resolve_param(session, channel, GENERATOR_SLOT, param)
        return {"kind": "channel", "channel": channel, "param": index}, f"{name} {pname}", None
    assert mixer_track is not None
    where = "master" if mixer_track == 0 else f"mixer track {mixer_track}"
    if slot is None:
        count = _live_int(session, "mixer.trackCount")
        if not 0 <= mixer_track < count:
            raise errors.invalid_argument(call, f"mixer track {mixer_track} does not exist; FL has 0 to {count - 1}")
        if param not in ("volume", "pan"):
            raise errors.invalid_argument(call, 'a mixer track automates "volume" or "pan"; pass slot for an effect')
        return {"kind": "mixer", "track": mixer_track, "param": param}, f"{where} {param}", None
    effect = routing.effect(session, call, mixer_track, slot)
    index, pname = resolve_param(session, mixer_track, slot, param)
    return {"kind": "effect", "track": mixer_track, "slot": slot, "param": index}, f"{effect.plugin} {pname} on {where}", effect
