"""One app edits an FL Studio at a time. Others stay connected and can read, and their edits are refused before
anything reaches FL. Nobody waits in line. What an engine sent before it ended is refused by FL itself."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import threading
from types import SimpleNamespace

import anyio
import pytest
from mcp.client import Client
from mcp.types import Implementation
from session_fakes import FIVE_CHANNEL_PROJECT, HELLO, TEMPLATE_CHANNELS, make_session, report_song
from test_controller_framing import quiet_history
from test_message_change import MESSAGE, READ, WRITE, by_a_request, message  # noqa: F401 - the fixture
from test_overwrite import fl, load_script_again, next_run  # noqa: F401 - the fixture
from test_song_change import Wire

from fl_mcp import errors, server
from fl_mcp.contract import FLLicense
from fl_mcp.errors import ToolError
from fl_mcp.fl_scripts import device_FLMCP as flmcp
from fl_mcp.kernel.host import KernelHost
from fl_mcp.kernel.launch import PosixLauncher, Workspace
from fl_mcp.schemas import ControlResponse, EditorReport
from fl_mcp.session import attach, controls, state
from fl_mcp.session import editor as editor_mod
from fl_mcp.session import link as link_mod
from fl_mcp.session.editor import Editor, now
from fl_mcp.session.state import editor_report

pytestmark = pytest.mark.usefixtures("known_install")

PID = HELLO.fl_pid
IDLE, UNKNOWN = EditorReport(state="idle"), EditorReport(state="unknown")
READ_FIRST = "The song is not as fl last showed it"
A, B = "a" * 32, "b" * 32


# -- FL's own script decides which edits run --------------------------------------


def asks(op, args, hold=None):
    return flmcp._dispatch({"id": 1, "op": "ctl.bound", "args": [flmcp._INSTANCE, hold, op, args]})


@pytest.fixture
def script(monkeypatch):
    volumes: list[float] = []
    monkeypatch.setattr(flmcp, "general", quiet_history())
    monkeypatch.setattr(flmcp, "_ask_saves", lambda: [1, 0])
    monkeypatch.setattr(flmcp, "_read_steps", lambda: (1, []))
    monkeypatch.setattr(flmcp, "_hold", None)
    monkeypatch.setattr(flmcp, "_deferred_ops", [])
    monkeypatch.setitem(flmcp.ALLOWED, "mixer", SimpleNamespace(
        setTrackVolume=lambda _, volume: volumes.append(volume), getTrackVolume=lambda _: 0.5))
    return volumes


def test_fl_refuses_an_edit_that_arrives_after_another_engine_took_over(script):
    assert asks("ctl.hold", [None, A])["ok"]
    assert asks("mixer.setTrackVolume", [1, 0.1], A)["ok"]
    assert asks("ctl.hold", [A, B])["ok"]
    late = asks("mixer.setTrackVolume", [1, 0.2], A)
    assert (late["ok"], late["err"]) == (False, flmcp.NOT_THE_EDITOR) and script == [0.1]
    assert asks("ctl.hold", [A, None])["ok"] is False, "an engine that is gone ended the hold of the one after it"
    assert asks("mixer.setTrackVolume", [1, 0.3], B)["ok"] and script == [0.1, 0.3]


def test_an_edit_fl_put_off_is_refused_when_the_hold_has_changed(script, monkeypatch):
    tried = []

    def unsafe(*_):
        tried.append(1)
        raise RuntimeError("Operation unsafe at current time")

    monkeypatch.setitem(flmcp.ALLOWED, "mixer", SimpleNamespace(setTrackVolume=unsafe))
    sent = []
    monkeypatch.setattr(flmcp, "_send_response", sent.append)
    asks("ctl.hold", [None, A])
    assert asks("mixer.setTrackVolume", [1, 0.1], A) is None and flmcp._deferred_ops
    asks("ctl.hold", [A, B])
    flmcp._retry_deferred_ops()
    assert tried == [1] and [said["err"] for said in sent] == [flmcp.NOT_THE_EDITOR]


def test_the_hold_does_not_change_while_a_job_of_the_last_one_runs(script, monkeypatch):
    asks("ctl.hold", [None, A])
    monkeypatch.setitem(flmcp._jobs, "current", {"phase": "running"})
    assert asks("ctl.hold", [A, B])["ok"] is False and flmcp._hold == A


def test_without_the_hold_fl_answers_questions_and_does_nothing_else(script, monkeypatch):
    asks("ctl.hold", [None, A])
    for op in flmcp.COMPOSITE_OPS:
        if op != "ctl.hold":
            monkeypatch.setitem(flmcp.COMPOSITE_OPS, op, lambda *_: "ran")
    for hold in (None, B):
        ran = {op for op in flmcp.COMPOSITE_OPS if op != "ctl.hold" and asks(op, [], hold)["ok"]}
        assert ran == {op for op in flmcp.COMPOSITE_OPS if op.startswith("state.")} | {"ctl.hello", "ctl.job"}
        assert asks("mixer.getTrackVolume", [1], hold)["ret"] == 0.5
        assert asks("mixer.setTrackVolume", [1, 0.9], hold)["err"] == flmcp.NOT_THE_EDITOR
    unbound = flmcp._dispatch({"id": 2, "op": "mixer.setTrackVolume", "args": [1, 0.9]})
    assert unbound["err"] == flmcp.NOT_THE_EDITOR and script == []


def test_the_engine_knows_the_scripts_refusal_by_its_words():
    assert link_mod.NOT_THE_EDITOR == flmcp.NOT_THE_EDITOR


# -- two engines on one FL --------------------------------------------------------


@pytest.fixture
def two(tmp_path, monkeypatch):
    """Two apps connected to one FL Studio, each through its own engine."""
    wire = Wire()
    wire.handlers["state.undo_probe"] = lambda _: {
        "outside": 0, "edits": len(wire.edits), "clean": False, "history_pos": 0, "history_count": 0, "history_last": 0}
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [PID])
    monkeypatch.setattr(state, "known_fl_pids", lambda: [PID])
    song = tmp_path / "song.flp"
    song.write_bytes(FIVE_CHANNEL_PROJECT.read_bytes())
    hosts = []
    for app in ("fl-copilot-desktop", "another-app"):
        session, _ = make_session(control=wire, project=song, fl_license=FLLicense.TRIAL)
        session.link._control_factory = lambda: wire
        hosts.append(KernelHost(session, Workspace.create(tmp_path / app), PosixLauncher(), os.environ))
        hosts[-1].serve(app)
    yield SimpleNamespace(wire=wire, first=hosts[0], second=hosts[1])
    for host in hosts:
        host.close()


def late_edit(two, number):
    """What an engine sent while it had the hold ``number`` and FL gets to only now."""
    return two.wire.send_request("ctl.bound", [HELLO.controller_id, number, "mixer.setCurrentTempo", [99]])


def dies(host: KernelHost) -> str:
    """The engine's process ends without a word: the system frees its lock, and FL still has its number."""
    number = host._session.editor.number
    host._session.editor.release()
    assert number is not None
    return number


