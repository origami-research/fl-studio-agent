"""The server side of the run kernel: boot it, run cells, serve its fl calls.

The MCP server owns the FL session; the kernel only ever reaches it through
``KernelHost._serve_call``. A run past its budget is interrupted, a kernel that
ignores the interrupt or dies is killed and replaced on the next run, and
every one of those endings is a distinct RunResult outcome.
"""

from __future__ import annotations

import collections
import contextlib
import functools
import logging
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any

from pydantic import ValidationError

from fl_mcp import budget, errors
from fl_mcp.actions import ActionLog
from fl_mcp.budget import RunBudget
from fl_mcp.contract import ENV_RUN_BUDGET, RunResult
from fl_mcp.errors import ToolError
from fl_mcp.kernel import wire
from fl_mcp.kernel.launch import KernelProcess, Launcher, Workspace
from fl_mcp.kernel.probe import loopback_listener
from fl_mcp.schemas import SavedSong
from fl_mcp.session import FLSession

log = logging.getLogger(__name__)

# A run's whole wall time: waiting for the kernel, starting it, the cell's own
# compute and every fl call it makes (#333). A client stops waiting for a tool call
# at its own limit (the arena harness at 900 s) and the run then gets no answer at
# all, so the budget stays well under that limit: past it a run still finishes the
# fl call in flight (one that plays in real time is refused up front if it would
# not fit) and the interrupt grace. A host whose client waits less sets ENV_RUN_BUDGET.
RUN_BUDGET_SECONDS = 600.0
# How long an interrupted cell gets to unwind before the kernel is killed.
INTERRUPT_GRACE_SECONDS = 5.0
# A kernel's start (interpreter, SDK import, boundary probe) gets 300 s rather than
# the 60 s it once had (#324). On a freshly reset 2-vCPU box with FL's web view
# keeping both CPUs busy, a start at below normal priority missed even 300 s; at
# normal priority it took 5 s. A start inside a run also stays within the run's budget.
KERNEL_BOOT_TIMEOUT_SECONDS = 300.0
# A kernel that stops reading its input must not block the server: a write to
# it that cannot finish in this long loses the kernel.
WIRE_WRITE_TIMEOUT_SECONDS = 10.0
_STDERR_TAIL_LINES = 20
_STDERR_LINE_BYTES = 4096
# Kernel stderr reaches the server log only up to this many lines per kernel,
# so a print loop to fd 2 cannot fill the disk; the tail is always kept.
_STDERR_LOG_LINES = 200
# A dead kernel's stderr pipe closes at once unless a grandchild still holds it.
_STDERR_DRAIN_SECONDS = 2.0
# Session calls whose ``output`` path the server writes, confined to renders, and the
# SDK call that asks for each (for the error a bad name gets).
_SERVER_WRITES = {
    "audition": "fl.audition",
    "render_wav": "fl.render",
    "render_stems": "fl.render",
    "separate": "fl.separate",
}
# Session calls that tell the model what the song holds now.
_SONG_READS = frozenset({
    "channel_names", "effect", "effect_params", "live_channels", "mixer_tracks", "pattern", "patterns", "playlist",
    "plugin_params", "read_notes", "scene_rolls", "scene_summary", "tempo",
})


# How a call fails when the song it was bound to is no longer the open one.
_LOST_SONG = frozenset(
    {"control_plane_unavailable", "note_plane_unavailable", "operation_unsafe", "unsupported_fl_build"}
)


def run_budget_from_env(environ: Mapping[str, str]) -> float:
    """The run budget a host set in ENV_RUN_BUDGET, else RUN_BUDGET_SECONDS; a bad value is a setup error."""
    value = environ.get(ENV_RUN_BUDGET)
    if value is None:
        return RUN_BUDGET_SECONDS
    try:
        seconds = float(value)
    except ValueError:
        seconds = 0.0
    if not 0 < seconds < float("inf"):
        raise ValueError(f"{ENV_RUN_BUDGET} must be a positive number of seconds; got {value!r}")
    return seconds


class _Exited:
    """The kernel closed its end of the wire: the process is gone or going."""


class _Garbled:
    def __init__(self, detail: str) -> None:
        self.detail = detail


