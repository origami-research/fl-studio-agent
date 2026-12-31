"""Notes are deleted only when they are the ones fl read: FL's own controller script, over an FL that has a
song file, an undo history and a changed flag, and a user who edits between any two of its turns.

FL cannot report notes, name who made an undo step, or tell two histories of one length apart. So what
keeps the user's note is the song itself: FL says it has nothing its file lacks, and the file is still the
one the notes were read from, in the same turn as the overwrite.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import flpkit
import pytest
from session_fakes import (
    FIVE_CHANNEL_PROJECT,
    HELLO,
    NOTES,
    TARGET,
    TEMPLATE_CHANNELS,
    FakeControl,
    FakeSpool,
    live_untargeted_bridge,
    load_script_again,
    make_session,
    next_run,
    report_song,
    score_notes,
    snapshot_answer,
)

from fl_mcp import errors, flp
from fl_mcp.contract import FLLicense
from fl_mcp.fl_scripts import device_FLMCP as flmcp
from fl_mcp.schemas import ChannelRef, ControlResponse, Note, RollCheck, SpoolResponse, Target
from fl_mcp.session import controls
from fl_mcp.sounds import Library

LICENSED, TRIAL = FLLicense.LICENSED, FLLicense.TRIAL
MINE = 75  # the note the user draws by hand
NEW = [Note(key=44, start=0, length=1)]
BESIDE = Target(pattern=1, channel=1)
Roll = tuple[int, int]


class OpenSong(FakeSpool):
    """The song FL has open: its notes, FL's undo history of them, and the file FL last saved it to."""

    def __init__(self, project: Path) -> None:
        super().__init__({op: SpoolResponse(id=0, ok=True, op=op) for op in ("ping", "add_notes", "load_in_channel")})
        self.project = project
        self.selected = {"pattern": 1, "channel": 0}
        self.live: dict[Roll, list] = {(1, 0): [Note(key=60, start=0, length=1)], (1, 1): [Note(key=61, start=0, length=1)]}
        self.before: list[dict[Roll, list]] = []  # one state for each step of FL's undo history
        self.changed = 1
        self.renamed = False  # a pattern, since the last save: FL writes it, and its changed flag does not show it
        self.saves_late = False  # FL has yet to make the save it was asked for
        self.just_before = None  # what the user does before FL's next edit turn
        self.name = project.stem  # as FL tells it to the Bridge
        self.pattern_name = "Pattern 1"
        self.channel_names = list(TEMPLATE_CHANNELS)
        self.bridge: int | None = None  # the number of the Bridge in the song
        self.heard = 0  # the saves that Bridge was told of
        self.save()

    # -- the user, at FL

    def draw(self, start: float = 2) -> None:
        self._step({**self.live, (1, 0): [*self.live[1, 0], Note(key=MINE, start=start, length=1)]})

    def undo(self) -> None:
        self.live, self.changed = self.before.pop(), 1

    def undo_then_draw(self) -> None:
        """The history is as long as it was and the note starts between two steps, so nothing FL tells the script shows it."""
        self.undo()
        self.draw(start=2.125)

    def save(self) -> None:
        if not self.project.exists():
            self.project.write_bytes(FIVE_CHANNEL_PROJECT.read_bytes())
        for (pattern, channel), notes in self.live.items():
            flpkit.write_notes(self.project, notes, channel=channel, pattern=pattern, mode="replace")
        stamp = max(time.time_ns(), self.project.stat().st_mtime_ns + 1_000)  # distinct on a coarse clock
        os.utime(self.project, ns=(stamp, stamp))
        self.changed, self.renamed = 0, False
        self._tell(self.heard + 1, self.project)

    @property
    def elsewhere(self) -> Path:
        return self.project.parent / "elsewhere" / self.project.name

    def save_as(self) -> None:
        """The song is another file of the same name from now on; the one fl read stays as it was."""
        self.project = self.elsewhere
        self.project.parent.mkdir(exist_ok=True)
        self.save()

    def autosave(self) -> None:
        """FL writes a copy in its Backup folder. The song still has the same unsaved changes in the same file."""
        self.changed = 2
        self._tell(self.heard + 1, self.shown)

    def idle(self) -> None:
        """FL's own turn, many a second, in which the script looks at it."""
        flmcp._look(closely=False)

    def opened(self, project: Path, *, reported: bool = True) -> None:
        """FL opens this song, which has the Bridge in it. That Bridge has a number no other had (native
        shipped_bridge_check.cpp). Not ``reported``: the report on disk is still the last song's."""
        self.project = project
        if reported:
            self.gets_bridge((self.bridge or 0) + 1, project)
        else:
            self.bridge, self.heard, self.shown = (self.bridge or 0) + 1, 0, project

    def reports(self) -> None:
        self._tell(self.heard, self.shown)

    def gets_bridge(self, number: int, shown: Path | None = None) -> None:
        """A Bridge added to an open song has not seen its file."""
        self.bridge = number
        self._tell(0, shown)

    def _tell(self, heard: int, shown: Path | None) -> None:
        if self.bridge is not None:
            self.heard, self.shown = heard, shown
            report_song(self.name, (self.bridge, heard), shown)

    def _step(self, live: dict[Roll, list]) -> None:
        self.before.append(self.live)
        self.live, self.changed = live, 1

    # -- the Bridge, in FL

    def find(self) -> tuple[int, int]:
        if self.bridge is None:
            raise ValueError("no mixer track holds the FL MCP plugin")
        return 0, 8

    def get_name(self, track, slot, flag, number):
        return f"{self.bridge} {self.heard}" if number == 0 else super().get_name(track, slot, flag, number)

    def take(self, op, **args):
        if op != "ping":
            roll = (self.selected["pattern"], self.selected["channel"])
            given = score_notes(args["path"], roll[1]) if op == "load_in_channel" else [*self.live.get(roll, []), *args["notes"]]
            self._step({**self.live, roll: given})
        super().take(op, **args)

    @property
    def edits(self) -> list[str]:
        return [op for op, _ in self.sent if op != "ping"]

    def keys(self, target: Target = TARGET) -> list[int]:
        return [n.key for n in self.live.get((target.pattern, target.channel), [])]


