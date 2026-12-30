"""Loading stock samples and presets into channels: select one channel, load, read back.

The fake FL answers as FL 2026 did live (docs/research/load-sample-preset-live-2026-11-02.md):
FHD_LoadInChannel loads into EVERY selected channel; a sample renames a sampler
after itself ("808 Kick #2" when that name is taken) and only renames a plugin
channel; an instrument preset puts its plugin on the channel and names it after
the preset; an effect preset adds its effect to the next free slot of the
channel's mixer track. Each test names the rule it holds: nothing reaches FL
before the arguments and the channel are known good, exactly one channel is
selected when the file is sent, and every result is FL's readback.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

import numpy as np
import pytest
import soundfile
from session_fakes import (
    HELLO,
    FakeControl,
    FakeSpool,
    bars,
    live_untargeted_bridge,
    mailbox,
    make_session,
    snapshot_answer,
)

from fl_mcp import errors, scene, sdk
from fl_mcp import sounds as sounds_mod
from fl_mcp.actions import ActionLog
from fl_mcp.core.carriers import CarrierUnavailable
from fl_mcp.core.transport import _wrong_project
from fl_mcp.fl.install import warm
from fl_mcp.fl.paths import fl_patches_dir
from fl_mcp.kernel import wire
from fl_mcp.schemas import (
    BRIDGE_PROTO,
    ChannelRoute,
    ChannelSound,
    ControlResponse,
    MixerEffect,
    PlacedClip,
    PlaylistClip,
    Sound,
    SpoolCommand,
    SpoolResponse,
)
from fl_mcp.session import WriteRejected
from fl_mcp.session import loading as loading_mod
from fl_mcp.session.detect import BRIDGE_HEARTBEAT_FILE
from fl_mcp.template import template_path

pytestmark = pytest.mark.usefixtures("known_install")

KICK = "Packs/Drums/Kicks/808 Kick.wav"
COWBELL = "Packs/Drums/Percussion/808 Cowbell.wav"
NUMBERED_HAT = "Packs/Drums/Kits/HQ Funk Kit/HH Closed HQ Funk #6.wav"
SYTRUS = "Plugin presets/Generators/Sytrus/Arp/3o3ish 2.fst"
OSC = "Plugin presets/Generators/3x Osc/Default.fst"
REEVERB = "Plugin presets/Effects/Fruity Reeverb 2/Drum Room.fst"
VST = "Plugin presets/VST/Some Synth/Init.fst"
SAMPLER = "Channel presets/Sampler/Default.fst"
PING_OK = SpoolResponse(id=0, ok=True, op="ping")


@pytest.fixture
def patches(tmp_path, monkeypatch):
    """A small copy of FL's Data/Patches layout."""
    root = tmp_path / "Patches"
    for relative in (KICK, COWBELL, NUMBERED_HAT, SYTRUS, OSC, REEVERB, VST, SAMPLER):
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(b"")
    monkeypatch.setattr(sounds_mod, "fl_patches_dir", lambda: root)
    monkeypatch.setattr(sounds_mod, "sound_library_dir", lambda: tmp_path / "sounds")
    monkeypatch.setattr(sounds_mod, "sound_search_dir", lambda: tmp_path / "sound-search")
    return root


def refused(detail: str) -> ControlResponse:
    return ControlResponse(id=1, ok=False, err=detail)


class FakeFL:
    """The template's channels and their mixer tracks, as FL's controller answers them."""

    def __init__(self) -> None:
        self.channels: list[dict[str, Any]] = [
            {"name": "808 Kick", "type": 0, "plugin": None, "fx": 1},
            {"name": "808 Clap", "type": 0, "plugin": None, "fx": 2},
            {"name": "808 HiHat", "type": 0, "plugin": None, "fx": 3},
            {"name": "808 Snare", "type": 0, "plugin": None, "fx": 4},
            {"name": "FLEX Bass", "type": 2, "plugin": "FLEX", "fx": 5},
        ]
        self.slots: dict[int, list[str | None]] = {track: [None] * 10 for track in range(6)}
        self.selected: list[int] = [0]
        self.deselects = True  # select_channels clears the rest, as selectOneChannel does
        self.ignores_loads = False

    def _unique(self, stem: str, channel: int) -> str:
        """FL's channel name for a file: its stem, or when another channel has that name,
        the stem without a " #n" it ends in, then " #2", " #3"... (live 2026-11-15:
        "HH Closed HQ Funk #6.wav" loaded twice named the second "HH Closed HQ Funk")."""
        taken = {c["name"] for i, c in enumerate(self.channels) if i != channel}
        if stem not in taken:
            return stem
        base = re.sub(r" #\d+$", "", stem)
        if base not in taken:
            return base
        number = 2
        while f"{base} #{number}" in taken:
            number += 1
        return f"{base} #{number}"

    def load(self, path: str) -> None:
        """FHD_LoadInChannel: the file goes to every selected channel."""
        if self.ignores_loads:
            return
        parts = PurePosixPath(Path(path).as_posix()).parts
        stem = PurePosixPath(path).stem
        for index in self.selected:
            channel = self.channels[index]
            if "Effects" in parts:
                slots = self.slots[channel["fx"]]
                # FL's own name differs from the folder in case, as live.
                slots[slots.index(None)] = parts[parts.index("Effects") + 1].replace("Reeverb", "reeverb")
            elif "Channel presets" in parts and channel["type"] == 4:
                # The stock sampler preset makes an audio-clip channel a sampler (live 2026-12-04).
                channel.update(type=0, name=self._unique(stem, index))
            elif "Generators" in parts:
                plugin = parts[parts.index("Generators") + 1]
                channel.update(type=2, plugin=plugin, name=self._unique(stem, index))
            else:
                channel["name"] = self._unique(stem, index)  # a plugin channel is only renamed

    def handlers(self) -> dict[str, Any]:
        def select(args):
            channel = args[0]
            self.selected = [channel] if self.deselects else sorted({*self.selected, channel})

        def selected(args):
            # selectedChannel(canBeNone, offset): the offset-th selected channel, or the last (live).
            offset = args[1] if len(args) > 1 else 0
            return self.selected[min(offset, len(self.selected) - 1)]

        def plugin_name(args):
            index, slot, _user_name, _global = args
            name = self.channels[index]["plugin"] if slot == -1 else self.slots[index][slot]
            return name if name is not None else refused("RuntimeError: Plugin not valid")

        return {
            "channels.selectOneChannel": select,
            "channels.selectedChannel": selected,
            "channels.getChannelName": lambda args: self.channels[args[0]]["name"],
            "channels.getChannelType": lambda args: self.channels[args[0]]["type"],
            "channels.getTargetFxTrack": lambda args: self.channels[args[0]]["fx"],
            "plugins.isValid": lambda args: int(self.channels[args[0]]["plugin"] is not None),
            "plugins.getPluginName": plugin_name,
            "mixer.isTrackPluginValid": lambda args: int(self.slots[args[0]][args[1]] is not None),
            "state.snapshot": lambda args: snapshot_answer([c["name"] for c in self.channels]),
            "channels.setChannelName": lambda args: self.channels[args[0]].update(name=args[1]),
            "patterns.patternMax": lambda args: 1,
            "patterns.getPatternName": lambda args: "Pattern 1",
            "patterns.getPatternLength": lambda args: 64,
        }


