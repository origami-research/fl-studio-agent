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
from fl_mcp.session import attach
from fl_mcp.session import detect as detect_mod
from fl_mcp.session import link as link_mod
from fl_mcp.session import state as state_mod

pytestmark = pytest.mark.usefixtures("known_install")


class OpenSong(FakeControl):
    """FL with one song open: its Master effects, and a Bridge that ticks once it is loaded."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(hello=HELLO, handlers={"state.mixer": lambda _: self.mixer()})
        self.now = 1000.0
        self.master = ["Emphasizer"]
        self.ignored = 0  # sends FL drops, as it does while a song is loading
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
        if self.ignored:
            self.ignored -= 1
            return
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


def test_a_send_fl_ignored_while_loading_is_repeated(fl):
    fl.song.ignored = 1
    attach.ensure_bridge(fl.session)
    assert len(fl.song.sent) == 2 and fl.song.master.count(BRIDGE_NAME) == 1


def test_fl_that_never_takes_it_is_reported_after_a_few_sends(fl):
    fl.song.ignored = 99
    with pytest.raises(errors.ToolError, match="did not connect"):
        attach.ensure_bridge(fl.session)
    assert len(fl.song.sent) == attach.SENDS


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


def test_a_song_opened_after_the_send_never_gets_a_second_one(fl, monkeypatch):
    fl.song.ignored = 99
    real = fl.song.open

    def open_then_switch(app, preset):
        real(app, preset)
        fl.song.hello = HELLO.model_copy(update={"controller_id": "2" * 32})

    monkeypatch.setattr(attach, "open_in_fl", open_then_switch)
    with pytest.raises(errors.ToolError):
        attach.ensure_bridge(fl.session)
    assert len(fl.song.sent) == 1


@pytest.mark.parametrize(("running", "says"), [([HELLO.fl_pid, 999], "More than one FL Studio"), ([], "did not connect")])
def test_nothing_is_sent_unless_the_song_is_in_the_only_fl(fl, monkeypatch, running, says):
    monkeypatch.setattr(attach, "fl_pids", lambda: running)
    with pytest.raises(errors.ToolError, match=says):
        attach.ensure_bridge(fl.session)
    assert fl.song.sent == []


def test_another_fls_bridge_is_not_taken_for_the_one_just_added(fl):
    fl.song.ignored = 99
    stamp = fl.song.stamp

    def another(epoch="d" * 32):
        stamp(epoch)
        text = fl.song.heartbeat.read_text(encoding="utf-8")
        fl.song.heartbeat.write_text(text.replace(f"pid={HELLO.fl_pid}", "pid=999"), encoding="utf-8")

    fl.song.stamp, fl.song.ticks = another, True
    with pytest.raises(errors.ToolError, match="did not connect"):
        attach.ensure_bridge(fl.session)
    assert len(fl.song.sent) == attach.SENDS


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


def test_a_removed_bridge_is_put_back_and_the_session_binds_the_new_one(fl):
    with fl.session._write_guard("write_notes", bridge=True):
        pass
    fl.song.master.remove(BRIDGE_NAME)
    fl.song.ticks = False
    fl.song.now += 60
    fl.song.stamp = lambda epoch="c" * 32: OpenSong.stamp(fl.song, epoch)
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


@pytest.mark.parametrize("prior_sends", [0, 1])
def test_each_send_rechecks_the_pid_even_if_the_process_list_is_unchanged(fl, monkeypatch, prior_sends):
    monkeypatch.setenv("FL_APP", str(fl.app))
    fl.song.ignored = 1
    other = fl.app.with_name("FL Studio 2026.app")
    probes = iter([fl.app] * (prior_sends + 1))
    monkeypatch.setattr(attach, "running_fl_app", lambda pid: next(probes, other))
    with pytest.raises(errors.ToolError, match="FL_APP"):
        attach.ensure_bridge(fl.session)
    assert len(fl.song.sent) == prior_sends
    assert fl.song.master == ["Emphasizer"]
