"""fl.meters(): live proof from FL itself that each channel makes sound.

FL plays a short span while its controller script reads FL's own mixer meters
(``mixer.getTrackPeaks``, API v1: the current peak of a mixer track, 1.0 = 0
dBFS) and keeps each track's loudest reading (a listen job, jobs.py). A channel
is heard on the mixer track it is routed to (``channels.getTargetFxTrack``,
carried by ``state.snapshot``). The readings are taken inside FL, on its idle
loop, and only while its playhead is inside the bars asked for: read from here,
a sweep came too late for a hit at the end of a bar and counted the next bar's
first one (#501), and many of them left FL not answering (#317).

What the meters cannot say is reported as such, never guessed: two channels on
one mixer track are measured together, and a channel routed straight to the
master shares its meter with the whole mix. Why a channel is silent is named
only from what FL or the session's note record states (muted, a muted mixer
track, zero volume, no notes in the bars played). FL is left stopped, with no
mute or solo state touched.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from fl_mcp import budget, errors
from fl_mcp.schemas import CHECK_MAX_BARS, Channel, ChannelCheck, CheckResult, MixerTrack, SessionState

from . import controls, jobs, playback
from .controls import FL_SONGLENGTH_ABSTICKS, FL_STEPS_PER_BEAT, _live_int
from .link import LIVE_ANSWER_SECONDS

if TYPE_CHECKING:
    from .facade import FLSession

# FL's mixer track 0 is the master.
MASTER = 0
# At or below -60 dBFS a meter's peak reads as silence. A meter shows a peak level, not the
# loudness a render is judged silent by (audio.SILENCE_LUFS), so the two are different numbers.
SILENCE_DBFS = -60.0


def check(
    session: FLSession,
    start_bar: int,
    bars: int,
    *,
    sleep: Callable[[float], None],
) -> CheckResult:
    """Play ``bars`` bars from ``start_bar`` and report which channels sounded."""
    if isinstance(start_bar, bool) or not isinstance(start_bar, int) or start_bar < 1:
        raise errors.invalid_argument("check", f"start_bar must be a whole number from 1, got {start_bar!r}")
    if isinstance(bars, bool) or not isinstance(bars, int) or not 1 <= bars <= CHECK_MAX_BARS:
        raise errors.invalid_argument("check", f"bars must be a whole number from 1 to {CHECK_MAX_BARS}, got {bars!r}")
    if session._ensure_hello() is None:
        raise session.link.not_answering("ctl.hello", LIVE_ANSWER_SECONDS, "nothing could be played")
    state = session.snapshot()
    if state.tempo_bpm is None or not state.ppq:
        raise errors.fl_api_error("state.snapshot", "it reported no tempo or ticks per beat")
    mode = controls.loop_mode(session)
    start_beat = controls.bar_start(session, start_bar, mode)
    end_beat = controls.bar_start(session, start_bar + bars, mode)
    playing = controls.playing_notes(session, state, start_beat, end_beat, "check")
    seconds = (end_beat - start_beat) * 60.0 / state.tempo_bpm
    budget.require(playback.QUIET_SECONDS + seconds, "This meter check", "check fewer bars")
    tracks = sorted({MASTER} | {c.mixer_track for c in state.channels if c.mixer_track is not None})

    span = f"bars {start_bar}-{start_bar + bars - 1}"
    start, end = round(start_beat * state.ppq), round(end_beat * state.ppq)
    spec: dict[str, object] = {"mode": "listen", "start": start, "meters": tracks}
    if mode == controls.FL_LOOP_MODE_PATTERN:
        steps = _live_int(session, "patterns.getPatternLength", [state.current_pattern])
        spec["lap"] = max(steps, 1) * state.ppq // FL_STEPS_PER_BEAT
    else:  # nothing plays past the song's end
        end = min(end, _live_int(session, "transport.getSongLength", [FL_SONGLENGTH_ABSTICKS]) + 1)
    spec["length"] = end - start
    playback.silence(session, "control_plane_unavailable", "the meter check", sleep)
    peaks = _listen(session, spec, tracks, seconds, span)

    levels = {track: _dbfs(peak) for track, peak in peaks.items()}
    results = _attribute(state, levels, playing, span)
    return CheckResult(
        start_bar=start_bar,
        bars=bars,
        seconds=round(seconds, 2),
        master_peak_dbfs=levels[MASTER],
        channels=results,
        summary=_summary(results, levels[MASTER], start_bar, bars),
    )


def _listen(
    session: FLSession, spec: dict[str, object], tracks: list[int], seconds: float, span: str
) -> dict[int, float]:
    """Each track's loudest reading while FL played the bars, 1.0 = 0 dBFS."""

    def unknown(detail: str) -> errors.ToolError:
        return errors.ToolError(
            "control_plane_unavailable",
            f"{detail} Which channels sound in {span} is unknown.",
            "Leave FL playing until the check ends, then run it again.",
            retryable=True,
        )

    status = jobs.run(session, spec, seconds, f"the meter check of {span}", unknown)
    if status["phase"] == "failed":
        raise unknown(f"FL stopped or moved before {span} had played: {status.get('error')}.")
    if status.get("first") is None:  # The initial zero peaks are not measurements.
        raise errors.ToolError(
            "control_plane_unavailable",
            f"FL took no meter reading in {span}. Which channels sound in {span} is unknown.",
            "Tell the user the requested bars could not be measured.",
        )
    answer = status.get("peaks")
    try:
        peaks = {track: float(peak) for track, peak in answer}
    except (TypeError, ValueError) as exc:
        raise errors.fl_api_error("ctl.job", f"returned malformed meter peaks {answer!r}") from exc
    if sorted(peaks) != tracks:
        raise errors.fl_api_error("ctl.job", f"returned {answer!r}, not a peak for each of tracks {tracks}")
    return peaks


