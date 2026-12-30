"""Reshaping a project's sounds live: mixer routing, sends, presets and stock sounds.

The controller is scripted with the answers FL 2026 gave live (controller API
45, docs/research/routing-presets-live-2026-11-02.md): routing and sends read
back exactly, a send needs afterRoutingChanged, FL's default send level is
0.8, stepping a preset renames the channel (the only preset readback), and a
sampler answers plugin calls with "Plugin not valid". Each test names the rule
it holds: a result is FL's readback, nothing is written before an argument is
known good, and a call that stops partway says what already landed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from session_fakes import HELLO, FakeControl, make_session, snapshot_answer

from fl_mcp import errors, flp, sdk
from fl_mcp import sounds as sounds_mod
from fl_mcp.actions import ActionLog
from fl_mcp.kernel import wire
from fl_mcp.schemas import ChannelPreset, ChannelRoute, ControlResponse, MixerLevels, MixerSend, Sound
from fl_mcp.session import WriteRejected

pytestmark = pytest.mark.usefixtures("known_install")

MIXER_TRACKS = 127  # a full mixer as mixer.trackCount reports it, the master included
DEFAULT_SEND_LEVEL = 0.8  # FL's level for a send just turned on (live)
FLEX_PRESETS = ["Default", "Analog Bass", "Bright Pluck", "Deep Sub", "Glass Keys", "Hollow Lead", "Pure Feather"]
# The saved song's channels; FL's live names follow the plugin's preset steps.
SAVED_CHANNELS = tuple(
    flp.FlpChannel(index=i, name=name, volume=10000, pan=6400, pitch_semitones=0)
    for i, name in enumerate(["808 Kick", "FLEX Bass"])
)


def refused(detail: str) -> ControlResponse:
    return ControlResponse(id=1, ok=False, err=detail)


class FakeMixer:
    """FL's mixer routing as its controller answers it."""

    def __init__(self, tracks: int = MIXER_TRACKS) -> None:
        self.tracks = tracks
        self.targets: dict[int, int] = {0: 1, 1: 2}
        self.sends: dict[tuple[int, int], bool] = {}
        self.levels: dict[tuple[int, int], float] = {}
        self.routing_applied = True
        self.volumes: dict[int, float] = {}  # a fader FL never moved reads 0.8 (0 dB)
        self.pans: dict[int, float] = {}

    def handlers(self) -> dict[str, Any]:
        def set_target(args):
            channel, track, _global = args
            self.targets[channel] = track

        def set_route(args):
            source, target, on = args
            self.sends[(source, target)] = on
            self.routing_applied = False  # FL shows it only after afterRoutingChanged

        def routing_changed(args):
            self.routing_applied = True

        def set_level(args):
            source, target, level = args
            self.levels[(source, target)] = level

        def send_active(args):
            return int(self.routing_applied and self.sends.get(tuple(args), False))

        def route_level(args):
            # Live, FL answered "Index out of range" for the level of a send that is off.
            if not send_active(args):
                return refused("RuntimeError: Index out of range")
            return self.levels.get(tuple(args), DEFAULT_SEND_LEVEL)

        def set_volume(args):
            track, volume, _pickup = args
            self.volumes[track] = volume

        def set_pan(args):
            track, pan, _pickup = args
            self.pans[track] = pan

        return {
            "mixer.trackCount": lambda args: self.tracks,
            "mixer.setTrackVolume": set_volume,
            "mixer.getTrackVolume": lambda args: self.volumes.get(args[0], 0.8),
            "mixer.setTrackPan": set_pan,
            "mixer.getTrackPan": lambda args: self.pans.get(args[0], 0.0),
            "channels.setTargetFxTrack": set_target,
            "channels.getTargetFxTrack": lambda args: self.targets[args[0]],
            "mixer.setRouteTo": set_route,
            "mixer.afterRoutingChanged": routing_changed,
            "mixer.setRouteToLevel": set_level,
            "mixer.getRouteSendActive": send_active,
            "mixer.getRouteToLevel": route_level,
        }


