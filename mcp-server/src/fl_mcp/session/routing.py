"""Live mixer routing: the mixer track a channel plays through, and sends
between mixer tracks.

Documented controller calls only, live-verified on FL 2026 (controller API 45,
docs/research/routing-presets-live-2026-11-02.md): ``channels.setTargetFxTrack``
reads back through ``getTargetFxTrack``; ``mixer.setRouteTo`` takes effect after
``mixer.afterRoutingChanged`` and reads back through ``getRouteSendActive``;
``mixer.setRouteToLevel`` reads back through ``getRouteToLevel``; a mixer track's
``setTrackVolume`` and ``setTrackPan`` read back through ``getTrackVolume`` and
``getTrackPan``, the reads fl.mixer already makes. Every result
is FL's readback, and a call that stops partway raises with what already landed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fl_mcp import errors
from fl_mcp.errors import WriteRejected
from fl_mcp.schemas import ChannelRoute, MixerEffect, MixerLevels, MixerSend

from .controls import PICKUP_NONE, _live_int, _live_read, _live_write, check_effect, plugin_name

# Effect slots on one mixer track (FL's slots 0..9).
MIXER_SLOTS = 10

if TYPE_CHECKING:
    from .facade import FLSession

# FL stored a 0.5 send level as exactly 0.5 live; a wider gap is not what was asked.
LEVEL_TOLERANCE = 0.01


def _where(track: int) -> str:
    return "the master" if track == 0 else f"mixer track {track}"


def _require_mixer_track(session: FLSession, call: str, track: int) -> None:
    """Refuse a mixer track FL does not have before anything is written."""
    count = _live_int(session, "mixer.trackCount")
    if not 0 <= track < count:
        raise errors.invalid_argument(
            call, f"mixer track {track} does not exist; FL has mixer tracks 0 (the master) to {count - 1}"
        )


def effect(session: FLSession, call: str, track: int, slot: int) -> MixerEffect:
    """THE lookup of one mixer slot's effect (MixerTrack.effect, Pattern.automate on an effect): the
    effect FL has there, or a refusal naming the empty slot. Three reads (the track count,
    whether the slot holds a plugin, and its name), never a scan of the mixer."""
    _require_slot(session, call, track, slot)
    return MixerEffect(mixer_track=track, slot=slot, plugin=plugin_name(session, track, slot))


def require_effect(session: FLSession, expected: MixerEffect) -> None:
    _require_slot(session, "MixerTrack.effect", expected.mixer_track, expected.slot)
    check_effect(session, expected)


def _require_slot(session: FLSession, call: str, track: int, slot: int) -> None:
    """Refuse a mixer slot that holds no effect, before its parameters are read or set:
    the track count and whether the slot holds a plugin, two reads."""
    _require_mixer_track(session, call, track)
    if not 0 <= slot < MIXER_SLOTS:
        raise errors.invalid_argument(call, f"effect slots are 0 to {MIXER_SLOTS - 1}, not {slot}")
    if not _live_read(session, "mixer.isTrackPluginValid", [track, slot]):
        raise errors.invalid_argument(
            call, f"{_where(track)} has no effect in slot {slot}; fl.mixer lists each track's effects"
        )


def route_channel(session: FLSession, channel: int, mixer_track: int) -> ChannelRoute:
    """Send a channel's sound to ``mixer_track`` and return the track FL now routes it to."""
    _require_mixer_track(session, "Channel.route", mixer_track)
    session._history.take_back(
        "channels.setTargetFxTrack", [channel, _live_int(session, "channels.getTargetFxTrack", [channel])]
    )
    _live_write(session, "channels.setTargetFxTrack", [channel, mixer_track])
    confirmed = _live_int(session, "channels.getTargetFxTrack", [channel])
    if confirmed != mixer_track:
        raise WriteRejected(
            f"FL Studio routes channel {channel} to {_where(confirmed)}, not {_where(mixer_track)}.",
            fix="Route it again; if FL keeps the old track, pick another mixer track.",
        )
    return ChannelRoute(channel=channel, mixer_track=confirmed)


