"""Live control ops: tempo, channel levels, plugin parameters.

Every result is a READBACK; a mid-call failure raises with what already
landed - it never falls through to the file path (the v1 cascade bug).
"""

from __future__ import annotations

import bisect
import logging
import math
import re
import shutil
import time
from collections.abc import Sequence
from numbers import Real
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from fl_mcp import audio, budget, errors
from fl_mcp.contract import FLLicense
from fl_mcp.core.carriers import CarrierUnavailable
from fl_mcp.errors import WriteRejected
from fl_mcp.schemas import (
    CAPTURE_MAX_SECONDS,
    ChannelLevels,
    ChannelTarget,
    MixerEffect,
    Note,
    PluginParam,
    PluginParamModel,
    PluginParams,
    PluginParamSpec,
    RenderReceipt,
    RenderSpan,
    SessionState,
    SpoolResponse,
    StemsReceipt,
)

from . import editor, playback
from .audition import Rack, audition
from .detect import heartbeat_live
from .link import LIVE_ANSWER_SECONDS
from .songfile import NEVER_SAVED, UNREPORTED

if TYPE_CHECKING:
    from .facade import FLSession

# Plugin-parameter surface: FL quantizes values to each control's own grid
# (E2: set 0.42 -> stored 0.41875), and big synths are big - bound the listing.
PLUGIN_PARAMS_DEFAULT_LIMIT = 40
PLUGIN_PARAM_TOLERANCE = 0.02
# A render's capture, this decay tail included, stops at CAPTURE_MAX_SECONDS
# because it holds the tool call for its whole length.
RENDER_TAIL_SECONDS = 0.5
# A render waits this long past its capture before asking for the WAV.
RENDER_SETTLE_SECONDS = 1.0
# What a render or a set of stems can leave out to fit the run's budget.
RENDER_SPLIT = "render fewer bars (bars=, start_bar=)"

# FL's MIDI-scripting vocabulary for the live span (IL FL-Studio-API-Stubs).
# Live-measured on FL 2026: getSongLength(ABSTICKS) is the
# playlist's LAST tick (1535 for a 1536-tick clip; 0 for an empty playlist) in
# either loop mode; getPatternLength counts 16th steps, not the beats the stubs
# document (32 beats of notes -> 128); getSongLength(MS) keeps its old value after
# a tempo change until the next edit, so seconds come from ticks and live tempo.
FL_LOOP_MODE_PATTERN = 0
FL_LOOP_MODE_SONG = 1
FL_SONGLENGTH_ABSTICKS = 2
FL_STEPS_PER_BEAT = 4
# The longest bar FL can be set to, in beats (16/2).
FL_MAX_BAR_BEATS = 32

log = logging.getLogger(__name__)

# FL's plugins.* convention for "the channel's own generator, not a mixer
# effect slot" (the slot argument every call here passes).
GENERATOR_SLOT = -1
# FL's answer to a plugins.* call on a channel that has no plugin (a sampler).
PLUGIN_NOT_VALID = "plugin not valid"
# FL's PIM_None: a set applies the value at once, with no controller pickup.
PICKUP_NONE = 0
# getChannelPitch / setChannelPitch's mode for whole semitones.
PITCH_SEMITONES = 1
_NUMBER = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*$")


def require_can_save(session: FLSession) -> None:
    """Raise when this FL cannot save the open song, or would stop to ask for its name."""
    if session.fl_license is FLLicense.TRIAL:
        raise errors.fl_trial_unsupported("saving")
    if session.song_file is NEVER_SAVED:
        # FL would open its Save As window and answer nothing until someone closes it.
        raise errors.ToolError(
            "operation_unsafe",
            "The open song has never been saved under a name of its own, so FL Studio could stop and ask for one. "
            "Nothing was saved.",
            "Ask the user to save the song once in FL Studio, under a name of its own. After that fl.save() works.",
        )
    if session.song_file is UNREPORTED:
        raise errors.ToolError(
            "operation_unsafe",
            f"{UNREPORTED.why}, and saving a song with no name makes FL Studio stop and ask for one. Nothing was saved.",
            UNREPORTED.fix,
            retryable=True,
        )
    if session._ensure_hello() is None:
        # A failed liveness probe does not shrink the save's documented
        # budget.  In session mode that probe crosses the broker first; using
        # 0 here made the resulting ctl.save error claim an expired request
        # even though no save request had received a zero-second timeout.
        raise session.link.not_answering("ctl.save", LIVE_ANSWER_SECONDS, "nothing was saved")


# A save that ended so was turned down before FL's save command ran. After any other error it may still come.
_NOT_ASKED = ("operation_unsafe", "fl_trial_unsupported", "unsupported_fl_build")


def still_saving(session: FLSession, pid: int, delays: Sequence[float] = (0.0,)) -> bool:
    """Whether FL can still make a save that this engine or one before it asked for, ``delays`` from now at the
    latest. Until the Bridge has seen that save end, or that FL has closed, FL is not asked again and nobody else
    edits."""
    for delay in delays:
        if delay:
            session._sleep(delay)
        if (asked := editor.SaveAsked.of(pid)) is None:
            return False
        said = session._report()
        if said.pid == pid and asked.is_made(said) and asked.done(pid):
            return False
    return True