class FakePlugin:
    """A plugin channel's presets as its controller answers them.

    ``position`` is the preset FL is on, which no getter reports; a step moves
    it and renames the channel to that preset, as FL did live.
    """

    def __init__(self, name: str = "FLEX Bass", position: int = 2, presets: list[str] | None = None) -> None:
        self.name = name
        self.position = position
        self.presets = list(FLEX_PRESETS if presets is None else presets)
        self.fail_step_at: int | None = None
        self.steps = 0

    def step(self, by: int) -> Any:
        if self.fail_step_at is not None and self.steps == self.fail_step_at:
            return refused("RuntimeError: plugin busy")
        self.steps += 1
        self.position = max(0, min(len(self.presets) - 1, self.position + by))
        self.name = self.presets[self.position]
        return None

    def handlers(self) -> dict[str, Any]:
        return {
            "channels.getChannelName": lambda args: self.name,
            "plugins.getPresetCount": lambda args: len(self.presets),
            "plugins.getName": lambda args: self.presets[args[3]] if args[2] == 6 else "FLEX",
            "plugins.nextPreset": lambda args: self.step(1),
            "plugins.prevPreset": lambda args: self.step(-1),
        }


def session_with(*fakes: FakeMixer | FakePlugin, project: Path | None = None):
    handlers: dict[str, Any] = {}
    for fake in fakes:
        handlers.update(fake.handlers())
    control = FakeControl(hello=HELLO, handlers=handlers)
    session, _ = make_session(control=control, project=project)
    return session, control


def ops(control: FakeControl) -> list[str]:
    return [op for op, _ in control.calls if op != "ping"]


# -- channel routing ------------------------------------------------------------


def test_route_returns_the_mixer_track_fl_reports():
    mixer = FakeMixer()
    session, control = session_with(mixer)

    assert session.route_channel(1, 5) == ChannelRoute(channel=1, mixer_track=5)
    assert ("channels.setTargetFxTrack", [1, 5, 1]) in control.calls
    assert ops(control)[-1] == "channels.getTargetFxTrack", "the result is read back after the write"


def test_a_route_fl_does_not_keep_raises_with_what_fl_has():
    mixer = FakeMixer()
    session, control = session_with(mixer)
    control.handlers["channels.setTargetFxTrack"] = lambda args: None  # FL ignores it

    with pytest.raises(WriteRejected, match="routes channel 1 to mixer track 2, not mixer track 5"):
        session.route_channel(1, 5)


def test_a_mixer_track_fl_does_not_have_is_refused_before_anything_is_written():
    session, control = session_with(FakeMixer(tracks=4))

    with pytest.raises(errors.ToolError, match="FL has mixer tracks 0 \\(the master\\) to 3") as raised:
        session.route_channel(1, 9)
    assert raised.value.category == "invalid_argument"
    assert "channels.setTargetFxTrack" not in ops(control)


def test_routing_is_live_only():
    session, _ = make_session(control=FakeControl(hello=None))

    with pytest.raises(errors.ToolError) as raised:
        session.route_channel(1, 5)
    assert raised.value.category == "control_plane_unavailable"


# -- mixer sends ------------------------------------------------------------------


def test_a_send_applies_its_routing_change_then_its_level_and_reads_both_back():
    """Live, a send showed only after afterRoutingChanged; the level was set after it."""
    mixer = FakeMixer()
    session, control = session_with(mixer)

    assert session.set_send(2, 5, on=True, level=0.5) == MixerSend(source=2, target=5, on=True, level=0.5)
    assert ops(control)[-5:] == [
        "mixer.setRouteTo",
        "mixer.afterRoutingChanged",
        "mixer.getRouteSendActive",
        "mixer.setRouteToLevel",
        "mixer.getRouteToLevel",
    ]


def test_a_send_without_a_level_keeps_fls_level():
    session, control = session_with(FakeMixer())

    assert session.set_send(2, 0) == MixerSend(source=2, target=0, on=True, level=DEFAULT_SEND_LEVEL)
    assert "mixer.setRouteToLevel" not in ops(control)


