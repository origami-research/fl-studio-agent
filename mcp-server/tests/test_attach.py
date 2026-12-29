"""The Bridge goes into whatever song FL has open, once, without the producer doing anything."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from session_fakes import HELLO, FakeControl, mailbox, make_session

from fl_mcp import errors
from fl_mcp.core.carriers import spool as spool_mod
from fl_mcp.fl import process
from fl_mcp.fl.paths import BRIDGE_NAME, bridge_binary_name, bridge_plugin_dir
from fl_mcp.schemas import BRIDGE_PROTO
from fl_mcp.session import attach, editor
from fl_mcp.session import detect as detect_mod
from fl_mcp.session import link as link_mod
from fl_mcp.session import state as state_mod

pytestmark = pytest.mark.usefixtures("known_install")


class OpenSong(FakeControl):
    """FL with one song open: its Master effects, and a Bridge that ticks once it is loaded."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(hello=HELLO, handlers={"state.mixer": lambda _: self.mixer()})
        self.now, self.started = 1000.0, 500.0  # the clock, and when this FL Studio started
        self.master = ["Emphasizer"]
        self.held_up = False  # FL does nothing with a preset it is handed, or not yet
        self.loads_silently = False  # in the mixer, held up by a window
        self.sent: list[tuple[Path, Path]] = []
        self.heartbeat = mailbox(tmp_path, HELLO.fl_pid) / detect_mod.BRIDGE_HEARTBEAT_FILE
        self.ticks = False

    def target_pid(self) -> int | None:
        return self.hello.fl_pid if self.hello else None

    def mixer(self):
        return [{"idx": 0, "effects": [[slot, name] for slot, name in enumerate(self.master)]}]

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.ticks:
            self.stamp()

    def stamp(self, epoch: str = "b" * 32) -> None:
        self.heartbeat.write_text(
            f"pid={HELLO.fl_pid}\ninstances=1\nproject_epoch={epoch}\nunix_time={int(self.now)}\n"
            f"proto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\n",
            encoding="utf-8",
        )

    def open(self, app: Path, preset: Path) -> None:
        self.sent.append((app, preset))
        assert preset.read_bytes() == attach.PRESET
        if not self.held_up:
            self.adds()

    def adds(self) -> None:
        self.master.append(BRIDGE_NAME)
        self.ticks = not self.loads_silently


@pytest.fixture
def fl(tmp_path, monkeypatch):
    song = OpenSong(tmp_path)
    app = tmp_path / "FL Studio 2025.app"
    library = bridge_plugin_dir(app) / bridge_binary_name()
    library.parent.mkdir(parents=True)
    library.touch()
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [tmp_path])
    monkeypatch.setattr(attach, "app_data_root", lambda: tmp_path / "data")
    monkeypatch.setattr(attach, "running_fl_app", lambda pid: app)
    monkeypatch.setattr(attach, "open_in_fl", song.open)
    monkeypatch.setattr(attach, "fl_pids", lambda: [HELLO.fl_pid])
    monkeypatch.setattr(editor, "process_started", lambda pid: song.started)
    session, _ = make_session(control=song, clock=lambda: song.now, sleep=song.sleep)
    session.link.hello(force=True)
    return SimpleNamespace(song=song, session=session, app=app, library=library)


def test_a_song_without_the_bridge_gets_one_from_the_fl_that_is_running(fl):
    attach.ensure_bridge(fl.session)
    assert fl.song.master == ["Emphasizer", BRIDGE_NAME]
    assert [app for app, _ in fl.song.sent] == [fl.app]
    attach.ensure_bridge(fl.session)
    assert len(fl.song.sent) == 1


def test_the_last_songs_heartbeat_does_not_hide_a_missing_bridge(fl):
    fl.song.stamp(epoch="a" * 32)
    fl.song.now += attach.TICKING_SECONDS + 1  # still "live" by the ten-second rule
    attach.ensure_bridge(fl.session)
    assert len(fl.song.sent) == 1


def edits(fl) -> None:
    with fl.session._write_guard("write_notes", bridge=True):
        pass


def refused(fl) -> errors.ToolError:
    with pytest.raises(errors.ToolError, match="has not shown it yet") as said:
        edits(fl)
    assert (said.value.refused, said.value.retryable) == ("editor_unknown", False)
    return said.value