@pytest.fixture
def fl(monkeypatch, tmp_path):
    """Opens FL on a song, with the controller script itself answering the questions and edits under test."""
    # ``loaded``: else it was open before the script began and got the Bridge since. ``by_app``: the user chose this
    # file in an app.
    def opened(fl_license=LICENSED, *, saved=True, loaded=True, by_app=True):
        song = OpenSong(tmp_path / "song.flp")
        selected = song.selected
        modules = {
            "general": SimpleNamespace(
                getUndoHistoryPos=lambda: len(song.before), getUndoHistoryCount=lambda: len(song.before),
                getUndoHistoryLast=lambda: 0, getUndoLevelHint=lambda: "", getChangedFlag=lambda: song.changed),
            "patterns": SimpleNamespace(
                jumpToPattern=lambda number: selected.update(pattern=number), patternNumber=lambda: selected["pattern"],
                setPatternName=lambda _, name: vars(song).update(pattern_name=name, renamed=True),
                getPatternName=lambda _: song.pattern_name, getPatternLength=lambda _: 16),
            "channels": SimpleNamespace(
                selectOneChannel=lambda channel, _: selected.update(channel=channel),
                selectedChannel=lambda *_: selected["channel"], channelCount=lambda *_: len(TEMPLATE_CHANNELS),
                isChannelSelected=lambda channel, *_: channel == selected["channel"],
                getGridBit=lambda channel, step, _: int(any(
                    n.start * 4 == step for n in song.live.get((selected["pattern"], channel), []))),
                getChannelName=lambda channel, *_: song.channel_names[channel]),
            "plugins": SimpleNamespace(getName=song.get_name),
            "midi": SimpleNamespace(FPT_Save=92, PME_System=2, GT_All=16, HW_Dirty_Patterns=1024),
            "transport": SimpleNamespace(
                globalTransport=lambda *_: None if song.saves_late or not (song.changed or song.renamed) else song.save()),
            "_find_bridge": song.find, "_hold": None, "_edits": 0, "_outside": 0, "_seen": None, "_steps": None, "_redrawn": False, "_clean": False, "_unflagged": None,
        }
        for name, module in modules.items():
            monkeypatch.setattr(flmcp, name, module, raising=False)
        for name in ("patterns", "channels"):
            monkeypatch.setitem(flmcp.ALLOWED, name, modules[name])
        song.idle()

        def script(op):
            def answer(args):
                if op in ("ctl.edit", "ctl.save") and song.just_before is not None:
                    act, song.just_before = song.just_before, None
                    act()
                said = flmcp._dispatch({"id": 1, "op": "ctl.bound", "args": [flmcp._INSTANCE, control.asked_with, op, args]})
                return ControlResponse(id=1, ok=said["ok"], ret=said.get("ret"), err=said.get("err"))
            return answer

        control = FakeControl(hello=HELLO, handlers={
            "state.snapshot": lambda _: snapshot_answer(TEMPLATE_CHANNELS),
            "patterns.patternMax": lambda _: 1,
            "patterns.isPatternDefault": lambda args: not any(p == args[0] and notes for (p, _), notes in song.live.items()),
            **{op: script(op) for op in ("ctl.hold", "state.undo_probe", "state.saved", "ctl.edit", "ctl.save",
                                       "patterns.setPatternName", "patterns.getPatternName", "patterns.getPatternLength",
                                       "channels.getChannelName")},
        })
        # the probe's own answer, not the shared fake's quiet one
        monkeypatch.setattr(control, "_undo_state", lambda: control.handlers["state.undo_probe"]([]).ret)
        stamp = live_untargeted_bridge(monkeypatch, tmp_path)
        first = song.project
        song.name = first.stem if saved else "Untitled project"
        monkeypatch.setattr("fl_mcp.session.edits.known_fl_pids", lambda: [HELLO.fl_pid])
        session, _ = make_session(
            control=control, transport=song, project=song.project if saved else None, fl_license=fl_license,
            clock=lambda: stamp)
        control.song = None  # this song has its own Bridge to report it
        song.gets_bridge(1, first if saved and loaded else None)
        if not by_app:
            session.host_file = None
        return session, song

    return opened


def in_file(song: OpenSong, target: Target = TARGET) -> list[int]:
    return [n.key for n in flp.read(song.project).notes_in(target.pattern, target.channel)]


def test_the_notes_fl_read_are_replaced_then_cleared(fl):
    session, song = fl()
    session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == in_file(song) == [44]
    session.write_notes(TARGET, NOTES, "replace")
    session.write_notes(TARGET, [], "replace")
    assert song.keys() == in_file(song) == [] and song.keys(BESIDE) == [61]
    assert song.edits == ["load_in_channel"] * 3


def both(*acts):
    return lambda song: [getattr(song, act)() for act in acts]


@pytest.mark.parametrize("between", [
    both("draw"),
    both("undo_then_draw"),
    both("draw", "save"),
    both("undo_then_draw", "save"),
    both("draw", "save_as"),
    lambda song: (song.draw(), song.project.unlink()),
    lambda song: (song.draw(), song.save(), song.project.unlink()),
], ids=["drawn", "undone and drawn", "drawn and saved", "undone, drawn and saved", "drawn and saved as another",
        "drawn, file gone", "drawn, saved, file gone"])
@pytest.mark.parametrize("fl_license", [LICENSED, TRIAL])
def test_a_note_drawn_just_before_fl_overwrites_stays(fl, fl_license, between):
    """P0 of 2026-12-26: a producer's note 75 was replaced by fl's 44 after an undo and an edit FL's counters hid."""
    session, song = fl(fl_license)
    song._step({**song.live})  # an edit of the user's own to take back
    song.save()
    song.just_before = lambda: between(song)

    with pytest.raises(errors.ToolError, match="No notes were written") as refused:
        session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == [60, MINE] and song.edits == [] and not refused.value.retryable
    assert "44" not in refused.value.message and song.keys(BESIDE) == [61]


def test_a_note_drawn_since_the_notes_were_read_stays(fl):
    session, song = fl()
    assert [n.key for n in session.read_notes(TARGET)] == [60]
    song.draw()
    with pytest.raises(errors.ToolError, match="The song changed in FL Studio since fl last looked"):
        session.write_notes(TARGET, NEW, "replace")
    next_run(session)
    with pytest.raises(errors.WriteRejected, match="No replacement was sent"):  # not these notes, though
        session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == [60, MINE] and song.edits == []


@pytest.mark.parametrize("hidden", [False, True])
def test_after_a_change_the_trial_deletes_no_notes_and_still_adds(fl, hidden):
    """It cannot save, so nothing shows whether the roll has a note fl never saw."""
    session, song = fl(TRIAL)
    session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == [44], "a song nothing has changed since it was opened is its file"
    if hidden:
        song.undo_then_draw()
    held = song.keys()

    with pytest.raises(errors.ToolError, match=r"trial cannot save.*Nothing was changed") as refused:
        session.write_notes(TARGET, NOTES, "replace")
    assert refused.value.category == "unsupported_in_live_session"
    assert song.keys() == held and song.edits == ["load_in_channel"]

    session.write_notes(TARGET, NOTES, "merge")
    assert song.keys() == [*held, 60]