def test_a_send_turns_off():
    mixer = FakeMixer()
    mixer.sends[(2, 5)] = True
    session, _ = make_session(control=FakeControl(hello=HELLO, handlers=mixer.handlers()))

    assert session.set_send(2, 5, on=False) == MixerSend(source=2, target=5, on=False, level=None)
    assert mixer.sends[(2, 5)] is False


def test_a_send_fl_leaves_off_raises():
    mixer = FakeMixer()
    session, control = session_with(mixer)
    control.handlers["mixer.afterRoutingChanged"] = lambda args: None  # the change never shows

    with pytest.raises(WriteRejected, match="left the send from mixer track 2 to mixer track 5 off"):
        session.set_send(2, 5, on=True)


class LoopingMixer(FakeMixer):
    """FL refuses a send that would close a loop: setRouteTo answers -1 and the send stays off
    (live, 26.2.3: 3 to 5 while 5 reaches 3 through 119 and 116)."""

    def __init__(self, routes: dict[int, int]) -> None:
        super().__init__()
        self.sends = {(source, target): True for source, target in routes.items()}

    def reaches(self, start: int, end: int) -> bool:
        return start == end or any(on and a == start and self.reaches(b, end) for (a, b), on in self.sends.items())

    def handlers(self) -> dict[str, Any]:
        handlers = super().handlers()
        switch = handlers["mixer.setRouteTo"]

        def set_route(args):
            source, target, on = args
            if on and self.reaches(target, source):
                return -1
            switch(args)
            return 1

        def mixer_tracks(args):
            rows: dict[int, list[list[float]]] = {}
            for (source, target), on in self.sends.items():
                if on:
                    rows.setdefault(source, []).append([target, self.levels.get((source, target), DEFAULT_SEND_LEVEL)])
            silent = {"name": "", "vol": 0.8, "pan": 0.0, "muted": False, "solo": False, "effects": []}
            return [{"idx": track, "sends": sends, **silent} for track, sends in rows.items()]

        return {**handlers, "mixer.setRouteTo": set_route, "state.mixer": mixer_tracks}


def test_a_send_that_would_loop_is_refused_naming_the_loop_and_changes_nothing():
    mixer = LoopingMixer({5: 119, 119: 116, 116: 3})
    before = dict(mixer.sends)
    session, control = session_with(mixer)

    with pytest.raises(WriteRejected, match="nothing was changed") as raised:
        session.set_send(3, 5, on=True, level=0.5)

    assert "would be a loop: mixer track 5 sends to mixer track 119 sends to mixer track 116" in raised.value.message
    assert "answered -1" in raised.value.message and not raised.value.retryable
    assert mixer.sends == before and not mixer.levels
    assert "mixer.setRouteToLevel" not in ops(control)


def test_the_same_two_tracks_take_a_send_the_way_that_closes_no_loop():
    mixer = LoopingMixer({5: 119, 119: 116, 116: 3})
    session, _ = session_with(mixer)

    assert session.set_send(5, 3, on=True, level=0.5) == MixerSend(source=5, target=3, on=True, level=0.5)


def test_a_refusal_fls_routing_does_not_explain_is_not_called_a_loop():
    mixer = LoopingMixer({})
    session, control = session_with(mixer)
    control.handlers["mixer.setRouteTo"] = lambda args: -1

    with pytest.raises(WriteRejected, match=r"left the send from mixer track 2 to mixer track 5 off") as raised:
        session.set_send(2, 5, on=True, level=0.5)
    assert "loop" not in raised.value.message


def test_a_refused_level_says_the_send_itself_landed():
    mixer = FakeMixer()
    session, control = session_with(mixer)
    control.handlers["mixer.setRouteToLevel"] = lambda args: refused("TypeError: bad level")

    with pytest.raises(errors.ToolError, match="kept: the send from mixer track 2 to the master is on") as failure:
        session.set_send(2, 0, on=True, level=0.5)
    assert not failure.value.retryable and errors.STOP in failure.value.fix
    assert mixer.sends[(2, 0)] is True


def test_a_level_fl_does_not_keep_raises():
    mixer = FakeMixer()
    session, control = session_with(mixer)
    control.handlers["mixer.setRouteToLevel"] = lambda args: None  # FL keeps its default

    with pytest.raises(WriteRejected, match=r"to level 0\.80, not 0\.30"):
        session.set_send(2, 5, level=0.3)