def test_a_preset_fl_has_not_taken_is_never_sent_again_however_long_it_takes(fl):
    """FL can still take it, so a second one could add a second Bridge, and an edit could land beside it."""
    fl.song.held_up = True
    for wait in (0, 60, 24 * 3600):
        fl.song.now += wait
        refused(fl)
    assert len(fl.song.sent) == 1 and fl.song.master == ["Emphasizer"]
    fl.song.adds()
    fl.song.stamp()
    edits(fl)
    assert len(fl.song.sent) == 1 and fl.song.master == ["Emphasizer", BRIDGE_NAME]
    assert editor.BridgeSent.of(HELLO.fl_pid) is None


def test_fl_opened_again_with_the_same_process_id_gets_a_bridge_of_its_own(fl):
    fl.song.held_up = True
    refused(fl)
    fl.song.held_up, fl.song.started = False, fl.song.started + 60
    edits(fl)
    assert len(fl.song.sent) == 2 and fl.song.master.count(BRIDGE_NAME) == 1


def test_a_preset_the_computer_never_handed_over_is_not_waited_for(fl, monkeypatch):
    def fails(*_):
        raise OSError("no such app")

    monkeypatch.setattr(attach, "open_in_fl", fails)
    with pytest.raises(errors.ToolError, match="did not connect"):
        edits(fl)
    assert editor.BridgeSent.of(HELLO.fl_pid) is None
    monkeypatch.setattr(attach, "open_in_fl", fl.song.open)
    edits(fl)
    assert len(fl.song.sent) == 1


def test_a_bridge_that_is_loaded_but_silent_is_never_added_twice(fl):
    fl.song.loads_silently = True
    attach.ensure_bridge(fl.session)
    with pytest.raises(errors.ToolError, match="not answering"):
        attach.ensure_bridge(fl.session)
    assert fl.song.master.count(BRIDGE_NAME) == 1 and len(fl.song.sent) == 1


def test_a_bridge_another_client_added_meanwhile_is_used(fl, monkeypatch):
    def claim(_lease) -> bool:
        fl.song.master.append(BRIDGE_NAME)
        return True

    monkeypatch.setattr(attach, "claim", claim)
    attach.ensure_bridge(fl.session)
    assert fl.song.sent == []


@pytest.mark.parametrize("has_its_own", [False, True])
def test_a_song_opened_after_the_send_shows_nothing_about_it(fl, monkeypatch, has_its_own):
    """FL could still add it, now to this song. Its own Bridge is not the one that was sent."""
    fl.song.held_up = True
    real = fl.song.open

    def open_then_switch(app, preset):
        real(app, preset)
        fl.song.hello = HELLO.model_copy(update={"controller_id": "2" * 32})
        if has_its_own:
            fl.song.adds()

    monkeypatch.setattr(attach, "open_in_fl", open_then_switch)
    refused(fl)
    assert len(fl.song.sent) == 1 and editor.BridgeSent.of(HELLO.fl_pid) is not None


@pytest.mark.parametrize(("running", "says"), [([HELLO.fl_pid, 999], "More than one FL Studio"), ([], "did not connect")])
def test_nothing_is_sent_unless_the_song_is_in_the_only_fl(fl, monkeypatch, running, says):
    monkeypatch.setattr(attach, "fl_pids", lambda: running)
    with pytest.raises(errors.ToolError, match=says):
        attach.ensure_bridge(fl.session)
    assert fl.song.sent == []


def test_another_fls_bridge_is_not_taken_for_the_one_just_added(fl):
    fl.song.held_up = True
    stamp = fl.song.stamp

    def another(epoch="d" * 32):
        stamp(epoch)
        text = fl.song.heartbeat.read_text(encoding="utf-8")
        fl.song.heartbeat.write_text(text.replace(f"pid={HELLO.fl_pid}", "pid=999"), encoding="utf-8")

    fl.song.stamp, fl.song.ticks = another, True
    refused(fl)
    assert len(fl.song.sent) == 1


def test_a_full_master_is_left_alone(fl):
    fl.song.master = ["Fruity Limiter"] * 10
    with pytest.raises(errors.ToolError, match="All 10 effect slots"):
        attach.ensure_bridge(fl.session)
    assert fl.song.sent == []


def test_fl_without_the_plugin_is_never_asked_to_load_it(fl):
    fl.library.unlink()
    with pytest.raises(errors.ToolError, match="not installed in the FL Studio that is open"):
        attach.ensure_bridge(fl.session)
    assert fl.song.sent == []


def test_the_first_edit_adds_it_before_the_first_look_at_fl(fl, monkeypatch):
    order = []
    monkeypatch.setattr(fl.session.live, "look", lambda: order.append("look"))
    monkeypatch.setattr(attach, "open_in_fl", lambda *args: (order.append("bridge"), fl.song.open(*args)))
    with fl.session._write_guard("write_notes", bridge=True):
        assert fl.session.transport.project_epoch == "b" * 32
    assert order[-2:] == ["bridge", "look"]