class LoadingSpool(FakeSpool):
    """The transport to the FL MCP Bridge: load_in_channel reaches the fake FL."""

    def __init__(self, fl: FakeFL) -> None:
        super().__init__(responses={"ping": PING_OK})
        self.fl = fl
        self.refuse: str | None = None

    def await_response(self, command: SpoolCommand, timeout: float) -> SpoolResponse:
        if command.op == "load_audio_clip":
            # FL gives an audio clip a channel of its own (type 4), named after the file, at the end of the rack.
            path = self.sent[-1][1]["path"]
            self.fl.channels.append({"name": PurePosixPath(path).stem, "type": 4, "plugin": None, "fx": 0})
            return SpoolResponse(id=command.id, ok=True, op="load_audio_clip")
        if command.op != "load_in_channel":
            return super().await_response(command, timeout)
        if self.refuse is not None:
            return SpoolResponse(id=command.id, ok=False, op="load_in_channel", err=self.refuse)
        self.fl.load(self.sent[-1][1]["path"])
        return SpoolResponse(id=command.id, ok=True, op="load_in_channel")


@pytest.fixture
def box(tmp_path, monkeypatch, patches):
    """A session on the template song with a live FL MCP Bridge and the fake FL
    behind it; the saved song keeps the template's names, whatever FL renames."""
    stamp = live_untargeted_bridge(monkeypatch, tmp_path)
    project = tmp_path / "agent.flp"
    shutil.copyfile(template_path(), project)
    fl = FakeFL()
    control = FakeControl(hello=HELLO, handlers=fl.handlers())
    spool = LoadingSpool(fl)
    session, _ = make_session(control=control, transport=spool, project=project, clock=lambda: stamp)
    return session, fl, control, spool


def loads(spool: LoadingSpool) -> list[dict[str, Any]]:
    return [args for op, args in spool.sent if op == "load_in_channel"]


def touched_fl(control: FakeControl, spool: LoadingSpool) -> bool:
    return any(op == "channels.selectOneChannel" for op, _ in control.calls) or any(op != "ping" for op, _ in spool.sent)


# -- samples ---------------------------------------------------------------------------


def test_a_sample_loads_into_the_one_selected_sampler_and_reads_back_its_new_name(box, patches):
    session, fl, control, spool = box

    loaded = session.load_sound(1, COWBELL, "sample")

    assert loaded == ChannelSound(channel=1, kind="sample", sound=COWBELL, name="808 Cowbell", plugin=None)
    assert ("channels.selectOneChannel", [1, 1]) in control.calls
    assert loads(spool) == [{"path": str(patches / COWBELL)}], "the Bridge gets the file's full path"
    assert [c["name"] for c in fl.channels] == ["808 Kick", "808 Cowbell", "808 HiHat", "808 Snare", "FLEX Bass"]


def test_an_old_channel_cannot_replace_the_new_occupant(box):
    session, fl, _, spool = box
    handle = sdk.FL(session).channel(1)
    fl.channels[1]["name"] = "Vocal"
    with pytest.raises(errors.ToolError, match="Vocal"):
        handle.load(COWBELL)
    assert not loads(spool) and fl.channels[1]["name"] == "Vocal"


def test_channel_verifies_selection_and_keeps_only_its_own_confirmed_renames(box):
    session, fl, control, spool = box
    channel = sdk.FL(session).channel(1)
    assert channel.load(COWBELL).name == "808 Cowbell"
    assert channel.load(KICK).name == "808 Kick #2"

    def swap(args):  # the user renames it after fl checked the name, just before FL runs the load
        fl.channels[1]["name"] = "Vocals"
        return control._script("ctl.edit", args)

    control.handlers["ctl.edit"] = swap
    with pytest.raises(errors.ToolError, match="Vocals"):
        channel.load(COWBELL)
    assert len(loads(spool)) == 2 and fl.channels[1]["name"] == "Vocals"


@pytest.mark.parametrize("call", [
    lambda c: c.set_param(1, 0.6), lambda c: c.set_levels(volume=0.2), lambda c: c.set_preset(0),
    lambda c: c.route(2), lambda c: c.params(), lambda c: c.presets(),
])
def test_stale_channel_methods_stop_before_acting(box, call):
    session, fl, control, spool = box
    channel = sdk.FL(session).channel(4)
    fl.channels[4]["name"] = "Lead"
    with pytest.raises(errors.ToolError, match="Lead"):
        call(channel)
    assert not touched_fl(control, spool)
    assert not any(".set" in op for op, _ in control.calls)


