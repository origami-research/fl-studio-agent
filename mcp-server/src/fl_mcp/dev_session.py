"""One-command live FL SDK session: FL starts first, then MIDI ports hot-plug."""

from __future__ import annotations

import argparse
import code
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator, Sequence
from pathlib import Path

from fl_mcp import sdk
from fl_mcp.contract import ENV_AGENT_PROJECT, ENV_SPOOL_ROOT
from fl_mcp.core.carriers.udp import PORT_FILE, BridgeEndpoint, discover
from fl_mcp.fl.process import bridged_pids, fl_kill_pid, fl_pids, launch_fl, windows_dev_launch
from fl_mcp.kernel.cell import new_namespace, run_cell
from fl_mcp.session import FLSession, create_session
from fl_mcp.session.detect import bridge_report, heartbeat_live
from fl_mcp.template import template_path

MARKER_FILE = ".fl-mcp-dev-session.json"
READY_TIMEOUT_SECONDS = 120.0


def main(argv: Sequence[str] | None = None) -> int:
    """Launch, attach, and expose a live SDK session. Returns a shell status."""
    args = _parser().parse_args(argv)
    with contextlib.ExitStack() as cleanup:
        project, copied_project = _project(args.project)
        if copied_project is not None:
            cleanup.callback(shutil.rmtree, copied_project.parent, ignore_errors=True)
        spool, temporary_spool = _spool(args.spool)
        if temporary_spool:
            cleanup.callback(shutil.rmtree, spool, ignore_errors=True)
        start = _windows_session if sys.platform == "win32" else _udp_session
        with start(project, spool) as fl:
            if args.exec_code is not None:
                _execute(args.exec_code, fl)
            elif not args.no_repl:
                code.interact("FL MCP dev session. Live SDK is bound as `fl`.", local={"fl": fl})
    return 0


@contextlib.contextmanager
def _windows_session(project: Path, spool: Path) -> Iterator[sdk.FL]:
    # A reused --spool can hold fresh-looking heartbeats, commands and another
    # developer's marker. Only this launch inherits the new, empty mailbox root.
    with tempfile.TemporaryDirectory(dir=spool, prefix="launch-") as directory:
        root = Path(directory)
        started = int(time.time())  # Bridge timestamps have whole-second precision.
        with (
            windows_dev_launch(project, root) as child,
            _session_environment(project, root),
            contextlib.closing(create_session(prewarm=False)) as session,
        ):
            _wait_for_windows(child, session, started)
            yield sdk.connect(session)


def _wait_for_windows(child: subprocess.Popen[bytes], session: FLSession, started: int) -> None:
    """Windows has no UDP endpoint. Bind the SDK's own session through Doctor's live checks."""

    def verify_child() -> None:
        if child.poll() is not None or fl_pids() != [child.pid]:
            raise OSError("Cannot identify the launched FL Studio as the only open instance.")

    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    reason = "no fresh Bridge heartbeat"
    while time.monotonic() < deadline:
        verify_child()
        beat = bridge_report(child.pid)
        if beat.at is not None and beat.at < started:
            raise OSError("The Bridge heartbeat predates this launch.")
        if beat.another_release or beat.abi == "mismatch":
            raise OSError("The launched FL Studio and Bridge are incompatible.")
        if heartbeat_live(beat):
            report = session.doctor()
            verify_child()
            if report.status == "ok":
                current = bridge_report(child.pid)
                if (
                    report.control_plane.fl_pid == report.note_plane.fl_pid == child.pid
                    and heartbeat_live(current)
                    and current.at is not None and current.at >= started
                    and current.project_epoch == beat.project_epoch == session.transport.project_epoch
                ):
                    return
                raise OSError("FL Studio changed during the dev session startup.")
            failure = report.control_plane if not report.control_plane.connected else report.note_plane
            reason = failure.fix or failure.detail or "controller not ready"
            if failure.fault in {"another_fl", "controller_stale", "bridge_abi"}:
                raise OSError(reason)
        time.sleep(0.2)
    raise TimeoutError(f"FL Studio was not ready within {READY_TIMEOUT_SECONDS:g}s: {reason}")