def reads(fl) -> None:
    """A run in which the model reads the song. The next one begins."""
    fl.session.live.begin_run()
    fl.session.live.will_read()
    fl.session.live.was_read()
    fl.session.live.begin_run()


@pytest.fixture
def counts(fl):
    """What FL's script counts. The computer hands over the Bridge, so that is a change by hand to it."""
    said = {"outside": 0, "edits": 0}
    fl.song.handlers["state.undo_probe"] = lambda _: said
    return said


def by_hand(counts) -> None:
    counts.update({name: n + 1 for name, n in counts.items()})


@pytest.mark.parametrize("in_message", [False, True])
def test_for_an_edit_on_an_old_read_no_bridge_is_added(fl, counts, in_message):
    reads(fl)
    if in_message:
        fl.session.live.begin_message()
        fl.session.live.begin_run(in_message=True)
    by_hand(counts)
    with pytest.raises(errors.ToolError, match="write_notes was not run") as said:
        edits(fl)
    assert said.value.refused == "song_changed"
    assert fl.song.sent == [] and editor.BridgeSent.of(HELLO.fl_pid) is None and fl.session.sent == 0
    assert fl.song.master == ["Emphasizer"]


@pytest.mark.parametrize("meanwhile", [False, True], ids=["only the Bridge", "a change of the user's too"])
@pytest.mark.parametrize("in_message", [False, True])
def test_after_the_bridge_is_added_the_song_has_to_be_read_before_the_edit(fl, counts, monkeypatch, in_message, meanwhile):
    """FL counts the Bridge as a change by hand, so one the user makes while it is added cannot be told from it."""
    def adds(app, preset):
        fl.song.open(app, preset)
        by_hand(counts)
        if meanwhile:
            by_hand(counts)

    monkeypatch.setattr(attach, "open_in_fl", adds)
    reads(fl)
    if in_message:
        fl.session.live.begin_message()
        fl.session.live.begin_run(in_message=True)
    ran = []
    for _ in range(2):  # reading nothing in between, the next try is refused as well
        with (
            pytest.raises(errors.ToolError, match="The song is not as fl last showed it") as said,
            fl.session._write_guard("write_notes", bridge=True),
        ):
            ran.append(1)
        assert said.value.refused == "song_changed"
        fl.session.live.begin_run(in_message=in_message)
    assert ran == [] and len(fl.song.sent) == fl.session.sent == 1
    fl.session.live.will_read()
    fl.session.live.was_read()
    fl.session.live.begin_run(in_message=in_message)
    edits(fl)
    assert len(fl.song.sent) == 1
    assert fl.session.live.changed_in_message() is None  # nothing says that the user changed it, or did not


def test_a_client_that_has_seen_nothing_yet_gets_the_bridge_and_its_edit(fl, counts, monkeypatch):
    monkeypatch.setattr(attach, "open_in_fl", lambda *given: (fl.song.open(*given), by_hand(counts)))
    edits(fl)
    assert len(fl.song.sent) == 1


def test_doctor_does_not_forget_a_bridge_sent_while_it_looked_for_the_one_before(fl, monkeypatch):
    """Doctor has seen that the first one is in the song. Before it says so, another engine sees that too, the user
    takes it out, and the other engine sends one of its own and dies."""
    pid, song = HELLO.fl_pid, fl.song
    monkeypatch.setattr(state_mod, "known_fl_pids", lambda: [pid])
    other, _ = make_session(control=song, clock=lambda: song.now, sleep=song.sleep)
    other.link.hello(force=True)
    editor.BridgeSent(song=HELLO.controller_id).note(pid)
    song.adds()
    shown, newer = attach.in_open_song, []

    def looks(session):
        said = shown(session)
        if not newer:
            newer.append(None)
            other.take_control("write_notes")
            song.master.remove(BRIDGE_NAME)
            song.ticks, song.held_up = False, True
            song.now += 60
            with pytest.raises(errors.ToolError, match="has not shown it yet"):
                attach.ensure_bridge(other)
            newer[0] = editor.BridgeSent.of(pid)
            other.editor.release()
        return said

    monkeypatch.setattr(attach, "in_open_song", looks)
    for _ in range(2):
        assert state_mod.editor_report(fl.session).state == "unknown"
        assert newer[0] is not None and editor.BridgeSent.of(pid) == newer[0]
        refused(fl)
        fl.session.hand_back()
    assert len(song.sent) == 1
    song.adds()
    song.stamp()
    assert state_mod.editor_report(fl.session).state == "idle"
    edits(fl)
    assert len(song.sent) == 1 and song.master.count(BRIDGE_NAME) == 1