def test_fl_numbers_a_sample_name_another_channel_already_has(box):
    session, fl, _, _ = box

    assert session.load_sound(2, KICK, "sample").name == "808 Kick #2"


def test_a_sample_named_with_a_number_reads_back_under_the_name_fl_gives_it(box):
    """FL treats a " #6" the file name ends in as its own numbering: loaded into a second
    channel, it shows the name without it. Refusing that as unconfirmed (a showcase run,
    2026-11-15) reported a load that had landed as failed."""
    session, fl, _, _ = box

    assert session.load_sound(2, NUMBERED_HAT, "sample").name == "HH Closed HQ Funk #6"
    assert session.load_sound(1, NUMBERED_HAT, "sample").name == "HH Closed HQ Funk"
    with pytest.raises(WriteRejected, match="did not confirm the sample"):
        fl.ignores_loads = True
        session.load_sound(3, NUMBERED_HAT, "sample")


def test_a_sample_into_a_plugin_channel_is_refused_before_fl_is_asked(box):
    """Live, FL only renamed a 3x Osc channel after the sample: nothing a model wants."""
    session, fl, control, spool = box

    with pytest.raises(errors.ToolError) as raised:
        session.load_sound(4, KICK, "sample")
    assert raised.value.category == "invalid_argument"
    assert "plays FLEX, not samples" in raised.value.message
    assert "fl.playlist.place" in raised.value.message
    assert not touched_fl(control, spool)


# -- presets ---------------------------------------------------------------------------


@pytest.mark.parametrize(("channel", "was"), [(4, "FLEX"), (3, None)])
def test_an_instrument_preset_replaces_the_channels_instrument(box, channel, was):
    session, fl, _, _ = box
    assert fl.channels[channel]["plugin"] == was

    loaded = session.load_sound(channel, SYTRUS, "preset")

    assert loaded == ChannelSound(channel=channel, kind="preset", sound=SYTRUS, name="3o3ish 2", plugin="Sytrus")
    assert loaded.effect is None


def test_an_effect_preset_adds_its_effect_to_the_next_free_slot_of_the_channels_mixer_track(box):
    session, fl, _, _ = box

    first = session.load_sound(2, REEVERB, "preset")
    second = session.load_sound(2, REEVERB, "preset")

    assert first.effect == MixerEffect(mixer_track=3, slot=0, plugin="Fruity reeverb 2")
    assert second.effect == MixerEffect(mixer_track=3, slot=1, plugin="Fruity reeverb 2")
    assert (first.name, first.plugin) == ("808 HiHat", None), "the instrument stays"


def test_a_full_mixer_track_is_refused_before_fl_is_asked(box):
    session, fl, control, spool = box
    fl.slots[3] = ["Fruity Limiter"] * 10

    with pytest.raises(errors.ToolError, match="mixer track 3, which channel 2 plays through, has no free effect slot"):
        session.load_sound(2, REEVERB, "preset")
    assert not touched_fl(control, spool)


# -- audio the model made ---------------------------------------------------------------


def wav_bytes(frames: int = 11025, rate: int = 44100) -> bytes:
    buffer = io.BytesIO()
    soundfile.write(buffer, np.full((frames, 2), 0.25), rate, format="WAV")
    return buffer.getvalue()


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    """The engine's own data folder, where it writes the WAVs FL loads."""
    root = tmp_path / "FLMCP"
    monkeypatch.setattr(loading_mod, "app_data_root", lambda: root)
    return root


def test_audio_the_model_made_loads_from_a_wav_the_engine_wrote(box, data_root):
    """FL is never pointed into the kernel's workspace: it loads the engine's own copy,
    named like the model's file so FL names the channel after it."""
    session, fl, control, _ = box

    loaded = session.load_audio(1, "My Chop.wav", wav_bytes())

    assert loaded == ChannelSound(channel=1, kind="sample", sound="My Chop.wav", name="My Chop", plugin=None)
    assert ("channels.selectOneChannel", [1, 1]) in control.calls
    [sent] = loads(box[3])
    path = Path(sent["path"])
    assert path.is_relative_to(data_root / "samples") and path.name == "My Chop.wav"
    samples, rate = soundfile.read(path, always_2d=True)
    assert rate == 44100 and samples.shape == (11025, 2)


def test_the_same_audio_is_written_once_and_loads_again_from_it(box, data_root):
    session, _, _, spool = box

    session.load_audio(1, "chop.wav", wav_bytes())
    session.load_audio(2, "chop.wav", wav_bytes())
    session.load_audio(3, "chop.wav", wav_bytes(frames=4410))

    first, again, other = (sent["path"] for sent in loads(spool))
    assert first == again != other
    assert len(list((data_root / "samples").rglob("*.wav"))) == 2


@pytest.mark.parametrize(
    "name", ["../x.wav", "a/b.wav", "a\\b.wav", "C:x.wav", "x.wav:stream", "NUL.wav", "..", ". .wav", "a\x01.wav", ""]
)
def test_a_name_that_could_leave_the_folder_is_refused_before_anything_is_written(box, data_root, name):
    session, _, control, spool = box

    with pytest.raises(errors.ToolError) as raised:
        session.load_audio(1, name, wav_bytes())
    assert raised.value.category == "invalid_argument"
    assert not data_root.exists()
    assert not touched_fl(control, spool)


def test_bytes_that_are_not_audio_are_refused_before_anything_is_written(box, data_root):
    session, _, control, spool = box

    with pytest.raises(errors.ToolError, match="not an audio file"):
        session.load_audio(1, "notes.wav", b"RIFF and then some text")
    assert not data_root.exists()
    assert not touched_fl(control, spool)