# -- mixer track levels -------------------------------------------------------------


def test_a_mixer_tracks_volume_and_pan_are_set_then_both_read_back():
    mixer = FakeMixer()
    session, control = session_with(mixer)

    assert session.set_mixer_levels(4, volume=0.7, pan=-0.25) == MixerLevels(mixer_track=4, volume=0.7, pan=-0.25)
    assert ops(control)[-4:] == [
        "mixer.setTrackVolume",
        "mixer.setTrackPan",
        "mixer.getTrackVolume",
        "mixer.getTrackPan",
    ]


def test_a_volume_alone_leaves_the_pan_and_reports_fls():
    mixer = FakeMixer()
    mixer.pans[0] = 0.5
    session, control = session_with(mixer)

    assert session.set_mixer_levels(0, volume=0.6) == MixerLevels(mixer_track=0, volume=0.6, pan=0.5)
    assert "mixer.setTrackPan" not in ops(control)


def test_a_mixer_track_fl_does_not_have_gets_no_levels():
    session, control = session_with(FakeMixer(tracks=4))

    with pytest.raises(errors.ToolError, match="FL has mixer tracks 0 \\(the master\\) to 3") as raised:
        session.set_mixer_levels(9, volume=0.5)
    assert raised.value.category == "invalid_argument"
    assert "mixer.setTrackVolume" not in ops(control)


def test_a_refused_pan_says_the_volume_landed():
    mixer = FakeMixer()
    session, control = session_with(mixer)
    control.handlers["mixer.setTrackPan"] = lambda args: refused("TypeError: bad pan")

    with pytest.raises(errors.ToolError, match=r"Stopped at mixer track 4's pan.*kept: volume") as failure:
        session.set_mixer_levels(4, volume=0.5, pan=0.3)
    assert not failure.value.retryable and errors.STOP in failure.value.fix
    assert mixer.volumes[4] == 0.5


def test_a_fader_fl_does_not_move_raises():
    mixer = FakeMixer()
    session, control = session_with(mixer)
    control.handlers["mixer.setTrackVolume"] = lambda args: None  # FL keeps the fader where it was

    with pytest.raises(WriteRejected, match=r"set mixer track 4's volume to 0\.80, not 0\.30"):
        session.set_mixer_levels(4, volume=0.3)


# -- presets ------------------------------------------------------------------------


def test_presets_lists_the_plugins_preset_names_in_fl_order():
    session, _ = session_with(FakePlugin())

    assert session.presets(1) == FLEX_PRESETS


def test_set_preset_on_a_channel_whose_name_shows_no_preset_steps_once_to_find_it():
    """A fresh channel keeps its own name, so where FL is in the list is unknown
    until one step renames it; the rest of the way is counted from there."""
    plugin = FakePlugin(name="FLEX Bass", position=2)
    session, control = session_with(plugin)

    result = session.set_preset(1, "Pure Feather")

    assert result == ChannelPreset(channel=1, index=6, name="Pure Feather")
    assert ops(control).count("plugins.nextPreset") == 4  # 2 -> 3 to learn the place, then 3 -> 6
    assert plugin.name == "Pure Feather"


def test_set_preset_steps_back_from_the_preset_the_channel_shows():
    plugin = FakePlugin(name="Hollow Lead", position=5)
    session, control = session_with(plugin)

    assert session.set_preset(1, 1).name == "Analog Bass"
    assert ops(control).count("plugins.prevPreset") == 4
    assert "plugins.nextPreset" not in ops(control)


def test_set_preset_already_on_it_steps_nowhere():
    session, control = session_with(FakePlugin(name="Deep Sub", position=3))

    assert session.set_preset(1, "deep sub") == ChannelPreset(channel=1, index=3, name="Deep Sub")
    assert not {"plugins.nextPreset", "plugins.prevPreset"} & set(ops(control))


