"""The one machine-wide MIDI wire, served over authenticated loopback TCP."""

from __future__ import annotations

import contextlib
import json
import logging
import re
import secrets
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Callable

from fl_mcp import errors, logs
from fl_mcp.core import shared_file
from fl_mcp.core.carriers import wire
from fl_mcp.core.shared_file import claim
from fl_mcp.errors import ToolError
from fl_mcp.fl.paths import app_data_root
from fl_mcp.fl.process import pid_alive
from fl_mcp.platform import platform_for
from fl_mcp.platform.runtime import BrokerEndpoint

log = logging.getLogger(__name__)
ENDPOINT_NAME = "control-broker.json"
MAX_CLIENT_TIMEOUT_SECONDS = 60.0
IDLE_TIMEOUT_SECONDS = 5 * 60.0
MAX_BROKER_LINE_BYTES = 1_048_576
# FL binds ports that appear while it runs, about 2 s after they do (docs/21), and can miss
# ports older than itself. A silent FL gets this long on one pair before the next.
REPLUG_SECONDS = 10.0

# Bump only when the authenticated envelope, PID addressing, response
# framing or failure semantics change. A new engine build alone must not
# evict a compatible owner and disconnect every other MIDI client.
def broker_version() -> str:
    return "1"


def default_endpoint(endpoint: BrokerEndpoint | Path | None = None) -> BrokerEndpoint:
    if isinstance(endpoint, BrokerEndpoint):
        return endpoint
    return BrokerEndpoint("127.0.0.1", 0, "", endpoint or app_data_root() / ENDPOINT_NAME)


def authenticate(conn, reader, endpoint: BrokerEndpoint) -> bool:
    message = {"kind": "broker_auth", "token": endpoint.token}
    conn.sendall((json.dumps(message) + "\n").encode("utf-8"))
    return json.loads(reader.readline(MAX_BROKER_LINE_BYTES)) == {"kind": "broker_auth", "ok": True}


def _read_endpoint(path: Path) -> BrokerEndpoint | None:
    data = shared_file.read_object(path)
    if data is None:
        return None
    host, port, token = data.get("host"), data.get("port"), data.get("token")
    if host == "127.0.0.1" and type(port) is int and 0 < port <= 65535 and isinstance(token, str) and token:
        return BrokerEndpoint(host, port, token, path)
    raise shared_file.Unreadable(path, "it does not say where the control connection listens")


def _write_endpoint(endpoint: BrokerEndpoint) -> None:
    value = {"host": endpoint.host, "port": endpoint.port, "token": endpoint.token}
    shared_file.write_object(endpoint.port_file, value)


def _error(exc: ToolError) -> dict[str, Any]:
    return {
        "kind": "error",
        "category": exc.category,
        "message": exc.message,
        "fix": exc.fix,
        "retryable": exc.retryable,
    }