def test_audio_into_a_plugin_channel_is_refused_before_fl_is_asked(box, data_root):
    session, _, control, spool = box

    with pytest.raises(errors.ToolError, match="plays FLEX, not samples"):
        session.load_audio(4, "chop.wav", wav_bytes())
    assert not touched_fl(control, spool)


# -- refusals before FL ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("sound", "kind"),
    [
        ("../Packs/x.wav", "sample"),
        ("/Packs/Drums/Kicks/808 Kick.wav", "sample"),
        (SYTRUS, "sample"),
        (KICK, "preset"),
        ("Packs/Drums/Kicks/missing.wav", "sample"),
        ("Packs/D:/Drums/x.wav", "sample"),  # a drive letter in a part would leave the folder on Windows
        (VST, "preset"),  # which plugin and role a VST preset loads as was not checked live
    ],
)
def test_a_sound_that_is_not_a_stock_file_of_its_kind_is_refused_before_fl_is_asked(box, sound, kind):
    session, _, control, spool = box

    with pytest.raises(errors.ToolError) as raised:
        session.load_sound(1, sound, kind)
    assert raised.value.category == "invalid_argument"
    assert control.calls == [] and spool.sent == []


def test_without_a_live_bridge_nothing_is_selected_or_sent(tmp_path, monkeypatch, patches):
    fl = FakeFL()
    control = FakeControl(hello=HELLO, handlers=fl.handlers())
    spool = LoadingSpool(fl)
    session, _ = make_session(control=control, transport=spool)  # no heartbeat: no live Bridge

    with pytest.raises(errors.ToolError) as raised:
        session.load_sound(1, COWBELL, "sample")
    assert raised.value.category == "note_plane_unavailable" and "restart FL Studio" in raised.value.fix
    assert not touched_fl(control, spool)


def test_a_second_selected_channel_stops_the_load_before_the_file_is_sent(box):
    """FL loads into every selected channel: a selection FL kept would overwrite another channel."""
    session, fl, _, spool = box
    fl.selected = [3]
    fl.deselects = False  # FL keeps channel 3 selected beside the target

    with pytest.raises(errors.ToolError, match=r"selected channels \[0, 3\]. Nothing was loaded") as raised:
        session.load_sound(0, COWBELL, "sample")
    assert not raised.value.retryable and raised.value.fix.startswith(errors.STOP)
    assert loads(spool) == []
    assert fl.channels[0]["name"] == "808 Kick"


def test_a_bridge_refusal_raises_in_plain_words(box):
    """The Bridge's own detail is logged, not shown: it names internals the model cannot act on."""
    session, _, _, spool = box
    spool.refuse = "no file at C:/x.wav"

    with pytest.raises(WriteRejected) as raised:
        session.load_sound(1, COWBELL, "sample")
    assert raised.value.message == (
        "FL Studio did not load 808 Cowbell.wav into channel 1. FL Studio refused it. Nothing was loaded."
    )
    assert not raised.value.retryable and raised.value.fix.startswith(errors.STOP)


def test_an_fl_plugin_older_than_the_tool_says_to_update_it_not_to_retry(box, tmp_path):
    """A Bridge of an earlier protocol cannot run this server's edits; a retry can never help."""
    session, _, control, spool = box
    heartbeat = mailbox(tmp_path) / BRIDGE_HEARTBEAT_FILE
    heartbeat.write_text(heartbeat.read_text().replace(f"proto={BRIDGE_PROTO}", f"proto={BRIDGE_PROTO - 1}"))

    with pytest.raises(errors.ToolError, match="different releases") as raised:
        session.load_sound(1, COWBELL, "sample")
    assert not raised.value.retryable and "fl-mcp-install" in raised.value.fix
    assert not touched_fl(control, spool)


def test_an_instrument_preset_fl_ignores_on_a_channel_already_playing_that_plugin_raises(box):
    """The plugin alone cannot confirm the load there; FL's rename to the preset does."""
    session, fl, _, _ = box
    fl.channels[4].update(plugin="Sytrus", name="Lead")
    fl.ignores_loads = True

    with pytest.raises(WriteRejected, match="did not confirm the preset"):
        session.load_sound(4, SYTRUS, "preset")


@pytest.mark.parametrize("sound", [COWBELL, SYTRUS, REEVERB])
def test_a_load_fl_does_not_show_raises(box, sound):
    """FL acknowledged but nothing changed (as an unreadable file name did live): never a success."""
    session, fl, _, _ = box
    fl.ignores_loads = True

    with pytest.raises(WriteRejected):
        session.load_sound(1, sound, "preset" if sound.endswith(".fst") else "sample")


@pytest.mark.parametrize("sound", [COWBELL, SYTRUS, REEVERB])
def test_a_readback_that_fails_after_the_load_is_never_safe_to_repeat(box, sound):
    """Issue #475: the readback's own "retry" answer said nothing about the load before it, so a second
    effect went in."""
    session, _, control, spool = box
    read = control.handlers["channels.getChannelName"]

    def silent_once_loaded(args):
        if loads(spool):
            raise errors.control_plane_unavailable("channels.getChannelName", 8)
        return read(args)

    control.handlers["channels.getChannelName"] = silent_once_loaded
    with pytest.raises(WriteRejected, match="may have loaded") as raised:
        session.load_sound(1, sound, "preset" if sound.endswith(".fst") else "sample")
    assert not raised.value.retryable and "before loading" in raised.value.fix


@pytest.mark.parametrize("cause, says, again", [
    (CarrierUnavailable("no settings folder"), "Nothing was loaded", True),
    (_wrong_project(), "No edit was sent.*reconnect before editing", False),  # the same retry would meet the same song
])
def test_a_load_that_was_never_sent_says_nothing_loaded_and_may_be_retried(box, cause, says, again):
    session, _, control, spool = box

    def unsendable(command):
        raise cause

    spool.offer = unsendable
    with pytest.raises(errors.ToolError, match=f"(?s){says}") as raised:
        session.load_sound(1, COWBELL, "sample")
    assert raised.value.retryable is again and "may have" not in raised.value.message
    assert not touched_fl(control, spool)


