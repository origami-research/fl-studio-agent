"""The one machine-wide MIDI wire, served over authenticated loopback TCP."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Callable

from fl_mcp import errors, logs, schemas
from fl_mcp.core.carriers import wire
from fl_mcp.errors import ToolError
from fl_mcp.fl.paths import app_data_root
from fl_mcp.fl_scripts import flmcp_codec
from fl_mcp.platform import platform_for
from fl_mcp.platform.runtime import BrokerEndpoint

log = logging.getLogger(__name__)
ENDPOINT_NAME = "control-broker.json"
MAX_CLIENT_TIMEOUT_SECONDS = 60.0
IDLE_TIMEOUT_SECONDS = 5 * 60.0
MAX_BROKER_LINE_BYTES = 1_048_576

# A running broker can outlive its install. Hash at import so a replacement
# client still sees the identity of the code serving the wire.
_BROKER_VERSION = hashlib.sha256(b"\0".join(
    Path(source).read_bytes()
    for source in (__file__, wire.__file__, schemas.__file__, errors.__file__, flmcp_codec.__file__)
)).hexdigest()


def broker_version() -> str:
    return _BROKER_VERSION


def default_endpoint(endpoint: BrokerEndpoint | Path | None = None) -> BrokerEndpoint:
    if isinstance(endpoint, BrokerEndpoint):
        return endpoint
    return BrokerEndpoint("127.0.0.1", 0, "", endpoint or app_data_root() / ENDPOINT_NAME)


def authenticate(conn, reader, endpoint: BrokerEndpoint) -> bool:
    message = {"kind": "broker_auth", "token": endpoint.token}
    conn.sendall((json.dumps(message) + "\n").encode("utf-8"))
    return json.loads(reader.readline(MAX_BROKER_LINE_BYTES)) == {"kind": "broker_auth", "ok": True}


def _read_endpoint(path: Path) -> BrokerEndpoint | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        result = BrokerEndpoint(data["host"], data["port"], data["token"], path)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if result.host == "127.0.0.1" and type(result.port) is int and 0 < result.port <= 65535 and isinstance(result.token, str) and result.token:
        return result
    return None


def _write_endpoint(endpoint: BrokerEndpoint) -> None:
    temporary = endpoint.port_file.with_suffix(".tmp")
    payload = (json.dumps({"host": endpoint.host, "port": endpoint.port, "token": endpoint.token}) + "\n").encode(
        "utf-8"
    )
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    temporary.replace(endpoint.port_file)


def _error(exc: ToolError) -> dict[str, Any]:
    return {
        "kind": "error",
        "category": exc.category,
        "message": exc.message,
        "fix": exc.fix,
        "retryable": exc.retryable,
    }


def _claim(lease: BinaryIO) -> bool:
    """Hold a stable sibling file until close. The discovery file itself is replaced."""
    try:
        if sys.platform == "win32":
            import msvcrt

            lease.seek(0)
            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


class ControlBroker:
    """Bind-wins TCP owner. Every connection must authenticate before a request."""

    def __init__(
        self, endpoint: BrokerEndpoint | Path | None = None, wire_factory: Callable[[], Any] | None = None
    ) -> None:
        self._requested_endpoint, self._endpoint = default_endpoint(endpoint), None
        self._wire_factory = wire_factory if wire_factory is not None else platform_for(sys.platform).control_factory()
        self._lease: BinaryIO | None = None
        self._wire: Any | None = None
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
            if not _claim(self._lease):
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
            self._wire = self._wire_factory()
            server.listen(16)
            server.settimeout(1)
            host, port = server.getsockname()[:2]
            endpoint = BrokerEndpoint(host, port, address.token or secrets.token_hex(16), path)
            _write_endpoint(endpoint)
            self._endpoint = endpoint
            self._last_client_at = time.monotonic()
            rollback.pop_all()
        return True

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
            if req.get("kind") == "broker_hello":
                kind = "broker_hello" if req.get("version") == _BROKER_VERSION else "broker_version_mismatch"
                return {"kind": kind, "version": _BROKER_VERSION}
            active = self._wire
            if active is None or self._shutdown.is_set():
                return _error(errors.control_plane_unavailable(req.get("op", ""), 0))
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
            result = active.send_request(
                req["op"],
                args=req.get("args") or [],
                kwargs=req.get("kwargs") or {},
                timeout=timeout,
                pid=req.get("pid"),
            )
            return {"kind": "response", "response": result.model_dump()}
        except ToolError as exc:
            return _error(exc)
        except Exception as exc:  # malformed client input must not drop the wire
            log.exception("a request failed in the broker")
            return {
                "kind": "error",
                "category": "fl_api_error",
                "message": f"{type(exc).__name__}: {exc}",
                "fix": "Check the song before repeating any edit.",
                "retryable": False,
            }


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