def test_filling_an_empty_roll_on_the_trial_deletes_nothing_the_user_put_there(fl):
    session, song = fl(TRIAL)
    session.write_notes(TARGET, NOTES, "merge")
    empty = Target(pattern=2, channel=0)
    song.just_before = lambda: song._step({**song.live, (2, 0): [Note(key=MINE, start=2, length=1)]})
    session.write_notes(empty, NEW, "replace")
    assert song.keys(empty) == [MINE, 44] and song.edits == ["add_notes", "add_notes"]


@pytest.mark.parametrize("mode", ["merge", "replace"])
def test_notes_never_go_to_a_channel_that_has_another_name_by_then(fl, mode):
    """Real FL, 2026-12-30: a channel renamed just before the edit got the notes meant for the one fl had read."""
    session, song = fl()
    song.just_before = lambda: song.channel_names.__setitem__(0, "Renamed")
    with pytest.raises(errors.ToolError) as refused:
        session.write_notes(TARGET, NEW, mode, RollCheck(channel=ChannelRef(0, TEMPLATE_CHANNELS[0])))
    said = str(refused.value)
    assert all(x in said for x in ("No notes were written", "channel 0 is now Renamed", "Stop editing and tell the user."))
    assert song.keys() == [60] and song.edits == [] and not refused.value.retryable


def test_a_channel_fl_never_named_takes_notes(fl):
    session, song = fl()
    song.channel_names[0] = ""
    session.write_notes(TARGET, NEW, "merge", RollCheck(channel=ChannelRef(0, "Channel 0")))
    assert song.keys() == [60, 44]


@pytest.mark.parametrize("fl_license", [LICENSED, TRIAL])
def test_a_pattern_of_several_rolls_is_cleared_only_where_fl_can_finish(fl, fl_license):
    session, song = fl(fl_license)
    if fl_license is LICENSED:
        assert len(session.clear_pattern(1)) == 2
        assert song.keys() == song.keys(BESIDE) == []
        return
    with pytest.raises(errors.ToolError, match=r"trial cannot save.*pattern 1 was not cleared.*Nothing was changed"):
        session.clear_pattern(1)
    assert (song.keys(), song.keys(BESIDE), song.edits) == ([60], [61], [])


def test_a_song_that_was_never_saved_keeps_its_notes_and_takes_more(fl):
    session, song = fl(saved=False)
    with pytest.raises(errors.ToolError, match="has never been saved"):
        session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == [60] and song.edits == []
    session.write_notes(TARGET, NEW, "merge")
    assert song.keys() == [60, 44]


def test_the_users_unsaved_change_is_saved_before_its_roll_is_replaced(fl):
    session, song = fl()
    song._step({**song.live, (1, 1): [*song.live[1, 1], Note(key=MINE, start=2, length=1)]})
    session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == in_file(song) == [44]
    assert song.keys(BESIDE) == in_file(song, BESIDE) == [61, MINE]


@pytest.mark.parametrize(("mode", "held", "sent"), [("replace", [44], "load_in_channel"), ("merge", [60, 44], "add_notes")])
def test_an_edit_whose_answer_is_lost_is_not_sent_again(fl, mode, held, sent):
    session, song = fl()
    answer = session.link.control.handlers["ctl.edit"]

    def lost(args):
        answer(args)
        raise errors.control_plane_unavailable("ctl.edit", 1.0)

    session.link.control.handlers["ctl.edit"] = lost
    with pytest.raises(errors.ToolError) as unknown:
        session.write_notes(TARGET, NEW, mode)
    said = str(unknown.value)
    assert all(x in said for x in ("may have been written", "did not confirm this edit", "Stop editing and tell the user."))
    assert unknown.value.retryable is False
    assert song.keys() == held and song.edits == [sent]


@pytest.mark.parametrize("flag", [1, 2, -1, None, False, 0.0, "0"])
def test_only_a_flag_of_zero_says_the_file_holds_everything(fl, flag):
    session, song = fl()
    session.require_saved()
    song.just_before = lambda: setattr(song, "changed", flag)
    with pytest.raises(errors.ToolError, match="No notes were written") as refused:
        session.write_notes(TARGET, NEW, "replace")
    seen = type(flag) is int  # FL says the song changed, and not only something that is no answer
    assert ("fl has no record of making that change" in str(refused.value)) is seen
    assert isinstance(refused.value, errors.WriteRejected) is not seen
    with pytest.raises(errors.ToolError):
        session.require_saved()
    assert song.edits == [] and song.changed is flag


def test_a_pattern_fl_renamed_is_not_in_the_file_until_the_next_save(fl):
    """FL's changed flag does not show a new name, so an app would have put an older version over it."""
    session, song = fl()
    session.require_saved()
    session.take_control("naming a pattern")
    session.link.call("patterns.setPatternName", [1, "Chorus"])
    assert song.changed == 0
    for _ in range(2):
        with pytest.raises(errors.ToolError):
            session.require_saved()
    song.save()
    assert session.require_saved()["path"] == str(song.project)
    session.link.call("patterns.setPatternName", [1, "Verse"])
    session.save_project()
    assert session.require_saved()["path"] == str(song.project)


def another_engine(session, song):
    """Started later, on the FL and the song that the first one has let go."""
    session.hand_back()
    control = session.link.control
    other, _ = make_session(
        control=control, transport=song, project=song.project, fl_license=session.fl_license, clock=session.link._wall)
    control.song = None
    song.reports()
    return other


@pytest.mark.parametrize("then", ["same run", "the next run starts the song afresh", "another engine"])
@pytest.mark.parametrize("fl_license", [LICENSED, TRIAL])
@pytest.mark.parametrize("saved", ["earlier", "just before the name", "just before a name with no answer"])
def test_a_renamed_pattern_is_not_in_the_file_after_fl_loads_its_script_again(
    fl, monkeypatch, fl_license, then, saved
):
    """FL runs the script in a new interpreter each time, so the new load knows nothing of the name, and FL's
    changed flag does not show it either."""
    session, song = fl(fl_license)
    session.require_saved()
    name_it = session.link.control.handlers["patterns.setPatternName"]

    def named(args):
        if saved != "earlier":
            song.save()  # after fl's look, so the file lacks the name and the save is newer than that look
        answer = name_it(args)
        if saved == "just before a name with no answer":
            raise errors.control_plane_unavailable("patterns.setPatternName", 1.0)
        return answer

    session.link.control.handlers["patterns.setPatternName"] = named
    with contextlib.suppress(errors.ToolError):
        session.rename_pattern(1, "Chorus")
    assert song.pattern_name == "Chorus"
    for name, fresh in {"_edits": 0, "_outside": 0, "_seen": None, "_steps": None, "_redrawn": False, "_clean": False, "_unflagged": None}.items():
        monkeypatch.setattr(flmcp, name, fresh)
    song.idle()
    if then == "the next run starts the song afresh":  # as follow_song does for a load it cannot tell from another song
        session._start_song(song.project)
    elif then == "another engine":
        session = another_engine(session, song)
    assert song.changed == 0 and flmcp._clean
    for _ in range(2):
        with pytest.raises(errors.ToolError, match="unsaved"):
            session.require_saved()
    if fl_license is TRIAL:
        with pytest.raises(errors.ToolError, match="were not replaced"):
            session.write_notes(TARGET, NEW, "replace")
        assert song.keys() == [60]
    song.save()
    assert session.require_saved()["path"] == str(song.project)
    session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == [44]


