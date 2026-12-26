"""Load a stock sample or preset, or audio the model made, into a channel, through the Bridge.

FL's documented host call ``FHD_LoadInChannel`` (plugin SDK id 43) sends a file
to the selected channels; the Bridge's ``load_in_channel`` command makes it with
a file name the Bridge owns (native/bridge/BRIDGE_FINDINGS.md). FL loads into
every selected channel, so the channel is selected alone over the control wire
and FL's selection is read back before the command.

What FL does with the file, live on FL 2026 (docs/research/load-sample-preset-live-2026-11-02.md):

- a sample loads into a sampler channel, which FL renames to the sample's name
  (``"808 Cowbell"``, or ``"808 Kick #2"`` when another channel has that name);
  into a plugin channel it only renames it, so it is refused before FL is asked;
- an instrument preset (``Plugin presets/Generators/<plugin>/...``) puts that
  plugin on the channel, replacing its instrument (a sampler too), and FL names
  the channel after the preset (both are checked);
- an effect preset (``Plugin presets/Effects/<plugin>/...``) adds that effect to
  the next free slot of the mixer track the channel plays through.

Each is confirmed by FL's readback: the channel's type, name and plugin, and
for an effect the mixer track's slots before and after.

Audio the model made (a chop, a stretched loop) arrives as the file's bytes, never
as a path: the server does not open files in the kernel's workspace, where a planted
link could point anywhere. The server decodes the bytes and writes a WAV of its own
under the engine's data folder, named after the model's file so FL names the channel
after it, and loads that file like a stock sample.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal

from fl_mcp import errors
from fl_mcp import sounds as stock_sounds
from fl_mcp.audio import decode_audio
from fl_mcp.errors import WriteRejected
from fl_mcp.fl.paths import app_data_root
from fl_mcp.fl.process import fl_process_running
from fl_mcp.schemas import ChannelSound, ChannelTarget, LoadKind, MixerEffect, PlaylistClip

from .arrangement import placement_failed
from .controls import (
    BEATS_PER_BAR,
    FL_LOOP_MODE_SONG,
    GENERATOR_SLOT,
    _live_int,
    _live_read,
    _live_write,
    channel_index,
)
from .notes import select_only
from .routing import MIXER_SLOTS

if TYPE_CHECKING:
    import numpy as np

    from .facade import FLSession

log = logging.getLogger(__name__)

NOTHING_LOADED = "Nothing was loaded."
# channels.getChannelType's answer for a sampler (FL's CT_Sampler).
CT_SAMPLER = 0
# FL's stock sampler channel preset, under Data/Patches: loading it makes a channel a sampler.
SAMPLER_PRESET = "Channel presets/Sampler/Default.fst"
# FL acknowledges after it loaded the file; a plugin took up to 3.2 s live.
LOAD_RESPONSE_TIMEOUT_SECONDS = 30.0

# A file name FL can name a channel after, on any OS: no folders, drive or stream
# separators, wildcards or control characters, and not a Windows device name.
_SAMPLE_NAME = re.compile(r"[^\\/:*?\"<>|\x00-\x1f]{1,100}")
_WINDOWS_DEVICES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{n}" for n in range(10)), *(f"LPT{n}" for n in range(10))}
)

Role = Literal["sample", "instrument", "effect"]


def _library_file(sound: str, kind: LoadKind, call: str = "Channel.load") -> tuple[Path, Role, str | None]:
    """The library file, what loading it does, and its plugin; checked before FL is touched."""
    lib = stock_sounds.library()
    if not lib.stock.is_dir():
        raise errors.stock_sounds_missing(lib.stock)
    try:
        path = stock_sounds.resolve(lib, sound, kind)
        if kind == "sample":
            return path, "sample", None
        role, plugin = stock_sounds.preset_role(sound)
    except ValueError as exc:
        taken = f"taken as a {kind} (a path under 'Plugin presets/' is a preset, any other a sample)"
        raise errors.invalid_argument(call, f"{taken}: {exc}") from None
    return path, role, plugin


def _require_bridge(session: FLSession) -> None:
    """Only the Bridge can load a file into a channel; refuse before selecting anything."""
    caps = session.caps
    if caps.bridge_live and session.breaker.admit(caps.bridge_heartbeat_at):
        return
    raise errors.ToolError(
        "note_plane_unavailable",
        f"FL Studio cannot load a sound right now. {NOTHING_LOADED}",
        "FL may be busy or still starting. Retry in a moment.",
        retryable=True,
    )


def _instrument(session: FLSession, channel: int) -> tuple[str, str | None, bool]:
    """The channel's name, its instrument plugin (None when it has none), and whether it is a sampler."""
    name = str(_live_read(session, "channels.getChannelName", [channel]))
    if _live_int(session, "channels.getChannelType", [channel]) == CT_SAMPLER:
        return name, None, True
    if not _live_read(session, "plugins.isValid", [channel, GENERATOR_SLOT]):
        return name, None, False
    return name, str(_live_read(session, "plugins.getPluginName", [channel, GENERATOR_SLOT, False])), False