def test_set_preset_takes_a_unique_part_of_a_name_and_lists_choices_otherwise():
    session, control = session_with(FakePlugin(name="Default", position=0))

    assert session.set_preset(1, "feather").index == 6
    with pytest.raises(errors.ToolError, match="several presets matching 'b'") as ambiguous:
        session.set_preset(1, "b")
    assert ambiguous.value.candidates == ["Analog Bass", "Bright Pluck", "Deep Sub"]
    with pytest.raises(errors.ToolError, match="no preset matching 'choir'") as unknown:
        session.set_preset(1, "choir")
    assert unknown.value.category == "unknown_target" and unknown.value.candidates == FLEX_PRESETS


def test_a_preset_index_out_of_range_is_refused_before_stepping():
    session, control = session_with(FakePlugin())

    with pytest.raises(errors.ToolError, match="presets 0 to 6, not 7"):
        session.set_preset(1, 7)
    assert "plugins.nextPreset" not in ops(control)


def test_landing_on_another_preset_raises_and_the_retry_steps_from_what_fl_shows():
    """A channel renamed by hand to a preset's name misleads the first count; the
    readback catches it, and the stepped channel's name is then FL's own."""
    plugin = FakePlugin(name="Hollow Lead", position=3)  # FL is on Deep Sub
    session, _ = session_with(plugin)

    with pytest.raises(WriteRejected, match="now shows the preset 'Default', not 'Bright Pluck'"):
        session.set_preset(1, "Bright Pluck")
    assert session.set_preset(1, "Bright Pluck").name == "Bright Pluck"


def test_a_step_that_fails_partway_says_how_far_it_got():
    plugin = FakePlugin(name="Default", position=0)
    plugin.fail_step_at = 1
    session, _ = session_with(plugin)

    with pytest.raises(WriteRejected, match="after 1 of 3 steps") as stopped:
        session.set_preset(1, 3)
    assert not stopped.value.retryable and "fl.channels" in stopped.value.fix
    assert plugin.steps == 1 and plugin.name == "Analog Bass"


def test_preset_step_with_a_lost_readback_requires_reselection():
    plugin = FakePlugin(name="Default", position=0)
    session, control = session_with(plugin)
    control.handlers["channels.getChannelName"] = lambda _: refused("Busy") if plugin.steps else plugin.name
    with pytest.raises(WriteRejected, match="after 1 of 1") as stopped:
        session.set_preset(1, 1)
    assert not stopped.value.retryable and "fl.channels" in stopped.value.fix
    assert plugin.position == 1 and plugin.steps == 1


def test_a_channel_name_that_never_shows_a_preset_cannot_be_confirmed():
    plugin = FakePlugin()
    session, control = session_with(plugin)
    control.handlers["channels.getChannelName"] = lambda args: "My Bass"  # FL never renames it

    with pytest.raises(WriteRejected, match="'My Bass' does not tell which of its presets") as raised:
        session.set_preset(1, "Pure Feather")
    assert raised.value.retryable is False


def test_a_step_that_fails_after_the_locating_step_counts_it():
    plugin = FakePlugin(name="FLEX Bass", position=0)
    plugin.fail_step_at = 2
    session, _ = session_with(plugin)

    with pytest.raises(WriteRejected, match="after 2 of 4 steps"):
        session.set_preset(1, 4)  # one step to learn the place (0 -> 1), then 3 more


@pytest.mark.parametrize("target", ["Init", "init", 0, 2])
def test_indistinguishable_target_presets_cannot_confirm_an_index(target):
    plugin = FakePlugin(name="Init", position=2, presets=["Init", "Wide Pad", "Init", "Pluck"])
    session, _ = session_with(plugin)

    with pytest.raises(errors.ToolError, match="Init") as rejected:
        session.set_preset(1, target)
    assert rejected.value.category == "unknown_target" and not rejected.value.retryable
    assert "unique" in rejected.value.fix and plugin.steps == 0


def test_presets_differing_only_in_case_can_still_be_chosen_by_index():
    plugin = FakePlugin(name="Init", position=0, presets=["Init", "INIT"])
    session, _ = session_with(plugin)
    with pytest.raises(errors.ToolError, match="several presets"):
        session.set_preset(1, "init")
    assert plugin.steps == 0
    assert session.set_preset(1, 1) == ChannelPreset(channel=1, index=1, name="INIT")