def save_project(session: FLSession, delays: Sequence[float]) -> bool:
    """Save the live project to its .flp via FL's FPT_Save transport command. Whether FL was seen to have made the
    save, ``delays`` after it at the latest.

    Live-verified 2026-09-02: live tempo 145 in RAM then save_project made the
    on-disk .flp reparse to 145 (was 130). FL's globalTransport return for
    FPT_Save is a non-flag internal int that varies per call, so it is NOT
    surfaced - success is by-effect. ``require_can_save`` comes first.
    """
    file, pid = session.live.file, session.link.controlled_pid()
    if file.saves is None or pid is None:  # nothing would show when FL has made the save
        raise errors.bridge_not_reporting()
    if still_saving(session, pid):
        raise errors.save_not_made()
    save = file.save_asked()
    save.note(pid)
    try:
        asked = session.link.call("ctl.save", [file.saves], timeout=LIVE_ANSWER_SECONDS)
    except errors.ToolError as exc:
        if exc.refused or exc.category in _NOT_ASKED:
            save.done(pid)
        raise
    if asked is False:
        save.done(pid)
        raise errors.ToolError(
            "operation_unsafe",
            "The song was saved in FL Studio just now, perhaps as another file. Nothing was saved over it.",
            "Run it again.",
            retryable=True,
        )
    return not still_saving(session, pid, delays)


def _live_read(session: FLSession, op: str, args: list) -> object:
    """One live controller read: FL's answer, or a typed error naming why not."""
    if session._ensure_hello() is None:
        raise session.link.not_answering(op, LIVE_ANSWER_SECONDS, "nothing could be read")
    return session.link.call(op, args, timeout=LIVE_ANSWER_SECONDS)


def _live_write(session: FLSession, op: str, args: list) -> object:
    """One live controller write: FL's answer, or a typed error naming why not.
    Never a file fallback: the caller reads the change back from FL."""
    if session._ensure_hello() is None:
        raise session.link.not_answering(op, LIVE_ANSWER_SECONDS, "nothing was changed")
    return session.link.call(op, args, timeout=LIVE_ANSWER_SECONDS)


def _live_int(session: FLSession, op: str, args: list | None = None) -> int:
    value = _live_read(session, op, args or [])
    if isinstance(value, bool) or not isinstance(value, int):
        raise errors.fl_api_error(op, f"returned {value!r}, not an integer")
    return value


# -- bars -------------------------------------------------------------------------
# A beat is a quarter note. How many make a bar is the open song's to say.


def loop_mode(session: FLSession) -> int:
    """FL_LOOP_MODE_PATTERN or FL_LOOP_MODE_SONG: which of the two a play or a render follows."""
    return _live_int(session, "transport.getLoopMode")


def pattern_bar_beats(session: FLSession) -> float:
    """Beats in a bar of the project's time signature, which every pattern counts in."""
    ppq = _live_int(session, "general.getRecPPQ")
    bar_ticks = _live_int(session, "general.getRecPPB")
    if ppq <= 0 or bar_ticks <= 0:
        raise errors.fl_api_error("general.getRecPPB", f"returned {bar_ticks} ticks a bar at {ppq} a beat")
    return bar_ticks / ppq


def _ruler(session: FLSession, tick: int) -> tuple[int, int, int]:
    """The bar, step and tick FL's song ruler shows at ``tick``: the project's time
    signature and every signature marker before it. (general.getRecPPB ignores markers.)"""
    shown = str(_live_read(session, "arrangement.currentTimeHint", [FL_LOOP_MODE_SONG, tick]))
    try:
        bar, step, rest = map(int, shown.split(":"))
    except ValueError:
        raise errors.fl_api_error("arrangement.currentTimeHint", f"returned {shown!r}, not bar:step:tick") from None
    if bar < 1 or step < 1 or rest < 0:
        raise errors.fl_api_error("arrangement.currentTimeHint", f"returned an invalid song position {shown!r}")
    return bar, step, rest


def bar_start(session: FLSession, bar: int, loop_mode: int = FL_LOOP_MODE_SONG) -> float:
    """The beat at which ``bar`` starts: in the song, or inside a pattern."""
    beats = (bar - 1) * pattern_bar_beats(session)
    if loop_mode == FL_LOOP_MODE_PATTERN:
        return beats
    ppq = _live_int(session, "general.getRecPPQ")
    tick = round(beats * ppq)
    if _ruler(session, tick) != (bar, 1, 0):  # a signature marker moved it
        ticks = range(bar * FL_MAX_BAR_BEATS * ppq)
        tick = bisect.bisect_left(ticks, bar, key=lambda t: _ruler(session, t)[0])
        if tick == len(ticks) or _ruler(session, tick) != (bar, 1, 0):
            raise errors.fl_api_error("arrangement.currentTimeHint", f"could not locate the start of bar {bar}")
    return tick / ppq


def bars_match(session: FLSession, first: int, start: float, bars: int, beats_per_bar: float) -> bool:
    """Check each planned downbeat against the song ruler, including the section's end."""
    ppq = _live_int(session, "general.getRecPPQ")
    return all(
        _ruler(session, round((start + offset * beats_per_bar) * ppq)) == (first + offset, 1, 0)
        for offset in range(1, bars + 1)
    )


def bar_count(session: FLSession, beats: float, loop_mode: int = FL_LOOP_MODE_SONG) -> int:
    """How many bars the first ``beats`` beats of the song, or of a pattern, reach into."""
    if loop_mode == FL_LOOP_MODE_PATTERN:
        return max(1, math.ceil(beats / pattern_bar_beats(session) - 1e-9))
    ppq = _live_int(session, "general.getRecPPQ")
    return _ruler(session, max(0, math.ceil(beats * ppq - 1e-6) - 1))[0]


