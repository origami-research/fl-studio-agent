"""When the song has a change fl did not make, no edit reaches FL until a new run has read the song. The refusal
says what is known, never who made the change, and never asks for the edit to be repeated or reversed."""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from session_fakes import FIVE_CHANNEL_PROJECT, load_script_again, make_session
from test_session_state import SNAPSHOT_PAYLOAD
from test_song_change import OTHER_SONG, Wire

import fl_mcp
from fl_mcp import errors, sdk
from fl_mcp.contract import FLLicense
from fl_mcp.kernel.host import KernelHost
from fl_mcp.kernel.launch import PosixLauncher, Workspace
from fl_mcp.schemas import Target
from fl_mcp.session import link as link_mod
from fl_mcp.session import notes

pytestmark = pytest.mark.usefixtures("known_install")

REFUSED = "The song changed in FL Studio since fl last looked, and fl has no record of making that change."
READ_FIRST = "The song is not as fl last showed it"


@pytest.fixture
def fl(tmp_path, monkeypatch):
    wire = Wire()
    wire.by_hand = 0
    wire.handlers["state.undo_probe"] = lambda _: {"outside": wire.by_hand, "edits": wire.by_hand, "clean": False,
                                                   "history_pos": wire.by_hand, "history_count": wire.by_hand, "history_last": 0}
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [wire.hello.fl_pid])
    song = tmp_path / "first.flp"
    song.write_bytes(FIVE_CHANNEL_PROJECT.read_bytes())
    session, _ = make_session(control=wire, project=song, fl_license=FLLicense.TRIAL)
    session.link._control_factory = lambda: wire
    host = KernelHost(session, Workspace.create(tmp_path / "work"), PosixLauncher(), os.environ)
    yield SimpleNamespace(wire=wire, session=session, host=host)
    host.close()


def change_by_hand(fl) -> None:
    fl.wire.by_hand += 1


def ok(fl, code: str, **options) -> None:
    result = fl.host.run(code, **options)
    assert result.outcome == "ok", result.traceback


def refused(fl, code: str, why: str = REFUSED, **options) -> str:
    result = fl.host.run(code, **options)
    assert result.outcome == "error" and why in result.traceback, result
    return result.traceback


def test_a_run_of_several_edits_goes_through(fl):
    ok(fl, "fl.set_tempo(130)\nfl.set_tempo(131)\nfl.set_tempo(132)")
    ok(fl, "fl.set_tempo(133)")
    assert fl.wire.edits == [130, 131, 132, 133]


def test_a_change_between_two_edits_of_a_run_stops_the_second(fl):
    fl.wire.after_edit = lambda: change_by_hand(fl)
    said = refused(fl, "fl.set_tempo(130)\nfl.set_tempo(131)")
    assert fl.wire.edits == [130], "the second edit was sent"
    assert "Changes fl made earlier may still be in the song." in said
    assert "Do not repeat this edit or reverse earlier ones" in said and "presses Undo in FL Studio" in said


def test_code_that_catches_the_refusal_still_edits_nothing(fl):
    fl.wire.after_edit = lambda: change_by_hand(fl)
    refused(fl, "fl.set_tempo(130)\ntry:\n    fl.set_tempo(131)\nexcept Exception:\n    pass\nfl.tempo\nfl.set_tempo(132)")
    assert fl.wire.edits == [130], "reading the song in the same run let an edit through"


def test_after_the_stop_only_a_run_after_one_that_read_edits(fl):
    fl.wire.after_edit = lambda: change_by_hand(fl)
    refused(fl, "fl.set_tempo(130)\nfl.set_tempo(131)")
    fl.wire.after_edit = lambda: None
    refused(fl, "fl.set_tempo(131)", READ_FIRST)
    ok(fl, "fl.tempo")
    assert fl.wire.edits == [130]
    ok(fl, "fl.set_tempo(132)")
    ok(fl, "fl.set_tempo(133)")  # nothing changed since
    assert fl.wire.edits == [130, 132, 133]


def test_a_change_between_runs_has_to_be_read_first(fl):
    ok(fl, "fl.set_tempo(130)")
    change_by_hand(fl)
    refused(fl, "fl.set_tempo(131)", READ_FIRST)
    refused(fl, "fl.tempo\nfl.set_tempo(131)", READ_FIRST)  # written before its read was seen
    ok(fl, "fl.set_tempo(132)")
    assert fl.wire.edits == [130, 132]