def test_a_name_two_presets_share_is_located_by_one_step_not_guessed():
    """The first of two equal names would miscount every time, so a retry could never land."""
    names = ["Init", "Wide Pad", "Init", "Pluck", "Sub"]
    plugin = FakePlugin(name="Init", position=2, presets=names)
    session, control = session_with(plugin)

    assert session.set_preset(1, "Sub") == ChannelPreset(channel=1, index=4, name="Sub")
    assert ops(control).count("plugins.nextPreset") == 2  # 2 -> 3 to learn the place, then 3 -> 4


@pytest.mark.parametrize("call", [lambda s: s.presets(0), lambda s: s.set_preset(0, 1)])
def test_a_sampler_channel_is_not_a_plugin(call):
    """Live: a sampler answers every plugins.* call with "Plugin not valid"."""
    control = FakeControl(
        hello=HELLO,
        handlers={
            "channels.getChannelName": lambda args: "808 Kick",
            "plugins.getPresetCount": lambda args: refused("TypeError: Plugin not valid"),
        },
    )
    session, _ = make_session(control=control)

    with pytest.raises(errors.ToolError) as raised:
        call(session)
    assert raised.value.category == "invalid_argument"
    assert raised.value.message == "808 Kick is a sampler channel, not a plugin, so it has no presets."
    assert "Channel.load" in raised.value.fix


# -- the sound library ------------------------------------------------------------------


STOCK_CLAP = "Packs/Drums/Claps/909 Clap.wav"
PACK_CLAP = "CC0/VCSL/Hand Percussion/Clap 2.wav"


@pytest.fixture
def patches(tmp_path, monkeypatch):
    """A small copy of FL's Data/Patches layout and of the CC0 packs' folder, with no sound
    index (so a search matches by name)."""
    root, packs = tmp_path / "Patches", tmp_path / "sounds"
    stock = (
        "Plugin presets/Generators/FLEX/Bass/Pure Feather.fst",
        "Plugin presets/Generators/FLEX/Keys/Glass Keys.fst",
        "Plugin presets/Effects/Fruity Reeverb 2/Big Hall.fst",
        "Packs/Drums/Kicks/808 Kick.wav",
        "Packs/Drums/Kicks/readme.txt",
        STOCK_CLAP,
    )
    for folder, relative in [(root, r) for r in stock] + [(packs, PACK_CLAP)]:
        (folder / relative).parent.mkdir(parents=True, exist_ok=True)
        (folder / relative).write_bytes(b"")
    monkeypatch.setattr(sounds_mod, "fl_patches_dir", lambda: root)
    monkeypatch.setattr(sounds_mod, "sound_library_dir", lambda: packs)
    monkeypatch.setattr(sounds_mod, "sound_search_dir", lambda: tmp_path / "sound-search")
    return root


def test_sounds_lists_what_this_fl_install_ships(patches):
    session, _ = make_session()

    assert session.sounds("808 kick") == [
        Sound(kind="sample", name="808 Kick", plugin=None, path="Packs/Drums/Kicks/808 Kick.wav")
    ]
    flex = session.sounds(kind="preset", plugin="flex")
    assert [(s.name, s.plugin) for s in flex] == [("Pure Feather", "FLEX"), ("Glass Keys", "FLEX")]
    assert [s.name for s in session.sounds("hall reeverb")] == ["Big Hall"]


def test_the_cc0_packs_are_samples_in_the_same_search(patches):
    """One search for every sample: the packs are listed beside FL's own, by their library path."""
    session, _ = make_session()

    assert [s.path for s in session.sounds("clap", kind="sample")] == [STOCK_CLAP, PACK_CLAP]


def test_a_guessed_name_says_which_sounds_exist(patches):
    """The C test guessed stock sounds by name ("909 Kick"); a wrong name or path now raises
    with the closest real ones, so the next try is a real sound."""
    lib = sounds_mod.library()

    with pytest.raises(ValueError, match=r"Did you mean 'Packs/Drums/Kicks/808 Kick.wav'"):
        sounds_mod.resolve(lib, "808 Kick", "sample")
    with pytest.raises(ValueError, match=r"FL has no sample at .*Did you mean 'Packs/Drums/Kicks/808 Kick.wav'"):
        sounds_mod.resolve(lib, "Packs/Drums/Kicks/808 Kik.wav", "sample")