def _dbfs(peak: float) -> float | None:
    """A meter reading in dBFS, or None for silence."""
    if peak <= 0:
        return None
    level = 20 * math.log10(peak)
    return round(level, 1) if level > SILENCE_DBFS else None


def _attribute(
    state: SessionState, levels: dict[int, float | None], playing: dict[int, bool] | None, span: str
) -> list[ChannelCheck]:
    """Turn mixer-track levels into a per-channel verdict, saying what is shared.

    FL's own state (a mute, a zero volume) settles a channel as silent outright.
    The session's note record ("no notes in these bars") only decides between
    channels that share a meter; a channel alone on a track that sounded is
    taken at the meter's word.
    """
    mixer = {t.index: t for t in state.mixer}

    def track_of(channel: Channel) -> int:
        return channel.mixer_track if channel.mixer_track is not None else MASTER

    fl_silenced = {c.index: _fl_silence(c, mixer.get(track_of(c))) for c in state.channels}
    no_notes = {
        c.index: f"it has no notes in {span}" if playing is not None and not playing.get(c.index) else None
        for c in state.channels
    }
    results = []
    for channel in state.channels:
        track = track_of(channel)
        level = levels.get(track)
        # The master's meter carries every channel; any other track, its own.
        sharing = [
            other.name
            for other in state.channels
            if other.index != channel.index
            and track in (MASTER, track_of(other))
            and fl_silenced[other.index] is None
            and no_notes[other.index] is None
        ]
        sounded: bool | None
        if level is None:
            sounded = False
            reason = (
                fl_silenced[channel.index]
                or no_notes[channel.index]
                or "it made no sound; check its instrument and levels"
            )
        elif fl_silenced[channel.index] is not None:
            sounded, level, reason = False, None, fl_silenced[channel.index]
        elif no_notes[channel.index] is not None and sharing:
            sounded, level, reason = False, None, no_notes[channel.index]
        elif track == MASTER:
            sounded, level = None, None  # the master's level is the whole mix, not this channel's
            reason = (
                "it plays straight into the master with the rest of the mix, so it cannot be "
                "measured on its own; route it to its own mixer track to check it"
            )
        else:
            sounded = True
            reason = f"measured together with {', '.join(sharing)} on mixer track {track}" if sharing else None
        results.append(
            ChannelCheck(
                channel=channel.index,
                name=channel.name,
                sounded=sounded,
                peak_dbfs=level,
                mixer_track=track,
                reason=reason,
            )
        )
    return results


def _fl_silence(channel: Channel, track: MixerTrack | None) -> str | None:
    """A setting in FL that keeps this channel silent, if there is one."""
    if channel.muted:
        return "it is muted"
    if channel.volume <= 0:
        return "its volume is 0"
    if track is not None and track.muted:
        return f"its mixer track {track.index} ({track.name}) is muted"
    return None


def _summary(results: Sequence[ChannelCheck], master: float | None, start_bar: int, bars: int) -> str:
    span = f"bars {start_bar}-{start_bar + bars - 1}"
    heard = [r for r in results if r.sounded]
    silent = [r for r in results if r.sounded is False]
    shared = [r for r in results if r.sounded is None]
    parts = [f"{len(heard)} of {len(results)} channels sounded in {span}"]
    parts[0] += f"; the master peaked at {master:g} dBFS." if master is not None else "; the master stayed silent."
    if silent:
        parts.append("Silent: " + "; ".join(f"{r.name} ({r.reason})" for r in silent) + ".")
    if shared:
        parts.append("Not measurable on their own (they play straight into the master): "
                     + ", ".join(r.name for r in shared) + ".")
    if master is None and heard:
        parts.append("Their mixer tracks play but nothing reaches the master: check the master volume and routing.")
    return " ".join(parts)