def test_a_second_app_can_read_but_not_edit_until_the_first_ends_its_message(two):
    assert two.first.run("fl.set_tempo(130)", hold=MESSAGE).outcome == "ok"
    said = two.second.run("fl.set_tempo(131)")
    assert (said.outcome, said.refused) == ("error", "editor_busy")
    assert "The FL Studio Agent app is editing in this FL Studio" in said.traceback
    assert "Nothing was sent to FL" in said.traceback and "Do not wait or retry" in said.traceback
    assert two.wire.edits == [130]
    assert two.second.run("print(fl.tempo)").outcome == "ok"
    assert editor_report(two.second._session) == EditorReport(state="writing", writer="desktop")

    assert two.first.end_hold(MESSAGE)[1] == IDLE
    assert two.wire.edits == [130], "the refused edit was kept and sent later"
    assert two.second.run("print(fl.tempo)").outcome == "ok"
    assert two.second.run("fl.set_tempo(132)").outcome == "ok"
    assert two.wire.edits == [130, 132]


def test_an_app_with_no_messages_edits_alone_only_during_its_run(two):
    assert two.second.run("fl.set_tempo(130)").outcome == "ok"
    assert editor_report(two.first._session) in (IDLE, UNKNOWN)  # unknown: it has not asked this FL anything yet
    assert two.first.run("fl.set_tempo(131)").outcome == "ok"
    assert editor_report(two.first._session) == IDLE and two.wire.edits == [130, 131]