def test_only_the_engine_that_edits_says_which_saves_may_lack_a_name(fl):
    """The one that gave the name ended before FL answered, and FL can take the name after any save that another sees."""
    session, song = fl()
    session.require_saved()
    session.take_control("naming a pattern")
    session.live.renames()
    session.link.hold = None
    session.editor.release()  # killed
    other = another_engine(session, song)
    for _ in range(2):
        with pytest.raises(errors.ToolError, match="unsaved"):
            other.require_saved()
        song.save()
    song.renamed = True  # now FL takes the name
    other.save_project()  # this one edits, so FL is past the name, and the save it makes has it
    assert other.require_saved()["path"] == str(song.project)


def test_a_name_given_in_another_song_says_nothing_of_the_open_one(fl):
    session, song = fl()
    session.rename_pattern(1, "Chorus")
    song.renamed = False
    song.opened(song.project)
    session._start_song(song.project)
    assert session.require_saved()["path"] == str(song.project)


# -- which of two files of one name FL has open. P0 of 2026-12-27: after a Save As into another folder, fl read
#    the old file and wrote over the new one.

OTHER_FILE = "FL Studio does not say which folder the open song is in"


def files(song: OpenSong) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in song.project.parents[1].rglob("*.flp")}


@pytest.mark.parametrize("notes", [NEW, []], ids=["replace", "clear"])
@pytest.mark.parametrize("fl_license", [LICENSED, TRIAL])
@pytest.mark.parametrize("saves", [
    both("draw", "save_as"), both("draw", "save", "idle", "draw", "save_as"), both("save_as"),
    both("draw", "save", "idle", "draw", "save", "idle", "draw", "save_as"),
], ids=["changed", "saved here first", "unchanged", "saved here twice first"])
@pytest.mark.parametrize("over", [False, True], ids=["new file", "over a file"])
@pytest.mark.parametrize("looked", [False, True], ids=["before the look", "after the look"])
def test_a_song_saved_into_another_folder_is_not_overwritten(fl, fl_license, saves, notes, over, looked):
    session, song = fl(fl_license)
    first = song.project
    assert [n.key for n in session.read_notes(TARGET)] == [60]
    if over:
        song.elsewhere.parent.mkdir()
        song.elsewhere.write_bytes(FIVE_CHANNEL_PROJECT.read_bytes())
    saves(song)
    if looked:
        song.idle()
    next_run(session)
    held, was = song.keys(), files(song)
    for ask in (lambda: session.write_notes(TARGET, notes, "replace"), session.require_saved):
        with pytest.raises(errors.ToolError, match=OTHER_FILE):
            ask()
    assert [n.key for n in session.read_notes(TARGET)] == held, "a read is of the file FL has open now"
    assert song.keys() == held and song.edits == [] and files(song) == was and first != session.project == song.project


@pytest.mark.parametrize("bridge", [True, False], ids=["seen", "before the Bridge was there"])
@pytest.mark.parametrize("changes", [both("draw", "save_as"), both("save_as"), both("save_as", "draw")],
                         ids=["changed first", "unchanged", "changed since"])
def test_with_no_app_to_keep_copies_fl_follows_the_song_to_its_new_file(fl, changes, bridge):
    """The user asked fl for this edit of the open song, wherever it is saved, and fl can see where that is."""
    session, song = fl(by_app=False)
    first, was = song.project, song.project.read_bytes()
    session.read_notes(TARGET)
    if not bridge:
        song.bridge = None
    changes(song)
    if not bridge:
        song.gets_bridge(2)
    next_run(session)
    if not bridge and song.changed == 0:  # FL may make no save of it, so it is not asked, and nothing shows the file
        session.save_project()
        for ask in (ASKS["read"], ASKS["replace"], ASKS["clear"]):
            with pytest.raises(errors.ToolError):
                ask(session)
        assert song.edits == [] and song.heard == 0
        song.draw()
        next_run(session)
    before = song.keys()
    session.save_project()
    assert [n.key for n in session.read_notes(TARGET)] == before
    session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == in_file(song) == [44] and session.project == song.project != first
    assert first.read_bytes() == was


@pytest.mark.parametrize("notes", [NEW, []], ids=["replace", "clear"])
@pytest.mark.parametrize("fl_license", [LICENSED, TRIAL])
@pytest.mark.parametrize("times", [1, 2])
@pytest.mark.parametrize(("loaded", "read_first"), [(True, True), (True, False), (False, False)],
                         ids=["read before", "not read before", "open before fl-mcp"])
def test_a_song_saved_by_hand_where_it_was_is_still_overwritten(
        fl, fl_license, loaded, read_first, times, notes):
    session, song = fl(fl_license, loaded=loaded)
    song.idle()
    if read_first:
        session.read_notes(TARGET)
    for _ in range(times):
        song.draw()
        song.save()
        song.idle()
    next_run(session)
    assert session.require_saved()["path"] == str(song.project)
    assert [n.key for n in session.read_notes(TARGET)] == [60, *[MINE] * times]
    if fl_license is LICENSED:
        session.save_project()
    session.write_notes(TARGET, notes, "replace")
    assert song.keys() == [n.key for n in notes] and song.edits == ["load_in_channel"]


@pytest.mark.parametrize("fl_license", [LICENSED, TRIAL])
@pytest.mark.parametrize("elsewhere", [False, True])
def test_a_song_open_before_fl_mcp_is_overwritten_only_after_a_save_shows_its_file(fl, fl_license, elsewhere):
    session, song = fl(fl_license, loaded=False, by_app=False)
    first, was = song.project, song.project.read_bytes()
    if elsewhere:
        song.bridge = None
        song.draw()
        song.save_as()
        song.gets_bridge(2)
        next_run(session)
    held = song.keys()
    with pytest.raises(errors.ToolError, match=OTHER_FILE):
        session.require_saved()
    with pytest.raises(errors.NotePlaneUnavailable):
        session.read_notes(TARGET)
    with pytest.raises(errors.ToolError, match=OTHER_FILE):
        session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == held and song.edits == []
    if fl_license is LICENSED:  # once there is something to save, fl has FL save it and sees which file FL writes
        song.draw()
        next_run(session)
        session.write_notes(TARGET, NEW, "replace")
        assert song.keys() == in_file(song) == [44] and session.project == song.project
    assert (first.read_bytes() == was) is (elsewhere or fl_license is TRIAL)