def live_arrangement_span(session: FLSession) -> RenderSpan:
    """How long FL's live arrangement plays from its start, in its current loop mode.

    THE answer to "how long is the arrangement": song mode reads the playlist's
    end, pattern mode the selected pattern's length, both at FL's live tempo.
    The saved .flp is never consulted: a trial FL never saves.
    """
    mode = loop_mode(session)
    tempo_bpm = _live_int(session, "mixer.getCurrentTempo") / 1000.0
    pattern: int | None = None
    source: Literal["song", "pattern"]
    if mode == FL_LOOP_MODE_SONG:
        source = "song"
        ppq = _live_int(session, "general.getRecPPQ")
        if ppq <= 0:
            raise errors.fl_api_error("general.getRecPPQ", f"returned {ppq} ticks per beat")
        last_tick = _live_int(session, "transport.getSongLength", [FL_SONGLENGTH_ABSTICKS])
        if last_tick <= 0:
            raise errors.ToolError(
                "render_failed",
                "FL is in song mode and its playlist is empty, so playing it records only silence.",
                "Place a pattern on the playlist, or switch FL to pattern mode, then render again.",
            )
        beats = (last_tick + 1) / ppq
    elif mode == FL_LOOP_MODE_PATTERN:
        source = "pattern"
        pattern = _live_int(session, "patterns.patternNumber")
        beats = _live_int(session, "patterns.getPatternLength", [pattern]) / FL_STEPS_PER_BEAT
    else:
        raise errors.fl_api_error("transport.getLoopMode", f"returned unknown loop mode {mode}")

    return RenderSpan(
        source=source,
        pattern=pattern,
        bars=bar_count(session, beats, mode),
        beats=beats,
        tempo_bpm=tempo_bpm,
        seconds=beats * 60.0 / tempo_bpm,
    )


def bar_range(session: FLSession, span: RenderSpan, start_bar: int, bars: int | None) -> RenderSpan:
    """The part of a live span from ``start_bar`` for ``bars`` bars (to its end when None).

    A range past the end is cut at the end, so the span says what actually plays; a
    start past the end is refused.
    """
    if isinstance(start_bar, bool) or not isinstance(start_bar, int) or start_bar < 1:
        raise errors.invalid_argument("fl.render", f"start_bar must be a whole number from 1, got {start_bar!r}")
    if bars is not None and (isinstance(bars, bool) or not isinstance(bars, int) or bars < 1):
        raise errors.invalid_argument("fl.render", f"bars must be a whole number from 1, or None, got {bars!r}")
    total = span.bars
    if start_bar > total:
        what = "song" if span.source == "song" else f"pattern {span.pattern}"
        raise errors.invalid_argument(
            "fl.render", f"the {what} is {total} bar{'s' if total != 1 else ''} long; start at bar 1 to {total}"
        )
    mode = FL_LOOP_MODE_SONG if span.source == "song" else FL_LOOP_MODE_PATTERN
    start = bar_start(session, start_bar, mode)
    end = span.beats if bars is None else min(span.beats, bar_start(session, start_bar + bars, mode))
    beats = end - start
    return span.model_copy(update={
        "start_bar": start_bar, "bars": total - start_bar + 1 if bars is None else min(bars, total - start_bar + 1),
        "start_beat": start, "beats": beats, "seconds": beats * 60.0 / span.tempo_bpm,
    })


def playing_notes(
    session: FLSession, state: SessionState, start: float, end: float, tool: str
) -> dict[int, bool] | None:
    """Per channel: does it have notes (or an audio clip) in the beats [start, end)
    about to play? None when unknown. Raises when the span starts past the end.

    Pattern mode loops the selected pattern; song mode plays the playlist. The
    playlist and the notes nobody wrote this session come from the song FL
    opened, with the clips added this session, so without that song the
    answer is unknown, never assumed. ``tool`` names the caller in a refusal.
    """
    loop_mode = _live_int(session, "transport.getLoopMode")
    if loop_mode == FL_LOOP_MODE_PATTERN:
        pattern = state.current_pattern
        if pattern is None:
            return None
        length = max(_live_int(session, "patterns.getPatternLength", [pattern]), 1) / FL_STEPS_PER_BEAT
        if start >= length:
            bars = bar_count(session, length, loop_mode)
            raise errors.invalid_argument(
                tool, f"pattern {pattern} is {bars} bar{'s' if bars != 1 else ''} long; start at bar 1 to {bars}"
            )
        try:
            notes = session.all_notes()
        except errors.NotePlaneUnavailable:
            return None
        return {
            c.index: any(overlaps_looped(n, start, end, length) for n in notes.get((pattern, c.index), []))
            for c in state.channels
        }
    if loop_mode != FL_LOOP_MODE_SONG:
        raise errors.fl_api_error("transport.getLoopMode", f"returned unknown loop mode {loop_mode}")
    last_tick = _live_int(session, "transport.getSongLength", [FL_SONGLENGTH_ABSTICKS])
    if last_tick <= 0:
        raise errors.ToolError(
            "invalid_argument",
            "FL is in song mode and its playlist is empty, so nothing would play.",
            f"Place a pattern on the playlist, or switch FL to pattern mode, then {tool} again.",
        )
    ppq = state.ppq or 1
    if start * ppq > last_tick:
        bars = bar_count(session, (last_tick + 1) / ppq)
        raise errors.invalid_argument(tool, f"the song is {bars} bars long; start at bar 1 to {bars}")
    try:
        notes = session.all_notes()
    except errors.NotePlaneUnavailable:
        return None
    # The song FL opened, plus the clips Pattern.place and Pattern.automate added since.
    clips = [clip for clip in session.playlist() if clip.start < end and clip.start + clip.length > start]
    patterns = {clip.pattern for clip in clips if clip.pattern is not None}
    audio_clips = {clip.channel for clip in clips if clip.channel is not None}
    return {
        c.index: c.index in audio_clips or any(notes.get((p, c.index)) for p in patterns) for c in state.channels
    }


def overlaps_looped(note: Note, start: float, end: float, length: float) -> bool:
    """Whether a note in a pattern of ``length`` beats, looping, sounds in [start, end)."""
    first = math.floor((start - note.start - note.length) / length)
    return any(
        note.start + k * length < end and note.start + note.length + k * length > start
        for k in range(first, math.ceil((end - note.start) / length) + 1)
    )