def test_what_another_app_edited_in_between_has_to_be_read_in_a_run_before_the_edit(two):
    """Its edits go through the same controller script, which counts them as fl's own."""
    assert two.first.run("fl.set_tempo(130)").outcome == "ok"
    assert two.second.run("fl.set_tempo(131)").outcome == "ok"
    for code in ("fl.set_tempo(132)", "print(fl.tempo)\nfl.set_tempo(132)"):
        said = two.first.run(code)
        assert (said.outcome, said.refused) == ("error", "song_changed") and READ_FIRST in said.traceback
    assert two.first.run("fl.set_tempo(133)").outcome == "ok"  # the run before it printed the tempo
    assert two.wire.edits == [130, 131, 133]


@pytest.mark.parametrize("seen", [False, True], ids=["first connection", "after an earlier read"])
def test_a_read_made_while_fl_did_not_say_what_changed_backs_no_edit(two, seen):
    """The look at FL's counts fails and the read itself goes through. Another engine edits. The first look that
    FL answers afterwards has nothing to compare with, so it must not pass for "nothing changed"."""
    if seen:
        assert two.first.run("print(fl.tempo)").outcome == "ok"
        two.first._session.live.adds_bridge()  # one of the ways to have nothing to compare with
    looks = two.wire.handlers["state.undo_probe"]

    def silent(_):
        raise errors.control_plane_unavailable("state.undo_probe", 1.0)

    two.wire.handlers["state.undo_probe"] = silent
    assert two.first.run("print(fl.tempo)").outcome == "ok"
    two.wire.handlers["state.undo_probe"] = looks
    assert two.second.run("print(fl.tempo)").outcome == "ok"
    assert two.second.run("fl.set_tempo(131)").outcome == "ok"
    for code in ("fl.set_tempo(132)", "print(fl.tempo)\nfl.set_tempo(132)"):
        said = two.first.run(code)
        assert (said.outcome, said.refused) == ("error", "song_changed") and two.wire.edits == [131]
    assert two.first.run("fl.set_tempo(133)").outcome == "ok", "the run before it read the song after a look"
    assert two.wire.edits == [131, 133]


def test_an_edit_made_while_the_bridge_is_on_its_way_has_to_be_read_first(two):
    """fl handed FL the Bridge and did not see it arrive, so its next look has nothing to compare with. The model's
    earlier read says nothing of what another engine did meanwhile."""
    assert two.first.run("print(fl.tempo)").outcome == "ok"
    two.first._session.live.adds_bridge()
    assert two.second.run("fl.set_tempo(131)").outcome == "ok"
    said = two.first.run("fl.set_tempo(132)")
    assert (said.outcome, said.refused) == ("error", "song_changed") and two.wire.edits == [131]
    assert two.first.run("print(fl.tempo)").outcome == "ok"
    assert two.first.run("fl.set_tempo(133)").outcome == "ok" and two.wire.edits == [131, 133]


def test_a_step_another_engine_sets_between_two_runs_is_not_taken_for_ours(fl, monkeypatch, tmp_path):  # noqa: F811
    """The same command from the same controller, told apart by who had the hold. FL's own script answers here."""
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [PID])
    session, song = fl()
    session.control.handlers["channels.getChannelName"] = lambda args: TEMPLATE_CHANNELS[args[0]]
    monkeypatch.setitem(flmcp.ALLOWED, "channels", SimpleNamespace(setGridBit=lambda *_: song.draw()))
    host = KernelHost(session, Workspace.create(tmp_path / "work"), PosixLauncher(), os.environ)
    try:
        assert host.run(WRITE).outcome == "ok"
        by_a_request(song)
        said = host.run(WRITE)
        assert (said.outcome, said.refused) == ("error", "song_changed") and READ_FIRST in said.traceback
        assert song.edits == ["add_notes"]
    finally:
        host.close()


def test_an_edit_of_an_engine_that_died_does_not_land_after_the_next_one_starts(two):
    assert two.second.run("print(fl.tempo)").outcome == "ok"
    assert two.first.run("fl.set_tempo(130)", hold=MESSAGE).outcome == "ok"
    number = dies(two.first)
    assert two.second.run("print(fl.tempo)").outcome == "ok"
    assert two.second.run("fl.set_tempo(131)").outcome == "ok"
    assert late_edit(two, number).err == flmcp.NOT_THE_EDITOR
    assert two.wire.edits == [130, 131]


