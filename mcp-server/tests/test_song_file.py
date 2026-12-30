"""The open song's file is the one FL's Bridge names, or none: a read or an append never uses
another song's notes, and a song whose file is unknown says so instead of reading as empty."""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import flpkit
import pytest
from session_fakes import (
    BRIDGE_EPOCH,
    FIVE_CHANNEL_PROJECT,
    HELLO,
    NOTES,
    NOW,
    TARGET,
    TEMPLATE_CHANNELS,
    FakeControl,
    FakeSpool,
    bridge_identity,
    bridge_ticks,
    mailbox,
    make_session,
    rewrites,
    snapshot_answer,
)

from fl_mcp import errors, flp
from fl_mcp.contract import FLLicense
from fl_mcp.core.carriers import spool as spool_mod
from fl_mcp.schemas import BRIDGE_PROTO, Note, SpoolResponse, Target
from fl_mcp.session import create_session, songfile
from fl_mcp.session import facade as facade_mod
from fl_mcp.session import link as link_mod
from fl_mcp.session import notes as note_ops
from fl_mcp.session.detect import BRIDGE_HEARTBEAT_FILE, read_heartbeat

pytestmark = pytest.mark.usefixtures("known_install")

OTHER_EPOCH = "b" * 32
OK = SpoolResponse(id=0, ok=True, op="add_notes", notes_written=1)


@pytest.fixture
def fl(tmp_path, monkeypatch):
    """FL with one song open. ``open(name)`` is what its Bridge reports; ``save(name)`` makes a file."""
    projects = tmp_path / "FL Studio" / "Projects"
    projects.mkdir(parents=True)
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [HELLO.fl_pid])
    selected = {"channel": 0, "pattern": 1}
    untouched: set[int] = set()  # patterns nothing was ever put in
    opened: list[Path | None] = [None]  # what the Bridge saw FL read the open song from
    control = FakeControl(hello=HELLO, handlers={
        "state.snapshot": lambda _: snapshot_answer(TEMPLATE_CHANNELS),
        "channels.selectedChannel": lambda _: selected["channel"],
        "channels.selectOneChannel": lambda args: selected.update(channel=args[0]),
        "patterns.jumpToPattern": lambda args: selected.update(pattern=args[0]),
        "patterns.patternNumber": lambda _: selected["pattern"],
        "patterns.isPatternDefault": lambda args: args[0] in untouched,
    })
    spool = FakeSpool(responses={"ping": SpoolResponse(id=0, ok=True, op="ping"), "add_notes": OK, "load_in_channel": OK})

    def song(
        name: str | None, epoch: str = BRIDGE_EPOCH, age: int = 0, file: Path | None = None, saves: int = 0,
    ) -> None:
        """``file``: what the Bridge saw FL read the song from, or write it to in the last of ``saves``. None:
        it was added to a song already open."""
        named = "" if name is None else f"project_file={name}\nsaves=1 {saves}\n"
        if file is not None:
            seen = file.stat()
            named += f"song_file={file}\nsong_size={seen.st_size}\nsong_modified_ns={seen.st_mtime_ns}\n"
        control.saves, opened[0] = saves, file
        control.song = file
        (mailbox(tmp_path) / BRIDGE_HEARTBEAT_FILE).write_text(
            bridge_identity(epoch=epoch) + f"unix_time={int(NOW) - age}\nproto={BRIDGE_PROTO}\nabi=ok\n"
            f"render_rate=1\n{named}", encoding="utf-8", newline="\n",
        )

    def save(name: str, folder: Path = projects, keys: tuple[int, ...] = (72, 74, 76)) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}.flp"
        shutil.copyfile(FIVE_CHANNEL_PROJECT, path)
        flpkit.write_notes(path, [Note(key, 0, 1) for key in keys], pattern=1, channel=0, mode="replace")
        return path

    def session(fl_license: FLLicense = FLLicense.TRIAL):
        session, store = make_session(control=control, transport=spool, fl_license=fl_license)
        session.link._control_factory = lambda: control
        control.song = opened[0]
        return session, store

    return SimpleNamespace(open=song, save=save, session=session, control=control, spool=spool, projects=projects,
                           untouched=untouched,
                           elsewhere=tmp_path / "elsewhere")


def keys(notes) -> list[int]:
    return [n.key for n in notes]


def saves(fl) -> list:
    """The saves FL was asked for, read from inside the frame that carries them."""
    return [call for call in fl.control.calls if call[0] == "ctl.save"]