def _play_seconds(span: RenderSpan) -> float:
    """How long one render of ``span`` holds FL: the quiet before it, the span, its decay tail, and the settle."""
    return playback.QUIET_SECONDS + span.seconds + RENDER_TAIL_SECONDS + RENDER_SETTLE_SECONDS


def _check_capture_length(span: RenderSpan) -> None:
    if span.seconds + RENDER_TAIL_SECONDS > CAPTURE_MAX_SECONDS:
        raise errors.ToolError(
            "render_failed",
            f"The live {span.source} is {span.beats:g} beats at {span.tempo_bpm:g} BPM ({span.seconds:.1f} s); "
            f"a render records at most {CAPTURE_MAX_SECONDS:g} s including its "
            f"{RENDER_TAIL_SECONDS:g} s tail.",
            "Render fewer bars (bars=, start_bar=), shorten the arrangement or raise the tempo.",
        )


def _capture_start(session: FLSession, seconds: float, timeout: float) -> SpoolResponse:
    """Arm the Bridge's capture, first stopping whatever capture it still has armed.

    The Bridge holds one capture and refuses a start while one is armed; only a
    capture_stop disarms it. A start it acknowledged after this side gave up, or
    a server that died mid-render, left it armed with nobody to stop it, and every
    later render failed "could not start recording" until FL was restarted (box
    take base-phonk-opus, 2026-11-02: ten renders over seven minutes). Renders are
    single-flight per FL, so whatever is armed at start time is a leftover: one
    rule, a stop before every start, clears it (with nothing armed the Bridge
    answers "no active capture" and nothing changes).
    """
    with session._transport_use():
        try:
            stopped = session.transport.send("capture_stop")
            session.transport.await_response(stopped, timeout=timeout)
        except (errors.ToolError, CarrierUnavailable) as exc:
            log.warning("could not clear the Bridge's capture before a render: %s", exc)
        started = session.transport.send("capture_start", seconds=seconds)
        return session.transport.await_response(started, timeout=timeout)