def test_after_an_engine_died_idle_means_that_fl_refuses_what_it_sent(two):
    assert two.second.run("print(fl.tempo)").outcome == "ok"
    assert two.first.run("fl.set_tempo(130)", hold=MESSAGE).outcome == "ok"
    number = dies(two.first)
    assert editor_report(two.second._session) == IDLE
    assert late_edit(two, number).err == flmcp.NOT_THE_EDITOR and two.wire.edits == [130]


def test_what_fl_plays_for_a_dead_engine_is_unknown_and_holds_the_next_one_back(two):
    assert two.second.run("print(fl.tempo)").outcome == "ok"
    assert two.first.run("fl.set_tempo(130)", hold=MESSAGE).outcome == "ok"
    dies(two.first)
    busy = errors_from_fl("RuntimeError: FL is still playing or recording for the last one")
    two.wire.handlers["ctl.hold"] = lambda _: busy
    assert editor_report(two.second._session) == UNKNOWN
    said = two.second.run("fl.set_tempo(131)")
    assert (said.outcome, said.refused) == ("error", "editor_unknown") and two.wire.edits == [130]
    del two.wire.handlers["ctl.hold"]
    assert editor_report(two.second._session) == IDLE


def errors_from_fl(err: str) -> ControlResponse:
    return ControlResponse(id=1, ok=False, err=err)


def test_while_fl_does_not_answer_nobody_is_said_to_be_done(two, monkeypatch):
    assert two.second.run("print(fl.tempo)").outcome == "ok"
    assert two.first.run("fl.set_tempo(130)", hold=MESSAGE).outcome == "ok"

    def silent(_):
        raise errors.control_plane_unavailable("ctl.hello", 1.0)

    two.wire.handlers["ctl.hello"] = silent
    assert two.first.end_hold(MESSAGE)[1] == UNKNOWN
    assert editor_report(two.second._session) == UNKNOWN
    assert two.second.run("fl.set_tempo(131)").outcome == "error"
    del two.wire.handlers["ctl.hello"]
    assert two.first.end_hold(MESSAGE)[1] == IDLE, "asking again did not settle it"
    assert two.wire.edits == [130]


def test_an_fl_that_was_closed_can_run_nothing_more(two, monkeypatch):
    assert two.first.run("fl.set_tempo(130)", hold=MESSAGE).outcome == "ok"
    dies(two.first)
    monkeypatch.setattr(state, "known_fl_pids", list)
    assert editor_report(two.first._session) == IDLE
    monkeypatch.setattr(state, "known_fl_pids", lambda: None)  # the system did not say what runs
    two.wire.handlers["ctl.hello"] = lambda _: errors_from_fl("silent")
    assert editor_report(two.first._session) == UNKNOWN


@pytest.fixture
def asked(fl, monkeypatch):  # noqa: F811
    """FL was asked for a save by an engine that has let go, and has not made it. FL's own script answers here."""
    started = [50.0]
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [PID])
    monkeypatch.setattr(state, "known_fl_pids", lambda: [PID])
    monkeypatch.setattr(editor_mod, "process_started", lambda _: started[-1])
    session, song = fl()
    sent = []
    press = flmcp.transport.globalTransport
    monkeypatch.setattr(flmcp.transport, "globalTransport", lambda *given: (sent.append(given), press(*given)))
    song.draw()
    song.saves_late = True
    with pytest.raises(ToolError, match="wrote no file"):
        session.save_project()
    session.hand_back()
    assert len(sent) == 1
    return SimpleNamespace(session=session, song=song, sent=sent, started=started)


def test_a_save_fl_makes_late_holds_everyone_back_until_it_is_made(asked):
    assert editor_report(asked.session) == UNKNOWN
    asked.song.save()
    assert editor_report(asked.session) == IDLE
    asked.session.take_control("set_tempo")