def _effects(session: FLSession, track: int) -> list[str | None]:
    """Each effect slot of a mixer track: its plugin's name, or None when empty."""
    return [
        str(_live_read(session, "plugins.getPluginName", [track, slot, False]))
        if _live_read(session, "mixer.isTrackPluginValid", [track, slot])
        else None
        for slot in range(MIXER_SLOTS)
    ]


def _send_load(session: FLSession, path: Path, op: str, where: str) -> None:
    """One load_in_channel or load_audio_clip command; a refusal or a timeout raises, and the breaker learns either way."""
    with session._transport_use():
        command = session.transport.send(op, path=str(path))
        try:
            response = session.transport.await_response(command, timeout=LOAD_RESPONSE_TIMEOUT_SECONDS)
        except errors.ToolError:
            if fl_process_running():
                session.breaker.record_soft_failure()
            else:
                session.breaker.record_hard_failure(f"{op} command {command.id} unacked; FL not running")
            raise
    if not response.ok:
        session.breaker.record_soft_failure()
        # The Bridge's own words stay in the log: they name internals the model cannot act on.
        log.warning("the Bridge refused %s %d: %s", op, command.id, response.err)
        if f"unknown op: {op}" in (response.err or ""):
            raise WriteRejected(
                f"FL Studio could not load {path.name}: the FL plugin this tool installs is older than this "
                f"tool, so it cannot load sounds. {NOTHING_LOADED}",
                fix="Ask the user to update the tool's FL plugin and restart FL Studio.",
                retryable=False,
            )
        raise WriteRejected(
            f"FL Studio refused to load {path.name} {where}. {NOTHING_LOADED}",
            fix="Retry; if it refuses again, pick another sound from fl.sounds().",
        )
    session.breaker.record_success()


# The " #2" FL numbers a channel name with when another channel has that name.
_NUMBERED = re.compile(r" #\d+$")


def _named_after(name: str, stem: str) -> bool:
    """FL names a channel after what it loaded, numbered " #n" when another channel has
    that name. FL reads a number the file name already ends in as its own: "HH Closed HQ
    Funk #6.wav" loaded into a second channel shows "HH Closed HQ Funk" (box run
    2026-11-15), so the names are compared without it."""
    return _NUMBERED.sub("", name) == _NUMBERED.sub("", stem)


def _same_plugin(fl_name: str | None, folder: str | None) -> bool:
    """Whether FL's name for a channel's plugin is the plugin of a preset folder. FL's names differ
    from its folders in case ("Fruity parametric EQ 2") and may add a word: SimSynth's presets
    load as "SimSynth Live" (FL 26.1.6.5639, all 73 refused before this)."""
    if fl_name is None or folder is None:
        return False
    fl_name, folder = fl_name.casefold(), folder.casefold()
    return fl_name == folder or fl_name.startswith(folder + " ")


def _ready(session: FLSession, channel: int, role: Role) -> tuple[int, list[str | None]] | None:
    """Refuse a load FL would not do, before anything is selected. For an effect,
    the mixer track it will land on and that track's slots now."""
    if role == "sample":
        name, instrument, sampler = _instrument(session, channel)
        if not sampler:
            raise errors.invalid_argument(
                "Channel.load",
                f"channel {channel} ({name}) plays {instrument or 'no instrument'}, not samples; load a sample "
                f"into a sampler channel, change this channel's instrument with Channel.load, or play the audio "
                f"file from the song with fl.playlist.place",
            )
        return None
    if role == "effect":
        track = _live_int(session, "channels.getTargetFxTrack", [channel])
        slots = _effects(session, track)
        if None not in slots:
            raise errors.invalid_argument(
                "Channel.load", f"mixer track {track}, which channel {channel} plays through, has no free effect slot"
            )
        return track, slots
    return None