def test_a_sent_load_with_no_reply_is_unknown_and_not_safe_to_repeat(box):
    session, _, _, spool = box
    answer = spool.await_response

    def silent(command, timeout):
        if command.op == "load_in_channel":
            raise errors.note_plane_unavailable(command.id, timeout)
        return answer(command, timeout)

    spool.await_response = silent

    with pytest.raises(WriteRejected, match="may have loaded") as raised:
        session.load_sound(1, COWBELL, "sample")
    assert not raised.value.retryable and "before loading" in raised.value.fix


# -- the SDK surface and the run kernel -------------------------------------------------


@pytest.fixture
def live(box):
    session, _, control, spool = box
    return sdk.connect(session), control, spool


def test_the_sdk_takes_fl_sounds_results_or_their_paths(live):
    fl, _, _ = live
    cowbell = Sound(kind="sample", name="808 Cowbell", path=COWBELL)
    sytrus = Sound(kind="preset", name="3o3ish 2", plugin="Sytrus", path=SYTRUS)

    assert fl.channel("808 Clap").load(cowbell).name == "808 Cowbell"
    assert fl.channel(2).load(KICK).name == "808 Kick #2"
    assert fl.channel("FLEX").load(sytrus).plugin == "Sytrus"


def test_the_sdk_sends_a_file_the_model_wrote_as_its_bytes(live, data_root, tmp_path, monkeypatch):
    """The kernel reads its own file and the server never opens a path in the workspace."""
    fl, _, spool = live
    monkeypatch.chdir(tmp_path)
    Path("chop.wav").write_bytes(wav_bytes())

    assert fl.channel("808 Clap").load("chop.wav").name == "chop"
    assert fl.channel(2).load(Path("chop.wav")).name == "chop #2"
    assert all(Path(sent["path"]).is_relative_to(data_root) for sent in loads(spool))


def test_the_sdk_refuses_a_missing_or_oversized_file_before_fl_is_asked(live, tmp_path, monkeypatch):
    fl, control, spool = live
    monkeypatch.chdir(tmp_path)
    Path("big.wav").write_bytes(wav_bytes())
    monkeypatch.setattr(sdk, "MAX_AUDIO_BYTES", 1000)

    for sample, words in (("nothing.wav", "not a sample in the library or a file you wrote"), ("big.wav", "is over")):
        with pytest.raises(errors.ToolError, match=words):
            fl.channel(1).load(sample)
    assert not touched_fl(control, spool)


def test_the_run_kernel_carries_audio_as_bytes():
    blob = wav_bytes(frames=10) + bytes(range(256))
    call = wire.encode_call("load_audio", (1, "chop.wav", blob), {})

    assert wire.decode_call(call) == {"channel": 1, "name": "chop.wav", "audio": blob}


def test_the_largest_audio_file_fits_one_kernel_message():
    """A message past the limit kills the kernel, so the SDK refuses a file before that."""
    blob = bytes(wire.MAX_AUDIO_BYTES)
    line = wire.encode(wire.encode_call("load_audio", (1, "x" * 96 + ".wav", blob), {}))

    assert len(line) <= wire.MAX_MESSAGE_BYTES


def test_a_name_fl_just_gave_a_channel_finds_it_at_once(live):
    """Live, FL renamed each channel it loaded into, and the lookup still knew only
    the saved song's names, so the model fell back to channel numbers. Every
    channel argument resolves against FL's live names."""
    fl, _, _ = live
    cowbell = Sound(kind="sample", name="808 Cowbell", path=COWBELL)

    assert fl.channel("808 Clap").load(cowbell).name == "808 Cowbell"
    assert fl.channel("808 Cowbell").load(SYTRUS).name == "3o3ish 2"
    assert fl.pattern().track("3o3ish 2").channel == 1
    with pytest.raises(sdk.ChannelNotFound, match="1: 3o3ish 2"):
        fl.pattern().track("808 Clap")


def test_the_result_names_a_renamed_channel_by_its_new_name_afterwards():
    """A later sentence about a channel this call renamed uses the name FL gave it."""
    actions = ActionLog(lambda channel: "808 Clap")
    actions.called("load_sound", {}, ChannelSound(channel=1, kind="sample", sound=COWBELL, name="808 Cowbell"))
    actions.called("route_channel", {}, ChannelRoute(channel=1, mixer_track=3))

    assert actions.sentences() == [
        "Loaded the sample 808 Cowbell into channel 1",
        "Routed 808 Cowbell to mixer track 3",
    ]


@pytest.mark.parametrize(
    "call",
    [
        lambda fl: fl.channel(1).load(""),
        lambda fl: fl.channel(1).load(5),
    ],
)
def test_the_sdk_refuses_a_sound_of_the_wrong_kind_before_fl_is_asked(live, call):
    fl, control, spool = live

    with pytest.raises(errors.ToolError) as raised:
        call(fl)
    assert raised.value.category == "invalid_argument"
    assert not touched_fl(control, spool)


@pytest.mark.parametrize(
    ("path", "taken_as"),
    [(KICK.replace("Packs", "Plugin presets"), "preset"), (SYTRUS.replace("Plugin presets", "Packs"), "sample")],
)
def test_a_path_the_sdk_cannot_find_says_what_it_was_taken_as(live, path, taken_as):
    fl, control, spool = live

    with pytest.raises(errors.ToolError) as raised:
        fl.channel(1).load(path)
    assert raised.value.category == "invalid_argument"
    assert f"taken as a {taken_as}" in raised.value.message
    assert not touched_fl(control, spool)