def script_again(asked, monkeypatch):
    """FL loads the controller script again: a new interpreter, which knows of no hold and no save."""
    monkeypatch.setattr(flmcp, "_send_event", lambda *_: None)
    monkeypatch.setattr(flmcp, "_hello_fields", dict)
    monkeypatch.setattr(flmcp.midi, "PL_LoadOk", 100, raising=False)
    named = flmcp._INSTANCE
    flmcp.OnProjectLoad(100)
    assert flmcp._hold is None
    monkeypatch.setattr(flmcp, "_INSTANCE", named)  # the name this wire asks by; the new load's ID is below
    load_script_again(monkeypatch, asked.session)


def other_bridge(asked, _):
    """[1, 1] -> [2, 5]: another Bridge's count is no later count of this one's."""
    asked.song.bridge = 2
    asked.song.elsewhere.parent.mkdir()
    asked.song.elsewhere.write_bytes(b"FLhd")
    asked.song._tell(5, asked.song.elsewhere)


def no_count(asked, _):
    report_song(asked.song.name, None, asked.song.project)


def no_file(asked, _):
    """The Bridge saw a save and not which file: an autosave can look so."""
    asked.song._tell(asked.song.heard + 1, None)


@pytest.mark.parametrize("then", [
    lambda *_: None, no_count, other_bridge, no_file, lambda asked, _: asked.song.autosave(), script_again,
], ids=["same count", "no count", "another Bridge", "no file seen", "autosave", "script loaded again"])
def test_nothing_but_the_save_itself_shows_that_fl_has_made_it(asked, monkeypatch, then):
    """Until then no engine edits, the one that asked neither, and FL is not asked to save once more."""
    session = asked.session
    then(asked, monkeypatch)
    for _ in range(2):
        assert editor_report(session) == UNKNOWN
        for act in (lambda: session.take_control("set_tempo"), session.save_project):
            with pytest.raises(ToolError) as refused:
                act()
            assert refused.value.refused == "editor_unknown"
        session.hand_back()
    assert len(asked.sent) == 1 and asked.song.edits == []


@pytest.mark.parametrize("ends", ["closed", "same number, another FL"])
def test_an_fl_that_was_closed_makes_no_save_any_more(asked, monkeypatch, ends):
    if ends == "closed":
        monkeypatch.setattr(state, "known_fl_pids", list)
    else:
        asked.started.append(60.0)
    assert editor_report(asked.session) == IDLE


def test_doctor_does_not_forget_a_save_asked_for_while_it_looked_at_the_one_before(asked, monkeypatch):
    """Doctor has seen that the first save is made. Before it says so, another engine sees that too, asks FL for a
    save of its own and dies."""
    session, song = asked.session, asked.song
    other, _ = make_session(
        control=session.link.control, transport=song, project=song.project, fl_license=FLLicense.LICENSED,
        clock=session._clock)
    is_made, newer = editor_mod.SaveAsked.is_made, []

    def looks(self, said):
        made = is_made(self, said)
        if made and not newer:
            newer.append(None)
            other.take_control("saving")
            other.live.look()
            assert controls.save_project(other, [0]) is False
            newer[0] = editor_mod.SaveAsked.of(PID)
            other.editor.release()
        return made

    song.save()
    song.draw()
    monkeypatch.setattr(editor_mod.SaveAsked, "is_made", looks)
    for _ in range(2):
        assert editor_report(session) == UNKNOWN
        assert newer[0] is not None and editor_mod.SaveAsked.of(PID) == newer[0]
        for act in (lambda: session.take_control("set_tempo"), session.save_project):
            with pytest.raises(ToolError) as refused:
                act()
            assert refused.value.refused == "editor_unknown"
        session.hand_back()
    assert len(asked.sent) == 2 and song.edits == []
    song.save()
    assert editor_report(session) == IDLE
    session.take_control("set_tempo")


def test_an_engine_that_began_and_died_while_doctor_looked_is_not_missed(two, monkeypatch):
    """FL had no number when Doctor asked, and has the dead engine's by the time Doctor answers."""
    assert two.first.run("print(fl.tempo)").outcome == "ok"
    other, looks = two.second._session, []

    def nobody(_):
        looks.append(1)
        if len(looks) == 2:  # the first is before Doctor asks FL
            other.take_control("set_tempo")
            other.editor.release()

    monkeypatch.setattr(editor_mod, "now", nobody)
    assert editor_report(two.first._session) == UNKNOWN
    assert editor_report(two.first._session) == IDLE