def _confirm(
    session: FLSession,
    loaded: ChannelSound,
    path: Path,
    role: Role,
    plugin: str | None,
    effect_track: tuple[int, list[str | None]] | None,
    sampler: bool,
) -> ChannelSound:
    """Raise unless FL's readback shows the load; return it with the effect FL added, if any."""
    channel = loaded.channel
    if role == "sample" and not (sampler and _named_after(loaded.name, path.stem)):
        raise WriteRejected(
            f"Channel {channel} shows {loaded.name!r} after loading {path.name}, so FL did not confirm the sample.",
            fix="Load it again; if FL keeps the old sound, pick another sampler channel.",
        )
    # FL names the channel after an instrument preset (live), so the name is checked too: the plugin
    # alone cannot tell a load from nothing when the channel already plays that plugin.
    if role == "instrument" and not (_same_plugin(loaded.plugin, plugin) and _named_after(loaded.name, path.stem)):
        raise WriteRejected(
            f"Channel {channel} plays {loaded.plugin or 'no plugin'} as {loaded.name!r} after loading "
            f"{path.name}, so FL did not confirm the preset.",
            fix="Load the preset again, or pick another preset from fl.sounds().",
        )
    if effect_track is None:
        return loaded
    track, before = effect_track
    added = [(slot, now) for slot, (then, now) in enumerate(zip(before, _effects(session, track))) if then != now]
    if len(added) != 1 or not _same_plugin(added[0][1], plugin):
        raise WriteRejected(
            f"Mixer track {track} did not gain one {plugin} after loading {path.name} (changed slots: {added}).",
            fix="Check the mixer track's effects before loading the preset again.",
            retryable=False,
        )
    slot, effect = added[0]
    return loaded.model_copy(update={"effect": MixerEffect(mixer_track=track, slot=slot, plugin=str(effect))})


def load_sound(session: FLSession, channel: ChannelTarget, sound: str, kind: LoadKind) -> ChannelSound:
    """Load the library ``sound`` (a path from fl.sounds()) into ``channel``; return what FL now has."""
    path, role, plugin = _library_file(sound, kind)
    return _load(session, channel, path, sound, kind, role, plugin)


def load_audio(session: FLSession, channel: ChannelTarget, name: str, audio: bytes) -> ChannelSound:
    """Load ``audio``, an audio file's bytes named ``name``, into the sampler ``channel``."""
    path = _imported_sample(name, audio)
    return _load(session, channel, path, name, "sample", "sample", None)


def _imported_sample(name: str, audio: bytes) -> Path:
    """The engine's own WAV of ``audio``: decoded, checked and written once per content,
    in a folder of its own so the file keeps the model's name."""
    stem = PurePosixPath(name).stem
    if not _SAMPLE_NAME.fullmatch(name) or stem.rstrip(" .") != stem or not stem or stem.upper() in _WINDOWS_DEVICES:
        raise errors.invalid_argument("Channel.load", f"{name!r} is not a file name FL can name a channel after")
    try:
        samples, rate = decode_audio(audio)
    except ValueError as exc:
        raise errors.invalid_argument("Channel.load", f"{name}: {exc}") from None
    return _written_wav(app_data_root() / "samples" / hashlib.sha256(audio).hexdigest()[:24], stem, samples, rate)


def _written_wav(folder: Path, stem: str, samples: np.ndarray, rate: int) -> Path:
    """``folder/stem.wav``, written once; float keeps whatever level the caller wrote, and FL reads 32-bit float WAVs."""
    path = folder / f"{stem}.wav"
    if not path.is_file():
        import soundfile

        folder.mkdir(parents=True, exist_ok=True)
        partial = folder / f".{stem}.{os.getpid()}.partial"
        soundfile.write(partial, samples, rate, subtype="FLOAT", format="WAV")
        partial.replace(path)
    return path


def _load(
    session: FLSession, target: ChannelTarget, path: Path, sound: str, kind: LoadKind, role: Role, plugin: str | None
) -> ChannelSound:
    _require_bridge(session)
    channel = channel_index(session, target)
    effect_track = _ready(session, channel, role)
    select_only(session, channel, unchanged=NOTHING_LOADED)
    channel_index(session, target)
    _send_load(session, path, "load_in_channel", f"into channel {channel}")
    name, instrument, sampler = _instrument(session, channel)
    loaded = ChannelSound(channel=channel, kind=kind, sound=sound, name=name, plugin=instrument)
    loaded = _confirm(session, loaded, path, role, plugin, effect_track, sampler)
    log.info("loaded %s into channel %d: %s", PurePosixPath(sound).name, channel, loaded)
    return loaded


