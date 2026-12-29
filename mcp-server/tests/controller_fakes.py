"""A fake FL for the controller script's jobs to run on, one OnIdle at a time.

It answers as FL did live (docs/research/arrangement-automation-live-2026-11-09.md, issue
#501): recording arms a tick after record() is called, the song position stops at the
song's end (a time marker extends it), a value is recorded only while FL records and plays.
A take's undo step is made as the take stops: in that turn on FL 26.1.6, after it on 26.2.3.
In song mode getSongPos stays at the song's end while currentTime follows the playhead; in
pattern mode currentTime stays 0 and getSongPos follows the playhead round the pattern.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace

from fl_mcp.fl_scripts import device_FLMCP as flmcp

PPQ = 96
BAR = 4 * PPQ
MIDI = SimpleNamespace(
    SONGLENGTH_ABSTICKS=2,
    REC_Chan_Vol=0,
    REC_Chan_Pan=1,
    REC_Chan_Plugin_First=0x8000,
    REC_Mixer_Vol=0x20000000 + 0x2000 + 0x40 + 0x81,
    REC_Mixer_Pan=0x20000000 + 0x2000 + 0x40 + 0x82,
    REC_Plug_MixLevel=0x20000000 + 0x2000 + 1,
    REC_Plug_Plugin_First=0x20000000 + 0x8000,
    FromMIDI_Max=1 << 30,
    REC_MIDIController=0x40 | 0x1 | 0x20,
)


class FakeFL:
    """FL's transport, song and controls as the controller sees them."""

    def __init__(self, song_ticks: int = 4 * BAR, *, arms: bool = True, step: int = 12, loops: bool = False,
                 loop_mode: int = 0, idle_seconds: float = 0.02) -> None:
        self.song_ticks = song_ticks
        self.loops = loops  # playing past the song's end goes back to its start, as FL's song mode does
        self.loop_mode = loop_mode  # 0 plays the pattern, which loops every `lap` ticks; 1 the song
        self.lap = 4 * BAR
        self.idle_seconds = idle_seconds
        self.starts = True
        self.tempo_bpm = 120.0
        self.meters: dict[int, Callable[[int], float]] = {}  # mixer track -> its peak at a tick
        self.pos = 0
        self.playing = False
        self.armed = False
        self.arm_pending = False
        self.arms = arms
        self.step = step
        self.pattern = 1
        self.markers: list[tuple[int, str]] = []
        self.recorded: list[tuple[int, int, int]] = []  # (tick, event, value) kept in the pattern
        self.values: dict[int, float] = {}
        self.clock = 0.0
        self.steps = 0  # in FL's undo history
        self.step_lands_late = False  # as on FL 26.2.3
        self.step_pending = False

    def tick(self) -> None:
        """One OnIdle: a pending arm and undo step land, the playhead moves, then the job steps."""
        self.clock += self.idle_seconds
        if self.step_pending:
            self.step_pending = False
            self.steps += 1
        if self.arm_pending:
            self.arm_pending = False
            if self.arms:
                self.armed = not self.armed
        if self.playing:
            self.pos += self.step
            end = self.song_ticks if self.loop_mode else self.lap
            if (self.loops or not self.loop_mode) and self.pos >= end:
                self.pos -= end
        flmcp.OnIdle()

    def peak(self, track, mode):
        assert mode == flmcp.PEAK_LR
        return self.meters[track](self.pos) if self.playing and track in self.meters else 0.0

    def get_song_pos(self, mode):
        assert mode == MIDI.SONGLENGTH_ABSTICKS
        return min(self.pos, self.song_ticks) if self.loop_mode else self.pos

    def set_song_pos(self, pos, mode):
        assert mode == MIDI.SONGLENGTH_ABSTICKS
        self.pos = min(pos, self.song_ticks + 1)

    def rec_event(self, event, value, flags):
        self.values[event] = value / MIDI.FromMIDI_Max
        if self.armed and self.playing:
            self.recorded.append((self.pos, event, value))

    def install(self, monkeypatch) -> None:
        fl = self

        def toggle_loop():
            fl.loop_mode = 1 - fl.loop_mode

        def record():
            fl.arm_pending = True

        def stop():
            if fl.playing and fl.armed:
                fl.step_pending = fl.step_lands_late
                fl.steps += not fl.step_lands_late
            fl.playing = False

        def add_marker(time, name):
            fl.markers.append((time, name))
            fl.song_ticks = max(fl.song_ticks, time - 1)

        patch = {
            "transport": SimpleNamespace(
                getLoopMode=lambda: fl.loop_mode, setLoopMode=toggle_loop, setSongPos=fl.set_song_pos,
                getSongPos=fl.get_song_pos,
                getSongLength=lambda mode: fl.song_ticks, record=record, isRecording=lambda: fl.armed,
                start=lambda: setattr(fl, "playing", fl.starts), stop=stop,
                isPlaying=lambda: fl.playing,
            ),
            "arrangement": SimpleNamespace(currentTime=lambda snap: fl.pos if fl.loop_mode else 0, addAutoTimeMarker=add_marker),
            "patterns": SimpleNamespace(
                jumpToPattern=lambda n: setattr(fl, "pattern", n), patternNumber=lambda: fl.pattern,
                getPatternLength=lambda _: fl.lap * 4 // PPQ,
            ),
            "general": SimpleNamespace(
                processRECEvent=fl.rec_event, getRecPPQ=lambda: PPQ, getChangedFlag=lambda: 0,
                getUndoHistoryPos=lambda: fl.steps, getUndoHistoryCount=lambda: fl.steps, getUndoHistoryLast=lambda: 0,
            ),
            "device": SimpleNamespace(getLinkedValue=lambda event: fl.values.get(event, 1.0)),
            "channels": SimpleNamespace(
                getRecEventId=lambda ch, useGlobal: ch << 16, channelCount=lambda *_: 1, getGridBit=lambda *_: 0,
            ),
            "mixer": SimpleNamespace(
                getTrackPeaks=fl.peak, getCurrentTempo=lambda: round(fl.tempo_bpm * 1000),
                getTrackPluginId=lambda track, slot: ((track << 6) + slot) << 16, trackCount=lambda: 3,
                isTrackPluginValid=lambda track, slot: (track, slot) == (0, 9),
            ),
            "plugins": SimpleNamespace(
                getPluginName=lambda track, slot: "FL MCP Bridge", getName=lambda *_: "1 0",  # no save yet
            ),
            "playlist": SimpleNamespace(trackCount=lambda: 4, getTrackActivityLevel=lambda t: 0.5 if t == 2 else 0.0),
            "midi": MIDI,
        }
        for name, module in patch.items():
            monkeypatch.setattr(flmcp, name, module, raising=False)
        monkeypatch.setattr(flmcp, "_now", lambda: fl.clock)
        monkeypatch.setattr(flmcp, "_jobs", {"current": None, "last": None, "seq": 0})