def test_a_save_asked_for_by_an_engine_that_came_and_went_while_doctor_looked_is_not_missed(asked, monkeypatch):
    """Nothing was outstanding when Doctor began. The other engine ends as it should, so FL has no number of its."""
    session, song = asked.session, asked.song
    song.save()
    assert editor_report(session) == IDLE
    song.draw()
    other, _ = make_session(
        control=session.link.control, transport=song, project=song.project, fl_license=FLLicense.LICENSED,
        clock=session._clock)
    looks = []

    def nobody(_):
        looks.append(1)
        if len(looks) == 2:  # the first is before Doctor asks FL
            other.take_control("saving")
            other.live.look()
            assert controls.save_project(other, [0]) is False
            other.hand_back()
            assert flmcp._hold is None

    monkeypatch.setattr(editor_mod, "now", nobody)
    assert editor_report(session) == UNKNOWN
    assert len(looks) == 2 and len(asked.sent) == 2


def test_a_save_is_not_asked_for_twice_in_one_hold(asked):
    session = asked.session
    asked.song.save()
    asked.song.draw()
    next_run(session)
    session.take_control("saving")
    assert controls.save_project(session, [0]) is False  # asked, and not seen made
    with pytest.raises(ToolError) as said:
        controls.save_project(session, [0])
    assert said.value.refused == "editor_unknown" and len(asked.sent) == 2


@pytest.mark.parametrize("answer", ["a save FL has made since", "refused", "lost"])
def test_only_a_save_that_fl_turned_down_leaves_nothing_to_wait_for(asked, answer):
    session, song = asked.session, asked.song
    song.save()
    song.draw()
    next_run(session)
    session.take_control("saving")
    session.live.look()
    if answer == "a save FL has made since":
        song.save()
    elif answer == "refused":
        session.link.control.handlers["ctl.save"] = lambda _: errors_from_fl(flmcp.NOT_THE_EDITOR)
    else:
        def lost(_):
            raise errors.control_plane_unavailable("ctl.save", 1.0)

        session.link.control.handlers["ctl.save"] = lost
    with pytest.raises(ToolError):
        controls.save_project(session, [0])
    assert (editor_mod.SaveAsked.of(PID) is not None) == (answer == "lost")


@pytest.mark.parametrize("ends", ["shown", "closed", "same number, another FL"])
def test_a_bridge_handed_to_fl_by_an_engine_that_died_can_still_be_added(two, monkeypatch, ends):
    """The computer hands it over, so FL's script cannot refuse it, and no time that passes says that FL will not."""
    assert two.first.run("fl.set_tempo(130)").outcome == "ok"
    session, added, started = two.first._session, [], [50.0]
    monkeypatch.setattr(attach, "in_open_song", lambda _: bool(added))
    monkeypatch.setattr(editor_mod, "process_started", lambda _: started[-1])
    editor_mod.BridgeSent(song=HELLO.controller_id).note(PID)
    for later in (0.0, 1e6):
        session._clock = lambda later=later: 100.0 + later
        assert editor_report(session) == UNKNOWN
    with pytest.raises(ToolError) as refused:
        session.take_control("set_tempo")
    assert refused.value.refused == "editor_unknown"
    session.hand_back()
    if ends == "shown":
        added.append(True)
    elif ends == "closed":
        monkeypatch.setattr(state, "known_fl_pids", list)
    else:
        started.append(60.0)
    assert editor_report(session) == IDLE


def test_a_bridge_in_another_song_does_not_show_that_the_one_sent_has_landed(two, monkeypatch):
    assert two.first.run("fl.set_tempo(130)").outcome == "ok"
    monkeypatch.setattr(attach, "in_open_song", lambda _: True)
    monkeypatch.setattr(editor_mod, "process_started", lambda _: 50.0)
    editor_mod.BridgeSent(song="9" * 32).note(PID)
    assert editor_report(two.first._session) == UNKNOWN
    said = two.second.run("fl.set_tempo(131)")
    assert (said.outcome, said.refused) == ("error", "editor_unknown") and two.wire.edits == [130]


# -- one message of an app ---------------------------------------------------------