@pytest.mark.parametrize("read", ["fl.tempo", "fl.channels", "fl.mixer"])
def test_where_the_notes_cannot_be_read_the_refusal_names_reads_that_let_the_next_edit_through(fl, read):
    """The trial never saves, so after a change by hand fl.scene() cannot answer (seen live in 26.2.3)."""
    master = {"idx": 0, "name": "Master", "vol": 0.8, "pan": 0.0, "muted": False, "solo": False, "effects": [], "sends": []}
    fl.wire.handlers |= {"state.snapshot": lambda _: SNAPSHOT_PAYLOAD, "state.mixer": lambda _: [master],
                         "mixer.trackCount": lambda _: 127}
    ok(fl, "fl.set_tempo(130)")
    change_by_hand(fl)
    refused(fl, "fl.set_tempo(131)", READ_FIRST)
    scene = fl.host.run("fl.scene()")
    assert scene.outcome == "error" and "Nothing shows yet which file" in scene.traceback and read in scene.traceback, scene
    refused(fl, "fl.set_tempo(131)", READ_FIRST)
    ok(fl, f"print({read})")
    ok(fl, "fl.set_tempo(132)")
    assert fl.wire.edits == [130, 132]


def _message(fl, name: str, *, after: str | None = None) -> dict[str, str]:
    """The next message of an app's user has begun, and the one ``after`` which it comes is over."""
    if after:
        fl.host.end_hold(after)
    ok(fl, "1 + 1", hold=name)
    return {"hold": name}


def test_a_change_during_a_message_of_an_apps_user_stops_its_edits_until_the_next_message(fl):
    """An app's model may answer one message in several runs."""
    first = _message(fl, "first")
    ok(fl, "fl.set_tempo(130)", **first)
    change_by_hand(fl)
    refused(fl, "fl.set_tempo(131)", **first)
    refused(fl, "fl.tempo\nfl.set_tempo(131)", **first)
    refused(fl, "fl.set_tempo(131)", **first)
    assert fl.wire.edits == [130], "a read in the same message let an edit through"
    second = _message(fl, "second", after="first")
    refused(fl, "fl.set_tempo(131)", READ_FIRST, **second)
    ok(fl, "fl.tempo", **second)
    ok(fl, "fl.set_tempo(132)", **second)
    ok(fl, "fl.set_tempo(133)", **second)
    assert fl.wire.edits == [130, 132, 133]


# --- what the app is told after each run of its user's message


def test_an_app_is_told_after_every_run_whether_the_song_has_a_change_fl_did_not_make(fl):
    message = _message(fl, "1")
    assert fl.host.run("fl.set_tempo(130)\nfl.set_tempo(131)", **message).song_changed is False, "fl's own edits are not one"
    assert fl.host.run("1 + 1", **message).song_changed is False
    change_by_hand(fl)
    assert fl.host.run("1 + 1", **message).song_changed is True, "a run that asks FL nothing hid the change"
    assert fl.host.run("fl.tempo", **message).song_changed is True, "reading the song hid the change"
    message = _message(fl, "2", after="1")
    assert fl.host.run("fl.tempo", **message).song_changed is False


def test_an_app_is_told_of_a_change_made_during_the_last_edit(fl):
    message = _message(fl, "1")
    fl.wire.after_edit = lambda: change_by_hand(fl)
    result = fl.host.run("fl.set_tempo(130)", **message)
    assert (result.outcome, result.song_changed) == ("ok", True)


def test_an_app_is_never_told_no_when_fl_could_not_say(fl, monkeypatch):
    message = _message(fl, "1")
    answer = fl.wire.handlers["state.undo_probe"]

    def silent(_):
        raise errors.control_plane_unavailable("state.undo_probe", 1.0)

    monkeypatch.setitem(fl.wire.handlers, "state.undo_probe", silent)
    assert fl.host.run("1 + 1", **message).song_changed is None
    monkeypatch.setitem(fl.wire.handlers, "state.undo_probe", answer)
    assert fl.host.run("1 + 1", **message).song_changed is False, "FL answers again and its count did not grow"
    load_script_again(monkeypatch, fl.session)
    assert fl.host.run("fl.tempo", **message).song_changed is None, "FL's count began again, so a change may have gone unseen"
    assert fl.host.run("fl.tempo", **message).song_changed is None
    message = _message(fl, "2", after="1")
    assert fl.host.run("fl.tempo", **message).song_changed is False


