"""What an app is told after a run that only reads: the checkpoint, FL's own controller script and the app's run, whole.

A step set through ``channels.setGridBit`` raises FL's changed flag and adds nothing to its undo history (FL 26.1.5 on
a Mac, 2026-12-28). The pads of some keyboards set steps so, in their own scripts: the producer's change."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from session_fakes import HELLO, TEMPLATE_CHANNELS
from test_overwrite import MINE, fl  # noqa: F401 - the fixture

from fl_mcp.fl_scripts import device_FLMCP as flmcp
from fl_mcp.kernel.host import KernelHost
from fl_mcp.kernel.launch import PosixLauncher, Workspace
from fl_mcp.schemas import Note
from fl_mcp.session import link as link_mod

READ = "print(len(fl.pattern(1).track(1).notes()))"
MESSAGE = "the app's message"
WRITE = "fl.pattern(1).track(1).write([Note(60, 1, .25)])"


def set_step(song) -> None:
    song.live = {**song.live, (1, 1): [*song.live[1, 1], Note(key=MINE, start=2, length=1)]}
    song.changed = 1


@pytest.fixture
def message(fl, monkeypatch, tmp_path):  # noqa: F811
    """An app's message has begun: the song is saved, and nothing has changed since."""
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [HELLO.fl_pid])
    session, song = fl()
    session.control.handlers["channels.getChannelName"] = lambda args: TEMPLATE_CHANNELS[args[0]]
    host = KernelHost(session, Workspace.create(tmp_path / "work"), PosixLauncher(), os.environ)
    host.checkpoint(session.doctor().project_session, MESSAGE)
    monkeypatch.setitem(flmcp.ALLOWED, "channels", SimpleNamespace(setGridBit=lambda *_: set_step(song)))
    yield host, song
    host.close()


def step_in_an_unsaved_song(song) -> None:
    """FL shows it nowhere but in its Channel Rack."""
    history, flag = len(song.before), song.changed
    song.live = {**song.live, (1, 2): [Note(key=MINE, start=1, length=.25)]}
    assert flag and (len(song.before), song.changed) == (history, flag)


def by_a_request(song) -> None:
    """Another fl session sets the step, through this same controller script."""
    before = flmcp._hold
    flmcp._hold = before or "another engine"
    said = flmcp._dispatch(
        {"id": 7, "op": "ctl.bound", "args": [flmcp._INSTANCE, flmcp._hold, "channels.setGridBit", [1, 2, 1]]})
    flmcp._hold = before
    assert said["ok"], said


@pytest.mark.parametrize(("change", "told", "known"), [
    (lambda song: None, False, True),
    (lambda song: song.draw(), True, False),
    (set_step, True, False),
    (by_a_request, False, False),
], ids=["nothing", "notes drawn", "a step from a keyboard's pads", "a step fl was asked to set"])
def test_a_read_tells_the_app_of_a_change_made_in_fl_and_never_gives_older_notes(message, change, told, known):
    host, song = message
    saved = song.project.read_bytes()
    change(song)
    result = host.run(READ, hold=MESSAGE)
    assert result.song_changed is told
    if known:
        assert (result.outcome, result.stdout) == ("ok", "1\n")
    else:
        assert result.outcome == "error" and "has changes since the song was opened or saved" in result.traceback
    assert song.project.read_bytes() == saved, "a read saved the song"
    wrote = host.run(WRITE, hold=MESSAGE)
    assert wrote.outcome == ("error" if told else "ok"), wrote.traceback
    assert song.edits == ([] if told else ["add_notes"])


@pytest.mark.parametrize("change", ["save", "autosave"])
def test_a_save_after_fls_own_edit_is_not_a_change_by_hand(message, change):
    host, song = message
    by_a_request(song)
    song.idle()
    getattr(song, change)()
    song.idle()
    assert (flmcp._edits, flmcp._outside) == (1, 0)


@pytest.mark.parametrize(("mode", "outside"), [("record", 0), ("play", 1), (None, 1)])
def test_only_a_recording_of_fls_own_may_mark_the_song_changed(message, monkeypatch, mode, outside):
    _, song = message
    job = mode and {"spec": {"mode": mode}, "owed": None, "phase": "running"}
    monkeypatch.setitem(flmcp._jobs, "current", job)
    song.changed = 1
    flmcp._look(own=flmcp._take_landed())
    assert flmcp._outside == outside


TEMPO = "print(fl.tempo)"


def test_a_step_from_pads_is_seen_in_a_song_with_unsaved_changes(message):
    host, song = message
    by_a_request(song)  # fl's own edit, which leaves the song unsaved as on a trial
    song.idle()
    assert host.run(TEMPO, hold=MESSAGE).song_changed is False
    step_in_an_unsaved_song(song)
    song.idle()
    assert host.run(TEMPO, hold=MESSAGE).song_changed is True
    assert host.run(WRITE, hold=MESSAGE).outcome == "error" and song.edits == []


@pytest.mark.parametrize("saved", [True, False])
def test_looking_at_another_pattern_is_not_a_change(message, saved):
    """FL raises its changed flag for it in a song without unsaved changes (live, 26.2.3)."""
    host, song = message
    if not saved:
        by_a_request(song)
    for number in (2, 1, 2):
        song.selected["pattern"], song.changed = number, 1
        song.idle()
    assert host.run(TEMPO, hold=MESSAGE).song_changed is False


def test_a_step_from_pads_is_seen_though_another_pattern_is_looked_at_before_the_next_run(message):
    """Only FL's word that it drew the pattern again makes an idle look read the steps in time."""
    host, song = message
    by_a_request(song)
    song.idle()
    step_in_an_unsaved_song(song)
    flmcp.OnRefresh(1024)
    song.idle()
    song.selected["pattern"] = 2
    song.idle()
    assert host.run(TEMPO, hold=MESSAGE).song_changed is True


def test_an_idle_look_reads_the_steps_only_after_fl_drew_a_pattern_again(message, monkeypatch):
    _, song = message
    song.idle()
    reads, read = [], flmcp._read_steps
    monkeypatch.setattr(flmcp, "_read_steps", lambda: reads.append(1) or read())
    for _ in range(3):
        song.idle()
    assert reads == []
    flmcp.OnRefresh(1024)
    for _ in range(3):
        song.idle()
    assert reads == [1]


def test_a_step_from_pads_while_fl_plays_for_the_engine_is_not_taken_for_its_own(message, monkeypatch):
    _, song = message
    by_a_request(song)
    monkeypatch.setitem(flmcp._jobs, "current", {"spec": {"mode": "play"}, "owed": None, "phase": "running"})
    monkeypatch.setattr(flmcp, "_job_step", lambda _: None)
    step_in_an_unsaved_song(song)
    flmcp.OnIdle()
    flmcp._look()
    assert flmcp._outside == 1
