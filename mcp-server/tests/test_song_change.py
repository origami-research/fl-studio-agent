"""One assistant session follows FL from song to song and through a restart: between runs it works
on the open song, and inside a run no edit reaches a song the run did not begin with."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from session_fakes import HELLO, FakeControl, bridge_identity, mailbox, make_session

from fl_mcp.core.carriers import spool as spool_mod
from fl_mcp.errors import ToolError, control_plane_unavailable
from fl_mcp.fl.paths import BRIDGE_NAME
from fl_mcp.kernel.host import KernelHost
from fl_mcp.kernel.launch import PosixLauncher, Workspace
from fl_mcp.schemas import BRIDGE_PROTO, PlacedClip, Target
from fl_mcp.session import attach
from fl_mcp.session import detect as detect_mod
from fl_mcp.session import link as link_mod
from fl_mcp.session.facade import FLSession
from fl_mcp.session.link import SETTLED_SECONDS

pytestmark = pytest.mark.usefixtures("known_install")

OTHER_SONG = HELLO.model_copy(update={"controller_id": "2" * 32})
LOADING = HELLO.model_copy(update={"controller_id": None})
OTHER_FL = HELLO.model_copy(update={"controller_id": "3" * 32, "fl_pid": 414})


class Wire(FakeControl):
    """FL's controller, in whichever FL and song it runs now. It takes a tempo and reports it."""

    def __init__(self) -> None:
        super().__init__(hello=HELLO, handlers={
            "mixer.getCurrentTempo": lambda _: round(self.bpm * 1000),
            "mixer.setCurrentTempo": self._set_tempo,
        })
        self.bpm = 120
        self.closed = 0.0  # when the FL that closes did
        self.after_edit = lambda: None

    def _set_tempo(self, args):
        self.bpm = args[0]
        self.after_edit()
        return True

    def target_pid(self) -> int:
        return self.hello.fl_pid

    @property
    def edits(self) -> list[float]:
        return [args[0] for op, args in self.calls if op == "mixer.setCurrentTempo"]


@pytest.fixture
def fl(tmp_path, monkeypatch):
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [wire.hello.fl_pid])
    wire = Wire()
    monkeypatch.setattr(link_mod, "ExitWatch", lambda pid: SimpleNamespace(pid=pid, exited=None, by=lambda: wire.closed))
    session, store = make_session(control=wire, project=tmp_path / "first.flp")
    session.link._control_factory = lambda: wire
    host = KernelHost(session, Workspace.create(tmp_path / "work"), PosixLauncher(), os.environ)
    yield SimpleNamespace(wire=wire, session=session, store=store, host=host)
    host.close()


def ok(fl, code: str) -> str | None:
    result = fl.host.run(code)
    assert result.outcome == "ok", result.traceback
    return result.result


def not_before_a_read(fl) -> None:
    """The model wrote its next run for the song it saw last. That run is refused, and so is one that also reads, which
    was written before its reads were seen. The one after it may edit."""
    edits = fl.wire.edits
    for code in ("fl.set_tempo(99)", "fl.tempo\nfl.set_tempo(99)"):
        result = fl.host.run(code)
        assert result.outcome == "error" and "The song is not as fl last showed it" in result.traceback, result
    assert fl.wire.edits == edits


def test_the_next_run_edits_the_song_that_is_open_now(fl):
    ok(fl, "fl.set_tempo(130)")
    fl.session.record_clip(PlacedClip(pattern=1, name="P", bar=1, beats=4, track=1), 0)
    fl.store.record_write(Target(pattern=1, channel=0), [], [], "replace", "live", 1)
    fl.session.unrestored_mutes[(0, "Kick")] = False
    first = fl.session.project

    ok(fl, "fl.set_tempo(131)")  # the same song: nothing is forgotten
    assert fl.session.project == first and fl.session._placed and fl.store.snapshot()

    fl.wire.hello = OTHER_SONG
    not_before_a_read(fl)
    assert ok(fl, "fl.set_tempo(140)") == "140.0"
    assert fl.wire.edits == [130, 131, 140]
    # Nothing known about the first song describes this one.
    assert fl.session.project is None and not fl.session._placed
    assert not fl.session.unrestored_mutes and not fl.store.snapshot()


def test_a_song_opened_during_a_run_gets_none_of_that_runs_edits(fl):
    ok(fl, "fl.tempo")
    fl.wire.after_edit = lambda: setattr(fl.wire, "hello", OTHER_SONG)
    result = fl.host.run(
        "for bpm in (130, 140, 150):\n"
        "    try:\n"
        "        fl.set_tempo(bpm)\n"
        "    except Exception as exc:\n"
        "        print(exc)"
    )
    assert result.stdout.count("opened another song") == 3, result
    assert fl.wire.edits == [130]
    fl.wire.after_edit = lambda: None
    ok(fl, "fl.tempo")
    assert ok(fl, "fl.set_tempo(160)") == "160.0"