def test_without_an_app_nothing_is_said(fl):
    ok(fl, "fl.tempo")
    change_by_hand(fl)
    assert fl.host.run("fl.tempo").song_changed is None


def test_another_song_begins_its_own_count(fl):
    ok(fl, "fl.set_tempo(130)")
    fl.wire.hello = OTHER_SONG
    change_by_hand(fl)
    ok(fl, "fl.tempo")
    ok(fl, "fl.set_tempo(131)")
    assert fl.wire.edits == [130, 131]


def test_notes_that_are_not_the_ones_read_stop_the_model_too():
    error = notes.roll_changed(Target(pattern=1, channel=0))
    assert not error.retryable
    assert error.fix.startswith(errors.STOP) and "For the next edit the user asks for" in error.fix


def test_a_song_change_is_not_something_to_run_again():
    error = errors.song_changed("Nothing was written.")
    assert (error.category, error.retryable) == ("operation_unsafe", False)
    assert "you" not in error.message.lower().split(), "it does not say who made the change"


# --- an edit that may have landed is never offered again

UNCERTAIN = ("may still take effect", "may have been", "may have changed", "may already", "Check what changed",
             "before repeating", "did not confirm", "Do not repeat")


def _raised() -> list[tuple[str, str, bool]]:
    """Every error the engine builds in one call that says ``retryable=True``, with the text in it."""
    found = []
    for path in sorted(Path(fl_mcp.__file__).parent.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                flags = [k.value for k in node.keywords if k.arg == "retryable"]
                if flags:
                    text = " ".join(n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str))
                    found.append((f"{path.name}:{node.lineno}", text, getattr(flags[0], "value", None) is True))
    return found


def test_no_error_offers_to_repeat_an_edit_whose_outcome_is_unknown():
    raised = _raised()
    assert any(again for _, _, again in raised), "the scan finds errors that may be retried"
    assert not [(where, text) for where, text, again in raised if again and any(u in text for u in UNCERTAIN)]


INVITES = re.compile(r"\b(retry|(try|set|place|rename|route|automate|load|write) (it |them |the \w+ )?again)\b", re.I)


def test_an_edit_fl_refused_or_did_not_confirm_is_never_offered_again():
    """``WriteRejected`` takes no ``retryable``, so no caller can turn a refusal into an invitation."""
    error = errors.WriteRejected("FL kept the old name.", "fl.patterns shows the names FL has.")
    assert not error.retryable and error.fix == f"{errors.STOP} fl.patterns shows the names FL has."
    with pytest.raises(TypeError):
        errors.WriteRejected("FL kept the old name.", "", retryable=True)

    texts = []
    for path in sorted(Path(fl_mcp.__file__).parent.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "WriteRejected":
                text = " ".join(n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str))
                texts.append((f"{path.name}:{node.lineno}", text))
    assert len(texts) > 20, "the scan finds the refusals"
    assert not [(where, text) for where, text in texts if INVITES.search(text)]


def test_a_mistake_in_the_code_is_corrected_without_repeating_what_fl_took(fl):
    """The pair of the refusals above: an unknown channel is refused before anything is sent for it."""
    fl.wire.handlers["state.snapshot"] = lambda _: SNAPSHOT_PAYLOAD
    refused(fl, "fl.set_tempo(130)\nfl.channel('Nope').set_levels(volume=0.5)", "No channel matching 'Nope'")
    ok(fl, "fl.set_tempo(131)")
    assert fl.wire.edits == [130, 131]


def test_the_sdk_says_what_an_edit_and_a_listen_reach():
    assert "an edit is heard at every bar it is placed at" in " ".join(sdk.Pattern.__doc__.split())
    assert "attach=True" in sdk.FL.listen.__doc__


@pytest.mark.parametrize("error", [errors.note_plane_unavailable(7, 10),
                                   errors.control_plane_unavailable("mixer.setTrackVolume", 10)])
def test_a_call_fl_never_answered_is_not_retryable(error):
    assert not error.retryable