# -- which file, or why none ----------------------------------------------------


def test_the_song_is_read_from_the_file_fl_was_seen_to_read(fl):
    mine = fl.save("My song", fl.projects / "2026", keys=(60, 64))
    fl.save("My song")
    fl.open("My song", file=mine)
    session, _ = fl.session()
    assert keys(session.read_notes(TARGET)) == [60, 64]
    assert session.project == mine
    assert session.read_notes(Target(pattern=1, channel=1)) == []  # the file is known, so empty is a fact


@pytest.mark.parametrize(("name", "why", "action"), [
    (songfile.UNTITLED, "has never been saved", "save"),
    ("", "has never been saved", "save"),
    ("Lost", "Nothing shows yet which file", "save"),
    ("Mine", "Nothing shows yet which file", "save"),  # there is one of that name
    (None, "has not said which song file is open", "wait"),
])
def test_an_unknown_file_is_never_an_empty_track_or_another_songs_notes(fl, name, why, action):
    fl.save("FLMCP Agent")
    fl.save("Mine")
    fl.save(songfile.UNTITLED)  # what FL calls every song never saved, so never proof of this one
    fl.open(name)
    session, store = fl.session()
    for read in (lambda: session.read_notes(TARGET), session.playlist, lambda: session.scene_rolls([1])):
        with pytest.raises(errors.ToolError, match=why) as unknown:
            read()
        assert "unknown" in unknown.value.message and unknown.value.fix
    report = session.doctor().project_file
    assert not report.connected and why in report.detail and report.fix
    assert report.model_dump(mode="json")["file_action"] == action
    assert "ask the user" not in report.fix

    # An append reaches FL and claims no total: what else is on the track is unknown.
    assert session.write_notes(TARGET, NOTES, "merge").total is None
    assert fl.spool.sent[-1][0] == "add_notes" and fl.spool.sent[-1][1]["notes"] == NOTES
    assert not store.writes
    with pytest.raises(errors.ToolError, match=why):
        session.read_notes(TARGET)
    # A replace would delete whatever is there, so it is refused.
    with pytest.raises(errors.ToolError, match="does not say which folder" if name in ("Lost", "Mine") else why):
        session.write_notes(TARGET, NOTES, "replace")
    assert not store.writes
    # A pattern nothing was ever put in holds nothing to lose, and reads back without a file.
    fl.untouched.add(1)
    assert session.write_notes(TARGET, NOTES, "replace").total == 1
    assert session.read_notes(TARGET) == NOTES


def scramble(monkeypatch, *paths: Path) -> None:
    """What flpkit says of a file an FL trial saved: its notes sit under pattern numbers in the thousands."""
    read = flp.read

    def scrambled(path, **given):
        saved = read(path, **given)
        if Path(path) not in paths:
            return saved
        return replace(saved, trial_saved=True, notes=tuple(replace(n, pattern=2825) for n in saved.notes))

    monkeypatch.setattr(flp, "read", scrambled)


def test_a_song_the_trial_saved_is_unknown_not_empty(fl, monkeypatch):
    mine = fl.save("Mine", keys=(60,))
    scramble(monkeypatch, mine)
    fl.open("Mine", file=mine)
    session, _ = fl.session()
    for read in (lambda: session.read_notes(TARGET), session.playlist, lambda: session.scene_rolls([1])):
        with pytest.raises(errors.ToolError, match="saved by the FL Studio trial"):
            read()
    with pytest.raises(errors.ToolError, match="saved by the FL Studio trial"):
        session.write_notes(TARGET, NOTES, "replace")
    assert not fl.spool.sent or fl.spool.sent[-1][0] == "ping"


def test_a_trial_save_over_the_known_file_takes_it_away(fl, monkeypatch):
    mine = fl.save("Mine", keys=(60,))
    fl.open("Mine", file=mine)
    session, _ = fl.session()
    other = Target(pattern=1, channel=1)
    session.write_notes(other, NOTES, "replace")
    assert keys(session.read_notes(TARGET)) == [60]
    scramble(monkeypatch, mine)
    session.follow_song(None)
    with pytest.raises(errors.ToolError, match="saved by the FL Studio trial"):
        session.read_notes(TARGET)
    assert session.read_notes(other) == NOTES  # written by this session, so still known


