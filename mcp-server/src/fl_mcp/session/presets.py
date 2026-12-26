"""A plugin channel's presets: list them, and step the plugin to one.

Documented controller calls only, live-verified on FL 2026 (controller API 45,
docs/research/routing-presets-live-2026-11-02.md): ``plugins.getPresetCount``
and ``plugins.getName(channel, -1, FPN_PRESET, i)`` list a plugin's presets, and
``plugins.nextPreset`` / ``prevPreset`` step it one preset at a time.

FL has no getter for the current preset. Stepping renames the channel to the
preset's name, and that name is the only readback: ``set_preset`` steps from
the preset the channel's name shows and confirms by the name it ends on.
A sampler channel is not a plugin, and FL answers its plugin calls with
"Plugin not valid".
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fl_mcp import errors
from fl_mcp.errors import WriteRejected
from fl_mcp.schemas import ChannelPreset, ChannelTarget

from .controls import GENERATOR_SLOT, _live_read, _live_write, channel_index, plugin_read

if TYPE_CHECKING:
    from .facade import FLSession

# plugins.getName's flag for a preset name (FL's FPN_Preset).
FPN_PRESET = 6
# How many presets an unmatched name lists back.
LISTED_PRESETS = 20
RESELECT = "Read fl.channels and select the channel again. Check its current sound before changing it."


def _channel_name(session: FLSession, target: ChannelTarget) -> str:
    if not isinstance(target, int):
        channel_index(session, target)  # The channel must still match after the preset scan.
        return target.name
    name = _live_read(session, "channels.getChannelName", [target])
    if not isinstance(name, str):
        raise errors.fl_api_error("channels.getChannelName", f"no name for channel {target}")
    return name


def _preset_count(session: FLSession, channel: int) -> int:
    count = plugin_read(
        session, "plugins.getPresetCount", [channel, GENERATOR_SLOT], channel=channel, slot=GENERATOR_SLOT, lacks="presets"
    )
    if isinstance(count, bool) or not isinstance(count, int):
        raise errors.fl_api_error("plugins.getPresetCount", f"returned {count!r}, not an integer")
    return count


def presets(session: FLSession, channel: int) -> list[str]:
    """The names of the channel plugin's presets, in FL's order."""
    count = _preset_count(session, channel)
    return [
        str(_live_read(session, "plugins.getName", [channel, GENERATOR_SLOT, FPN_PRESET, index]))
        for index in range(count)
    ]


def _choose(names: list[str], preset: int | str, channel: int) -> int:
    """The index of ``preset``: an index, a name (any case), or a unique part of one."""
    if isinstance(preset, int):
        if 0 <= preset < len(names):
            return preset
        raise errors.invalid_argument(
            "Channel.set_preset", f"channel {channel} has presets 0 to {len(names) - 1}, not {preset}"
        )
    wanted = preset.casefold()
    exact = [index for index, name in enumerate(names) if name.casefold() == wanted]
    matches = exact or [index for index, name in enumerate(names) if wanted in name.casefold()]
    if len(matches) == 1:
        return matches[0]
    candidates = [names[index] for index in matches] or names
    raise errors.ToolError(
        "unknown_target",
        f"Channel {channel} has {'several presets matching' if matches else 'no preset matching'} {preset!r}.",
        f"Choose an entry with a unique name from Channel.presets(). Choices include {errors.candidate_preview(candidates)}.",
        candidates=candidates[:LISTED_PRESETS],
    )


def _place(names: list[str], shown: str) -> int | None:
    """Where in the list the channel's name puts FL, when exactly one preset has that name."""
    return names.index(shown) if shown.strip() and names.count(shown) == 1 else None


def _step(session: FLSession, channel: int, steps: int, *, taken: int = 0) -> str:
    """Step and read back once. A lost response can leave a different sound and name."""
    op = "plugins.nextPreset" if steps > 0 else "plugins.prevPreset"
    total = taken + abs(steps)
    try:
        while taken < total:
            _live_write(session, op, [channel, GENERATOR_SLOT])
            taken += 1
        return _channel_name(session, channel)
    except errors.ToolError as exc:
        raise WriteRejected(
            f"Could not confirm channel {channel}'s preset after {taken} of {total} steps. {exc.message}",
            fix=RESELECT, retryable=False,
        ) from exc


def set_preset(session: FLSession, target: ChannelTarget, preset: int | str) -> ChannelPreset:
    """Step the channel's plugin to ``preset`` and confirm it by the channel's new name."""
    channel = channel_index(session, target)
    names = presets(session, channel)
    if not names:
        raise errors.invalid_argument("Channel.set_preset", f"the plugin on channel {channel} has no presets")
    index = _choose(names, preset, channel)
    wanted = names[index]
    if _place(names, wanted) != index:
        raise errors.ToolError(
            "unknown_target", f"Channel {channel}'s displayed name {wanted!r} cannot confirm preset {index}.",
            "Choose a preset with a unique name from Channel.presets().",
        )
    shown = _channel_name(session, target)
    place = _place(names, shown)
    taken = 0
    if place is None:
        # A step makes FL name its current preset on a fresh or renamed channel.
        shown = _step(session, channel, 1)
        taken = 1
        place = _place(names, shown)
        if place is None:
            raise WriteRejected(
                f"Channel {channel}'s name {shown!r} does not tell which of its presets is active after one step.",
                fix=RESELECT, retryable=False,
            )
    if place != index:
        shown = _step(session, channel, index - place, taken=taken)
    if shown != wanted:
        raise WriteRejected(
            f"Channel {channel} now shows the preset {shown!r}, not {wanted!r}.",
            fix=RESELECT, retryable=False,
        )
    return ChannelPreset(channel=channel, index=index, name=shown)