def test_a_song_opened_in_an_fl_too_busy_to_answer_at_once_is_followed(fl, monkeypatch):
    ok(fl, "fl.set_tempo(130)")
    answer = fl.wire.send_request

    def slow(op, args=None, kwargs=None, timeout=2.0):
        if op == "ctl.hello" and timeout < 4:  # the slowest answer measured was 3.7 s
            raise control_plane_unavailable(op, timeout)
        return answer(op, args, kwargs, timeout)

    monkeypatch.setattr(fl.wire, "send_request", slow)
    fl.wire.hello = OTHER_SONG
    ok(fl, "fl.tempo")
    assert ok(fl, "fl.set_tempo(140)") == "140.0"


def test_another_song_is_never_called_an_unsupported_fl(fl):
    ok(fl, "fl.set_tempo(130)")
    fl.wire.hello = OTHER_SONG
    with pytest.raises(ToolError, match="opened another song") as refused:
        fl.session.set_tempo(140)
    assert refused.value.category == "operation_unsafe" and fl.wire.edits == [130]


def only_the_other_fl_runs(fl, monkeypatch, *, closed, started) -> None:
    fl.wire.hello, fl.wire.closed = OTHER_FL, closed
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [OTHER_FL.fl_pid])
    monkeypatch.setattr(link_mod, "process_started", {OTHER_FL.fl_pid: started}.get)


@pytest.mark.parametrize("after", [0.1, 3])
def test_a_restarted_fl_is_followed(fl, songs, monkeypatch, after):
    """Also one started right after the last one closed, whose Bridge can have reported in that same second."""
    ok(fl, "fl.set_tempo(130)")
    songs.sleep(30)  # the last heartbeat
    songs.epoch = None
    only_the_other_fl_runs(fl, monkeypatch, closed=songs.now, started=songs.now + after)
    songs.sleep(5)
    not_before_a_read(fl)
    assert ok(fl, "fl.set_tempo(140)") == "140.0"


@pytest.mark.parametrize("bridge", [True, False])
@pytest.mark.parametrize("before", [25, 0.1, 0, None], ids=["long before", "just before", "as it closed", "unknown"])
def test_an_fl_started_while_the_bound_one_ran_is_refused_until_every_fl_is_closed(
        fl, songs, monkeypatch, bridge, before):
    """No run came while both were open, so only the start of the other FL shows that they were."""
    if not bridge:
        songs.path.unlink()
        songs.epoch = None
    ok(fl, "fl.set_tempo(130)")
    songs.sleep(30)
    songs.epoch = None  # the bound FL closes
    only_the_other_fl_runs(
        fl, monkeypatch, closed=songs.now, started=None if before is None else songs.now - before)
    songs.sleep(60)  # its heartbeat is too old to say that it runs
    for _ in range(2):
        result = fl.host.run("fl.set_tempo(140)")
        assert "already open is still there" in (result.traceback or ""), result
    assert fl.wire.edits == [130]
    monkeypatch.setattr(link_mod, "process_started", lambda pid: songs.now)  # the user opened one song again
    songs.sleep(5)
    ok(fl, "fl.tempo")
    assert ok(fl, "fl.set_tempo(150)") == "150.0" and fl.wire.edits == [130, 150]


def test_an_fl_open_beside_one_that_went_to_another_song_and_closed_is_refused(fl, songs, monkeypatch):
    ok(fl, "fl.set_tempo(130)")
    songs.epoch = "b" * 32
    songs.sleep(5)
    only_the_other_fl_runs(fl, monkeypatch, closed=songs.now, started=songs.now - 1)
    assert "already open is still there" in (fl.host.run("fl.set_tempo(140)").traceback or "")
    assert fl.wire.edits == [130]


def test_an_fl_with_the_process_id_of_one_that_exited_is_watched_anew(fl):
    ok(fl, "fl.tempo")
    first = fl.session.link._exit
    fl.wire.hello = OTHER_SONG
    ok(fl, "fl.tempo")
    assert fl.session.link._exit is first, "the same FL loaded its script again"
    first.exited = 5.0
    fl.wire.hello = HELLO
    ok(fl, "fl.tempo")
    assert fl.session.link._exit is not first


def test_a_process_list_that_cannot_be_read_does_not_say_that_the_bound_fl_closed(fl, monkeypatch):
    ok(fl, "fl.set_tempo(130)")
    asked = []
    fl.session.link._exit.by = lambda: asked.append(True)
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: None)
    assert fl.session.link.song_changed(None) is False and not asked


def test_a_second_fl_beside_the_bound_one_is_never_edited(fl, monkeypatch):
    ok(fl, "fl.set_tempo(130)")
    fl.wire.hello = OTHER_FL
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413, 414])
    assert fl.host.run("fl.set_tempo(140)").outcome == "error"
    assert fl.wire.edits == [130]


def test_a_song_that_never_finishes_loading_is_not_followed(fl, songs):
    ok(fl, "fl.set_tempo(130)")
    fl.wire.hello = LOADING
    assert fl.host.run("fl.set_tempo(140)").outcome == "error"
    assert fl.wire.edits == [130]
    fl.wire.hello = OTHER_SONG
    ok(fl, "fl.tempo")
    assert ok(fl, "fl.set_tempo(140)") == "140.0"