def test_a_song_saved_back_where_fl_read_it_is_overwritten_again(fl):
    session, song = fl()
    first = song.project
    song.save_as()
    song.idle()
    with pytest.raises(errors.ToolError, match=OTHER_FILE):
        session.write_notes(TARGET, NEW, "replace")
    song.project = first
    song.save()
    song.idle()
    assert session.require_saved()["path"] == str(first)
    session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == [44]


def heard(*said):
    """The Bridge's answers from now on, one after another. A new Bridge, or a save it saw no file of, shows none."""
    def happens(song: OpenSong) -> None:
        for number, saves in said:
            song.bridge, song.heard = number, saves
            if type(number) is type(saves) is int:
                song._tell(saves, None)
            song.idle()
    return happens


@pytest.mark.parametrize("fl_license", [LICENSED, TRIAL])
@pytest.mark.parametrize("happens", [
    heard((None, 0)), heard((None, 0), (2, 0)), heard((2, 0)), heard((2, 0), (3, 0)), heard((1, 1)), heard((1, 2)),
    heard(("", "")), heard(("one", 0)), heard((1, "0 0")),
], ids=["gone", "gone, then a new one", "replaced", "replaced twice", "a save heard and no file written",
        "two saves in a look", "says nothing", "says no number", "says too much"])
def test_without_the_open_songs_file_from_the_bridge_nothing_is_overwritten(fl, fl_license, happens):
    """FL still says the song has no unsaved change, and the file fl read is as it was."""
    session, song = fl(fl_license)
    assert session.require_saved()["path"] == str(song.project)
    happens(song)
    next_run(session)
    was = {song.project: song.project.read_bytes()}
    for ask in (session.require_saved, lambda: session.write_notes(TARGET, NEW, "replace"),
                lambda: session.write_notes(TARGET, [], "replace"), session.save_project):
        with pytest.raises(errors.ToolError):
            ask()
    assert song.keys() == [60] and song.edits == [] and {song.project: song.project.read_bytes()} == was
    if song.bridge is not None:
        session.write_notes(Target(pattern=2, channel=0), NEW, "merge")  # deletes nothing, so it needs no file


def test_a_save_as_in_the_turn_before_the_edit_stops_it(fl):
    session, song = fl()
    session.read_notes(TARGET)
    for ask in (lambda: session.write_notes(TARGET, NEW, "replace"), session.save_project):
        song.just_before = song.save_as
        with pytest.raises(errors.ToolError):
            ask()
    assert song.keys() == [60] and song.edits == []


ASKS = {
    "replace": lambda session: session.write_notes(TARGET, NEW, "replace"),
    "clear": lambda session: session.write_notes(TARGET, [], "replace"),
    "save": lambda session: session.save_project(),
    "confirm": lambda session: session.require_saved(),
    "read": lambda session: session.read_notes(TARGET),
}


def written_by_another(path: Path) -> None:
    """Another program changes the file: it gets a new time and other notes, and FL has no part in it."""
    flpkit.write_notes(path, NEW, channel=1, pattern=1, mode="replace")
    stamp = time.time_ns() + 1_000_000_000
    os.utime(path, ns=(stamp, stamp))


@pytest.mark.parametrize("ask", ASKS.values(), ids=ASKS)
@pytest.mark.parametrize("by_app", [True, False], ids=["the app's file", "no app"])
@pytest.mark.parametrize(("known", "seen", "then"), [
    (True, True, True), (True, False, True), (True, False, False), (False, False, True), (False, False, False),
], ids=["written after the look", "written before the look", "not written", "first look, written", "first look"])
def test_a_later_time_on_the_first_file_never_makes_it_the_open_one(fl, ask, by_app, known, seen, then):
    """P0 of 2026-12-28: the first file changed on disk after a Save As, and its time made fl trust it again."""
    session, song = fl(by_app=by_app)
    first = song.project
    if known:
        assert session.require_saved()["path"] == str(first)
    song.draw()
    song.save()
    song.draw()
    song.save_as()
    if seen:
        song.idle()
        next_run(session)
        session.read_notes(TARGET)
    if then:
        written_by_another(first)
    if known:
        next_run(session)
    was = first.read_bytes()
    if by_app and ask is not ASKS["read"]:
        held = files(song)
        with pytest.raises(errors.ToolError, match=OTHER_FILE):
            ask(session)
        assert song.edits == [] and files(song) == held
    else:  # with no app, the user's edit is of the song FL has open, in its new file
        answer = ask(session)
        if ask is ASKS["read"]:
            assert [n.key for n in answer] == song.keys() == [60, MINE, MINE]
        if ask is ASKS["confirm"]:
            assert answer["path"] == str(song.project)
        assert session.project == song.project != first
    assert first.read_bytes() == was


def refused_or_true(session, song, ask) -> None:
    """Refused, but for a read of a song that is all in its new file: that says what FL has, not the first file."""
    if ask is ASKS["read"] and song.changed == 0:
        assert [n.key for n in ask(session)] == song.keys()
        return
    with pytest.raises(errors.ToolError):
        ask(session)


def test_a_late_report_of_the_last_song_is_not_a_save_of_the_open_one(fl):
    """FL writes nothing, and only the file the last song's Bridge last wrote is new in the report."""
    session, song = fl(by_app=False)
    last = song.project
    song.elsewhere.parent.mkdir()
    shutil.copyfile(last, song.elsewhere)
    song.opened(song.elsewhere)
    assert session.require_saved()["path"] == str(song.project)
    stamp = last.stat().st_mtime_ns + 1_000_000
    os.utime(last, ns=(stamp, stamp))
    report_song(song.name, (song.bridge - 1, 1), last)
    session.live.file.save_asked().note(HELLO.fl_pid)
    assert controls.still_saving(session, HELLO.fl_pid)
    song.changed = 1
    song.save()
    assert not controls.still_saving(session, HELLO.fl_pid)