class _Kernel:
    """One live kernel process and the threads that drain its pipes."""

    def __init__(self, process: KernelProcess) -> None:
        self.process = process
        self.messages: queue.Queue[wire.Ready | wire.Call | wire.Done | _Exited | _Garbled] = queue.Queue()
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=_STDERR_TAIL_LINES)
        self._writes: queue.SimpleQueue[tuple[bytes, threading.Event] | None] = queue.SimpleQueue()
        threading.Thread(target=self._read_wire, args=(process.stdout,), daemon=True).start()
        threading.Thread(target=self._write_wire, args=(process.stdin,), name="kernel-write", daemon=True).start()
        self._stderr_reader = threading.Thread(target=self._read_stderr, args=(process.stderr,), daemon=True)
        self._stderr_reader.start()
        self._kill_lock = threading.Lock()
        self._exit_code: int | None = None

    def _write_wire(self, stream: IO[bytes]) -> None:
        while (item := self._writes.get()) is not None:
            data, finished = item
            with contextlib.suppress(OSError, ValueError):
                stream.write(data)
                stream.flush()
            finished.set()

    def _read_wire(self, stream: IO[bytes]) -> None:
        while line := stream.readline(wire.MAX_MESSAGE_BYTES + 1):
            if len(line) > wire.MAX_MESSAGE_BYTES:
                self.messages.put(_Garbled(f"sent a message over {wire.MAX_MESSAGE_BYTES >> 20} MiB"))
                return
            try:
                self.messages.put(wire.parse_from_kernel(line))
            except ValidationError as exc:
                self.messages.put(_Garbled(f"sent an unreadable message ({exc.error_count()} errors)"))
                return
        self.messages.put(_Exited())

    def _read_stderr(self, stream: IO[bytes]) -> None:
        logged = 0
        while raw := stream.readline(_STDERR_LINE_BYTES):
            line = raw.decode("utf-8", "replace").rstrip()
            self.stderr_tail.append(line)
            if logged < _STDERR_LOG_LINES:
                log.info("kernel %d: %s", self.process.pid, line)
            elif logged == _STDERR_LOG_LINES:
                log.warning("kernel %d: further stderr is not logged", self.process.pid)
            logged += 1

    def next(self, timeout: float) -> wire.Ready | wire.Call | wire.Done | _Exited | _Garbled | None:
        try:
            return self.messages.get(timeout=max(timeout, 0.0))
        except queue.Empty:
            return None

    def send(self, message: wire.Exec | wire.Interrupt | wire.Reply, timeout: float) -> bool:
        """False when the write did not finish in ``timeout``: the kernel stopped reading.

        Writes serialize onto one persistent daemon thread per kernel so a full pipe cannot
        block the server without spawning a thread per RPC; killing the kernel unblocks it.
        """
        if self._exit_code is not None:
            return False
        finished = threading.Event()
        self._writes.put((wire.encode(message), finished))
        return finished.wait(timeout)

    def kill(self) -> int:
        """Kill and reap, once: close() and a start finishing at shutdown may both kill the
        same kernel, and two waits on one Windows process race its handle. The stderr tail
        is complete once this returns."""
        with self._kill_lock:
            if self._exit_code is None:
                self.process.kill()
                self._exit_code = self.process.wait()
                self._writes.put(None)
                self._stderr_reader.join(timeout=_STDERR_DRAIN_SECONDS)
            return self._exit_code

    def stderr_note(self) -> str:
        return "\nKernel stderr (last lines):\n" + "\n".join(self.stderr_tail) if self.stderr_tail else ""


class _Cell:
    """What one cell's fl calls did in FL, and the budget and song of the run it belongs to."""

    def __init__(self, session: FLSession | None, run_budget: RunBudget, song: str | None) -> None:
        self.budget = run_budget
        self.song = song
        self.reached_fl = False
        self.actions = ActionLog(session.track_name if session is not None else None)