def test_a_removed_bridge_is_put_back_and_the_session_binds_the_new_one(fl):
    with fl.session._write_guard("write_notes", bridge=True):
        pass
    fl.song.master.remove(BRIDGE_NAME)
    fl.song.ticks = False
    fl.song.now += 60
    fl.song.stamp = lambda epoch="c" * 32: OpenSong.stamp(fl.song, epoch)
    with (
        pytest.raises(errors.ToolError, match="set_mixer_levels was not run"),  # it saw the song before that
        fl.session._write_guard("set_mixer_levels"),
    ):
        pytest.fail("ran")
    reads(fl)
    with fl.session._write_guard("set_mixer_levels"):
        assert fl.session.transport.project_epoch == "c" * 32


def test_connect_answers_soon_while_a_window_blocks_the_controller(fl, monkeypatch):
    """FL's welcome window silences the controller until it is closed. Copilot stops a check after 45 s."""
    monkeypatch.setattr(link_mod, "known_fl_pids", lambda: [413, 414])
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)
    silent = OpenSong(fl.app.parent)
    silent.hello = None
    session, _ = make_session(
        control=silent, clock=lambda: silent.now, monotonic=lambda: silent.now, sleep=silent.sleep
    )
    began = silent.now
    report = session.connect()
    assert silent.now - began < 20
    assert not report.control_plane.connected
    assert "welcome screen" in report.control_plane.fix
    assert silent.sent == []


def test_doctor_reads_the_mixer_before_calling_a_bridge_stalled(fl, monkeypatch):
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [fl.song.heartbeat.parent.parent])
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: True)
    fl.song.stamp()
    fl.song.now += 60
    assert state_mod.doctor(fl.session, clock=lambda: fl.song.now).note_plane.fault == "bridge_unloaded"
    fl.song.master.append(BRIDGE_NAME)
    assert state_mod.doctor(fl.session, clock=lambda: fl.song.now).note_plane.fault == "bridge_stalled"
    assert fl.song.sent == []  # a report changes nothing


@pytest.mark.parametrize(
    ("platform", "command"),
    [
        ("win32", ["/fl/FL.app", "/x/b.fst"]),
        ("darwin", ["open", "-g", "-a", "/fl/FL.app", "/x/b.fst"]),
    ],
)
def test_a_file_goes_to_the_running_fl_without_a_shell(monkeypatch, platform, command):
    ran = []
    monkeypatch.setattr(process.sys, "platform", platform)
    monkeypatch.setattr(process.subprocess, "Popen", lambda argv, **_: ran.append(argv))
    process.open_in_fl(Path("/fl/FL.app"), Path("/x/b.fst"))
    assert ran == [command]


def test_connect_checks_the_running_app_before_adding_and_recovers_on_the_right_pin(fl, monkeypatch):
    other = fl.app.with_name("FL Studio 2026.app")
    monkeypatch.setenv("FL_APP", str(other))
    monkeypatch.setattr(state_mod, "running_fl_app", lambda pid: fl.app)
    monkeypatch.setattr(state_mod, "fl_process_running", lambda: True)
    monkeypatch.setattr(state_mod, "pid_alive", lambda pid: True)
    report = fl.session.connect()
    assert report.status == "not_ready" and report.control_plane.fault == "another_fl"
    assert fl.song.sent == [] and fl.song.master == ["Emphasizer"]
    monkeypatch.setenv("FL_APP", str(fl.app))
    assert fl.session.connect().status == "ok"
    assert len(fl.song.sent) == 1 and fl.song.master == ["Emphasizer", BRIDGE_NAME]


def test_the_send_rechecks_the_pid_even_if_the_process_list_is_unchanged(fl, monkeypatch):
    monkeypatch.setenv("FL_APP", str(fl.app))
    other = fl.app.with_name("FL Studio 2026.app")
    probes = iter([fl.app])
    monkeypatch.setattr(attach, "running_fl_app", lambda pid: next(probes, other))
    with pytest.raises(errors.ToolError, match="FL_APP"):
        attach.ensure_bridge(fl.session)
    assert fl.song.sent == [] and editor.BridgeSent.of(HELLO.fl_pid) is None
    assert fl.song.master == ["Emphasizer"]