def test_a_session_bound_to_a_saved_song_never_follows(fl, monkeypatch):
    """Desktop's checkpoint: the user chose one song, and it was saved for safety."""
    ok(fl, "fl.set_tempo(130)")
    fl.session.project.touch()
    monkeypatch.setattr(FLSession, "save_project", lambda _: None)
    monkeypatch.setattr(fl.session, "require_saved", lambda: None)
    monkeypatch.setattr(fl.session, "doctor", lambda: SimpleNamespace(project_session="saved"))
    assert fl.host.checkpoint("saved", "a message")[0].outcome == "ok"
    fl.wire.hello = OTHER_SONG
    for code in ("fl.tempo", "fl.set_tempo(140)"):
        assert fl.host.run(code, hold="a message").outcome == "error"
    assert fl.wire.edits == [130]


def test_a_bridge_in_another_song_is_followed_between_runs(fl, songs):
    ok(fl, "fl.tempo")
    songs.epoch = "b" * 32
    songs.sleep(1)
    with pytest.raises(ToolError):
        fl.session.transport.bind_project("b" * 32)
    ok(fl, "fl.tempo")
    fl.session.transport.bind_project("b" * 32)


def test_plain_python_asks_fl_nothing(fl):
    ok(fl, "fl.tempo")
    asked = len(fl.wire.frames)
    assert ok(fl, "1 + 1") == "2"
    assert len(fl.wire.frames) == asked


# -- the song that was open when the run was asked for ----------------------------


class Songs:
    """FL with a Bridge in its song. Time passes only while the session waits, and the Bridge of
    the open song ticks once a second. A loading FL leaves the last song's heartbeat behind."""

    def __init__(self, fl, path) -> None:
        self.fl, self.path = fl, path
        self.now, self.epoch = 1000.0, "a" * 32
        self.events: list[tuple[float, object]] = []
        fl.wire.handlers["state.mixer"] = lambda _: [{"idx": 0, "effects": []}]
        self.tick()

    def tick(self) -> None:
        if self.epoch:
            self.path.write_text(
                bridge_identity(epoch=self.epoch)
                + f"unix_time={int(self.now)}\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\nproject_file=\nsaves=1 0\n", encoding="utf-8",
            )

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        for due, event in [e for e in self.events if e[0] <= self.now]:
            self.events.remove((due, event))
            event()
        self.tick()

    def open(self, *, bridge: bool = True, reports_after: float = 0.0) -> None:
        """Load the other song. Its controller answers at once, its Bridge ``reports_after``."""
        self.fl.wire.hello, self.epoch = OTHER_SONG, None
        if bridge:
            self.events.append((self.now + reports_after, lambda: setattr(self, "epoch", "b" * 32)))
            self.sleep(0)


@pytest.fixture
def songs(fl, tmp_path, monkeypatch):
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    songs = Songs(fl, mailbox(tmp_path) / detect_mod.BRIDGE_HEARTBEAT_FILE)
    fl.session._clock = fl.session._monotonic = lambda: songs.now
    fl.session._sleep = songs.sleep
    return songs


def switch_after_asking(fl, monkeypatch, switch) -> None:
    """``switch`` runs once the run was asked for, before the run's first fl call."""
    served = fl.host._run_cell

    def run_cell(*args):
        monkeypatch.setattr(fl.host, "_run_cell", served)
        switch()
        return served(*args)

    monkeypatch.setattr(fl.host, "_run_cell", run_cell)


@pytest.mark.parametrize("switched", [False, True])
@pytest.mark.parametrize("call", ["fl.tempo", "fl.set_tempo(140)"])
def test_first_contact_identifies_the_song_and_stops_the_request(fl, monkeypatch, switched, call):
    fl.session.control = None  # direct ports still closed, no Bridge
    assert ok(fl, "1 + 1") == "2" and fl.session.control is None and not fl.wire.frames

    def open_second():
        fl.wire.hello, fl.wire.bpm = OTHER_SONG, 137

    if switched:
        switch_after_asking(fl, monkeypatch, open_second)
    else:
        open_second()
    result = fl.host.run(call)
    assert result.outcome == "error" and result.refused == "song_changed" and not result.actions
    assert "check the open song in FL Studio" in result.traceback and "ask again" in result.traceback
    assert fl.wire.frames == ["ctl.hello"] and not fl.wire.calls and not fl.wire.saves

    # Even a listener that missed the announcement can use the verified reply on a new request.
    monkeypatch.setattr(fl.wire, "announced_controller", lambda pid: None)
    assert fl.session.song_at_request().controller_id == OTHER_SONG.controller_id
    assert ok(fl, call) == ("137.0" if call == "fl.tempo" else "140.0")
    assert fl.wire.edits == ([] if call == "fl.tempo" else [140])