def test_the_run_kernel_carries_a_load_and_its_result():
    call = wire.decode_call(wire.encode_call("load_sound", (2, REEVERB, "preset"), {}))
    assert call == {"channel": 2, "sound": REEVERB, "kind": "preset"}
    result = ChannelSound(
        channel=2, kind="preset", sound=REEVERB, name="808 HiHat",
        effect=MixerEffect(mixer_track=3, slot=0, plugin="Fruity Reeverb 2"),
    )
    assert wire.decode_result("load_sound", wire.encode_result("load_sound", result)) == result


def test_each_load_reads_as_one_sentence_from_fls_readback():
    actions = ActionLog(lambda channel: "stale saved name")
    actions.called("load_sound", {}, ChannelSound(channel=1, kind="sample", sound=COWBELL, name="808 Cowbell"))
    actions.called("load_sound", {}, ChannelSound(channel=2, kind="sample", sound=KICK, name="808 Kick #2"))
    actions.called("load_sound", {}, ChannelSound(channel=4, kind="preset", sound=SYTRUS, name="3o3ish 2",
                                                  plugin="Sytrus"))
    actions.called("load_sound", {}, ChannelSound(channel=2, kind="preset", sound=REEVERB, name="808 HiHat",
                                                  effect=MixerEffect(mixer_track=3, slot=1, plugin="Fruity Reeverb 2")))
    actions.called("load_audio", {}, ChannelSound(channel=3, kind="sample", sound="My Chop.wav", name="My Chop"))

    assert actions.sentences() == [
        "Loaded the sample 808 Cowbell into channel 1",
        "Loaded the sample 808 Kick into channel 2, now named 808 Kick #2",
        "Loaded the Sytrus preset 3o3ish 2 into channel 4",
        "Added Fruity Reeverb 2 (Drum Room) to mixer track 3 in effect slot 1",
        "Loaded the sample My Chop into channel 3",
    ]
    assert not any(re.search("stale", s) for s in actions.sentences())


def test_a_guessed_sample_name_is_refused_with_the_real_ones(live):
    """Live 2026-11-13: fl.channel("Sampler 1").load("909 Kick") said only "no file at"; a name
    that is no file is looked up in the library, which names the closest real sounds."""
    fl, control, spool = live

    with pytest.raises(errors.ToolError, match=r"Did you mean 'Packs/Drums/Kicks/808 Kick\.wav'"):
        fl.channel(1).load("808 Kick")
    assert not touched_fl(control, spool)


def test_a_plugin_fl_names_with_an_extra_word_is_the_folders_plugin():
    """SimSynth's stock presets load as "SimSynth Live": a word FL adds is the same plugin, another plugin is not."""
    assert loading_mod._same_plugin("SimSynth Live", "SimSynth")
    assert loading_mod._same_plugin("Fruity parametric EQ 2", "Fruity Parametric EQ 2")
    assert not loading_mod._same_plugin("SimSynth", "SimSynth Live")
    assert not loading_mod._same_plugin("Sytrus", "Sy")
    assert not loading_mod._same_plugin(None, "Sytrus")


# -- playlist audio clips ---------------------------------------------------------------


def _clip_placer(box):
    """The session with FL selecting the playlist and adding an audio clip like FL 2026, and the spool
    that records it. arrangement.liveSelection(t, False) starts a selection at t and (t, True) ends it
    there; an end at its start clears it (live 2026-12-04)."""
    session, fl, control, spool = box
    state = {"mode": 0, "select": -1, "start": -1}

    def live_selection(args):
        time, stop = args
        if not stop:
            state.update(start=time, select=-1)
        else:
            state.update(select=state["start"] if time > state["start"] else -1)

    fl.handlers_extra = {
        "general.getRecPPQ": lambda args: 48,
        **bars(48),
        "mixer.getCurrentTempo": lambda args: 120000,
        "transport.getLoopMode": lambda args: state["mode"],
        "transport.setLoopMode": lambda args: state.update(mode=1),
        "transport.isPlaying": lambda args: 0,
        "arrangement.liveSelection": live_selection,
        "arrangement.selectionStart": lambda args: state["select"],
    }
    fl.selection = state
    control.handlers.update(fl.handlers_extra)
    original = spool.await_response

    def respond(command, timeout):
        if command.op != "load_audio_clip":
            return original(command, timeout)
        spool.sent_clip = (state["select"], spool.sent[-1][1]["path"])
        fl.channels.append({"name": Path(spool.sent_clip[1]).stem, "type": 4, "plugin": None, "fx": 0})
        return SpoolResponse(id=command.id, ok=True, op="load_audio_clip")

    spool.await_response = respond
    return session, spool


def test_an_audio_clip_is_placed_at_the_selected_bar_and_listed_in_the_playlist(box, patches):
    """FL adds an audio clip where the playlist selection starts (live 2026-12-04: a render from bar 8
    heard clips placed at bars 9 and 11 at 2 s and 6 s); its new channel is the readback."""
    soundfile.write(patches / COWBELL, np.zeros(44100, dtype="float32"), 44100, format="WAV")
    session, spool = _clip_placer(box)

    clips = session.place_sound(COWBELL, [3])

    assert spool.sent_clip == (2 * 4 * 48, str(patches / COWBELL)), "the clip is sent with bar 3 selected"
    assert [(c.start, c.channel) for c in clips] == [(8.0, 5)]
    assert clips[0] in session.playlist()


def test_saved_audio_replaces_only_its_session_entry(box, patches, monkeypatch):
    session, _ = _clip_placer(box)
    soundfile.write(patches / COWBELL, np.zeros(44100, dtype="float32"), 44100, format="WAV")
    (first,) = session.place_sound(COWBELL, [3])
    (other,) = session.place_sound(COWBELL, [3])
    later = first.model_copy(update={"start": 12})
    session.record_audio_clip(later)
    session.record_clip(PlacedClip(pattern=5, name="Verse", bar=3, beats=4), 8)
    rows = [scene.ClipRow(track=2, start_beat=8, length_beats=2, channel=5, arrangement=i) for i in (0, 1)]
    monkeypatch.setattr(scene, "clips_from_project", lambda _: rows)

    expected = [
        PlaylistClip(track=2, start=8, length=2, channel=5, arrangement=0),
        PlaylistClip(track=2, start=8, length=2, channel=5, arrangement=1),
        PlaylistClip(track=None, start=8, length=4, pattern=5, arrangement=None),
        other, later,
    ]
    assert session.playlist() == expected
    assert session.playlist() == expected