def _live_render(
    session: FLSession, output: Path, seconds: float, *, start_tick: int = 0, refuse_silence: bool = True
) -> tuple[Path, bool]:
    """Play the live arrangement from ``start_tick`` while the master Bridge records it;
    return the WAV and whether it recorded silence (audio.SILENCE_LUFS).

    The Bridge starts recording when FL starts playing, wherever it plays from. A
    silent recording of the whole mix means FL's audio path is broken, so it is
    refused; a range or a soloed render may be silent, and is returned saying so.
    """
    response_timeout = min(10.0, max(2.0, seconds / 2.0 + 2.0))
    # The Bridge starts recording when FL starts playing, so a playing song is stopped first.
    playback.silence(session, "render_failed", "the render", time.sleep)
    start = _capture_start(session, seconds, response_timeout)
    if not start.ok:
        log.warning("the Bridge refused capture_start: %s", start.err)
        raise errors.ToolError(
            "render_failed",
            "FL Studio could not start recording.",
            "Retry the render in a moment.",
            retryable=True,
        )
    try:
        with playback.stopping(session):
            # Position is a controller operation, so it remains on the control wire
            # rather than reaching from the Bridge into FL on a mixer callback.
            # The song's start in FL's default mode (a fraction of the song), as every render
            # until 2026-11-03; any other bar in absolute ticks, as fl.check positions.
            position = [0] if start_tick == 0 else [start_tick, FL_SONGLENGTH_ABSTICKS]
            positioned = session.link.request("transport.setSongPos", position, timeout=LIVE_ANSWER_SECONDS)
            if not positioned.ok:
                raise errors.ToolError(
                    "render_failed",
                    positioned.err or "FL refused loop start",
                    "Wait for FL to settle, then retry.",
                    retryable=True,
                )
            session.link.command("transport.start")
            # The Bridge ends recording at its requested frame count. This is only
            # the bounded transport wait before we ask it to finalize the WAV.
            time.sleep(seconds + RENDER_SETTLE_SECONDS)
    finally:
        with session._transport_use():
            stopped_cmd = session.transport.send("capture_stop")
            stopped = session.transport.await_response(stopped_cmd, timeout=response_timeout)

    if not stopped.ok or not stopped.path or stopped.frames_written is None:
        log.warning("Bridge capture_stop failed: %s", stopped.err)
        raise errors.ToolError(
            "render_failed",
            "The render recorded no audio.",
            "FL's audio output may be unavailable. Retry the render.",
            retryable=True,
        )
    captured = Path(stopped.path)
    if not captured.is_file() or captured.stat().st_size <= 44:
        log.warning("Bridge capture WAV %s is missing or empty", captured)
        raise errors.ToolError(
            "render_failed",
            "The render's recording is missing or empty.",
            "Retry the render.",
            retryable=True,
        )
    expected_frames = start.frames_requested
    if (
        start.sample_rate is None
        or expected_frames is None
        or stopped.sample_rate != start.sample_rate
        or stopped.drop_count
        or abs(stopped.frames_written - expected_frames) > expected_frames * 0.01
    ):
        log.warning(
            "Bridge capture did not verify: requested=%s written=%s rate=%s drops=%s",
            expected_frames, stopped.frames_written, stopped.sample_rate, stopped.drop_count,
        )
        raise errors.ToolError(
            "render_failed",
            "The render's recording was incomplete (audio dropped out while recording).",
            "Retry the render.",
            retryable=True,
        )
    try:
        frames, rate = audio.wav_format(captured)
        lufs = audio.integrated_lufs(captured)
    except (OSError, ValueError) as exc:
        log.warning("Bridge WAV %s could not be read: %s", captured, exc)
        raise errors.ToolError(
            "render_failed",
            f"The render's recording could not be read: {exc}.",
            "Retry the render.",
            retryable=True,
        ) from exc
    silent = lufs <= audio.SILENCE_LUFS
    if (
        rate != start.sample_rate
        or abs(frames - expected_frames) > expected_frames * 0.01
        or (refuse_silence and silent)
    ):
        log.warning(
            "Bridge WAV did not verify: frames=%s/%s rate=%s/%s lufs=%.1f",
            frames, expected_frames, rate, start.sample_rate, lufs,
        )
        refused = refuse_silence and silent
        raise errors.ToolError(
            "render_failed",
            "The render recorded silence." if refused else "The render's recording was incomplete.",
            "Check that the song has notes on channels that make sound, then render again."
            if refused
            else "Retry the render.",
            retryable=True,
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(captured, output)
    return output, silent


def _prepare_render(session: FLSession, start_bar: int, bars: int | None) -> tuple[RenderSpan, RenderSpan, int]:
    """The live span, the part of it to record, and the absolute tick it starts at."""
    if not heartbeat_live(session._report()):
        log.warning("render refused: the Master-insert Bridge is not live (check bridge_heartbeat.txt)")
        raise errors.fl_not_prepared("render_failed", "nothing was recorded")
    whole = live_arrangement_span(session)
    span = bar_range(session, whole, start_bar, bars)
    start_tick = 0
    if start_bar > 1:
        ppq = _live_int(session, "general.getRecPPQ")
        if ppq <= 0:
            raise errors.fl_api_error("general.getRecPPQ", f"returned {ppq} ticks per beat")
        start_tick = round(span.start_beat * ppq)
    return whole, span, start_tick


def render_wav(
    session: FLSession,
    output: Path,
    *,
    start_bar: int = 1,
    bars: int | None = None,
    solo: Sequence[int] = (),
    mute: Sequence[int] = (),
) -> RenderReceipt:
    """Play the live arrangement once, or ``bars`` bars of it from ``start_bar``, and
    record the live mix; with ``solo``/``mute``, only those channels sound (audition).

    The length is FL's own, read live just before the capture
    (live_arrangement_span); nothing is saved first, so a trial FL renders
    exactly like a licensed one. The Bridge and FL audio output device are
    required: it fails loudly when that live path is unavailable.
    """
    whole, span, start_tick = _prepare_render(session, start_bar, bars)
    _check_capture_length(span)
    budget.require(_play_seconds(span), "This render", RENDER_SPLIT)
    everything = span.beats == whole.beats and not solo and not mute
    with audition(session, solo, mute):
        path, silent = _live_render(
            session,
            output.expanduser().resolve(),
            span.seconds + RENDER_TAIL_SECONDS,
            start_tick=start_tick,
            refuse_silence=everything,
        )
    return RenderReceipt(path=path, span=span, solo=sorted(solo), mute=sorted(mute), silent=silent)


def render_stems(
    session: FLSession,
    output: Path,
    by: str,
    *,
    start_bar: int = 1,
    bars: int | None = None,
    channels: Sequence[int] = (),
) -> StemsReceipt:
    """One render per channel (``by="channels"``) or per mixer track, soloing the
    channels routed to it (``by="mixer"``): the Bridge records only the master, so
    each stem is its own play. Files are named ``<output stem>-<label>.wav`` beside
    ``output``.

    Only channels with notes (or an audio clip) in the bars played are recorded, and
    only the mixer tracks they feed: a silent stem costs a full play (box run
    2026-11-03: 20 of 23 stems were empty and took most of 6.5 minutes). The rest
    are reported as ``skipped``. When the session cannot tell (no copy of the song
    FL opened), every channel is recorded. ``channels`` names the channels to record
    instead, each alone, notes or not.

    A stem may still be silent, so none is refused for silence; the whole set is
    bounded like one render, at CAPTURE_MAX_SECONDS of recording.
    """
    if by not in ("channels", "mixer"):
        raise errors.invalid_argument("fl.render", f'stems must be "channels" or "mixer", got {by!r}')
    if channels and by != "channels":
        raise errors.invalid_argument("fl.render", "a list of stems names channels; it cannot be mixer stems")
    state = session.snapshot()
    rack = {c.index: c for c in state.channels}
    if not rack:
        raise errors.invalid_argument("fl.render", "FL has no channels to record stems of")
    missing = [c for c in channels if c not in rack]
    if missing:
        raise errors.invalid_argument("fl.render", f"no channel at index {', '.join(map(str, missing))}")
    _, span, start_tick = _prepare_render(session, start_bar, bars)
    if channels:
        heard, skipped = list(dict.fromkeys(channels)), []
    else:
        playing = playing_notes(session, state, span.start_beat, span.start_beat + span.beats, "fl.render")
        heard = [i for i in rack if playing is None or playing.get(i)]
        skipped = [i for i in rack if i not in heard]
    if by == "channels":
        groups = [(f"{i}-{rack[i].name}", (i,)) for i in heard]
    else:
        names = {t.index: t.name for t in state.mixer}
        tracks = sorted({rack[i].mixer_track for i in heard if rack[i].mixer_track is not None})
        groups = [
            (f"mixer{t}-{names.get(t, '')}", tuple(i for i in heard if rack[i].mixer_track == t)) for t in tracks
        ]
    if not groups:
        last = span.start_bar + span.bars - 1
        where = f"bar {last}" if last == span.start_bar else f"bars {span.start_bar}-{last}"
        raise errors.ToolError(
            "invalid_argument",
            f"No channel has notes in {where}, so there are no stems to record.",
            'Render bars that have notes, or name the channels to record: stems=["Bass", "Kick"].',
        )
    recorded = len(groups) * (span.seconds + RENDER_TAIL_SECONDS)
    if recorded > CAPTURE_MAX_SECONDS:
        raise errors.ToolError(
            "render_failed",
            f"{len(groups)} stems of {span.seconds:.1f} s each record {recorded:.0f} s; "
            f"one call records at most {CAPTURE_MAX_SECONDS:g} s.",
            "Render fewer bars (bars=, start_bar=), or name fewer channels (stems=[...]).",
        )
    budget.require(
        len(groups) * _play_seconds(span),
        f"Recording {len(groups)} stems",
        f"{RENDER_SPLIT}, or name fewer channels (stems=[...])",
    )
    receipts = []
    with Rack(session) as mutes:
        for label, solo in groups:
            mutes.hear(solo)
            path, silent = _live_render(
                session,
                output.expanduser().resolve().with_name(f"{output.stem}-{_label(label)}.wav"),
                span.seconds + RENDER_TAIL_SECONDS,
                start_tick=start_tick,
                refuse_silence=False,
            )
            receipts.append(RenderReceipt(path=path, span=span, solo=list(solo), silent=silent))
    return StemsReceipt(stems=receipts, skipped=skipped)


def _label(text: str) -> str:
    """A file-name-safe stem label: letters, digits and dashes, at most 40 characters."""
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[:40] or "stem"


def set_tempo(session: FLSession, bpm: float) -> float:
    """Live only, confirmed via the getCurrentTempo readback (BPM x 1000), which it returns.
    When FL does not answer it raises: the saved song is never rewritten in its place,
    which would need FL killed and reopened and would lose its unsaved work."""
    if session._ensure_hello() is None:
        raise session.link.not_answering("mixer.setCurrentTempo", LIVE_ANSWER_SECONDS, "the tempo was not changed")
    resp = session.link.request("mixer.setCurrentTempo", [bpm, 1], timeout=LIVE_ANSWER_SECONDS)
    if not resp.ok:
        # Unsafe-at-current-time means busy (warm-up window after a
        # load, addendum A6) - retryable, and NEVER a fallthrough.
        if errors.is_operation_unsafe(resp.err or ""):
            raise errors.operation_unsafe("mixer.setCurrentTempo")
        raise WriteRejected(
            f"mixer.setCurrentTempo({bpm}) failed inside FL: {resp.err}",
            "fl.tempo shows the tempo FL has. It can be 10 to 999 BPM.",
        )
    readback = session.link.request("mixer.getCurrentTempo", timeout=LIVE_ANSWER_SECONDS)
    if not readback.ok or readback.ret is None:
        raise WriteRejected(
            f"FL Studio took the tempo but did not report it back ({readback.err}).",
            "fl.tempo shows the tempo FL has.",
        )
    return float(readback.ret) / 1000.0


CHANNEL_LEVELS = "fl.channels shows the levels FL has."
_CHANNEL_LEVEL_READS = (
    ("volume", "channels.getChannelVolume", lambda channel: [channel, False]),  # 0..1, not dB
    ("pan", "channels.getChannelPan", lambda channel: [channel]),
    ("pitch_semitones", "channels.getChannelPitch", lambda channel: [channel, PITCH_SEMITONES]),
)


def set_channel_levels(
    session: FLSession,
    channel: int,
    *,
    volume: float | None = None,
    pan: float | None = None,
    pitch_semitones: int | None = None,
) -> ChannelLevels:
    """Live only, all-or-nothing per call: a mid-call failure raises with what already
    landed, and when FL does not answer nothing is written (the saved song is never
    rewritten in its place)."""
    if volume is None and pan is None and pitch_semitones is None:
        raise ValueError("nothing to change - pass volume, pan and/or pitch_semitones")

    if session._ensure_hello() is None:
        raise session.link.not_answering("channels.setChannelVolume", LIVE_ANSWER_SECONDS, "the levels were not changed")
    requested = [
        ("volume", "channels.setChannelVolume", [channel, volume, PICKUP_NONE]),
        ("pan", "channels.setChannelPan", [channel, pan, PICKUP_NONE]),
        ("pitch_semitones", "channels.setChannelPitch", [channel, pitch_semitones, PITCH_SEMITONES, PICKUP_NONE]),
    ]
    applied: list[str] = []
    for field_name, op, args in requested:
        if args[1] is None:
            continue
        resp = session.link.request(op, args, timeout=LIVE_ANSWER_SECONDS)
        if not resp.ok:
            if errors.is_operation_unsafe(resp.err or ""):
                failed = errors.operation_unsafe(op)  # busy, not broken (A6)
            else:
                failed = WriteRejected(f"{op} failed inside FL: {resp.err}.", CHANNEL_LEVELS)
            raise errors.partly_done(failed, field_name, applied) if applied else failed
        applied.append(field_name)

    readbacks = {}
    for field_name, op, get_args in _CHANNEL_LEVEL_READS:
        resp = session.link.request(op, get_args(channel), timeout=LIVE_ANSWER_SECONDS)
        if not resp.ok or resp.ret is None:
            raise WriteRejected(
                f"FL Studio took the levels but did not report {op} back ({resp.err}).",
                CHANNEL_LEVELS,
            )
        readbacks[field_name] = resp.ret
    return ChannelLevels(
        channel=channel,
        volume=float(readbacks["volume"]),
        pan=float(readbacks["pan"]),
        pitch_semitones=round(float(readbacks["pitch_semitones"])),
    )


# -- plugin parameters (live-only; E2-verified ops) --------------------------
#
# A generator's parameters exist only inside the running plugin - there is
# no file representation we can honestly edit (plugin state is an opaque
# vendor blob). So this surface is live-or-error, never a file fallback.


def plugin_read(session: FLSession, op: str, args: list, *, channel: int, slot: int, lacks: str) -> object:
    """One plugins.* read of a channel's instrument (``slot`` GENERATOR_SLOT) or of a mixer
    effect. A sampler channel has no instrument plugin, and FL answers every plugins.* call
    on it with "Plugin not valid" (live, API 45): that is errors.not_a_plugin, naming what
    the caller wanted (``lacks``), not an FL failure."""
    try:
        return _live_read(session, op, args)
    except errors.ToolError as exc:
        if slot == GENERATOR_SLOT and exc.category == "fl_api_error" and PLUGIN_NOT_VALID in exc.message.lower():
            name = str(_live_read(session, "channels.getChannelName", [channel]))
            raise errors.not_a_plugin(name, lacks) from exc
        raise


def plugin_param_count(session: FLSession, index: int, slot: int) -> int:
    """How many parameters the plugin has: a channel's instrument, or with ``slot`` the
    effect in that slot of mixer track ``index``; a sampler channel raises not_a_plugin."""
    count = plugin_read(session, "plugins.getParamCount", [index, slot], channel=index, slot=slot, lacks="parameters")
    if type(count) is not int or count < 0:
        raise errors.fl_api_error("plugins.getParamCount", f"invalid parameter count {count!r}")
    return count


def check_name(where: str, expected: str, actual: object, lookup: str) -> None:
    """An index can acquire a new occupant between SDK calls, or during lookup."""
    if actual != expected:
        raise errors.ToolError(
            "unknown_target", f"{where} changed from {expected!r} to {actual!r}.",
            f"Read {lookup} and choose the intended target again.",
        )


def channel_index(session: FLSession, target: ChannelTarget) -> int:
    """Explicit indices address the current occupant. SDK handles must still match."""
    if isinstance(target, int):
        return target
    actual = _live_read(session, "channels.getChannelName", [target.index])
    label = f"Channel {target.index}"
    check_name(label, target.name, label if actual == "" else actual, "fl.channels")
    return target.index


def plugin_name(session: FLSession, index: int, slot: int) -> str:
    name = _live_read(session, "plugins.getPluginName", [index, slot, False])
    if not isinstance(name, str) or not name.strip():
        raise errors.fl_api_error("plugins.getPluginName", f"FL returned no plugin name for index {index}, slot {slot}")
    return name


def check_effect(session: FLSession, effect: MixerEffect) -> None:
    actual = plugin_name(session, effect.mixer_track, effect.slot)
    check_name(f"Mixer track {effect.mixer_track} slot {effect.slot}", effect.plugin, actual, "fl.mixer")


def _plugin_model(session: FLSession, index: int, slot: int) -> PluginParamModel | None:
    """Select static semantics only when the session was explicitly given them."""
    if not session.plugin_param_models:
        return None
    plugin = plugin_name(session, index, slot)
    return next((model for model in session.plugin_param_models if model.plugin == plugin), None)


def _spec(model: PluginParamModel | None, index: int, name: str) -> PluginParamSpec | None:
    if model is None:
        return None
    return next((item for item in model.parameters if item.index == index and item.name == name), None)


def _option_index(spec: PluginParamSpec, value: float) -> int:
    assert spec.options is not None
    if len(spec.options) == 1:
        return 0
    return round(value * (len(spec.options) - 1))


def _display(value: float, spec: PluginParamSpec | None) -> str:
    if spec is None:
        return f"{value:g}"
    if spec.options is not None:
        return spec.options[_option_index(spec, value)]
    if spec.minimum is not None and spec.maximum is not None:
        shown = spec.minimum + value * (spec.maximum - spec.minimum)
        if spec.step is not None:
            shown = round((shown - spec.minimum) / spec.step) * spec.step + spec.minimum
        suffix = f" {spec.unit}" if spec.unit else ""
        return f"{shown:g}{suffix}"
    return f"{value:g}"


def _shown(session: FLSession, index: int, channel: int, slot: int) -> str | None:
    """FL's own text for a parameter's value ("-35.4dB", "20.0:1", "14.92ms"), or None
    where the plugin gives none: FL documents getParamValueString for some plugins only."""
    try:
        shown = _live_read(session, "plugins.getParamValueString", [index, channel, slot])
    except errors.ToolError:
        return None
    return shown if isinstance(shown, str) and shown else None


def _param(
    index: int, name: str, value: float, spec: PluginParamSpec | None, shown: str | None = None
) -> PluginParam:
    """A captured model's display wins; FL's own text is next; the number last."""
    return PluginParam(
        index=index,
        name=name,
        value=value,
        display=_display(value, spec) if spec is not None or shown is None else shown,
        kind=spec.kind if spec is not None else "continuous",
        options=list(spec.options) if spec is not None and spec.options is not None else None,
        minimum=spec.minimum if spec is not None else None,
        maximum=spec.maximum if spec is not None else None,
        step=spec.step if spec is not None else None,
        unit=spec.unit if spec is not None else None,
    )


def _normalized(value: object) -> bool:
    return isinstance(value, Real) and not isinstance(value, bool) and 0 <= value <= 1


def _resolve_value(value: float | str, spec: PluginParamSpec | None) -> float:
    def invalid(fix: str) -> errors.ToolError:
        return errors.ToolError("invalid_argument", f"Invalid parameter value {value!r}.", fix)

    if not isinstance(value, str):
        if not _normalized(value):
            raise invalid("Pass a finite normalized number from 0 to 1.")
        return float(value)
    if spec is None:
        raise invalid("This control has no known labels. Pass a number from 0 to 1 without quotes.")
    if spec.options is not None:
        option = next(
            (index for index, label in enumerate(spec.options) if label.casefold() == value.casefold()),
            None,
        )
        if option is None:
            raise invalid(f"For {spec.name!r}, choose from {errors.candidate_preview(list(spec.options))}.")
        return option / max(len(spec.options) - 1, 1)
    if spec.minimum is None or spec.maximum is None or spec.minimum >= spec.maximum:
        raise invalid(f"{spec.name!r} has no known display range. Pass a number from 0 to 1.")
    suffix = f" {spec.unit}" if spec.unit else ""
    text = value.removesuffix(suffix).strip() if suffix else value.strip()
    match = _NUMBER.fullmatch(text)
    shown = float(match.group(1)) if match else None
    if shown is None or not spec.minimum <= shown <= spec.maximum:
        raise invalid(f"Use {spec.minimum:g} to {spec.maximum:g}{suffix} for {spec.name!r}.")
    return (shown - spec.minimum) / (spec.maximum - spec.minimum)


def plugin_params(
    session: FLSession,
    channel: int,
    *,
    slot: int = GENERATOR_SLOT,
    query: str | None = None,
    limit: int = PLUGIN_PARAMS_DEFAULT_LIMIT,
) -> PluginParams:
    """A plugin's parameters (name + normalized value): the channel's generator, or
    with ``slot`` the effect in that slot of mixer track ``channel``.

    ``query`` filters by case-insensitive substring; ``limit`` bounds the
    result because big synths are BIG (Sytrus: 597 params). FL reads them all in
    one round trip (``state.plugin_params``)."""
    count = plugin_param_count(session, channel, slot)  # a sampler channel raises not_a_plugin here
    model = _plugin_model(session, channel, slot)
    rows = _live_read(session, "state.plugin_params", [channel, slot, query, limit])
    out: list[PluginParam] = []
    if not isinstance(rows, list) or len(rows) > limit:
        raise errors.fl_api_error("state.plugin_params", "invalid parameter list")
    for row in rows:
        if not isinstance(row, list) or len(row) != 4:
            raise errors.fl_api_error("state.plugin_params", "incomplete parameter")
        index, name, value, shown = row
        if (
            type(index) is not int or not 0 <= index < count or (out and index <= out[-1].index)
            or not isinstance(name, str) or (query and query.lower() not in name.lower())
            or not _normalized(value) or (shown is not None and not isinstance(shown, str))
        ):
            raise errors.fl_api_error("state.plugin_params", "inconsistent parameter list")
        spec = _spec(model, index, name)
        out.append(_param(index, name, value, spec, None if spec else shown))
    return PluginParams(out, count=count, limit=limit)


def resolve_param(session: FLSession, channel: int, slot: int, param: int | str) -> tuple[int, str]:
    """Parameter edits and automation share the controller's single filtered search."""
    where = f"channel {channel}" if slot == GENERATOR_SLOT else f"mixer track {channel} slot {slot}"
    listing = "Channel.params()" if slot == GENERATOR_SLOT else "Effect.params()"
    if isinstance(param, str):
        matches = plugin_params(session, channel, slot=slot, query=param)
        exact = [p for p in matches if p.name.lower() == param.lower()]
        chosen = exact or matches
        # Even an exact name may repeat beyond the returned page.
        truncated = len(matches) == matches.limit < matches.count
        if not param.strip() or len(chosen) != 1 or truncated:
            choices = [f"{p.index}: {p.name}" for p in chosen[:8]]
            reason = "not fully listed" if truncated else "ambiguous" if matches else "unknown"
            raise errors.ToolError(
                "unknown_target",
                f"Parameter {param!r} is {reason} on {where}.",
                f"Choose an index from {listing}." + (f" Matches: {', '.join(choices)}." if choices else ""),
                candidates=choices,
            )
        index = chosen[0].index
    else:
        if isinstance(param, bool) or not isinstance(param, int):
            raise errors.invalid_argument("parameter", f"use a name or integer index from {listing}, got {param!r}")
        index = param
        count = plugin_param_count(session, channel, slot)
        if not 0 <= index < count:
            raise errors.ToolError(
                "invalid_argument", f"No parameter at index {index} on {where}.",
                f"Choose an index from {listing}." if count else "Choose a plugin with parameters.",
            )

    name = _live_read(session, "plugins.getParamName", [index, channel, slot])
    if not isinstance(name, str):
        raise errors.fl_api_error("plugins.getParamName", f"invalid name for parameter {index}")
    if isinstance(param, str):
        check_name(f"Parameter {index}", chosen[0].name, name, listing)
    return index, name


def set_plugin_param(
    session: FLSession, target: ChannelTarget | MixerEffect, param: int | str, value: float | str,
) -> PluginParam:
    """Set one parameter (by index, or by unique name/substring) and return
    the READBACK. FL quantizes to the plugin's own step grid, so the
    confirmed value may differ slightly from the request - beyond
    PLUGIN_PARAM_TOLERANCE it raises instead of pretending."""
    if isinstance(target, MixerEffect):
        channel, slot = target.mixer_track, target.slot
    else:
        channel, slot = channel_index(session, target), GENERATOR_SLOT
    index, name = resolve_param(session, channel, slot, param)
    model = _plugin_model(session, channel, slot)
    requested = _resolve_value(value, _spec(model, index, name))

    def read_value() -> float:
        raw = _live_read(session, "plugins.getParamValue", [index, channel, slot])
        if not _normalized(raw):
            raise errors.fl_api_error("plugins.getParamValue", f"invalid value for {name!r}")
        return float(raw)

    read_value()  # a parameter FL cannot report could not be confirmed
    if isinstance(target, MixerEffect):
        # FL can swap a plugin during parameter lookup. Check before
        # sending a value to the new occupant of this slot.
        check_effect(session, target)
    else:
        channel_index(session, target)
    # FL's generic plugin API is positional: value first, then the index
    # advertised by getParamCount/getParamName/getParamValue.
    session.link.call(
        "plugins.setParamValue",
        [requested, index, channel, slot, PICKUP_NONE],
        timeout=LIVE_ANSWER_SECONDS,
    )

    confirmed = read_value()
    if abs(confirmed - requested) > PLUGIN_PARAM_TOLERANCE:
        raise WriteRejected(
            f"param {name!r} readback {confirmed} is not the requested {requested}",
            "params() shows the value the control has.",
        )
    spec = _spec(model, index, name)
    return _param(index, name, confirmed, spec, None if spec else _shown(session, index, channel, slot))