def test_a_file_the_user_chose_is_not_the_songs_until_fl_reads_it(fl):
    fl.save("Mine")
    read = fl.save("Mine", fl.elsewhere)
    fl.open("Mine")
    session, _ = fl.session()
    session.host_file = read  # the user chose it in the app
    session.follow_song(None)
    assert session.project is None
    fl.open("Mine", file=read)
    session.follow_song(None)
    assert session.project == read

    fl.open("Other")
    session.follow_song(None)
    assert session.project is None and session.song_file is songfile.NOT_SHOWN


@pytest.mark.parametrize("name", ["Other", songfile.UNTITLED, ""])
def test_a_file_with_another_name_than_the_songs_is_not_its(fl, name):
    """FL names the song as it is now; what the Bridge saw it read can be a template or the song before."""
    fl.open(name, file=fl.save("Mine"))
    session, _ = fl.session()
    session.follow_song(None)
    assert session.project is None


def test_names_match_as_the_file_systems_match_them(fl):
    mine = fl.save("E\u0301te\u0301 = 日本 \u2028 1.5")
    fl.open("\u00c9t\u00e9 = 日本 \u2028 1.5".lower(), file=mine)
    session, _ = fl.session()
    session.follow_song(None)
    assert session.project == mine


# -- when the answer changes -----------------------------------------------------


def test_a_factory_session_starts_without_a_file(fl, monkeypatch):
    agent = fl.save("FLMCP Agent")
    monkeypatch.setenv("FLMCP_AGENT_PROJECT", str(agent))
    monkeypatch.setattr(facade_mod, "platform_for", lambda _: SimpleNamespace(control_factory=lambda root: lambda: fl.control))
    session = create_session()
    assert session.project is None and session.host_file == agent


def test_a_new_name_is_followed_between_runs(fl):
    fl.open("First", file=fl.save("First", keys=(60,)))
    session, _ = fl.session()
    assert keys(session.read_notes(TARGET)) == [60]
    fl.open("First 2", file=fl.save("First 2", keys=(67,)))  # FL's "Save new version": same song, same Bridge, new file
    session.follow_song(None)
    assert keys(session.read_notes(TARGET)) == [67]


def test_the_song_just_left_never_names_the_next_ones_file(fl):
    second = fl.save("Second", keys=(67,))
    fl.open("First", file=fl.save("First", keys=(60,)))
    session, _ = fl.session()
    assert keys(session.read_notes(TARGET)) == [60]

    fl.control.hello = HELLO.model_copy(update={"controller_id": "2" * 32})
    waits = []

    def sleep(seconds):  # the next song's Bridge reports only after a moment
        waits.append(seconds)
        if len(waits) == 3:
            fl.open("Second", OTHER_EPOCH, file=second)
        elif len(waits) > 3:
            bridge_ticks()

    session._sleep = sleep
    session.follow_song(None)
    assert len(waits) == 4 and session.project == second  # one more tick proves whose Bridge it is
    assert keys(session.read_notes(TARGET)) == [67]


def test_a_song_whose_bridge_never_reports_has_no_file(fl):
    fl.open("First", file=fl.save("First"))
    session, _ = fl.session()
    session.follow_song(None)
    fl.control.hello = HELLO.model_copy(update={"controller_id": "2" * 32})
    session._sleep = lambda _: None  # First's heartbeat is still on disk and still fresh, and never stamped again
    session.follow_song(None)
    assert session.project is None and session.song_file is songfile.UNREPORTED


def test_an_old_heartbeat_names_nothing(fl):
    fl.open("First", age=10, file=fl.save("First"))
    session, _ = fl.session()
    session.follow_song(None)
    assert session.project is None


def test_a_deleted_file_is_not_known_any_more(fl):
    mine = fl.save("First")
    fl.open("First", file=mine)
    session, _ = fl.session()
    session.follow_song(None)
    mine.unlink()
    session.follow_song(None)
    assert session.project is None and session.song_file is songfile.NOT_SHOWN


def test_a_file_fl_writes_late_does_not_replace_what_this_session_wrote(fl):
    fl.untouched.add(1)
    fl.open("Late")
    session, _ = fl.session()
    session.write_notes(TARGET, NOTES, "replace")
    saved = fl.save("Late")
    flpkit.write_notes(saved, NOTES, pattern=1, channel=0, mode="replace")
    fl.open("Late", file=saved, saves=1)
    session.follow_song(None)
    assert session.project == saved
    assert keys(session.read_notes(TARGET)) == keys(NOTES)