def test_catching_first_contact_cannot_retry_read_edit_or_save(fl):
    fl.session.control = None
    result = fl.host.run(
        "for call in (fl.save, lambda: fl.tempo, lambda: fl.set_tempo(140), fl.save):\n"
        "    try:\n"
        "        call()\n"
        "    except Exception as exc:\n"
        "        print(exc.retryable)\n"
        "'done'"
    )
    assert result.stdout == "False\n" * 4 and not result.actions, result
    assert result.outcome == "error" and result.result is None and result.refused == "song_changed"
    assert "Do not retry automatically" in result.traceback and "ask again" in result.traceback
    assert fl.wire.frames == ["ctl.hello"] and not fl.wire.calls and not fl.wire.saves


@pytest.mark.parametrize("fl_open", [True, False])
def test_a_connection_failure_is_not_a_song_identification(fl, monkeypatch, fl_open):
    fl.session.control = None

    def unavailable():
        raise link_mod.ControlUnavailable("missing port")

    with monkeypatch.context() as patch:
        patch.setattr(fl.session.link, "_control_factory", unavailable)
        if not fl_open:
            patch.setattr(link_mod, "known_fl_pids", list)
        result = fl.host.run("fl.tempo")
    assert result.outcome == "error" and "missing port" in result.traceback and result.refused is None
    assert fl.session.link.controller_id is None and not fl.wire.frames
    assert fl.host.run("fl.tempo").refused == "song_changed" and not fl.wire.calls
    assert ok(fl, "fl.tempo") == "120.0"


def test_first_contact_does_not_open_a_hold_or_run_the_code(fl):
    fl.session.control = None
    with pytest.raises(ToolError, match="ask again") as stopped:
        fl.host.run("raise AssertionError", hold="message")
    assert not stopped.value.retryable and stopped.value.refused == "song_changed"
    assert fl.wire.frames == ["ctl.hello"] and fl.session.link.hold is None
    assert ok(fl, "fl.tempo") == "120.0"


@pytest.mark.parametrize("during_handshake", [False, True])
def test_first_contact_cannot_bind_a_different_fl(fl, monkeypatch, during_handshake):
    fl.session.control = None

    def switch():
        fl.wire.hello = OTHER_FL
        return fl.wire

    if during_handshake:
        monkeypatch.setattr(fl.session.link, "_control_factory", switch)
    else:
        switch_after_asking(fl, monkeypatch, switch)
    result = fl.host.run("fl.set_tempo(140)")
    assert result.outcome == "error" and "opened another song" in result.traceback
    assert fl.session.link.controller_id is None and not fl.wire.calls
    assert fl.session.song_at_request().controller_id is None


def test_a_song_identified_on_first_contact_must_still_match_the_next_request(fl, monkeypatch):
    fl.session.control = None
    assert fl.host.run("fl.tempo").outcome == "error"
    switch_after_asking(fl, monkeypatch, lambda: setattr(fl.wire, "hello", OTHER_SONG))
    result = fl.host.run("fl.set_tempo(140)")
    assert result.outcome == "error" and "opened another song" in result.traceback
    assert not fl.wire.calls
    assert ok(fl, "fl.tempo") == "120.0"


@pytest.mark.parametrize("start", ["one", "bound", "empty", "closed"])
def test_a_run_cannot_read_or_edit_a_new_load_in_the_same_process_without_a_bridge(fl, monkeypatch, start):
    if start in ("bound", "closed"):
        ok(fl, "fl.tempo")
    pids = [] if start in ("empty", "closed") else [HELLO.fl_pid]
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: pids)
    monkeypatch.setattr(fl.wire, "target_pid", lambda: pids[0] if pids else None)
    before = len(fl.wire.frames)
    assert ok(fl, "1 + 1") == "2" and len(fl.wire.frames) == before
    at = len(fl.wire.calls)

    def switch():
        pids[:] = [HELLO.fl_pid]
        fl.wire.hello = OTHER_SONG
        fl.wire.bpm = 137

    switch_after_asking(fl, monkeypatch, switch)
    result = fl.host.run(
        "for call in (lambda: fl.tempo, lambda: fl.set_tempo(140)):\n"
        "    try:\n"
        "        call()\n"
        "    except Exception as exc:\n"
        "        print('refused', 'FL Studio was not open when this request began' in str(exc))"
    )
    assert result.stdout == f"refused {start in ('empty', 'closed')}\n" * 2 and not result.actions, result
    assert not fl.wire.calls[at:] and not fl.wire.edits
    assert ok(fl, "fl.tempo") == "137.0"