class ControlBroker:
    """Bind-wins TCP owner. Every connection must authenticate before a request."""

    def __init__(
        self, endpoint: BrokerEndpoint | Path | None = None, wire_factory: Callable[[], Any] | None = None
    ) -> None:
        self._requested_endpoint, self._endpoint = default_endpoint(endpoint), None
        self._wire_factory = wire_factory if wire_factory is not None else platform_for(sys.platform).wire_factory()
        self._lease: BinaryIO | None = None
        self._wire: Any | None = None
        self._wire_lock = threading.Lock()
        self._opened_at = 0.0
        # The FLs asked on the current ports, and whether each has answered on them.
        self._hosts: dict[int, bool] = {}
        self._server: socket.socket | None = None
        self._shutdown = threading.Event()
        self._last_client_at, self._client_count, self._client_lock = 0.0, 0, threading.Lock()

    def bind(self) -> bool:
        if self._lease is not None or self._shutdown.is_set():
            return False
        address = self._requested_endpoint
        path = address.port_file
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.ExitStack() as rollback:
            self._lease = path.with_name(path.name + ".lock").open("a+b")
            rollback.callback(self.close)
            if not claim(self._lease):
                return False
            existing = _read_endpoint(path)
            if existing and _endpoint_answers(existing):
                return False
            server = self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if address.port:
                if sys.platform == "win32":
                    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                        server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:
                    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                server.bind((address.host, address.port))
            except OSError:
                return False
            self._open_wire()
            server.listen(16)
            server.settimeout(1)
            host, port = server.getsockname()[:2]
            endpoint = BrokerEndpoint(host, port, address.token or secrets.token_hex(16), path)
            _write_endpoint(endpoint)
            self._endpoint = endpoint
            self._last_client_at = time.monotonic()
            rollback.pop_all()
        return True

    def _open_wire(self) -> None:
        self._wire = self._wire_factory()
        self._opened_at = time.monotonic()
        self._hosts = {}

    def _missed_ports(self, pid: int) -> bool:
        """Whether ``pid`` may have launched after these ports and never bound them. A pair that a
        running FL answers on is never replaced, so a connected FL cannot lose its ports."""
        if not getattr(self._wire, "announces_hello", False) or self._hosts.get(pid):
            return False
        answered = [host for host, replied in self._hosts.items() if replied]
        if answered:
            return not any(pid_alive(host) for host in answered)
        return pid in self._hosts and time.monotonic() - self._opened_at >= REPLUG_SECONDS

    def serve_forever(self) -> None:
        server = self._server
        assert server is not None
        try:
            while not self._shutdown.is_set():
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    if (
                        self._client_count == 0
                        and time.monotonic() - self._last_client_at >= IDLE_TIMEOUT_SECONDS
                    ):
                        break
                    continue
                except OSError:
                    break
                with self._client_lock:
                    self._client_count += 1
                threading.Thread(target=self._serve_client, args=(conn,), daemon=True).start()
        finally:
            self.close()

    def close(self) -> None:
        endpoint, self._endpoint = self._endpoint, None
        if endpoint:
            self._shutdown.set()
        if self._server:
            with contextlib.suppress(OSError):
                self._server.close()
            self._server = None
        if self._wire is not None:
            with contextlib.suppress(Exception):
                self._wire.close()
            self._wire = None
        try:
            if endpoint and _read_endpoint(endpoint.port_file) == endpoint:
                endpoint.port_file.unlink(missing_ok=True)
        finally:
            if self._lease:
                self._lease.close()
                self._lease = None

    def _serve_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            with conn, conn.makefile("r", encoding="utf-8") as reader:
                auth_line = reader.readline(MAX_BROKER_LINE_BYTES)
                if not auth_line or (len(auth_line) >= MAX_BROKER_LINE_BYTES and not auth_line.endswith("\n")):
                    return
                auth = json.loads(auth_line)
                endpoint = self._endpoint
                allowed = (endpoint is not None and isinstance(auth, dict) and auth.get("kind") == "broker_auth"
                           and secrets.compare_digest(str(auth.get("token", "")), endpoint.token))
                conn.sendall((json.dumps({"kind": "broker_auth", "ok": allowed}) + "\n").encode("utf-8"))
                if not allowed:
                    return
                conn.settimeout(MAX_CLIENT_TIMEOUT_SECONDS + 10.0)
                while True:
                    line = reader.readline(MAX_BROKER_LINE_BYTES)
                    if not line:
                        break
                    if len(line) >= MAX_BROKER_LINE_BYTES and not line.endswith("\n"):
                        break
                    try:
                        parsed_req = json.loads(line)
                    except ValueError:
                        parsed_req = None
                    if not isinstance(parsed_req, dict):
                        response = {
                            "kind": "error",
                            "category": "fl_api_error",
                            "message": "invalid broker JSON",
                            "fix": "Check the broker client.",
                            "retryable": True,
                        }
                    else:
                        response = self._handle(parsed_req)
                    conn.sendall((json.dumps(response) + "\n").encode("utf-8"))
                    if response.get("kind") == "broker_version_mismatch":
                        self._shutdown.set()
                        return
        except (OSError, ValueError):
            return
        finally:
            with self._client_lock:
                self._client_count -= 1
                if self._client_count == 0:
                    self._last_client_at = time.monotonic()

    def _handle(self, req: dict[str, Any]) -> dict[str, Any]:
        try:
            if req.get("kind") == "announcement":
                # A local observation only. Never open, recycle or send anything on the ports.
                current = self._wire
                pid = req.get("pid")
                load = current.announced_controller(pid) if current and type(pid) is int else None
                return {"kind": "announcement", "controller_id": load}
            if req.get("kind") == "broker_hello":
                offered = req.get("version")
                # Early v1 clients added a source fingerprint and expect their
                # exact offer back. A bare digest carries no protocol evidence.
                if isinstance(offered, str) and re.fullmatch(broker_version() + r"(?::[0-9a-f]{16})?", offered):
                    return {"kind": "broker_hello", "version": offered}
                return {"kind": "broker_version_mismatch", "version": broker_version()}
            timeout = float(req.get("timeout", 2))
            if not 0 < timeout <= MAX_CLIENT_TIMEOUT_SECONDS:
                return _error(
                    ToolError(
                        "control_plane_busy",
                        f"Requested control timeout {timeout:g}s exceeds the {MAX_CLIENT_TIMEOUT_SECONDS:g}s broker limit.",
                        "Retry with a timeout no greater than 60 seconds.",
                        retryable=True,
                    )
                )
            return self._forward(req, timeout)
        except ToolError as exc:
            return _error(exc)
        except Exception as exc:  # malformed client input must not drop the wire
            log.exception("a request failed in the broker")
            return {
                "kind": "error",
                "category": "fl_api_error",
                "message": f"{type(exc).__name__}: {exc}",
                "fix": errors.IF_AN_EDIT,
                "retryable": False,
            }

    def _forward(self, req: dict[str, Any], timeout: float) -> dict[str, Any]:
        """Serialize virtual-port replacement with dispatch. Never replay a command."""
        pid = req.get("pid")
        if type(pid) is not int or pid <= 0:
            raise ValueError("An FL Studio process is required.")
        op = req["op"]
        deadline = time.monotonic() + timeout
        if not self._wire_lock.acquire(timeout=timeout):
            raise errors.control_plane_busy(op, timeout)
        try:
            if self._shutdown.is_set():
                raise errors.control_plane_unavailable(op, timeout)
            if op == "ctl.hello" and self._missed_ports(pid):
                log.info("FL Studio %d has not answered on these MIDI ports; opening a new pair", pid)
                self._wire.close()
                self._wire = None
            if self._wire is None:
                self._open_wire()
            self._hosts.setdefault(pid, False)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise errors.control_plane_busy(op, timeout)
            result = self._wire.send_request(
                op, args=req.get("args") or [], kwargs=req.get("kwargs") or {}, timeout=remaining, pid=pid,
            )
            self._hosts[pid] = True
            return {"kind": "response", "response": result.model_dump()}
        finally:
            self._wire_lock.release()


def _endpoint_answers(endpoint: BrokerEndpoint) -> bool:
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=0.5) as conn:
            conn.settimeout(0.5)
            with conn.makefile("r", encoding="utf-8") as reader:
                return authenticate(conn, reader, endpoint)
    except (OSError, ValueError):
        return False


def main() -> None:
    logs.configure("broker")
    broker = ControlBroker()
    try:
        bound = broker.bind()
    except wire.ControlUnavailable:
        log.exception("control wire unavailable; broker cannot start")
        raise SystemExit(1)
    if bound:
        broker.serve_forever()


if __name__ == "__main__":
    main()