@contextlib.contextmanager
def _udp_session(project: Path, spool: Path) -> Iterator[sdk.FL]:
    token = uuid.uuid4().hex
    marker = spool / MARKER_FILE
    endpoint: BridgeEndpoint | None = None
    _prepare(spool, marker, token)
    try:
        # FL first, ports second. Measured 2026-09-04 on the dev Mac: when the
        # broker's virtual ports already exist at FL launch the wire stays silent
        # even after recycles, while ports that appear after FL is up are bound by
        # hot-plug and hello answers at once (this is also the arena's order:
        # FL boots, then fl-studio-agent connects). So the broker is started by the first
        # session request below, never before launch_fl.
        launch_fl(project, spool_root=spool)
        endpoint = _wait_for_bridge(spool)
        _wait_for_hello(spool)
        with _session_environment(project, spool):
            yield sdk.connect()
    finally:
        _teardown(marker, token, endpoint.pid if endpoint is not None else None)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, help="FL project to open")
    parser.add_argument("--spool", type=Path, help="session spool directory (Windows uses a fresh subfolder)")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--exec", dest="exec_code", help="Python to run with the live SDK bound as fl")
    action.add_argument(
        "--no-repl", action="store_true", help="verify bridge and control readiness, then exit"
    )
    return parser


def _project(project: Path | None) -> tuple[Path, Path | None]:
    if project is not None:
        return project.expanduser().resolve(), None
    template = template_path()
    if not template.is_file():
        raise FileNotFoundError(f"bridge project template is missing: {template}")
    directory = Path(tempfile.mkdtemp(prefix="fl-mcp-dev-project-"))
    copied = directory / template.name
    shutil.copy2(template, copied)
    return copied, copied


def _spool(spool: Path | None) -> tuple[Path, bool]:
    if spool is None:
        return Path(tempfile.mkdtemp(prefix="fl-mcp-dev-spool-")), True
    root = spool.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root, False


def _prepare(spool: Path, marker: Path, token: str) -> None:
    marker.write_text(json.dumps({"token": token}) + "\n", encoding="utf-8")


def _wait_for_bridge(spool: Path) -> BridgeEndpoint:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        pids = bridged_pids(spool)
        if len(pids) == 1 and (endpoint := discover([spool / str(pids[0])])):
            return endpoint
        time.sleep(0.2)
    raise TimeoutError(f"FL did not publish {PORT_FILE} under {spool} within {READY_TIMEOUT_SECONDS:g}s")


def _wait_for_hello(spool: Path) -> None:
    """Wait for the controller through the SAME path fl-studio-agent uses.

    A raw BrokerControl.await_hello never recycles a silent wire, so this tool
    could report "controller attached, no response" forever while fl-studio-agent itself
    connected fine (the arena's real-engine test). ControlLink.hello() recycles
    the ports for a hot-plug bind exactly like the server does.
    """
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    session = create_session()
    try:
        while time.monotonic() < deadline:
            if session.link.hello() is not None:
                return
            time.sleep(1.0)
    finally:
        session.link.close()
    raise TimeoutError(
        f"no controller hello within {READY_TIMEOUT_SECONDS:g}s (FL up, wire silent after recycles)"
    )


@contextlib.contextmanager
def _session_environment(project: Path, spool: Path) -> Iterator[None]:
    old_project, old_spool = os.environ.get(ENV_AGENT_PROJECT), os.environ.get(ENV_SPOOL_ROOT)
    os.environ[ENV_AGENT_PROJECT], os.environ[ENV_SPOOL_ROOT] = str(project), str(spool)
    try:
        yield
    finally:
        _restore_environment(ENV_AGENT_PROJECT, old_project)
        _restore_environment(ENV_SPOOL_ROOT, old_spool)


def _restore_environment(name: str, value: str | None) -> None:
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


def _execute(source: str, fl: sdk.FL) -> None:
    """Run one cell the way the run tool does; a failing cell raises its traceback."""
    result = run_cell(source, new_namespace(fl))
    print(result.stdout, end="")
    if result.traceback is not None:
        raise RuntimeError(result.traceback)
    if result.result is not None:
        print(result.result)


def _teardown(marker: Path, token: str, pid: int | None) -> None:
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if payload.get("token") != token:
        return
    if pid is not None:
        fl_kill_pid(pid)
    marker.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