@pytest.mark.parametrize("other_track", [2, None])
def test_each_saved_clip_matches_at_most_one_placement(box, monkeypatch, other_track):
    session, *_ = box
    for track in (other_track, 3):
        session.record_clip(PlacedClip(pattern=1, name="Verse", bar=1, beats=4, track=track), 0)
    row = scene.ClipRow(track=3, start_beat=0, length_beats=4, pattern=1)
    monkeypatch.setattr(scene, "clips_from_project", lambda _: [row])
    assert [clip.track for clip in session.playlist()] == [3, other_track]


@pytest.mark.parametrize("failure", ["second", "cleanup", "both"])
def test_audio_placement_error_preserves_prior_bars_and_selection_failure(box, patches, failure):
    soundfile.write(patches / COWBELL, np.zeros(44100, dtype="float32"), 44100, format="WAV")
    session, spool = _clip_placer(box)
    control = box[2]
    select = control.handlers["arrangement.liveSelection"]

    def live_selection(args):
        if failure != "second" and args == [0, True]:
            raise errors.control_plane_unavailable("arrangement.liveSelection", 2)
        select(args)

    control.handlers["arrangement.liveSelection"] = live_selection
    if failure != "cleanup":
        control.handlers["arrangement.selectionStart"] = lambda _: 8 * 48
    with pytest.raises(errors.ToolError) as refused:
        session.place_sound(COWBELL, [3, 5])
    assert not refused.value.retryable and "fl.playlist" in refused.value.fix
    assert "3" in refused.value.message and "5" in refused.value.message
    if failure != "cleanup":
        assert "bar 5" in refused.value.message
    if failure != "second":
        assert "selection" in str(refused.value)
    assert [op for op, _ in spool.sent].count("load_audio_clip") == (2 if failure == "cleanup" else 1)


def test_a_place_leaves_no_selection_so_the_next_one_lands_at_its_own_bar(box, patches):
    """A selection left behind confines playback to it and keeps FL's song position inside it, so the
    next place re-selected the first bar and was refused (0.1.28 on the arena box)."""
    soundfile.write(patches / COWBELL, np.zeros(44100, dtype="float32"), 44100, format="WAV")
    session, spool = _clip_placer(box)

    session.place_sound(COWBELL, [13])
    assert spool.fl.selection["select"] == -1
    session.place_sound(COWBELL, [21])

    assert spool.sent_clip[0] == 20 * 4 * 48
    assert spool.fl.selection["select"] == -1


def test_a_loop_with_a_known_tempo_is_stretched_to_the_songs_before_it_is_placed(box, patches, data_root):
    """A name that states 60 bpm in a 120 bpm song plays twice as fast, at the same pitch: FL gets a file
    half as long; a sample with no tempo goes as it is."""
    loop = "Packs/Loops/Guitar 60bpm.wav"
    (patches / loop).parent.mkdir(parents=True, exist_ok=True)
    tone = np.sin(2 * np.pi * 440 * np.arange(88200) / 44100).astype("float32")
    soundfile.write(patches / loop, np.stack([tone, tone], axis=1), 44100, format="WAV")
    soundfile.write(patches / COWBELL, tone, 44100, format="WAV")
    session, spool = _clip_placer(box)

    clips = session.place_sound(loop, [1])

    sent = Path(spool.sent_clip[1])
    assert sent.is_relative_to(data_root) and sent.stem == "Guitar 60bpm"
    stretched, rate = soundfile.read(sent)
    assert stretched.shape[1] == 2 and abs(len(stretched) / rate - 1.0) < 0.02
    assert clips[0].length == pytest.approx(2.0, abs=0.05)
    session.place_sound(COWBELL, [2])
    assert spool.sent_clip[1] == str(patches / COWBELL)


# -- fl.channels.add --------------------------------------------------------------------


def test_add_starts_a_channel_with_a_silent_clip_and_turns_it_into_the_preset(live, data_root):
    """FL's one way to a new channel is an audio clip, which gets a channel of its own; the preset loaded into
    it makes it an instrument (live 2026-12-03). The clip is the engine's silent WAV, and no selection or
    transport move is needed to add it."""
    fl, control, spool = live

    added = fl.channels.add(SYTRUS)

    assert (added.index, added.name) == (5, "3o3ish 2")
    assert spool.fl.channels[5]["plugin"] == "Sytrus"
    sent = [(op, args) for op, args in spool.sent if op != "ping"]
    assert [op for op, _ in sent] == ["load_audio_clip", "load_in_channel"]
    clip = Path(sent[0][1]["path"])
    assert clip.is_relative_to(data_root)
    samples, _ = soundfile.read(clip)
    assert not samples.any()
    assert [op for op, _ in control.calls if op.startswith(("arrangement.", "transport."))] == []


def test_add_takes_a_sound_and_returns_a_bound_channel(live):
    fl, _, spool = live

    added = fl.channels.add(Sound(kind="preset", name="Default", plugin="3x Osc", path=OSC))

    assert spool.fl.channels[added.index]["plugin"] == "3x Osc"
    assert added.load(SYTRUS).plugin == "Sytrus"