def test_edits_after_the_message_ended_wait_for_the_users_next_one(message, monkeypatch):  # noqa: F811
    host, song = message
    monkeypatch.setattr(state, "known_fl_pids", lambda: [PID])
    assert host.run(WRITE, hold=MESSAGE).outcome == "ok"
    done, editor = host.end_hold(MESSAGE)
    assert done.song_changed is False and editor == IDLE
    with pytest.raises(ToolError, match="The app has ended this message"):
        host.run(WRITE, hold=MESSAGE)
    assert song.edits == ["add_notes"]
    assert host.end_hold(MESSAGE)[1] == IDLE  # again, as after a lost reply
    host.checkpoint(host._session.doctor().project_session, "the next message")
    assert host.run(WRITE, hold="the next message").outcome == "ok" and song.edits == ["add_notes"] * 2


def test_stop_ends_a_run_that_is_going_and_nothing_more_is_edited(two):
    done, edited = [], threading.Event()
    two.wire.after_edit = edited.set
    going = threading.Thread(target=lambda: done.append(two.first.run(
        "import time\nfl.set_tempo(130)\ntry:\n    for _ in range(3000):\n        time.sleep(.02)\n"
        "finally:\n    fl.set_tempo(131)", hold=MESSAGE)))
    going.start()
    assert edited.wait(20)
    assert two.first.end_hold(MESSAGE)[1] == IDLE
    going.join(20)
    assert done and done[0].outcome == "interrupted" and "was stopped by the app" in done[0].traceback
    assert two.wire.edits == [130]


def test_during_a_message_a_run_that_is_not_part_of_it_is_refused(two):
    assert two.first.run("fl.set_tempo(130)", hold=MESSAGE).outcome == "ok"
    for hold in (None, "another message"):
        with pytest.raises(ToolError) as refused:
            two.first.run("fl.set_tempo(131)", hold=hold)
        assert refused.value.refused == "editor_busy"
    assert two.first.end_hold("another message")[1] == EditorReport(state="writing", writer="desktop")
    assert two.first.run("fl.set_tempo(132)", hold=MESSAGE).outcome == "ok", "ending another message stopped this one"
    assert two.wire.edits == [130, 132]


def test_a_refusal_after_an_edit_is_not_called_one_that_reached_nothing(two):
    assert two.first.run("fl.set_tempo(130)").outcome == "ok"
    said = two.first.run("fl.set_tempo(131)\n1 / 0")
    assert said.outcome == "error" and said.refused is None
    two.wire.after_edit = lambda: two.wire.handlers.update({"state.undo_probe": lambda _: {"outside": 1}})
    said = two.first.run("fl.set_tempo(132)\nfl.set_tempo(133)")
    assert said.outcome == "error" and said.refused is None, "its first edit had reached FL"
    assert two.wire.edits == [130, 131, 132]


def test_a_run_for_another_song_than_the_one_open_does_not_start(message):  # noqa: F811
    host, song = message
    host.end_hold(MESSAGE)
    with pytest.raises(ToolError) as refused:
        host.run(WRITE, song="0" * 64)
    assert refused.value.refused == "song_changed" and song.edits == []
    assert host.run(WRITE, song=host._session.doctor().project_session).outcome == "ok" and song.edits == ["add_notes"]


# -- the lock ------------------------------------------------------------------------

HOLD = """
import sys
from pathlib import Path
from fl_mcp.session import editor
editor.app_data_root = lambda: Path(sys.argv[1])
held = editor.Editor()
held.writer = "desktop"
held.take(int(sys.argv[2]), "an edit")
print("held", flush=True)
sys.stdin.read()
"""