@pytest.mark.parametrize("first", ["one", "two", "unknown"])
def test_a_run_never_moves_to_another_fl_before_its_first_call(fl, monkeypatch, first):
    """The first FL has no Bridge. It closes before the kernel calls fl, leaving only the second."""
    pids = {"one": [HELLO.fl_pid], "two": [HELLO.fl_pid, OTHER_FL.fl_pid], "unknown": None}[first]
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: pids)
    monkeypatch.setattr(fl.wire, "target_pid", lambda: pids[0] if pids and len(pids) == 1 else None)
    assert ok(fl, "1 + 1") == "2" and not fl.wire.frames

    def switch():
        nonlocal pids
        pids = [OTHER_FL.fl_pid]
        fl.wire.hello = OTHER_FL

    switch_after_asking(fl, monkeypatch, switch)
    result = fl.host.run("fl.set_tempo(140)")
    assert fl.wire.edits == [] and result.outcome == "error", result
    why = {"one": "opened another song", "two": "More than one FL Studio", "unknown": "lost the connection"}
    assert why[first] in result.traceback
    assert ok(fl, "fl.tempo") == "120.0"


@pytest.mark.parametrize("reports_after", [1.5, 60])
def test_a_first_read_does_not_show_the_song_opened_during_a_run(fl, songs, monkeypatch, reports_after):
    def switch():
        songs.open(reports_after=reports_after)
        fl.wire.bpm = 137

    switch_after_asking(fl, monkeypatch, switch)
    result = fl.host.run("fl.tempo")
    assert result.outcome == "error", result
    assert not any(op == "mixer.getCurrentTempo" for op, _ in fl.wire.calls)
    songs.sleep(60)
    assert ok(fl, "fl.tempo") == "137.0"


@pytest.mark.parametrize("first_run", [True, False])
@pytest.mark.parametrize("reports_after", [0, 1.5, 60])
def test_a_song_opened_before_the_runs_first_call_is_not_edited(fl, songs, monkeypatch, first_run, reports_after):
    edits = []
    if not first_run:
        ok(fl, "fl.set_tempo(125)")
        edits = [125]
    switch_after_asking(fl, monkeypatch, lambda: songs.open(reports_after=reports_after))
    result = fl.host.run(
        "for bpm in (130, 140):\n"
        "    try:\n"
        "        fl.set_tempo(bpm)\n"
        "    except Exception as exc:\n"
        "        print('refused')"
    )
    assert result.stdout.count("refused") == 2 and fl.wire.edits == edits, result
    songs.sleep(60)
    ok(fl, "fl.tempo")
    assert ok(fl, "fl.set_tempo(150)") == "150.0"
    assert fl.wire.edits == [*edits, 150]


def test_a_song_opened_while_the_session_connects_is_not_edited(fl, songs):
    """The Bridge was read in the first song and the controller answered from the second."""
    answer, switched = fl.wire.await_hello, []

    def switch_then_answer(*args, **kwargs):
        if not switched:
            switched.append(songs.open(reports_after=2))
        return answer(*args, **kwargs)

    fl.wire.await_hello = switch_then_answer
    result = fl.host.run("fl.set_tempo(130)")
    assert switched and result.outcome == "error" and fl.wire.edits == [], result


@pytest.mark.parametrize("first_run", [True, False])
def test_a_song_opened_without_the_bridge_never_gets_one_from_the_run_before_it(fl, songs, monkeypatch, first_run):
    if not first_run:
        ok(fl, "fl.tempo")
    monkeypatch.setattr(attach, "_add", lambda *_: pytest.fail(f"{BRIDGE_NAME} was added to the other song"))

    def switch():
        songs.open(bridge=False)
        songs.sleep(5)

    switch_after_asking(fl, monkeypatch, switch)
    assert fl.host.run("fl.set_tempo(130)").outcome == "error"
    assert fl.wire.edits == []


@pytest.mark.parametrize("call", ["fl.undo()", "fl.draft().__enter__()"])
@pytest.mark.parametrize("change", ["none", "another song", "reloaded script"])
def test_no_run_can_take_changes_back_whatever_song_fl_has_now(fl, songs, call, change):
    ok(fl, "fl.set_tempo(130)")
    fl.wire.hello = {"none": HELLO, "another song": OTHER_SONG, "reloaded script":
                     HELLO.model_copy(update={"controller_id": "4" * 32})}[change]
    result = fl.host.run(f"{call}\nfl.set_tempo(99)")
    assert result.outcome == "error" and "is not available" in result.traceback, result
    assert fl.wire.edits == [130] and fl.wire.bpm == 130


def test_the_same_song_is_proved_once(fl, songs):
    began = songs.now
    ok(fl, "fl.set_tempo(130)")
    proved = songs.now
    assert proved - began <= 1.5
    ok(fl, "fl.set_tempo(140)")
    ok(fl, "fl.set_tempo(150)")
    assert songs.now == proved and fl.wire.edits == [130, 140, 150]


# -- a reloaded controller script: a new controller beside the same Bridge -------

RELOADED = OTHER_SONG