@pytest.mark.parametrize(("sound", "name"), [(KICK, "808 Kick #2"), (COWBELL, "808 Cowbell")])
def test_add_a_sample_makes_a_sampler_channel_playing_it(live, sound, name):
    """A new channel starts as an audio clip, which is not a sampler; FL's stock sampler preset makes it one
    and the sample then loads as into any sampler (live 2026-12-04: rendered RMS 0.18 with notes, 0.0 before)."""
    fl, control, spool = live

    added = fl.channels.add(sound)

    assert added.name == name
    assert spool.fl.channels[added.index]["type"] == 0
    sent = [(op, Path(args["path"]).name) for op, args in spool.sent if op != "ping"]
    assert sent == [("load_audio_clip", "silence.wav"), ("load_in_channel", "Default.fst"), ("load_in_channel", PurePosixPath(sound).name)]
    assert [op for op, _ in control.calls if op.startswith(("arrangement.", "transport."))] == []
    assert fl.channels.add(sound).name == f"{PurePosixPath(sound).stem} #{2 if sound == COWBELL else 3}"


def test_add_takes_a_sample_by_sound_or_workspace_file(live, data_root, tmp_path, monkeypatch):
    fl, _, spool = live
    monkeypatch.chdir(tmp_path)
    Path("chop.wav").write_bytes(wav_bytes())

    by_sound = fl.channels.add(Sound(kind="sample", name="808 Cowbell", path=COWBELL))
    by_file = fl.channels.add(Path("chop.wav"))

    assert (by_sound.name, by_file.name) == ("808 Cowbell", "chop")
    assert spool.fl.channels[by_file.index]["type"] == 0
    assert Path(loads(spool)[-1]["path"]).is_relative_to(data_root)
    assert by_file.load(KICK).name == "808 Kick #2"


@pytest.mark.parametrize("sound", [OSC, KICK])
def test_failed_load_after_channel_creation_does_not_invite_a_second_add(live, sound):
    fl, _, spool = live
    spool.refuse = "load failed"
    with pytest.raises(WriteRejected) as failure:
        fl.channels.add(sound)
    assert not failure.value.retryable and "channel 5" in failure.value.message
    assert "fl.channels" in failure.value.fix
    assert len(spool.fl.channels) == 6


def test_lost_channel_readback_does_not_invite_a_second_add(live):
    fl, control, spool = live
    snapshot = control.handlers["state.snapshot"]

    def read(args):
        if len(spool.fl.channels) == 6:
            raise errors.control_plane_unavailable("state.snapshot", 1)
        return snapshot(args)

    control.handlers["state.snapshot"] = read
    with pytest.raises(WriteRejected) as failure:
        fl.channels.add(KICK)
    assert not failure.value.retryable and "fl.channels" in failure.value.fix
    assert len(spool.fl.channels) == 6
    assert loads(spool) == []


def test_add_a_sample_fl_does_not_make_a_sampler_raises_and_loads_no_sample(live):
    fl, _, spool = live
    original = spool.fl.load
    spool.fl.load = lambda path: None if path.endswith("Default.fst") else original(path)

    with pytest.raises(WriteRejected, match="did not make channel 5 a sampler"):
        fl.channels.add(KICK)
    assert [Path(a["path"]).name for a in loads(spool)] == ["Default.fst"]


@pytest.mark.parametrize(
    ("sound", "match"),
    [(REEVERB, "effect preset; pass an instrument preset"), (VST, "VST presets"), ("Packs/Drums/Nope.wav", "Nope")],
)
def test_add_refuses_what_is_not_an_instrument_preset_or_sample_before_fl_is_asked(live, sound, match):
    fl, control, spool = live

    with pytest.raises(errors.ToolError, match=match):
        fl.channels.add(sound)
    assert not touched_fl(control, spool)
    assert len(fl.channels) == 5


def test_add_names_the_missing_sampler_preset_before_fl_is_asked(live, patches):
    fl, control, spool = live
    (patches / SAMPLER).unlink()

    with pytest.raises(errors.ToolError):
        fl.channels.add(KICK)
    assert not touched_fl(control, spool)


@pytest.mark.parametrize("prewarm", [False, True], ids=["bundled", "standalone"])
def test_first_stretch_uses_or_populates_the_server_cache(tmp_path, monkeypatch, prewarm):
    """A fresh server can stretch without packs, and never recompiles a warmed stretch."""
    fl = tmp_path / "FL"
    monkeypatch.setenv("FL_APP", str(fl))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("NUMBA_OPT", raising=False)
    assert not fl_patches_dir().exists()
    cache = tmp_path / "numba"

    def compiled():
        # A cache miss can overwrite the same path.
        return {p: p.stat().st_mtime_ns for p in cache.rglob("*") if p.is_file()}

    if prewarm:
        step = warm(cache)
        assert step.status == "OK", step.detail
        assert "NUMBA_OPT" not in os.environ
    warmed = compiled()
    assert any("overlap_add" in p.name for p in warmed) is prewarm

    wav = tmp_path / "loop.wav"
    soundfile.write(wav, 0.5 * np.sin(2 * np.pi * 440 * np.arange(44100) / 44100), 44100)
    output = tmp_path / "stretched.wav"
    place = (
        "import sys, soundfile; from fl_mcp.audio import decode_audio; from fl_mcp.session.loading import stretched; "
        "x, sr = decode_audio(open(sys.argv[1], 'rb').read()); "
        "soundfile.write(sys.argv[2], stretched(x, 0.8), sr, subtype='FLOAT')"
    )
    subprocess.run([sys.executable, "-c", place, str(wav), str(output)], env={**os.environ, "NUMBA_CACHE_DIR": str(cache)}, check=True)

    if prewarm:
        assert compiled() == warmed
    else:
        assert any("overlap_add" in p.name for p in compiled())
    y, sr = soundfile.read(output)
    assert len(y) == round(sr / 0.8) and np.isfinite(y).all()
    assert np.fft.rfftfreq(len(y), 1 / sr)[np.argmax(abs(np.fft.rfft(y)))] == pytest.approx(440, abs=1)