@pytest.mark.parametrize("ask", ASKS.values(), ids=ASKS)
@pytest.mark.parametrize("by_app", [True, False], ids=["the app's file", "no app"])
@pytest.mark.parametrize("first_look", [False, True], ids=["read before", "first look"])
def test_a_song_of_the_same_name_is_never_taken_for_the_last_one_while_fl_opens_it(fl, ask, by_app, first_look):
    """FL opens A, B and A again, none of them saved since. Each time the report is the last song's for a
    while (3.6 s live on a Mac, 2026-12-28), and no Bridge has seen a save. Only the report can show the file: FL is
    not asked to save a song with no changes, since nothing would show whether that save is still to come."""
    session, song = fl(by_app=by_app)
    a, b = song.project, song.elsewhere
    b.parent.mkdir()
    shutil.copyfile(a, b)
    flpkit.write_notes(b, [Note(key=MINE, start=0, length=1)], channel=0, pattern=1, mode="replace")
    if not first_look:
        assert [n.key for n in session.read_notes(TARGET)] == [60]
    for opened in (b, a):
        was = {path: path.read_bytes() for path in (a, b)}
        song.live = {**song.live, (1, 0): [flp.tool_note(note.record) for note in flp.read(opened).notes_in(1, 0)]}
        song.opened(opened, reported=False)
        next_run(session)
        if ask is ASKS["save"] and not by_app:
            ask(session)  # it is as saved as it can be
        else:
            with pytest.raises(errors.ToolError):
                ask(session)
        assert {path: path.read_bytes() for path in (a, b)} == was and song.edits == [] and song.heard == 0
        song.reports()
        next_run(session)
        assert [n.key for n in session.read_notes(TARGET)] == song.keys() == in_file(song)
        if by_app and opened == b:
            for change in ("replace", "clear", "save", "confirm"):
                with pytest.raises(errors.ToolError, match=OTHER_FILE):
                    ASKS[change](session)
            assert {path: path.read_bytes() for path in (a, b)} == was and song.edits == []
        else:
            assert session.require_saved()["path"] == str(opened)


@pytest.mark.parametrize("ask", ASKS.values(), ids=ASKS)
@pytest.mark.parametrize("since", [
    both("save_as"), both("draw", "save_as"), both("draw", "save_as", "draw"), both("save", "save_as"),
    both("draw", "autosave", "save_as"), both("save_as", "draw", "autosave"),
], ids=["saved as", "drawn, saved as", "drawn, saved as, drawn", "saved, saved as", "autosaved, saved as",
        "saved as, autosaved"])
def test_a_save_as_right_after_fls_own_save_is_not_hidden_by_it(fl, since, ask):
    """P0 of 2026-12-28: both saves came before the script's next look. fl took its own for the last one, read
    the first file as the open song and wrote over the second."""
    session, song = fl()
    first = song.project
    song.draw()
    asked = session.link.control.handlers["ctl.save"]

    def save(args):
        said = asked(args)
        since(song)
        return said

    session.link.control.handlers["ctl.save"] = save
    session.save_project()
    session.link.control.handlers["ctl.save"] = asked
    assert in_file(song) and first != song.project
    next_run(session)
    was, held = files(song), song.keys()
    refused_or_true(session, song, ask)
    assert files(song) == was and song.keys() == held and song.edits == []


@pytest.mark.parametrize("ask", ASKS.values(), ids=ASKS)
@pytest.mark.parametrize("since", [
    both("draw", "save_as", "draw", "autosave", "idle"), both("draw", "autosave", "save_as", "idle", "draw"),
    both("draw", "autosave", "idle", "save_as"), both("draw", "autosave", "idle", "save_as", "draw", "autosave"),
    both("save_as", "undo_then_draw", "idle"),
], ids=["saved as and autosaved in a look", "autosaved and saved as in a look", "autosaved, then saved as",
        "autosaved around a save as", "saved as, then changed with the history as it was"])
def test_an_autosave_never_hides_a_save_as(fl, since, ask):
    session, song = fl()
    song._step({**song.live})  # a step to take back
    song.save()
    song.idle()
    assert [n.key for n in session.read_notes(TARGET)] == [60]
    since(song)
    next_run(session)
    was, held = files(song), song.keys()
    refused_or_true(session, song, ask)
    assert files(song) == was and song.keys() == held and song.edits == []


@pytest.mark.parametrize("times", [1, 3])
def test_an_autosave_does_not_end_trust_in_the_open_file(fl, times):
    """FL makes one every few minutes while the song has unsaved changes."""
    session, song = fl()
    first = song.project
    song.draw()
    for _ in range(times):
        song.autosave()
        song.idle()
    next_run(session)
    with pytest.raises(errors.NotePlaneUnavailable):
        session.read_notes(TARGET)
    session.save_project()
    assert [n.key for n in session.read_notes(TARGET)] == [60, MINE]
    assert session.require_saved()["path"] == str(first)
    session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == in_file(song) == [44] and song.project == first


@pytest.mark.parametrize("elsewhere", [False, True])
def test_a_song_that_gets_the_bridge_later_is_known_from_its_next_save(fl, elsewhere):
    session, song = fl()
    song.bridge = None
    song.draw()
    (song.save_as if elsewhere else song.save)()  # nobody hears it
    song.gets_bridge(3)
    song.idle()
    next_run(session)
    for ask in (session.require_saved, lambda: session.write_notes(TARGET, NEW, "replace")):
        with pytest.raises(errors.ToolError, match=OTHER_FILE):
            ask()
    with pytest.raises(errors.NotePlaneUnavailable):
        session.read_notes(TARGET)
    song.save()
    song.idle()
    assert [n.key for n in session.read_notes(TARGET)] == [60, MINE]
    if elsewhere:
        with pytest.raises(errors.ToolError, match=OTHER_FILE):
            session.write_notes(TARGET, NEW, "replace")
        assert song.edits == []
    else:
        session.write_notes(TARGET, NEW, "replace")
        assert song.keys() == in_file(song) == [44]


@pytest.mark.parametrize("saves", [1, "1 0", [1], [1, 0, 0], [1, None], [1, 0.0], {}, ...])
def test_only_an_exact_answer_says_which_saves_the_bridge_saw(fl, saves):
    session, song = fl()
    control = session.link.control
    asked = control.handlers["state.undo_probe"]
    control._undo_state = lambda: {k: v for k, v in {**asked([]).ret, "saves": saves}.items() if v is not ...}
    control.handlers["state.undo_probe"] = lambda args: ControlResponse(id=1, ok=True, ret=control._undo_state())
    with pytest.raises(errors.ToolError):
        session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == [60] and song.edits == []


@pytest.mark.parametrize("late", [False, True], ids=["never", "a moment later"])
def test_a_report_of_an_earlier_moment_is_waited_out(fl, monkeypatch, late):
    """FL is still writing, or the Bridge has not written its next report: the last one still names the first file."""
    session, song = fl()
    song.draw()
    with monkeypatch.context() as silent:
        silent.setattr(f"{__name__}.report_song", lambda *_: None)
        song.save_as()
    first = session.project
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if late and len(waits) == 3:
            report_song("song", (1, 1), song.project)

    session.live.file._sleep = sleep
    session.live.sync()
    assert session.live.file.path == (song.project if late else None)
    assert session.project == (song.project if late else first) and session.live.whole is late