def test_the_first_save_of_a_song_makes_its_file_the_answer(fl):
    fl.untouched.add(1)
    fl.open(songfile.UNTITLED)
    session, _ = fl.session()
    session.write_notes(TARGET, NOTES, "replace")
    fl.open("Named", file=fl.save("Named", keys=(60, 62)), saves=1)
    session.follow_song(None)
    assert keys(session.read_notes(TARGET)) == [60, 62]


def test_a_first_save_the_trial_scrambles_keeps_what_this_session_wrote(fl, monkeypatch):
    fl.untouched.add(1)
    fl.open(songfile.UNTITLED)
    session, _ = fl.session()
    session.write_notes(TARGET, NOTES, "replace")
    saved = fl.save("Named", keys=(60, 62))
    scramble(monkeypatch, saved)
    fl.open("Named", file=saved, saves=1)
    session.follow_song(None)
    assert session.read_notes(TARGET) == NOTES
    assert session.scene_rolls([1]) == [(1, 0, NOTES)]


@pytest.mark.parametrize("opened_as", ["Named", songfile.UNTITLED])
def test_a_held_file_with_a_later_save_makes_the_notes_unknown_until_let_go(fl, monkeypatch, opened_as):
    """The user edits fl's notes by hand and saves; something holds the file when it is next read."""
    fl.untouched.add(1)
    if opened_as != songfile.UNTITLED:
        fl.save(opened_as, keys=())
    fl.open(opened_as)
    session, _ = fl.session()
    session.write_notes(TARGET, NOTES, "replace")
    edited = fl.save("Named", keys=(60, 62))
    os.utime(edited, (time.time() + 5,) * 2)
    fl.open("Named", file=edited, saves=1)
    session.follow_song(None)
    read = flp.read

    def held(path, **given):
        if Path(path) == edited:
            raise PermissionError(13, "Permission denied", str(path))
        return read(path, **given)

    sent = len(fl.spool.sent)
    with monkeypatch.context() as holding:
        holding.setattr(flp, "read", held)
        for reading in (lambda: session.read_notes(TARGET), lambda: session.scene_rolls([1])):
            with pytest.raises(errors.NotePlaneUnavailable) as unknown:
                reading()
            assert unknown.value.retryable
        assert note_ops.readable_notes(session, 1) == {}
        with pytest.raises(errors.ToolError) as refused:
            session.write_notes(TARGET, NOTES, "replace")
        assert refused.value.retryable
    assert len(fl.spool.sent) == sent
    assert keys(session.read_notes(TARGET)) == [60, 62]


def test_saving_a_song_with_no_name_never_opens_fls_save_window(fl):
    fl.untouched.add(1)
    fl.open(songfile.UNTITLED)
    session, _ = fl.session(FLLicense.LICENSED)
    session.follow_song(None)
    with pytest.raises(errors.ToolError, match="never been saved") as refused:
        session.save_project()
    assert refused.value.category == "operation_unsafe" and not saves(fl)
    session.write_notes(TARGET, NOTES, "replace")
    assert not saves(fl)


def test_a_song_lookup_fl_did_not_answer_is_made_again_by_the_next_save(fl, monkeypatch):
    mine = fl.save("My song")
    fl.control.handlers["ctl.save"], fl.control.changed = rewrites(mine), True
    fl.open("My song", file=mine)
    session, _ = fl.session(FLLicense.LICENSED)

    def silent(**_):
        raise errors.control_plane_unavailable("ctl.hello", 1)

    with monkeypatch.context() as lost:
        lost.setattr(session.link, "confirm_host", silent)
        session.learn_song_file()
    assert session.project is None and session.song_file == songfile.UNREPORTED
    session.save_project()  # the same run: nothing followed the song in between
    assert len(saves(fl)) == 1


def test_a_save_waits_until_fl_says_which_song_is_open(fl):
    fl.open(None)
    session, _ = fl.session(FLLicense.LICENSED)
    with pytest.raises(errors.ToolError, match="has not said which song file is open") as refused:
        session.save_project()
    assert refused.value.retryable and not saves(fl)
    mine = fl.save("My song")
    fl.control.handlers["ctl.save"], fl.control.changed = rewrites(mine), True
    fl.open("My song", file=mine)
    session.follow_song(None)
    session.save_project()
    assert len(saves(fl)) == 1


# -- what the computer says -------------------------------------------------------