def test_sounds_without_fls_stock_folder_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(sounds_mod, "fl_patches_dir", lambda: tmp_path / "missing")
    session, _ = make_session()

    with pytest.raises(errors.ToolError, match="stock sounds were not found") as raised:
        session.sounds("kick")
    assert raised.value.category == "unknown_target"


def test_a_sound_file_is_the_library_file_the_kernel_reads(patches):
    """fl.sounds searches here; run code then reads the file itself, read-only (docs/38),
    from FL's folder or the packs' alike."""
    session, _ = make_session()

    assert session.sound_file("Packs/Drums/Kicks/808 Kick.wav") == (patches / "Packs/Drums/Kicks/808 Kick.wav").resolve()
    assert session.sound_file(PACK_CLAP).parent.name == "Hand Percussion"
    for outside in ("../secrets.wav", "Packs/../../x.wav", "C:/Windows/win.ini"):
        with pytest.raises(errors.ToolError) as raised:
            session.sound_file(outside)
        assert raised.value.category == "invalid_argument"


# -- the SDK surface ------------------------------------------------------------------


@pytest.fixture
def live(tmp_path, monkeypatch):
    """The SDK on a saved song whose channel 1 is "FLEX Bass"; FL renames it as its preset steps."""
    mixer, plugin = FakeMixer(), FakePlugin()
    saved = tmp_path / "agent.flp"
    saved.write_bytes(b"")
    saved_song = flp.FlpProject(ppq=96, tempo=120.0, channels=SAVED_CHANNELS, notes=())
    monkeypatch.setattr(flp, "read", lambda path: saved_song)
    session, control = session_with(mixer, plugin, project=saved)
    control.handlers["state.snapshot"] = lambda args: snapshot_answer(["808 Kick", plugin.name])
    return sdk.connect(session), control


def test_channel_swap_during_preset_lookup_prevents_the_first_step(live):
    fl, control = live
    bass = fl.channel("FLEX")
    get_name = control.handlers["plugins.getName"]

    def swap(args):
        control.handlers["channels.getChannelName"] = lambda _: "Choir"
        return get_name(args)

    control.handlers["plugins.getName"] = swap
    with pytest.raises(errors.ToolError, match="Choir") as rejected:
        bass.set_preset("Pure Feather")
    assert rejected.value.category == "unknown_target"
    assert not {"plugins.nextPreset", "plugins.prevPreset"} & set(ops(control))


def test_sdk_calls_name_channels_like_fl_track(live):
    fl, control = live

    assert fl.channel("FLEX").route(3) == ChannelRoute(channel=1, mixer_track=3)
    assert fl.channel("FLEX Bass").presets() == FLEX_PRESETS
    assert fl.channel(1).set_preset("Pure Feather").name == "Pure Feather"
    assert fl.mixer[3].send(0, level=0.6) == MixerSend(source=3, target=0, on=True, level=0.6)
    assert fl.mixer[3].set_levels(pan=0.4) == MixerLevels(mixer_track=3, volume=0.8, pan=0.4)
    with pytest.raises(sdk.ChannelNotFound):
        fl.channel("Lead").route(3)


def test_a_channel_goes_by_the_preset_name_fl_gave_it_at_once(live):
    """Stepping a preset renames the channel in FL while the saved song keeps the
    old name; the next call naming the channel finds it by the name FL reported."""
    fl, _ = live

    assert fl.channel("FLEX Bass").set_preset("Pure Feather").name == "Pure Feather"
    assert fl.channel("Pure Feather").route(3) == ChannelRoute(channel=1, mixer_track=3)
    assert fl.channel("Pure Feather").presets() == FLEX_PRESETS
    with pytest.raises(sdk.ChannelNotFound, match="1: Pure Feather"):
        fl.channel("FLEX Bass").presets()


