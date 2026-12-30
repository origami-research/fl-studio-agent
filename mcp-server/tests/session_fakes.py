"""Shared doubles for the session suite (split along the package seams).

The wire and store are injected fakes (their real implementations are other
lanes' work); the spool is the real one where the protocol matters.

Fixtures (the spool isolation) live in the test modules that use them -
importing fixtures trips F811 when they appear as parameters.
"""

from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from flpkit import codec
from flpkit.formats.notes import NotesFormat

from fl_mcp import errors, flp
from fl_mcp.contract import FLLicense
from fl_mcp.controller_version import CONTROLLER_BUILD, CONTROLLER_PROTOCOL_VERSION
from fl_mcp.core import shared_file
from fl_mcp.core.carriers import spool as spool_mod
from fl_mcp.core.carriers.spool import SpoolCarrier
from fl_mcp.core.transport import Transport
from fl_mcp.platform import Platform
from fl_mcp.schemas import (
    BRIDGE_PROTO,
    ControlResponse,
    HelloEvent,
    Note,
    NoteDelta,
    PluginParamModel,
    RenderSpan,
    SpoolCommand,
    SpoolResponse,
    Target,
)
from fl_mcp.session import FLSession
from fl_mcp.session import detect as detect_mod
from fl_mcp.session.link import ControlLink
from fl_mcp.store import Store