def test_the_lock_is_held_across_processes_and_freed_when_its_process_is_killed():
    root, mine = editor_mod.app_data_root(), Editor()
    other = subprocess.Popen(
        [sys.executable, "-c", HOLD, str(root), str(PID)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline().strip() == "held"
        with pytest.raises(ToolError, match="The FL Studio Agent app is editing") as refused:
            mine.take(PID, "set_tempo")
        assert (refused.value.retryable, refused.value.refused) == (False, "editor_busy")
        assert now(PID) == EditorReport(state="writing", writer="desktop")
        mine.take(PID + 1, "set_tempo")  # another FL Studio is not held
        mine.release()
    finally:
        other.kill()
        other.communicate()
    assert editor_mod._file(PID, "json").exists(), "the process ended its hold by itself"
    assert now(PID) is None, "an engine that is gone was still named"
    mine.take(PID, "set_tempo")
    assert now(PID) == EditorReport(state="writing", writer="assistant")
    mine.release()


def test_an_edit_that_finds_another_editor_is_refused_though_that_one_ends_a_moment_later(monkeypatch):
    """Whoever loses does not try again: the song it would edit is not the one it saw."""
    winner, loser = Editor(), Editor()
    winner.take(PID, "set_tempo")
    monkeypatch.setattr(editor_mod.time, "sleep", lambda _: winner.release())
    with pytest.raises(ToolError) as refused:
        loser.take(PID, "set_tempo")
    assert refused.value.refused == "editor_busy" and loser.number is None


def test_an_app_that_only_looks_who_edits_is_not_taken_for_an_editor(monkeypatch):
    looking = editor_mod._lock(PID, "editing")
    monkeypatch.setattr(editor_mod.time, "sleep", lambda _: looking.close())
    mine = Editor()
    mine.take(PID, "set_tempo")
    assert mine.number is not None and now(PID) == EditorReport(state="writing", writer="assistant")
    mine.release()
    assert now(PID) is None


def test_an_editor_whose_name_cannot_be_read_is_still_an_editor():
    mine = Editor()
    mine.take(PID, "set_tempo")
    editor_mod._file(PID, "json").write_text("{", "utf-8")
    assert now(PID) == UNKNOWN
    with pytest.raises(ToolError, match="Another app is editing"):
        Editor().take(PID, "set_tempo")
    mine.release()
    assert now(PID) is None


# -- the wire ------------------------------------------------------------------------


@pytest.fixture
def asks_server(message, monkeypatch):  # noqa: F811
    host, song = message
    monkeypatch.setattr(state, "known_fl_pids", lambda: [PID])

    @contextlib.asynccontextmanager
    async def lifespan(*_, **__):
        yield {"kernel": host}

    monkeypatch.setattr(server, "lifespan", lifespan)

    def ask(*requests):
        async def go():
            me = Implementation(name="fl-copilot-desktop", version="1")
            async with Client(server.create_server(), client_info=me) as client:
                return [await client.call_tool("run", {"code": code}, meta={
                    f"origamiresearch.co/{name}": value for name, value in meta.items()}) for code, meta in requests]

        return [(answer.is_error or False, {
            name.removeprefix("origamiresearch.co/"): value for name, value in (answer.meta or {}).items()
            if name.startswith("origamiresearch.co/")}) for answer in anyio.run(go)]

    return SimpleNamespace(ask=ask, host=host, song=song)


def test_an_app_holds_fl_for_its_message_and_ends_it_through_run(asks_server):
    hold, end = {"hold": MESSAGE}, {"hold": MESSAGE, "hold_end": True}
    wrote, other, back, again, late = asks_server.ask((WRITE, hold), (WRITE, {}), ("", end), ("", end), (WRITE, hold))
    assert wrote == (False, {"song_changed": False})
    assert other == (True, {"refused": "editor_busy"})
    assert back == (False, {"editor": {"state": "idle"}, "song_changed": False})
    assert again == (False, {"editor": {"state": "idle"}})
    assert late == (True, {}) and asks_server.song.edits == ["add_notes"]


def test_an_edit_refused_inside_the_code_is_told_to_the_app(asks_server):
    end = ("", {"hold": MESSAGE, "hold_end": True})
    asks_server.ask((READ, {"hold": MESSAGE}), end)
    asks_server.song.draw()
    ((failed, told),) = asks_server.ask((WRITE, {}))
    assert failed and told == {"refused": "song_changed"} and asks_server.song.edits == []


@pytest.mark.parametrize("request_", [
    ("", {"hold_end": True}), (WRITE, {"hold": MESSAGE, "hold_end": True}), ("", {"hold": MESSAGE, "hold_end": False}),
    (WRITE, {"hold": ""}), (WRITE, {"hold": 1}), (WRITE, {"project_session": "1"}),
    ("fl.save()", {"project_session": "a" * 64}),
])
def test_a_malformed_request_does_nothing(asks_server, request_):
    ((failed, told),) = asks_server.ask(request_)
    assert failed and told == {} and asks_server.song.edits == [] and asks_server.host.is_open(MESSAGE)