def test_a_reloaded_script_leaves_the_song_and_the_next_runs_work_on_it(fl, songs):
    ok(fl, "fl.set_tempo(130)")
    fl.store.record_write(Target(pattern=1, channel=0), [], [], "replace", "live", 1)
    fl.session.live.empty.add(2)
    fl.session.record_clip(PlacedClip(pattern=1, name="P", bar=1, beats=4, track=1), 0)
    fl.wire.hello = RELOADED

    not_before_a_read(fl)
    assert ok(fl, "fl.set_tempo(140)") == "140.0"
    assert ok(fl, "fl.set_tempo(150)") == "150.0"
    # The reloaded script counts changes afresh, so nobody can say whether the notes were edited.
    assert fl.wire.edits == [130, 140, 150] and not fl.store.snapshot() and not fl.session.live.empty
    assert fl.session._placed, "the clips fl placed in this song were forgotten"


def test_a_song_nothing_proved_is_not_edited_after_another_load(fl, songs):
    """The session never saw the Bridge and the controller in one song, and the last heartbeat is all there is."""
    ok(fl, "fl.set_tempo(130)")
    fl.session._proven = None
    fl.wire.hello, songs.epoch = RELOADED, None
    result = fl.host.run("fl.set_tempo(140)")
    assert result.outcome == "error" and fl.wire.edits == [130], result
    songs.sleep(60)
    ok(fl, "fl.tempo")
    assert ok(fl, "fl.set_tempo(150)") == "150.0"


def test_a_silent_fl_with_another_songs_bridge_is_sent_nothing_more_in_the_run(fl, songs, monkeypatch):
    answer, sent = fl.wire.send_request, []

    def loads_another():
        def silent(op, args=None, kwargs=None, timeout=2.0):
            sent.append(op)
            raise control_plane_unavailable(op, timeout)

        songs.epoch = "b" * 32
        songs.tick()
        monkeypatch.setattr(fl.wire, "send_request", silent)

    after_a_read(fl, monkeypatch, loads_another)
    result = fl.host.run("fl.tempo\nfl.set_tempo(140)")
    assert "opened another song" in (result.traceback or "") and not sent, result
    monkeypatch.setattr(fl.wire, "send_request", answer)


def loads_again(fl, songs, monkeypatch, seconds: float, silent: bool = True) -> None:
    """FL runs its script and the song's Bridge, then loads for ``seconds``: it drops what it is asked or says it is
    loading, its Bridge does not tick, and it names a new controller at the end. Seen in FL 26.1.6 just after it started."""
    answer, epoch, done = fl.wire.send_request, songs.epoch, songs.now + seconds

    def send(op, args=None, kwargs=None, timeout=2.0):
        if songs.now < done and (silent or op != "ctl.hello"):
            songs.sleep(timeout)
            raise control_plane_unavailable(op, timeout)
        return answer(op, args, kwargs, timeout)

    def loaded():
        fl.wire.hello, songs.epoch = RELOADED, epoch

    monkeypatch.setattr(fl.wire, "send_request", send)
    songs.epoch, fl.wire.hello = None, LOADING
    songs.events.append((done, loaded))


@pytest.mark.parametrize("asked_after", [0, 5])  # the Bridge's last heartbeat still counts, or no longer does
@pytest.mark.parametrize("seconds", [7, 18])
@pytest.mark.parametrize("silent", [True, False])
def test_a_run_waits_for_fl_to_finish_loading(fl, songs, monkeypatch, silent, seconds, asked_after):
    ok(fl, "fl.set_tempo(130)")
    loads_again(fl, songs, monkeypatch, seconds, silent)
    songs.sleep(asked_after)
    ok(fl, "fl.tempo")
    assert ok(fl, "fl.set_tempo(140)") == "140.0"
    assert ok(fl, "fl.set_tempo(150)") == "150.0"
    assert fl.wire.edits == [130, 140, 150]
    assert not fl.session._is_left(fl.session._report()), "the open song's Bridge was taken for the last song's"


@pytest.mark.parametrize(("bridge_ticks", "least", "most"), [(True, 8, 9), (False, 30, 35)])
def test_a_silent_fl_is_waited_for_only_while_it_may_be_loading(fl, songs, monkeypatch, bridge_ticks, least, most):
    ok(fl, "fl.set_tempo(130)")
    epoch = songs.epoch
    loads_again(fl, songs, monkeypatch, 10_000)
    songs.epoch = epoch if bridge_ticks else None
    began = songs.now
    assert fl.session._song_changed_once_loaded() is None
    assert least <= songs.now - began <= most
    fl.session.link.stopped_answering = True  # already waited for once
    began = songs.now
    assert fl.session._song_changed_once_loaded() is None
    assert songs.now - began <= 9


@pytest.mark.parametrize("shift", [3600, -3600])
def test_setting_the_computers_clock_neither_cuts_nor_stretches_that_wait(fl, songs, monkeypatch, shift):
    ok(fl, "fl.set_tempo(130)")
    loads_again(fl, songs, monkeypatch, 10_000)
    songs.epoch, began = None, songs.now
    fl.session._clock = lambda: songs.now + (shift if songs.now > began + 2 else 0)
    assert fl.session._song_changed_once_loaded() is None
    assert 30 <= songs.now - began <= 35