def bars(ppq: int, per_bar: float = 4) -> dict[str, Callable[[list[Any]], Any]]:
    """FL's bar length and song ruler (bar:step:tick) with no signature markers."""
    def hint(args):
        bar, within = divmod(args[1], round(per_bar * ppq))
        step, rest = divmod(within, ppq // 4)
        return f"{bar + 1:02}:{step + 1:02}:{rest:02}"

    return {"general.getRecPPB": lambda args: round(per_bar * ppq), "arrangement.currentTimeHint": hint}


def arrangement(
    *, loop_mode: int = 0, tempo_bpm: float = 130.0, song_last_tick: int = 1535, pattern: int = 1, steps: int = 16
) -> dict[str, Callable[[list[Any]], Any]]:
    """FL's live arrangement as the controller answers it, in the units measured
    on FL 2026 (see controls.py): the playlist's last tick, the selected
    pattern's length in 16th steps, tempo as BPM x 1000."""
    return {
        "transport.getLoopMode": lambda args: loop_mode,
        "mixer.getCurrentTempo": lambda args: round(tempo_bpm * 1000),
        "general.getRecPPQ": lambda args: 96,
        **bars(96),
        "transport.getSongLength": lambda args: song_last_tick if args == [2] else None,
        "patterns.patternNumber": lambda args: pattern,
        "patterns.getPatternLength": lambda args: steps if args == [pattern] else None,
    }


# What a render of the template's four-bar pattern at 130 BPM reports.
# The engine's earlier five-channel session template (808 Kick, 808 Clap, 808 HiHat, 808 Snare,
# FLEX Bass; PPQ 96): a fixed project for tests of engine behaviour, which must not change when
# the packaged palette does (test_template covers the packaged one).
FIVE_CHANNEL_PROJECT = Path(__file__).parent / "fixtures" / "five-channel-session.flp"

RENDER_SPAN = RenderSpan(
    source="pattern",
    pattern=1,
    bars=4,
    beats=16.0,
    tempo_bpm=130.0,
    seconds=16 * 60 / 130,
)
HELLO = HelloEvent(
    script_ver=CONTROLLER_PROTOCOL_VERSION, script_build=CONTROLLER_BUILD, fl_ver="2026", ppq=96,
    fl_version=(26, 1, 5, 5384), controller_id="1" * 32, fl_pid=413,
)
TEMPLATE_CHANNELS = ("808 Kick", "808 Clap", "808 HiHat", "808 Snare", "FLEX Bass")


def snapshot_answer(names: Sequence[str]) -> dict[str, Any]:
    """FL's ``state.snapshot`` answer for channels named ``names``, in the
    controller's own shape: the live names every channel lookup reads."""
    return {
        "ppq": 96,
        "tempo": 120_000,
        "playing": False,
        "current_pattern": 1,
        "channels": [
            {"idx": i, "name": name, "vol": 0.78, "pan": 0.0, "muted": False, "target_mixer_track": i + 1}
            for i, name in enumerate(names)
        ],
        "mixer": [],
    }
TARGET = Target(pattern=1, channel=0)
NOTES = [Note(key=60, start=0, length=1)]


def rewrites(song: Path) -> Callable[[list[Any]], None]:
    """FL's save of the open song into ``song``, as a ``ctl.save`` handler."""
    def save(_: list[Any]) -> None:
        before = song.stat().st_mtime_ns if song.exists() else 0
        song.touch()
        stamp = max(time.time_ns(), before + 1000)  # Linux can stamp a file some ms before the clock's time
        os.utime(song, ns=(stamp, stamp))

    return save


# Composite controller reads, with the FL module and functions each one calls.
_COMPOSITES = {
    "state.plugin_params": ("plugins", ("getParamCount", "getParamName", "getParamValue", "getParamValueString")),
    "state.patterns": ("patterns", ("patternCount", "patternMax", "patternNumber", "isPatternDefault",
                                    "getPatternName", "getPatternLength")),
}


class FakeControl:
    """The MidiControl surface the session consumes, with scripted answers."""

    announces_hello = False

    def __init__(
        self,
        hello: HelloEvent | None = None,
        handlers: dict[str, Any] | None = None,
        dropped: int = 0,
    ) -> None:
        self.hello = hello
        self.pid = 413  # the FL process it addresses
        self.handlers = handlers or {}
        self.dropped_frames = dropped
        self.calls: list[tuple[str, list[Any]]] = []
        self.frames: list[str] = []
        self.closed = False
        self.bridge: FakeSpool | None = None  # the Bridge in the song FL has open
        self.saves = 0  # of that song, since FL opened it
        self.changed = False  # whether it has something its file lacks
        self.song: Path | None = None  # its file
        self.editing: dict[str | None, str | None] = {}  # by load of the script: the hold whose edits it runs
        self.asked_with: str | None = None  # the hold of the request it now answers

    def close(self) -> None:
        self.closed = True

    def await_hello(self, timeout: float = 5.0) -> HelloEvent:
        if self.hello is None:
            raise errors.control_plane_unavailable("hello", timeout)
        return self.hello

    def announced_controller(self, pid: int) -> str | None:
        # OnInit and every successful OnProjectLoad announce the load on these open ports.
        return self.hello.controller_id if self.hello and self.hello.fl_pid == pid else None

    def target_pid(self) -> int:
        return self.pid

    def hold(self, pid: int) -> None:
        pass

    def send_request(
        self,
        op: str,
        args: list[Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        timeout: float = 2.0,
    ) -> ControlResponse:
        self.frames.append(op)
        if op == "ctl.hello" and op not in self.handlers:
            hello = self.await_hello()
            now = {"hold": self.editing.get(hello.controller_id)}
            return ControlResponse(id=0, ok=True, ret=hello.model_dump(mode="json") | now)
        if op == "ctl.bound":
            assert args
            if self.hello is None or args[0] != self.hello.controller_id:
                raise errors.control_plane_unavailable(op, timeout)
            song, self.asked_with, op, args = args
            if op == "ctl.hold":
                return self._set_hold(song, args)
            if self.asked_with is None or self.asked_with != self.editing.get(song):
                from fl_mcp.fl_scripts import device_FLMCP as flmcp

                if not (op in (*flmcp.QUESTIONS, "ping") or op.startswith("state.") or flmcp.READS.match(op)):
                    return ControlResponse(id=0, ok=False, err=flmcp.NOT_THE_EDITOR)
        if op == "state.mixer" and op not in self.handlers:  # the open song holds the Bridge (attach.py's one read)
            return ControlResponse(id=len(self.calls), ok=True, ret=[{"idx": 0, "effects": [[8, "FL MCP Bridge"]]}])
        if op != "state.undo_probe":  # read around every write; not one of the calls under test
            self.calls.append((op, args or []))
        if op == "ping" and "ping" not in self.handlers:
            # Like the real controller: ping answers whenever the wire is alive,
            # which for the fake means "whenever a hello was scripted".
            return ControlResponse(
                id=len(self.calls), ok=self.hello is not None, err=None if self.hello else "dead wire"
            )
        if op in ("ctl.edit", "state.saved") and op not in self.handlers:
            return self._script(op, args or [])
        if op == "ctl.save":
            return self._save(args or [])
        if op == "state.undo_probe":
            state = self._undo_state()
            return state if isinstance(state, ControlResponse) else ControlResponse(id=len(self.calls), ok=True, ret=state)
        if op == "patterns.isPatternDefault" and op not in self.handlers:  # every pattern has something in it
            return ControlResponse(id=len(self.calls), ok=True, ret=False)
        if op in _COMPOSITES and op not in self.handlers:
            return self._composite(op, args or [])
        if op not in self.handlers:
            return ControlResponse(id=len(self.calls), ok=False, err=f"no handler for {op}")
        ret = self.handlers[op](args or [])
        # A handler may script a full failure response (e.g. unsafe-at-current-time).
        if isinstance(ret, ControlResponse):
            return ret
        return ControlResponse(id=len(self.calls), ok=True, ret=ret)

    def _set_hold(self, song: str, args: list[Any]) -> ControlResponse:
        if "ctl.hold" in self.handlers and not (answer := self.handlers["ctl.hold"](args)).ok:
            return answer
        if args[0] != self.editing.get(song):
            return ControlResponse(id=0, ok=False, err="another engine has taken over")
        self.editing[song] = args[1]
        return ControlResponse(id=0, ok=True, ret=True)

    def _save(self, args: list[Any]) -> ControlResponse:
        """What a test scripts, as ``rewrites`` does; else a save that had nothing to write. FL counts one it made."""
        if "ctl.save" in self.handlers:
            answer = self.saved(lambda: self.handlers["ctl.save"](args))
            if isinstance(answer, ControlResponse):
                return answer
        return ControlResponse(id=len(self.calls), ok=True)

    def saved(self, save: Callable[[], Any]) -> Any:
        """FL saves the song, asked or by hand, and its Bridge sees that and which file FL wrote."""
        answer = save()
        self.saves, self.changed = self.saves + 1, False
        self.report()
        return answer

    def report(self) -> None:
        if self.song is not None and self.song.exists():
            report_song(self.song.stem, (1, self.saves), self.song)

    def _undo_state(self) -> dict[str, Any]:
        """FL's undo history as a test scripts it; one that never moves when it does not."""
        quiet = {"history_pos": 0, "history_count": 0, "history_last": 0, "history_hint": "", "edits": 0,
                 "outside": 0, "clean": not self.changed, "saves": [1, self.saves]}
        return quiet | self.handlers.get("state.undo_probe", lambda args: {})([])

    def _resolve(self, op: str) -> Callable[..., Any]:
        """FL's own function ``op`` as the controller script calls it."""
        def call(*given: Any) -> Any:
            answer = self.send_request(op, list(given))
            if not answer.ok:
                raise RuntimeError(answer.err)
            return answer.ret

        return call

    def _script(self, op: str, args: list[Any]) -> ControlResponse:
        """The controller script's own ``ctl.edit`` or ``state.saved``, run over what a test scripts: FL's undo
        history, its selection and the Bridge's commands."""
        from fl_mcp.fl_scripts import device_FLMCP as flmcp

        def bridge(*given: Any) -> str:
            assert self.bridge is not None, "no Bridge is in this FL"
            return self.bridge.get_name(*given)

        with (
            patch.object(flmcp, "_find_bridge", lambda: (0, 8)),
            patch.object(flmcp, "_INSTANCE", "this song"),
            patch.object(flmcp, "_hold", self.asked_with),  # ``send_request`` has compared it
            patch.object(flmcp, "_own", lambda change: change()),
            patch.object(flmcp, "_look", lambda: None),
            patch.object(flmcp, "_outside", self._undo_state()["outside"]),
            patch.object(flmcp, "_clean", self._undo_state()["clean"]),
            patch.object(flmcp, "_ask_saves", lambda: self._undo_state()["saves"]),
            patch.object(flmcp, "plugins", SimpleNamespace(getName=bridge), create=True),
            patch.object(flmcp, "patterns", _Module(self, "patterns"), create=True),
            patch.object(flmcp, "channels", _Module(self, "channels"), create=True),
            patch.object(flmcp, "arrangement", _Module(self, "arrangement"), create=True),
        ):
            bound = ["this song", self.asked_with, op, args]
            answer = flmcp._dispatch({"id": len(self.calls), "op": "ctl.bound", "args": bound})
        return ControlResponse(id=answer["id"], ok=answer["ok"], ret=answer.get("ret"), err=answer.get("err"))

    def _composite(self, op: str, args: list[Any]) -> ControlResponse:
        """The controller script's own composite read, run over the per-op handlers
        a test scripts, as FL's own module would answer them."""
        from fl_mcp.fl_scripts import device_FLMCP as flmcp

        def fl_call(name: str) -> Callable[..., Any]:
            def call(*given: Any) -> Any:  # inside the script: no round trip, so not in self.calls
                return self.handlers[f"{module}.{name}"](list(given))

            return call

        module, names = _COMPOSITES[op]
        with patch.object(flmcp, module, SimpleNamespace(**{n: fl_call(n) for n in names}), create=True):
            answer = flmcp._dispatch({"id": len(self.calls), "op": op, "args": args})
        return ControlResponse(id=answer["id"], ok=answer["ok"], ret=answer.get("ret"), err=answer.get("err"))


class _Module:
    """One of FL's own modules, as the controller script sees it: each function is the handler a test scripts."""

    def __init__(self, control: FakeControl, name: str) -> None:
        self._control, self._name = control, name

    def __getattr__(self, function: str) -> Callable[..., Any]:
        return self._control._resolve(f"{self._name}.{function}")


class FakePlatform:
    """The session's OS seam without the host OS: the fast suite runs on linux
    CI, where the real platform_for() fails closed. Only what the suite drives
    is implemented; anything else fails loudly instead of touching the host."""

    def __init__(self, control: FakeControl | None = None) -> None:
        self._control = control if control is not None else FakeControl(hello=None)

    def control_factory(self, root=None) -> Callable[[], FakeControl]:
        return lambda: self._control


def song_note(
    key: int, position: int = 0, length: int = 96, *,
    channel: int = 0, velocity: int = 100, pattern: int = 1, ppq: int = 96,
) -> flp.SongNote:
    """A note of a song, as flp.read gives it."""
    record = flp.NoteRecord(key, position / ppq, length / ppq, velocity / 127, channel=channel, raw_values=True)
    return flp.SongNote(position, length, key, channel, velocity, 64, pattern, record=record)


def score_notes(path: str, channel: int = 0) -> list[flp.NoteRecord]:
    """What FL puts in its selected channel from the score file fl gave it."""
    header, body = codec.chunks(Path(path).read_bytes())
    stream = codec.Stream(body)
    (blob,) = [bytes(stream[at : at + size]) for event, at, size in stream if event == flp.EVENT_PATTERN_NOTES]
    return [replace(n, channel=channel) for n in NotesFormat().decode(blob, int.from_bytes(header[4:6], "little"))]


class FakeSpool(Transport):
    """The Bridge and its mailbox, without the filesystem: scripted responses, by op. An edit runs when
    FL's controller script asks for it, and its response is then its receipt; a scripted exception, or
    no response, leaves only the claim the Bridge writes before it asks FL for anything."""

    def __init__(self, responses: dict[str, SpoolResponse | Exception | list] | None = None) -> None:
        super().__init__([], cast(SpoolCarrier, SimpleNamespace(
            offer=self._offer, receipt=lambda command_id: self.receipts.get(command_id), withdraw=self._withdraw)))
        self.responses = responses or {}
        self.sent: list[tuple[str, dict[str, Any]]] = []  # what the Bridge took up, as the caller gave it
        self.ids: list[int] = []
        self.offered: dict[int, SpoolCommand] = {}
        self.receipts: dict[int, SpoolResponse] = {}
        self._given: dict[int, dict[str, Any]] = {}
        self._asked: int | None = None  # the command whose text the controller script asked about

    def command(self, op: str, **args: Any) -> SpoolCommand:
        command = super().command(op, **args)
        self._given[command.id] = args
        return command

    def _offer(self, command: SpoolCommand) -> str:
        self.offered[command.id] = command
        return f"{command.id:016x}"

    def _withdraw(self, command_id: int) -> None:
        self.offered.pop(command_id, None)

    def get_name(self, track: int, slot: int, flag: int, number: int) -> str:
        """The Bridge's two answers through FL's ``plugins.getName``: the text it holds, then "ran"."""
        asked, self._asked = self._asked, None
        if asked == number:
            self._run(self.offered[number])
            return "ran"
        if number not in self.offered:
            return ""
        self._asked = number
        return f"{number} {number:016x}"

    def _run(self, command: SpoolCommand) -> None:
        claim = {"id": command.id, "op": command.op, "request_id": command.request_id,
                 "project_epoch": command.project_epoch}
        self.receipts[command.id] = SpoolResponse(ok=False, outcome_unknown=True, **claim)
        self.take(command.op, **self._given[command.id])
        self.ids.append(command.id)
        try:
            outcome = self.await_response(command, 0)
        except errors.ToolError:
            return
        self.receipts[command.id] = outcome.model_copy(update=claim)

    def take(self, op: str, **args: Any) -> None:
        """The Bridge takes up a command. A fake song changes here."""
        self.sent.append((op, args))

    def send(self, op: str, **args: Any) -> SpoolCommand:
        command = self.command(op, **args)
        self.take(op, **args)
        self.ids.append(command.id)
        return command

    def await_response(self, command: SpoolCommand, timeout: float) -> SpoolResponse:
        outcome = self.responses.get(command.op)
        if isinstance(outcome, list):  # scripted in order, one per call
            outcome = outcome.pop(0) if outcome else None
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is None:
            raise errors.note_plane_unavailable(command.id, timeout)
        return outcome


class FakeStore(Store):
    """The real Store (on a throwaway root) that also lists each write it was
    handed, so tests can assert what the session recorded."""

    def __init__(self) -> None:
        super().__init__("fake", root=Path(tempfile.mkdtemp(prefix="flmcp-fake-store-")))
        self.writes: list[tuple[Target, list[Note], list[Note], str, str, int]] = []

    def record_write(self, target, before, after, mode, backend, command_id, *, revision=None) -> NoteDelta:
        self.writes.append((target, before, after, mode, backend, command_id))
        return super().record_write(target, before, after, mode, backend, command_id, revision=revision)


# The suite's time: every heartbeat stamp and every session's clock start here. It moves only
# when a session sleeps, so a stalled computer cannot age a stand-in Bridge or an answer from FL.
NOW = float(int(time.time()))


def only_waits_pass_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a wait moves the shared files' clock, so a slow computer cannot use up their retries."""
    now = [0.0]
    monkeypatch.setattr(shared_file, "time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))


def unproved(hello: HelloEvent) -> None:
    """No Bridge says which song the new controller is in."""
    raise errors.another_song()


def linked(wire: Any, factory: Callable[[], Any], **options: Any) -> ControlLink:
    """A link whose wire is already open; ``factory`` opens the next one."""
    link = ControlLink(factory, unproved, **options)
    link.control = wire
    return link


def load_script_again(monkeypatch, session: FLSession) -> None:
    """FL loads its controller script again in the same song, as that song's Bridge proves (test_song_change.py)."""
    session.link.control.hello = HELLO.model_copy(update={"controller_id": "2" * 32})
    monkeypatch.setattr(session.link, "_prove_song", lambda hello: None)
    session.link.confirm_host()


def next_run(session: FLSession) -> None:
    """The model looks the song up in one run and starts the next, whose edits may rest on what it saw."""
    session.live.begin_run()
    session.live.will_read()
    session.live.was_read()
    session.live.begin_run()


def make_session(
    *,
    control: FakeControl | None = None,
    transport: FakeSpool | Transport | None = None,
    store: FakeStore | None = None,
    project: Path | None = None,
    session_spool_root: Path | None = None,
    plugin_param_models: tuple[PluginParamModel, ...] = (),
    platform: FakePlatform | None = None,
    fl_license: FLLicense = FLLicense.LICENSED,
    clock: Callable[[], float] = lambda: NOW,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> tuple[FLSession, FakeStore]:
    store = store or FakeStore()
    slept = [NOW]

    def pause(seconds: float) -> None:
        slept[0] += seconds
        bridge_ticks(clock)

    # The fakes implement exactly the surface FLSession consumes; the casts are
    # honest because every method the session calls exists on the doubles.
    session = FLSession(
        transport=cast(Transport, transport or FakeSpool()),
        store=cast(Store, store),
        project=project,
        session_spool_root=session_spool_root,
        # NEVER the real MidiControl in the fast suite (real ports + open FL
        # segfault rtmidi); a recycle in a test yields another silent fake.
        control_factory=cast(Any, lambda: FakeControl(hello=None)),
        plugin_param_models=plugin_param_models,
        platform=cast(Platform, platform or FakePlatform()),
        fl_license=fl_license,
        clock=clock,
        # The suite never really waits: a retry or a check's polling pause is
        # recorded by the caller's clock double when it needs to observe it.
        monotonic=monotonic or (lambda: slept[0]),
        sleep=sleep or pause,
    )
    if control is not None and isinstance(transport, FakeSpool):
        control.bridge = transport
    session.host_file = project
    if isinstance(control, FakeControl):
        control.song = project
        control.report()
    session.control = control  # already open, as after the session's first call to FL
    return session, store


BRIDGE_EPOCH = "a" * 32


def bridge_ticks(clock: Callable[[], float] = lambda: NOW) -> None:
    """The next second of a live Bridge: a new stamp on the same heartbeat, a stale one stays stale."""
    for path in [beat for root in spool_mod.spool_roots() for beat in root.glob(f"*/{detect_mod.BRIDGE_HEARTBEAT_FILE}")]:
        beat = detect_mod.read_heartbeat(path, clock=clock)
        if beat.age < 1 and beat.at is not None:
            stamp = int(beat.at)
            ahead = stamp - int(clock())  # a fake sleep takes no time, and a stamp far ahead reads as corrupt
            new = stamp + 1 if ahead < 5 else int(clock())
            path.write_text(path.read_text("utf-8").replace(f"unix_time={stamp}", f"unix_time={new}"), "utf-8")


def report_song(name: str, saves: tuple[int, int] | None = (1, 0), file: Path | None = None) -> None:
    """The Bridge's next heartbeat: the open song's name, the saves this Bridge has seen, and the file FL just read
    the song from or wrote it to. None: it saw none, or for ``saves``, FL is writing a file."""
    said = f"project_file={name}\n" + ("" if saves is None else f"saves={saves[0]} {saves[1]}\n")
    if file is not None:
        said += f"song_file={file}\nsong_size={file.stat().st_size}\nsong_modified_ns={file.stat().st_mtime_ns}\n"
    for path in [beat for root in spool_mod.spool_roots() for beat in root.glob(f"*/{detect_mod.BRIDGE_HEARTBEAT_FILE}")]:
        kept = [line for line in path.read_text("utf-8").splitlines() if not line.startswith(("project_file=", "saves=", "song_"))]
        path.write_text("\n".join(kept) + "\n" + said, "utf-8")


def bridge_identity(pid: int = 413, epoch: str = BRIDGE_EPOCH) -> str:
    return f"pid={pid}\ninstances=1\nproject_epoch={epoch}\n"


def mailbox(root: Path, pid: int = 413) -> Path:
    """The folder the Bridge in FL process ``pid`` makes under a spool root, and writes everything in."""
    (root / str(pid)).mkdir(parents=True, exist_ok=True)
    return root / str(pid)


def live_untargeted_bridge(monkeypatch, root: Path) -> int:
    """A live Bridge's fresh, compatible heartbeat under ``root``, and nothing else: no
    answer to a ping, no selected channel. Returns the heartbeat's stamp: FL re-stamps it
    every second and this one never does, so a session that must see it fresh through a
    slow step (numba compiling a stretch) runs on this clock."""
    monkeypatch.setattr(spool_mod, "spool_roots", lambda: [root])
    stamp = int(NOW)
    heartbeat = bridge_identity() + f"unix_time={stamp}\nproto={BRIDGE_PROTO}\nabi=ok\nrender_rate=1\n"
    (mailbox(root) / detect_mod.BRIDGE_HEARTBEAT_FILE).write_text(heartbeat, encoding="utf-8")
    return stamp