def test_fl_save_succeeds_only_when_fl_was_seen_to_write_the_song(fl):
    session, song = fl(loaded=False, by_app=False)
    song.draw()
    session.save_project()
    assert session.require_saved()["path"] == str(song.project)
    session.link.control.handlers["ctl.save"] = lambda _: ControlResponse(id=1, ok=True, ret=True)  # and nothing more
    song.draw()
    with pytest.raises(errors.ToolError, match="wrote no file that fl could see"):
        session.save_project()
    with pytest.raises(errors.ToolError):
        session.require_saved()


@pytest.mark.parametrize("by_app", [True, False])
@pytest.mark.parametrize("since", [both("draw", "save_as"), both("draw", "save_as", "idle", "draw")], ids=["saved as", "then changed"])
@pytest.mark.parametrize("late", [False, True], ids=["before the look", "after the look"])
def test_fl_is_not_asked_to_save_a_file_the_app_did_not_mean(fl, by_app, since, late):
    session, song = fl(by_app=by_app)
    first = song.project
    song.draw()
    session.save_project()  # it saves the file it knows
    assert in_file(song) == [60, MINE]
    was = []

    def save_as():
        since(song)
        was.append((files(song), song.changed))

    if late:
        song.draw()  # so that there is something to save
        song.just_before = save_as  # in FL's turn just before the one that saves
    else:
        save_as()
    if by_app or late:
        with pytest.raises(errors.ToolError, match="perhaps as another file" if late else OTHER_FILE):
            session.save_project()
        assert was == [(files(song), song.changed)]
        return
    session.save_project()  # the user means the open song
    assert song.changed == 0 and files(song)[first] == was[0][0][first]
    assert session.require_saved()["path"] == str(song.project) != str(first)


@pytest.mark.parametrize("ask", [
    lambda session: session.save_project(), lambda session: session.write_notes(TARGET, NEW, "replace"),
    lambda session: session.write_notes(TARGET, [], "replace"), lambda session: session.read_notes(TARGET),
], ids=["save", "replace", "clear", "read"])
def test_an_apps_song_is_never_saved_while_its_file_is_in_doubt(fl, ask):
    """The app keeps a copy of the file it opened. Which one FL has open is unknown here."""
    session, song = fl(loaded=False)
    song.draw()
    was = files(song)
    with pytest.raises(errors.ToolError):
        ask(session)
    assert files(song) == was and song.changed == 1 and song.edits == []
    song.save()  # what the error asks of the user
    ask(session)
    session.save_project()
    assert session.require_saved()["path"] == str(song.project)


@pytest.mark.parametrize("loaded", [True, False])
def test_saving_a_song_nothing_has_changed_succeeds_though_fl_writes_no_file(fl, loaded):
    """FL 26.1.6 and 26.2.3 wrote none for a song just opened (evidence of issue #471)."""
    session, song = fl(loaded=loaded, by_app=loaded)
    was = files(song)
    session.save_project()
    assert files(song) == was
    if loaded:
        assert session.require_saved()["path"] == str(song.project)
        return
    for refused in (session.require_saved, lambda: session.write_notes(TARGET, NEW, "replace")):
        with pytest.raises(errors.ToolError, match=OTHER_FILE) as error:
            refused()
    assert song.keys() == [60] and song.edits == [] and files(song) == was
    # what the error says to do: any edit gives FL something to save
    assert "into a new pattern" in error.value.fix
    session.write_notes(Target(pattern=2, channel=0), NEW, "merge")
    session.save_project()
    session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == [44]


def test_a_script_loaded_again_still_knows_the_open_file(fl, monkeypatch):
    """The Bridge has seen every save, also those made while no script ran."""
    session, song = fl(TRIAL)
    session.require_saved()
    song.draw()
    song.save()
    for name, value in {"_seen": None, "_steps": None, "_redrawn": False, "_clean": False}.items():
        monkeypatch.setattr(flmcp, name, value)
    load_script_again(monkeypatch, session)
    next_run(session)
    assert [n.key for n in session.read_notes(TARGET)] == [60, MINE]
    session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == [44]


@pytest.mark.parametrize("change", [
    lambda said: None, lambda said: {}, lambda said: [], lambda said: True, lambda said: {**said, "saved": 1},
    lambda said: {**said, "saved": "true"}, lambda said: {**said, "size": float(said["size"])},
    lambda said: {**said, "modified_ns": str(said["modified_ns"])}, lambda said: {**said, "modified_ns": said["modified_ns"] + 1},
    lambda said: {**said, "path": said["path"].upper()}, lambda said: {**said, "more": 1},
    lambda said: {k: v for k, v in said.items() if k != "path"}, lambda said: {"saved": False, "why": None},
])
def test_only_the_exact_confirmation_says_a_song_is_saved(fl, change):
    session, song = fl()
    said = session.require_saved()
    assert said == {"saved": True, "path": str(song.project), "size": song.project.stat().st_size,
                    "modified_ns": song.project.stat().st_mtime_ns}
    session.link.control.handlers["state.saved"] = lambda _: change(dict(said))
    with pytest.raises(errors.ToolError, match="may have unsaved work"):
        session.require_saved()


@pytest.mark.parametrize("edit", [
    lambda session: session.set_tempo(137.0),
    lambda session: session.set_channel_levels(1, volume=0.5),
    lambda session: session.new_pattern("Hook"),
])
def test_an_edit_is_not_sent_to_an_fl_that_does_not_answer(edit):
    """FL may run what it was sent long after the call gave up on it."""
    def silent(args):
        raise errors.control_plane_unavailable("state.undo_probe", 1.0)

    control = FakeControl(hello=HELLO, handlers={"state.undo_probe": silent})
    session, _ = make_session(control=control)
    with pytest.raises(errors.ToolError) as raised:
        edit(session)
    assert raised.value.category == "control_plane_unavailable"
    assert {op for op, _ in control.calls} <= {"state.undo_probe"}


READS = {
    "notes": lambda session: session.read_notes(TARGET), "scene": lambda session: session.scene_summary(),
    "rolls": lambda session: session.scene_rolls(), "playlist": lambda session: session.playlist(),
    "samples": lambda session: session.sample_references(),
}


def unread(session) -> None:
    """Every read that only the song's file can answer says so, not what some file holds."""
    for name, read in READS.items():
        with pytest.raises(errors.NotePlaneUnavailable) as refused:
            read(session)
        assert "unknown" in refused.value.message, name
        assert "licensed FL Studio" in refused.value.fix, name