class KernelHost:
    """Runs cells in one persistent kernel, restarting it after it is lost."""

    def __init__(
        self,
        session: FLSession | None,
        workspace: Workspace,
        launcher: Launcher,
        environ: Mapping[str, str],
        *,
        run_budget: float = RUN_BUDGET_SECONDS,
        interrupt_grace: float = INTERRUPT_GRACE_SECONDS,
        boot_timeout: float = KERNEL_BOOT_TIMEOUT_SECONDS,
        write_timeout: float = WIRE_WRITE_TIMEOUT_SECONDS,
    ) -> None:
        self.workspace = workspace
        self._session = session
        self._launcher = launcher
        self._environ = environ
        self._run_budget = run_budget
        self._interrupt_grace = interrupt_grace
        self._boot_timeout = boot_timeout
        self._write_timeout = write_timeout
        self._kernel: _Kernel | None = None
        self._starting: _Kernel | None = None  # a start in progress, which close() kills
        self._start_failure: ToolError | None = None  # why start() could not, for the first run
        self._closed = False
        self._one_song = False  # Desktop saved this song to protect it: never follow FL to another
        self._lock = threading.Lock()  # MCP runs sync tools on worker threads

    def start(self) -> None:
        """Start the kernel now, in the background, so its start (slowest right after a
        machine boots) overlaps the client's setup and the model's first turn instead of
        delaying the first cell. The first run waits for it, and reports its failure."""
        threading.Thread(target=self._start_ahead, name="kernel-start", daemon=True).start()

    def _start_ahead(self) -> None:
        with self._lock:
            if self._kernel is not None or self._closed:
                return
            try:
                self._kernel = self._boot(self._boot_timeout)
            except ToolError as exc:
                log.warning("the kernel did not start ahead of the first run: %s", exc.message)
                self._start_failure = exc
                return
            if self._closed:  # close() ran while it started and may not have seen it
                self._kernel.kill()

    def checkpoint(self, expected: str) -> tuple[RunResult, SavedSong]:
        """Desktop's save, and the file it is in. It runs on the trusted host. A cell can rebind fl or forge stdout."""
        with self._lock:
            self._one_song = True
            session = self._expected_song(expected)
            session.save_project()
            saved = session.require_saved()
            self._expected_song(expected)
            session.live.begin_message()
            return RunResult(outcome="ok", stdout="", actions=["Saved the song"]), saved

    def require_saved(self, expected: str) -> tuple[RunResult, SavedSong]:
        """Desktop asks, before it puts back a saved copy, whether that would lose unsaved work, and of which
        file. Only reads."""
        with self._lock:
            session = self._expected_song(expected)
            saved = session.require_saved()
            self._expected_song(expected)
            return RunResult(outcome="ok", stdout="", actions=[]), saved

    def _expected_song(self, expected: str) -> FLSession:
        """The session, on the song Desktop means."""
        session = self._session
        # Desktop saved a copy of the file its user chose. Another song's file has no copy.
        if (session is not None and not self._closed and session.doctor().project_session == expected
                and session.is_host_file()):
            return session
        raise ToolError(
            "operation_unsafe",
            "Could not verify the open FL Studio song.",
            "Check which song is open, then reconnect.",
        )

    def run(self, code: str) -> RunResult:
        """Run one cell within the run budget. Raises kernel_unavailable if no kernel can start.

        Whatever the outcome, the result's actions are the fl calls FL confirmed
        while the cell ran, recorded here as the server served them: the kernel
        runs model code, so nothing it reports about FL is taken on its word.
        """
        run_budget = RunBudget.starting_now(self._run_budget)
        # The run is for the song open now, not the one open once the kernel and FL are ready.
        song = self._session.ticking_song() if self._session is not None else None
        waited = "waiting for the kernel (another call, or its start) used"
        if not self._lock.acquire(timeout=self._run_budget):
            raise budget.did_not_run(run_budget, waited)
        try:
            note = self._drop_dead_kernel()
            if self._kernel is None:
                failure, self._start_failure = self._start_failure, None
                if failure is not None:  # start() already tried; the next run tries again
                    raise failure
                if run_budget.left() > 0:
                    self._kernel = self._boot(min(self._boot_timeout, run_budget.left()))
            if self._kernel is None or run_budget.left() <= 0:  # a cell sent now would be interrupted at once
                raise budget.did_not_run(run_budget, waited)
            kernel = self._kernel
            cell = _Cell(self._session, run_budget, song)
            try:
                result = self._run_cell(kernel, code, cell)
            except BaseException:
                self._kernel = None
                kernel.kill()
                raise
            if result.outcome == "kernel_lost":
                self._kernel = None
            result = result.model_copy(
                update={"stdout": note + result.stdout, "actions": cell.actions.sentences()}
            )
            return result.with_song_changed(self._session.live.changed_in_message()) if self._one_song else result
        finally:
            self._lock.release()

    def close(self) -> None:
        """Kill the kernel without waiting for a running cell: shutdown must not hang on one."""
        self._closed = True
        for kernel in (self._starting, self._kernel):
            if kernel is not None:
                kernel.kill()
        self._kernel = None
        self._launcher.release(self.workspace)

    # -- lifecycle ----------------------------------------------------------------

    def _drop_dead_kernel(self) -> str:
        """A kernel can die between cells (a background thread's os._exit); say so, start fresh."""
        if self._kernel is None or self._kernel.process.poll() is None:
            return ""
        code = self._kernel.kill()
        self._kernel = None
        return (
            f"[The previous kernel exited with code {code} between runs; its variables are gone. "
            "This cell ran in a fresh kernel.]\n"
        )

    def _boot(self, timeout: float) -> _Kernel:
        if not self._launcher.confined:
            return self._start([sys.executable, "-I", "-m", "fl_mcp.kernel.child"], timeout)
        with loopback_listener() as port:
            return self._start(
                [
                    sys.executable, "-I", "-m", "fl_mcp.kernel.child",
                    "--probe", str(self.workspace.canary),
                    "--probe-home", str(Path.home()),
                    "--probe-port", str(port),
                ],
                timeout,
            )  # fmt: skip

    def _start(self, argv: list[str], timeout: float) -> _Kernel:
        env = self.workspace.kernel_env(self._environ, python=Path(sys.executable))
        started = time.monotonic()
        try:
            kernel = _Kernel(self._launcher(argv, workspace=self.workspace, env=env))
        except (OSError, subprocess.SubprocessError) as exc:
            log.exception("kernel launch failed")
            raise errors.kernel_unavailable(f"launch failed: {exc}") from exc
        launched = time.monotonic()
        self._starting = kernel
        try:
            message = kernel.next(timeout)
        finally:
            self._starting = None
        if not isinstance(message, wire.Ready):
            code = kernel.kill()
            reason = "did not start in time" if message is None else f"exited with code {code}"
            raise errors.kernel_unavailable(f"the kernel {reason}.{kernel.stderr_note()}")
        if self._launcher.confined and (message.probe is None or message.probe.breached):
            kernel.kill()
            log.error("kernel boundary probe failed: %s", message.probe)
            raise errors.kernel_unavailable(
                f"its OS boundary is not in place ({message.probe}); refusing to run model code unconfined."
            )
        log.info(
            "kernel %d ready in %s: launched in %.1f s, started in %.1f s",
            message.pid, self.workspace.work, launched - started, time.monotonic() - launched,
        )  # fmt: skip
        return kernel

    def _run_cell(self, kernel: _Kernel, code: str, cell: _Cell) -> RunResult:
        if not kernel.send(wire.Exec(code=code), self._write_timeout):
            return self._stalled(kernel)
        # The interrupt is sent only while no fl call is being served, so it lands
        # between fl calls; past the budget the server refuses every further call.
        result = self._await_done(kernel, cell, cell.budget.deadline)
        if result is not None:
            return result
        if not kernel.send(wire.Interrupt(), self._write_timeout):
            return self._stalled(kernel)
        result = self._await_done(kernel, cell, time.monotonic() + self._interrupt_grace)
        if result is None:
            return self._lost(
                kernel,
                f"ran past the run's {cell.budget.seconds:g} s budget and did not stop within "
                f"{self._interrupt_grace:g} s of an interrupt, so it was killed",
            )
        if result.outcome != "error":
            return result
        return result.model_copy(
            update={
                "outcome": "interrupted",
                "traceback": f"The run reached its {cell.budget.seconds:g} s budget (time in fl calls "
                "included), so the cell was interrupted between fl calls; the kernel and its variables "
                "are intact, and actions lists what FL did. Continue in the next run.\n"
                + (result.traceback or ""),
            }
        )

    def _await_done(self, kernel: _Kernel, cell: _Cell, until: float) -> RunResult | None:
        """Serve the cell's calls until it finishes; None at ``until`` (time.monotonic), checked
        before each message, so a call that ends past it is the last one served."""
        while (left := until - time.monotonic()) > 0:
            message = kernel.next(left)
            if message is None:
                return None
            if isinstance(message, wire.Done):
                return message.run_result()
            if isinstance(message, wire.Call):
                if not kernel.send(self._serve_call(message, cell), self._write_timeout):
                    return self._stalled(kernel)
            elif isinstance(message, _Garbled):
                return self._lost(kernel, f"{message.detail}, so it was killed")
            else:
                code = kernel.kill()
                return self._lost(kernel, f"exited with code {code}")
        return None

    def _stalled(self, kernel: _Kernel) -> RunResult:
        return self._lost(
            kernel, f"stopped reading its input for {self._write_timeout:g} s, so it was killed"
        )

    def _lost(self, kernel: _Kernel, what_happened: str) -> RunResult:
        kernel.kill()
        log.warning("the kernel process %s", what_happened)
        return RunResult(
            outcome="kernel_lost",
            stdout="",
            traceback=f"The kernel process {what_happened}. The next run starts fresh. Variables and output "
            "were lost. Workspace files and changes in FL can remain. Check actions and the current state "
            f"before repeating an edit.{kernel.stderr_note()}",
            actions=[],
        )

    # -- the fl surface ---------------------------------------------------------------

    def _serve_call(self, call: wire.Call, cell: _Cell) -> wire.Reply:
        started = time.monotonic()
        try:
            value = self._dispatch(call, cell)
        except ToolError as exc:
            log.info(
                "fl.%s refused after %.1f s: %s: %s",
                call.method, time.monotonic() - started, exc.category, exc.message,
            )  # fmt: skip
            return wire.Reply(id=call.id, error=wire.WireError.from_tool_error(exc))
        except Exception as exc:  # the RPC boundary: logged here, reported to the cell as its error
            log.exception("kernel call %s failed after %.1f s", call.method, time.monotonic() - started)
            return wire.Reply(
                id=call.id,
                error=wire.WireError(
                    category="internal_error",
                    message=f"{type(exc).__name__}: {exc}",
                    fix="Report this; the engine kept running.",
                ),
            )
        log.info("fl.%s took %.1f s", call.method, time.monotonic() - started)
        return wire.Reply(id=call.id, value=value)

    def _dispatch(self, call: wire.Call, cell: _Cell) -> Any:
        if cell.budget.left() <= 0:  # the cell is being interrupted: FL does nothing more for it
            raise budget.spent(cell.budget)
        if self._session is None:
            # A kernel without FL (the box lockdown's boundary probe): plain Python works, fl does not.
            raise errors.ToolError(
                "control_plane_unavailable",
                "This Python session is not connected to FL Studio.",
                "Use plain Python here; FL calls need the engine's FL session.",
            )
        if not cell.reached_fl:
            if not self._one_song:
                self._session.follow_song(cell.song)
            self._session.live.begin_run(in_message=self._one_song)
            cell.reached_fl = True
        elif not self._one_song:
            self._session.stay_in_song()
        kwargs = wire.decode_call(
            call,
            read_audio=lambda path, label: self.workspace.read_audio(path, wire.MAX_AUDIO_BYTES, label),
        )
        if call.method in _SERVER_WRITES:
            kwargs["output"] = self.workspace.output_path(kwargs["output"], _SERVER_WRITES[call.method])
        serve = functools.partial(getattr(self._session, call.method), **kwargs)
        with budget.serving(cell.budget):  # a call that plays in real time refuses what would not fit
            try:
                value = serve()
            except ToolError as exc:
                if exc.category not in _LOST_SONG or self._one_song:
                    raise
                # FL drops what it was asked just before it loads its script again. An edit is never sent twice.
                if not self._session.stay_in_song() or call.method not in _SONG_READS:
                    raise
                value = serve()
        if call.method in _SONG_READS:
            self._session.live.was_read()
        # Recorded the moment FL confirmed it, so it counts even if the cell
        # never reads the reply (an interrupt, a later error, a lost kernel).
        cell.actions.called(call.method, kwargs, value)
        return wire.encode_result(call.method, value)