def set_send(
    session: FLSession, source: int, target: int, *, on: bool, level: float | None = None
) -> MixerSend:
    """Turn the send from ``source`` to ``target`` on or off, optionally at
    ``level`` (normalized 0..1), and return FL's readback of that send."""
    for track in (source, target):
        _require_mixer_track(session, "MixerTrack.send", track)
    was_on = bool(_live_read(session, "mixer.getRouteSendActive", [source, target]))
    if was_on:  # undo runs these last to first: the send on, FL told, then its level
        session._history.take_back(
            "mixer.setRouteToLevel", [source, target, _live_read(session, "mixer.getRouteToLevel", [source, target])]
        )
    session._history.take_back("mixer.afterRoutingChanged", [])
    session._history.take_back("mixer.setRouteTo", [source, target, was_on])
    _live_write(session, "mixer.setRouteTo", [source, target, on])
    _live_write(session, "mixer.afterRoutingChanged", [])
    if level is not None:
        try:
            _live_write(session, "mixer.setRouteToLevel", [source, target, level])
        except errors.ToolError as exc:
            raise WriteRejected(
                f"FL Studio turned {'on' if on else 'off'} the send from {_where(source)} to "
                f"{_where(target)} but did not take its level: {exc.message}",
                fix="Set the level again; the send keeps the state FL already took.",
            ) from exc
    active = _live_read(session, "mixer.getRouteSendActive", [source, target])
    if not isinstance(active, (bool, int)):
        raise errors.fl_api_error("mixer.getRouteSendActive", f"reported the send as {active!r}")
    # A send that is off has no level: FL answers getRouteToLevel "Index out of range" (live, 2026-11-02).
    confirmed_level = _live_read(session, "mixer.getRouteToLevel", [source, target]) if active else None
    if active and not isinstance(confirmed_level, (int, float)):
        raise errors.fl_api_error("mixer.getRouteToLevel", f"reported the send's level as {confirmed_level!r}")
    sent = MixerSend(
        source=source, target=target, on=bool(active), level=None if confirmed_level is None else float(confirmed_level)
    )
    if sent.on != on:
        raise WriteRejected(
            f"FL Studio left the send from {_where(source)} to {_where(target)} {'on' if sent.on else 'off'}.",
            fix="Check both mixer tracks, then send again.",
            retryable=False,
        )
    if level is not None and sent.level is not None and abs(sent.level - level) > LEVEL_TOLERANCE:
        raise WriteRejected(
            f"FL Studio set the send from {_where(source)} to {_where(target)} to level "
            f"{sent.level:.2f}, not {level:.2f}.",
            fix="Set the level again.",
        )
    return sent


def set_mixer_levels(
    session: FLSession, track: int, *, volume: float | None = None, pan: float | None = None
) -> MixerLevels:
    """Set mixer track ``track``'s fader (``volume`` 0..1, 0.8 is 0 dB) and/or ``pan``
    (-1..1), and return FL's readback of both."""
    _require_mixer_track(session, "MixerChannel.set_levels", track)
    landed: list[str] = []
    for name, op, get, value in (
        ("volume", "mixer.setTrackVolume", "mixer.getTrackVolume", volume),
        ("pan", "mixer.setTrackPan", "mixer.getTrackPan", pan),
    ):
        if value is None:
            continue
        session._history.take_back(op, [track, _live_read(session, get, [track]), PICKUP_NONE])
        try:
            _live_write(session, op, [track, value, PICKUP_NONE])
        except errors.ToolError as exc:
            if not landed:
                raise
            raise WriteRejected(
                f"FL Studio set {_where(track)}'s {', '.join(landed)} but not its {name}: {exc.message}",
                fix=f"Set the {name} again; the {', '.join(landed)} FL already took is kept.",
            ) from exc
        landed.append(name)
    readback = {}
    for name, op in (("volume", "mixer.getTrackVolume"), ("pan", "mixer.getTrackPan")):
        value = _live_read(session, op, [track])
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise errors.fl_api_error(op, f"reported {_where(track)}'s {name} as {value!r}")
        readback[name] = float(value)
    levels = MixerLevels(mixer_track=track, **readback)
    for name, asked in (("volume", volume), ("pan", pan)):
        took = getattr(levels, name)
        if asked is not None and abs(took - asked) > LEVEL_TOLERANCE:
            raise WriteRejected(
                f"FL Studio set {_where(track)}'s {name} to {took:.2f}, not {asked:.2f}.",
                fix=f"Set the {name} again.",
            )
    return levels