def place_sound(session: FLSession, sound: str, bars: list[int]) -> list[PlaylistClip]:
    """Add the library ``sound`` (a sample path from fl.sounds()) to the playlist at each of ``bars``,
    time-stretched to the song's tempo when its tempo is known (``Sound.bpm``), as it is otherwise."""
    path, _, _ = _library_file(sound, "sample")
    samples, rate = decode_audio(path.read_bytes())
    bpm, tempo = stock_sounds.loop_bpm(sound, len(samples) / rate), session.tempo()
    if bpm is not None and bpm != tempo:
        key = hashlib.sha256(f"{sound}@{tempo}".encode()).hexdigest()[:24]
        path = _written_wav(app_data_root() / "samples" / key, path.stem, stretched(samples, tempo / bpm), rate)
    return _place(session, path, bars)


def stretched(samples: np.ndarray, rate: float) -> np.ndarray:
    """``samples`` (frames, channels last, as decode_audio returns them) played ``rate`` times as fast, pitch kept.
    Standalone setup warms the Numba cache. Bundled setup leaves compilation to first use."""
    import librosa

    return librosa.effects.time_stretch(samples.T, rate=rate).T


def place_audio(session: FLSession, name: str, audio: bytes, bars: list[int]) -> list[PlaylistClip]:
    """Add ``audio``, an audio file's bytes named ``name``, to the playlist at each of ``bars``."""
    return _place(session, _imported_sample(name, audio), bars)


def _place(session: FLSession, path: Path, bars: list[int]) -> list[PlaylistClip]:
    """FL adds an audio clip where the playlist is selected: select each bar, then load."""
    _require_bridge(session)
    ppq = _live_int(session, "general.getRecPPQ")
    samples, rate = decode_audio(path.read_bytes())
    beats = len(samples) / rate * session.tempo() / 60.0
    _stop_in_song_mode(session)
    clips = []
    ordered = sorted(set(bars))
    failed = cleanup = None
    try:
        for bar in ordered:
            start = (bar - 1) * BEATS_PER_BAR
            _select(session, start * ppq, (start + BEATS_PER_BAR) * ppq)
            if _live_int(session, "arrangement.selectionStart") != start * ppq:
                raise WriteRejected(f"FL Studio would not select the playlist from bar {bar}. {NOTHING_LOADED}", fix="Retry.")
            channel = _add_clip_channel(session, path, f"at bar {bar}")
            clip = PlaylistClip(track=None, start=start, length=beats, channel=channel, arrangement=None)
            session.record_audio_clip(clip)
            clips.append(clip)
    except errors.ToolError as exc:
        failed = exc
    finally:
        # A selection left behind confines playback to it, and FL keeps the song position inside it.
        try:
            _select(session, 0, 0)
        except errors.ToolError as exc:
            cleanup = exc
    if failed and not clips and not cleanup:
        raise failed
    if failed or cleanup:
        problem = f"Stopped at bar {bar}. {failed.message}" if failed else ""
        if cleanup:
            problem += f" Could not clear the playlist selection. {cleanup.message}"
        raise placement_failed(ordered[:len(clips)], problem.strip()) from (failed or cleanup)
    return clips


def _add_clip_channel(session: FLSession, path: Path, where: str) -> int:
    """FL adds an audio clip, and a channel of its own named after the file: the new channel is the readback."""
    before = {c.index for c in session.live_channels()}
    try:
        _send_load(session, path, "load_audio_clip", where)
        added = [c for c in session.live_channels() if c.index not in before]
    except WriteRejected:
        raise  # Explicit refusal from the Bridge.
    except errors.ToolError as exc:
        raise WriteRejected(
            f"FL Studio may have added a channel {where}. {exc.message}",
            fix="Check fl.channels and fl.playlist before adding anything else.", retryable=False,
        ) from exc
    if len(added) != 1 or not _named_after(added[0].name, path.stem):
        raise WriteRejected(
            f"FL Studio did not confirm an audio clip of {path.name} {where} (new channels: {[c.name for c in added]}).",
            fix="Check fl.channels before adding it again.",
            retryable=False,
        )
    return added[0].index