def bound_only(fl, monkeypatch, songs, when=lambda op: None) -> None:
    """As in FL, a request for a load of the script that is gone is dropped. ``when`` sees each one arrive."""
    answer = fl.wire.send_request

    def send(op, args=None, kwargs=None, timeout=2.0):
        if op == "ctl.bound":
            when(args[2])
            if args[0] != fl.wire.hello.controller_id:
                songs.sleep(timeout)
                raise control_plane_unavailable(op, timeout)
        return answer(op, args, kwargs, timeout)

    monkeypatch.setattr(fl.wire, "send_request", send)


def once(ops, do):
    """``do`` it as the first request for one of ``ops`` arrives."""
    done = []

    def when(op):
        if op in ops and not done:
            done.append(op)
            do()

    return when


def after_a_read(fl, monkeypatch, do) -> None:
    """``do`` it as the next ``fl`` call that reads the song ends, before the run's next one."""
    was_read = fl.session.live.was_read

    def then():
        monkeypatch.setattr(fl.session.live, "was_read", was_read)
        was_read()
        do()

    monkeypatch.setattr(fl.session.live, "was_read", then)


def test_a_script_loaded_again_between_the_calls_of_a_run_costs_nothing(fl, songs, monkeypatch):
    """FL does this by itself about three seconds after its first start on a computer."""
    bound_only(fl, monkeypatch, songs)
    ok(fl, "fl.tempo")
    began = songs.now
    after_a_read(fl, monkeypatch, lambda: setattr(fl.wire, "hello", RELOADED))
    assert ok(fl, "fl.set_tempo(130)\nfl.tempo\nfl.tempo\nfl.set_tempo(140)\nfl.tempo") == "140.0"
    assert fl.wire.edits == [130, 140] and songs.now - began < 2, "a call was sent to the load that is gone"


def test_a_read_that_fls_script_missed_as_it_was_loaded_again_is_asked_again(fl, songs, monkeypatch):
    reads = ("mixer.getCurrentTempo", "state.undo_probe")
    bound_only(fl, monkeypatch, songs, once(reads, lambda: setattr(fl.wire, "hello", RELOADED)))
    assert ok(fl, "print(fl.tempo)\nfl.set_tempo(140)") == "140.0"
    assert fl.wire.edits == [140]


def test_an_edit_that_fls_script_may_have_missed_is_not_sent_again(fl, songs, monkeypatch):
    sent = []

    def when(op):
        if op == "mixer.setCurrentTempo":
            sent.append(op)
            fl.wire.hello = RELOADED

    bound_only(fl, monkeypatch, songs, when)
    result = fl.host.run("fl.set_tempo(130)")
    assert result.outcome == "error" and "another song" not in result.traceback and len(sent) == 1, result


def test_the_script_loaded_again_just_before_an_edit_is_sent_gets_that_edit(fl, songs, monkeypatch):
    ok(fl, "fl.tempo")
    look = fl.session._require_write_host

    def loaded_again(action):
        fl.wire.hello = RELOADED
        look(action)

    monkeypatch.setattr(fl.session, "_require_write_host", loaded_again)
    bound_only(fl, monkeypatch, songs)
    assert ok(fl, "fl.set_tempo(130)") == "130.0"
    assert fl.wire.edits == [130]


def first_start(fl, songs, monkeypatch, loads) -> list[float]:
    """FL loads its script at each of ``loads``, and every load after the first is a new controller in the same
    song. Returns when it was sent each tempo."""
    ids, sent = ["1" * 32, RELOADED.controller_id, "9" * 32], []

    def hello():
        load = max(n for n, at in enumerate(loads) if at <= songs.now)
        return HELLO.model_copy(update={"controller_id": ids[load], "loaded_for": songs.now - loads[load]})

    monkeypatch.setattr(type(fl.wire), "hello", property(lambda _: hello(), lambda *_: None), raising=False)
    fl.session.link._sleep = songs.sleep
    bound_only(fl, monkeypatch, songs, lambda op: sent.append(songs.now) if op == "mixer.setCurrentTempo" else None)
    return sent


@pytest.mark.parametrize("again_after", [1.0, SETTLED_SECONDS - 0.1])
def test_an_edit_waits_until_fl_is_past_loading_its_script_twice(fl, songs, monkeypatch, again_after):
    """FL's first start on a computer. It drops an edit sent just before the second load."""
    began = songs.now
    sent = first_start(fl, songs, monkeypatch, [began, began + again_after])
    assert ok(fl, "fl.tempo\nfl.set_tempo(130)\nfl.set_tempo(131)") == "131.0"
    assert fl.wire.edits == [130, 131]
    assert all(at >= began + again_after + SETTLED_SECONDS for at in sent)


def test_only_an_edit_waits_and_only_just_after_fl_loaded_its_script(fl, songs, monkeypatch):
    began = songs.now
    sent = first_start(fl, songs, monkeypatch, [began])
    ok(fl, "fl.tempo")
    assert songs.now < began + SETTLED_SECONDS, "a read waited"
    ok(fl, "fl.set_tempo(130)")
    assert sent == [began + SETTLED_SECONDS]
    ok(fl, "fl.set_tempo(131)")
    assert sent == [began + SETTLED_SECONDS] * 2, "a later edit waited"