@pytest.mark.parametrize(("line", "name"), [
    ("", None), ("project_file=\n", ""), ("project_file=a=b\n", "a=b"), ("project_file= x \u2028y\n", " x \u2028y"),
])
def test_the_heartbeats_file_name_is_read_as_written(tmp_path, line, name):
    path = tmp_path / BRIDGE_HEARTBEAT_FILE
    path.write_text(f"unix_time={int(NOW)}\n{line}proto={BRIDGE_PROTO}\n", encoding="utf-8", newline="\n")
    heartbeat = read_heartbeat(path)
    assert heartbeat.project_file == name and heartbeat.proto == BRIDGE_PROTO


SONG_LINES = {"saves": "7 2", "song_file": "/a=b/Song.flp", "song_size": "10", "song_modified_ns": "20"}


@pytest.mark.parametrize(("change", "saves", "shown"), [
    ({}, (7, 2), True),
    ({"saves": None}, None, True),  # FL is writing
    ({"saves": ""}, None, True), ({"saves": "7"}, None, True), ({"saves": "7 2 1"}, None, True),
    ({"saves": "7 x"}, None, True), ({"saves": "7  2"}, None, True),
    ({"song_file": None}, (7, 2), False), ({"song_file": ""}, (7, 2), False),
    ({"song_size": None}, (7, 2), False), ({"song_size": "-1"}, (7, 2), False), ({"song_size": "x"}, (7, 2), False),
    ({"song_modified_ns": None}, (7, 2), False), ({"song_modified_ns": "2.0"}, (7, 2), False),
])
def test_only_a_whole_report_names_the_file_fl_has_open(tmp_path, change, saves, shown):
    path = tmp_path / BRIDGE_HEARTBEAT_FILE
    lines = "".join(f"{k}={v}\n" for k, v in (SONG_LINES | change).items() if v is not None)
    path.write_text(f"unix_time={int(NOW)}\n{lines}", encoding="utf-8", newline="\n")
    heartbeat = read_heartbeat(path)
    assert heartbeat.saves == saves
    assert (heartbeat.song_file, heartbeat.song_stamp) == ((Path("/a=b/Song.flp"), (10, 20)) if shown else (None, None))


# -- the host's file belongs to one song load ------------------------------------

NEXT_CONTROLLER = HELLO.model_copy(update={"controller_id": "2" * 32})


def host_session(fl, chosen: Path):
    """A session whose host's user chose ``chosen``, and a way to take a run's first fl call."""
    session, _ = fl.session()
    session.host_file = chosen

    def next_run():
        session.follow_song(session.song_at_request())

    return session, next_run


@pytest.mark.parametrize("seen", [True, False])  # whether the Bridge was in the copy when FL opened it
def test_a_copy_opened_after_the_hosts_file_is_never_read_from_it(fl, seen):
    first = fl.save("Song", fl.projects / "Ideas", keys=(60,))
    fl.open("Song", file=first)
    session, next_run = host_session(fl, first)
    next_run()
    assert keys(session.read_notes(TARGET)) == [60]

    copy = fl.save("Song", fl.projects / "Backup", keys=(67,))
    fl.control.hello = NEXT_CONTROLLER
    fl.open("Song", epoch=OTHER_EPOCH, file=copy if seen else None)
    session.follow_song(session.song_at_request())  # asked for after the second song was open

    if seen:
        assert keys(session.read_notes(TARGET)) == [67] and session.project == copy
    else:
        with pytest.raises(errors.ToolError, match="Nothing shows yet which file"):
            session.read_notes(TARGET)
    assert session.host_file == first  # still the only file the host may save over


@pytest.mark.parametrize("seen", [True, False])
def test_the_hosts_file_counts_once_fl_is_seen_to_open_it(fl, seen):
    mine = fl.save("Song", keys=(67,))
    fl.open("Before", file=fl.save("Before", keys=(60,)))  # the engine started before FL loaded the host's file
    session, next_run = host_session(fl, mine)
    next_run()
    assert keys(session.read_notes(TARGET)) == [60]

    fl.control.hello = NEXT_CONTROLLER
    fl.open("Song", epoch=OTHER_EPOCH, file=mine if seen else None)
    session.follow_song(session.song_at_request())

    if seen:
        assert keys(session.read_notes(TARGET)) == [67] and session.live.file.is_open()
    else:
        with pytest.raises(errors.ToolError, match="Nothing shows yet which file"):
            session.read_notes(TARGET)