def _silence() -> Path:
    """The engine's own 10 ms silent WAV: the clip that starts a channel has nothing to play."""
    import numpy as np

    return _written_wav(app_data_root() / "samples" / "silence", "silence", np.zeros(441, dtype="float32"), 44100)


def add_channel(session: FLSession, sound: str, audio: bytes | None = None) -> ChannelSound:
    """Add a channel for ``sound``, an instrument preset or a sample (``audio``: a file's bytes named ``sound``).
    FL's one way to a new channel is an audio clip, which gets a channel of its own. An instrument preset loaded
    into that channel replaces its clip; a sample needs a sampler first, so FL's stock sampler preset goes in,
    then the sample."""
    instrument = "pass an instrument preset (a Sound of kind 'preset' from fl.sounds(), under Plugin presets/Generators/) or a sample"
    sampler = plugin = None
    if audio is None and stock_sounds.is_preset_path(sound):
        path, role, plugin = _library_file(sound, "preset", "Channels.add")
        if role != "instrument":
            raise errors.invalid_argument("Channels.add", f"{sound} is an {role} preset; {instrument}")
    else:
        path = _imported_sample(sound, audio) if audio is not None else _library_file(sound, "sample", "Channels.add")[0]
        stock = stock_sounds.library().stock
        sampler = stock / SAMPLER_PRESET
        if not sampler.is_file():
            raise errors.stock_sounds_missing(stock)
    _require_bridge(session)
    channel = _add_clip_channel(session, _silence(), "to start a channel")
    try:
        if sampler is None:
            return _load(session, channel, path, sound, "preset", "instrument", plugin)
        select_only(session, channel, unchanged=NOTHING_LOADED)
        _send_load(session, sampler, "load_in_channel", f"into channel {channel}")
        if _instrument(session, channel)[2]:
            return _load(session, channel, path, sound, "sample", "sample", None)
    except errors.ToolError as exc:
        raise WriteRejected(
            f"FL Studio added channel {channel} but did not confirm loading {PurePosixPath(sound).name}. {exc.message}",
            fix="Check fl.channels and the new channel's sound before adding another.", retryable=False,
        ) from exc
    raise WriteRejected(
        f"FL Studio did not make channel {channel} a sampler. The new channel plays nothing.",
        fix="Check fl.channels before adding another.", retryable=False,
    )


def _stop_in_song_mode(session: FLSession) -> None:
    """FL adds an audio clip to the playlist in song mode, with the transport stopped."""
    if _live_int(session, "transport.getLoopMode") != FL_LOOP_MODE_SONG:
        _live_write(session, "transport.setLoopMode", [])
    if _live_read(session, "transport.isPlaying", []):
        _live_write(session, "transport.stop", [])


def _select(session: FLSession, start: int, end: int) -> None:
    """Select the playlist from ``start`` to ``end`` ticks, where FL adds an audio clip; equal ticks clear it.
    arrangement.liveSelection sets the start, then the end (live 2026-12-04, past the song's end too)."""
    _live_write(session, "arrangement.liveSelection", [start, False])
    _live_write(session, "arrangement.liveSelection", [end, True])


def name_channel(session: FLSession, channel: int, name: str) -> str:
    """Name ``channel`` (``channels.setChannelName``) and return FL's readback, which must match.

    Loading renames a channel after its file; the audition channel is found by name, so
    it is named back after each load."""
    _live_write(session, "channels.setChannelName", [channel, name])
    now = str(_live_read(session, "channels.getChannelName", [channel]))
    if now != name:
        raise WriteRejected(
            f"Channel {channel} is named {now!r} after naming it {name!r}, so FL did not confirm the name.",
            fix="Read fl.channels and retry.",
        )
    return now


def channels_named(session: FLSession, names: tuple[str, ...], call: str) -> dict[str, int]:
    """Each of ``names``' channel index, by FL's live channel names (any case); raises
    naming every one this project lacks, before anything changes."""
    live = {c.name.casefold(): c.index for c in session.snapshot().channels}
    missing = [name for name in names if name.casefold() not in live]
    if missing:
        raise errors.invalid_argument(
            call,
            f"this project has no channel named {', '.join(missing)}: {call} needs the agent project's "
            f"{', '.join(names)} channel{'s' if len(names) > 1 else ''}",
        )
    return {name: live[name.casefold()] for name in names}