@pytest.mark.parametrize("bridge", ["another", "none", "stopped"])
def test_a_song_loaded_during_a_run_is_not_taken_for_the_script_loaded_again(fl, songs, bridge):
    """The new controller looks the same in both. Only the Bridge of the run's own song tells them apart."""
    if bridge == "none":
        songs.path.unlink()
        songs.epoch = None
    ok(fl, "fl.tempo")

    def switch():
        fl.wire.hello, songs.epoch = RELOADED, "b" * 32 if bridge == "another" else None

    fl.wire.after_edit = switch
    result = fl.host.run(
        "for bpm in (130, 140, 150):\n"
        "    try:\n"
        "        fl.set_tempo(bpm)\n"
        "    except Exception as exc:\n"
        "        print(exc)\n"
        "try:\n"
        "    fl.tempo\n"
        "except Exception as exc:\n"
        "    print(exc)"
    )
    assert result.stdout.count("opened another song") == 4 and fl.wire.edits == [130], result


@pytest.mark.parametrize("changed", [{}, {"history_pos": 5, "history_count": 5}, {"edits": 1, "outside": 1}],
                         ids=["unchanged", "before the new load looked", "undone and drawn since"])
def test_a_change_by_hand_as_the_script_is_loaded_again_stops_the_run(fl, songs, monkeypatch, changed):
    """The new load counts changes from zero, but FL's own undo history goes on. An undo and a new edit can bring
    that back to where it was, and then only the new load's count shows them."""
    said = {"history_pos": 4, "history_count": 4, "history_last": 0, "edits": 3, "outside": 2, "clean": False,
            "saves": None}
    fl.wire.handlers["state.undo_probe"] = lambda _: dict(said)

    def loaded_again():
        fl.wire.hello = RELOADED
        said.update({"edits": 0, "outside": 0} | changed)

    after_a_read(fl, monkeypatch, loaded_again)
    result = fl.host.run("fl.set_tempo(130)\nfl.tempo\nfl.set_tempo(140)")
    assert fl.wire.edits == ([130] if changed else [130, 140]), result
    assert ("fl has no record of making that change" in (result.traceback or "")) == bool(changed)


@pytest.mark.parametrize("new_bridge_reports", [True, False])
def test_a_song_reopened_beside_the_last_heartbeat_is_refused_once(fl, songs, new_bridge_reports):
    ok(fl, "fl.set_tempo(130)")
    fl.store.record_write(Target(pattern=1, channel=0), [], [], "replace", "live", 1)
    fl.wire.hello, songs.epoch = RELOADED, None  # the last Bridge's heartbeat stays, never stamped again
    if new_bridge_reports:  # after this run was asked for
        songs.events.append((songs.now + 1, lambda: setattr(songs, "epoch", "b" * 32)))
    result = fl.host.run(
        "for bpm in (140, 141):\n"
        "    try:\n"
        "        fl.set_tempo(bpm)\n"
        "    except Exception:\n"
        "        print('refused')"
    )
    assert result.stdout == "refused\nrefused\n" and fl.wire.edits == [130], result
    songs.epoch = "b" * 32  # the reopened song's Bridge
    songs.sleep(60)
    ok(fl, "fl.tempo")
    assert ok(fl, "fl.set_tempo(150)") == "150.0"
    assert ok(fl, "fl.set_tempo(160)") == "160.0"
    assert fl.wire.edits == [130, 150, 160] and not fl.store.snapshot()


@pytest.mark.parametrize("new_bridge_reports", [True, False])
def test_a_song_loaded_once_the_reload_is_proved_gets_nothing_and_the_next_run_starts_clean(
        fl, songs, monkeypatch, new_bridge_reports):
    ok(fl, "fl.set_tempo(130)")
    fl.store.record_write(Target(pattern=1, channel=0), [], [], "replace", "live", 1)
    confirm = fl.session.confirm_song

    def proved_then_loaded_again(epoch, hello):
        confirm(epoch, hello)
        monkeypatch.setattr(fl.session, "confirm_song", confirm)
        fl.wire.hello, songs.epoch = OTHER_FL.model_copy(update={"fl_pid": HELLO.fl_pid}), None
        if new_bridge_reports:
            songs.events.append((songs.now + 1, lambda: setattr(songs, "epoch", "c" * 32)))

    monkeypatch.setattr(fl.session, "confirm_song", proved_then_loaded_again)
    fl.wire.hello = RELOADED

    result = fl.host.run("fl.set_tempo(140)")

    assert result.outcome == "error" and fl.wire.edits == [130], result
    songs.sleep(60)  # a new Bridge has reported by now, or the song has none
    assert ok(fl, "fl.tempo") and fl.wire.edits == [130] and not fl.store.snapshot()
    assert ok(fl, "fl.set_tempo(150)") == "150.0"