@pytest.mark.parametrize("fl_license", [LICENSED, TRIAL])
@pytest.mark.parametrize("by_app", [True, False])
def test_a_file_fl_was_not_seen_to_open_is_never_read_for_the_open_song(fl, fl_license, by_app):
    """2026-12-28: an unchanged song had no file to show, so the only file with its name was read in its place."""
    session, song = fl(fl_license, by_app=by_app)
    chosen = song.project
    opened = song.elsewhere
    opened.parent.mkdir()
    opened.write_bytes(chosen.read_bytes())
    song.project = opened
    song.draw()
    song.save()  # this file has a note the other has not
    song.gets_bridge(2)
    next_run(session)
    was = files(song)
    unread(session)
    assert files(song) == was and song.edits == [] and session.project is None

    song.opened(opened)  # with the Bridge in it, FL is seen to read it
    next_run(session)
    assert [n.key for n in session.read_notes(TARGET)] == [60, MINE] and session.project == opened

    song.gets_bridge(9)
    next_run(session)
    unread(session)
    song.save()  # or to write it
    next_run(session)
    assert [n.key for n in session.read_notes(TARGET)] == [60, MINE] and session.project == opened


@pytest.mark.parametrize("read", READS.values(), ids=READS)
def test_a_file_changed_by_another_program_is_not_read_for_the_open_song(fl, read, tmp_path, monkeypatch):
    session, song = fl()
    monkeypatch.setattr(type(session), "_library", lambda _: Library(stock=tmp_path, packs=tmp_path, search=tmp_path))
    session.link.control.handlers["state.patterns"] = lambda _: {
        "patterns": [{"number": 1, "name": "Pattern 1", "length_beats": 4.0}]}
    session.link.control.handlers["state.mixer"] = lambda _: [{
        "idx": 0, "name": "Master", "vol": 0.8, "pan": 0.0, "muted": False, "solo": False, "effects": [], "sends": []}]
    read(session)
    flpkit.write_notes(song.project, NEW, channel=0, pattern=1, mode="replace")
    next_run(session)
    with pytest.raises(errors.NotePlaneUnavailable, match="Nothing shows yet which file"):
        read(session)
    song.draw()
    song.save()
    next_run(session)
    read(session)
    assert [n.key for n in session.read_notes(TARGET)] == song.keys()


def test_a_file_the_user_only_chose_is_not_taken_for_the_open_song(fl):
    """Seen on FL 26.1.5: the song had just been opened from another folder and nothing had saved it since. The user
    chose this file of the same name in the app, which then replaced it as if FL had it open."""
    session, song = fl()
    chosen, opened = song.project, song.elsewhere
    opened.parent.mkdir()
    opened.write_bytes(chosen.read_bytes())
    song.opened(opened)
    was = files(song)
    for ask in ("replace", "clear", "save", "confirm"):
        with pytest.raises(errors.ToolError, match=OTHER_FILE):
            ASKS[ask](session)
    assert files(song) == was and song.changed == 0 and song.edits == []

    song.opened(chosen)  # what the error asks of the user: no save is needed
    next_run(session)
    assert session.require_saved()["path"] == str(chosen)
    session.write_notes(TARGET, NEW, "replace")
    assert song.keys() == in_file(song) == [44]


@pytest.mark.parametrize("fl_license", [LICENSED, TRIAL])
@pytest.mark.parametrize("by_app", [True, False])
@pytest.mark.parametrize("read", [
    lambda session: session.scene_summary(), lambda session: session.scene_rolls(),
    lambda session: session.read_notes(TARGET), lambda session: session.connect(),
], ids=["scene", "rolls", "notes", "connect"])
def test_reading_a_song_never_saves_it(fl, monkeypatch, read, by_app, fl_license):
    """FL Copilot reads the song as soon as it connects, before the producer has asked for anything. Their unsaved
    work goes into their file only when they ask for an edit or a save (ENGINE-SAVES)."""
    session, song = fl(fl_license, by_app=by_app)
    song.draw()
    was, asked = files(song), []
    save = session.link.control.handlers["ctl.save"]
    session.link.control.handlers["ctl.save"] = lambda args: (asked.append(args), save(args))[1]
    try:
        read(session)
    except errors.NotePlaneUnavailable as exc:
        assert "changes since the song was opened or saved" in exc.message
        assert (exc.category, exc.retryable) == ("note_plane_unavailable", False)  # FL Copilot reads on without notes
        assert ("fl.save()" in exc.fix) is (fl_license is LICENSED)
    assert (files(song) == was, song.changed, asked) == (True, 1, [])


def test_a_licensed_fl_saves_a_write_to_check_it_with_what_the_user_changed_meanwhile(fl):
    """The owner kept this save on 2026-12-28, and Track.write says so (ENGINE-SAVES)."""
    session, song = fl()
    session.write_notes(BESIDE, NEW, "merge")
    assert in_file(song, BESIDE) == song.keys(BESIDE) == [61, 44] and song.changed == 0
    take = song.take

    def then_draws(op, **args):
        take(op, **args)
        if op == "add_notes":
            song.just_before = song.draw  # between fl's edit and the save that checks it

    song.take = then_draws
    session.write_notes(BESIDE, NOTES, "merge")
    assert in_file(song) == song.keys() == [60, MINE]
    with pytest.raises(errors.ToolError, match="The song changed in FL Studio"):
        session.set_tempo(120.0)


def test_a_write_that_no_save_can_check_stands_and_is_not_sent_again(fl):
    """The song goes to another folder while the notes are written: the app has no copy of that file."""
    session, song = fl()
    take = song.take

    def then_saves_as(op, **args):
        take(op, **args)
        if op == "add_notes":
            song.save_as()
            song.draw()

    song.take = then_saves_as
    was = song.project.read_bytes()
    assert session.write_notes(TARGET, NEW, "merge").wrote == 1
    assert song.edits == ["add_notes"] and song.keys() == [60, 44, MINE] and song.changed == 1
    assert (song.project.parent.parent / "song.flp").read_bytes() == was


def test_a_score_names_the_version_of_the_fl_that_reads_it(fl):
    """Seen on FL 26.1.5: a score that names a later version opens a dialog, and FL answers nothing until it is closed."""
    session, song = fl()
    scores = []
    take = song.take
    song.take = lambda op, **args: (scores.append(Path(args["path"]).read_bytes()) if op == "load_in_channel" else None, take(op, **args))[1]
    session.write_notes(TARGET, NEW, "replace")
    assert len(scores) == 1 and b"26.1.5.5384\0" in scores[0]