@pytest.mark.parametrize(
    "call",
    [
        lambda fl, flex: flex.route(-1),
        lambda fl, flex: flex.route(2.0),
        lambda fl, flex: fl.mixer[2].send(2),
        lambda fl, flex: fl.mixer[2].send(5, level=1.5),
        lambda fl, flex: fl.mixer[2].send(5, on="yes"),
        lambda fl, flex: fl.mixer[2].send(5, level=0.4, on=False),
        lambda fl, flex: fl.mixer[2].set_levels(),
        lambda fl, flex: fl.mixer[2].set_levels(volume=1.5),
        lambda fl, flex: fl.mixer[2].set_levels(pan=-2.0),
        lambda fl, flex: fl.mixer["FLEX"].set_levels(volume=0.5),
        lambda fl, flex: flex.set_preset(-1),
        lambda fl, flex: flex.set_preset(""),
        lambda fl, flex: fl.sounds(limit=0),
        lambda fl, flex: fl.sounds(limit=201),
        lambda fl, flex: fl.sounds(kind="loop"),
        lambda fl, flex: fl.sounds(like=3),
        lambda fl, flex: fl.audition("Plugin presets/Generators/FLEX/Bass/Pure Feather.fst", notes=[{"key": 999}]),
    ],
)
def test_sdk_refuses_bad_arguments_before_fl_is_asked(live, call):
    fl, control = live
    flex = fl.channel("FLEX")
    before = len(control.calls)

    with pytest.raises(errors.ToolError) as raised:
        call(fl, flex)
    assert raised.value.category == "invalid_argument"
    assert control.calls[before:] == []


def test_sdk_sounds_returns_library_sounds(live, patches):
    fl, _ = live

    assert [s.path for s in fl.sounds("808", kind="sample")] == ["Packs/Drums/Kicks/808 Kick.wav"]


def test_the_run_kernel_carries_these_calls_and_their_results():
    """A preset by name stays a str and by index an int across the kernel's JSON."""
    by_name = wire.decode_call(wire.encode_call("set_preset", (1, "Pure Feather"), {}))
    by_index = wire.decode_call(wire.encode_call("set_preset", (1, 6), {}))
    assert by_name == {"channel": 1, "preset": "Pure Feather"}
    assert by_index == {"channel": 1, "preset": 6}
    send = wire.decode_call(wire.encode_call("set_send", (2, 5), {"on": False, "level": None}))
    assert send == {"source": 2, "target": 5, "on": False, "level": None}
    found = [Sound(kind="preset", name="Pure Feather", plugin="FLEX", path="Plugin presets/x.fst")]
    assert wire.decode_result("sounds", wire.encode_result("sounds", found)) == found


# -- what the result says FL did ----------------------------------------------------------


def test_each_change_reads_as_one_sentence_from_fls_readback():
    names = {0: "808 Kick", 1: "FLEX Bass", 4: "Pure Feather"}
    actions = ActionLog(lambda channel: names[channel])
    actions.called("route_channel", {"channel": 1, "mixer_track": 3}, ChannelRoute(channel=1, mixer_track=3))
    actions.called("route_channel", {"channel": 0, "mixer_track": 0}, ChannelRoute(channel=0, mixer_track=0))
    actions.called("set_send", {}, MixerSend(source=3, target=5, on=True, level=0.5))
    actions.called("set_send", {}, MixerSend(source=3, target=0, on=False))
    actions.called("set_preset", {}, ChannelPreset(channel=1, index=6, name="Pure Feather"))
    # A channel this call had not named yet reads its live name, already the preset's.
    actions.called("set_preset", {}, ChannelPreset(channel=4, index=6, name="Pure Feather"))
    actions.called("presets", {}, FLEX_PRESETS)
    actions.called("sounds", {}, [])

    assert actions.sentences() == [
        "Routed FLEX Bass to mixer track 3",
        "Routed 808 Kick to the master",
        "Sent mixer track 3 to mixer track 5 at level 0.50",
        "Stopped sending mixer track 3 to the master",
        "Loaded preset Pure Feather on FLEX Bass",
        "Loaded preset Pure Feather on channel 4",
    ]
