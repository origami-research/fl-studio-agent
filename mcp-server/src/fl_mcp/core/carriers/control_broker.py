"""The one machine-wide MIDI wire, served over authenticated loopback TCP."""

from __future__ import annotations

import contextlib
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
from typing import Any, Callable

from fl_mcp import logs
from fl_mcp.core.carriers.wire import WIRE_PROTOCOL_VERSION, ControlUnavailable
from fl_mcp.errors import ToolError
from fl_mcp.fl.paths import app_data_root
from fl_mcp.platform import platform_for
from fl_mcp.platform.runtime import BrokerEndpoint

log = logging.getLogger(__name__)
ENDPOINT_NAME = "control-broker.json"
MAX_CLIENT_TIMEOUT_SECONDS = 60.0
IDLE_TIMEOUT_SECONDS = 5 * 60.0
MAX_BROKER_LINE_BYTES = 1_048_576


def broker_version() -> str:
    source = Path(__file__).read_bytes()
    digest = hashlib.sha256(source + b"\0" + str(WIRE_PROTOCOL_VERSION).encode()).hexdigest()
    return f"{WIRE_PROTOCOL_VERSION}:{digest[:16]}"


def default_endpoint() -> BrokerEndpoint:
    return BrokerEndpoint("127.0.0.1", 0, "", app_data_root() / ENDPOINT_NAME)


def _makefile_utf8(conn: Any) -> Any:
    try:
        return conn.makefile("r", encoding="utf-8")
    except TypeError:
        return conn.makefile("r")


def _readline_bounded(reader: Any, limit: int) -> str:
    try:
        return reader.readline(limit)
    except TypeError:
        return reader.readline()


def _read_endpoint(path: Path) -> BrokerEndpoint | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        result = BrokerEndpoint(data["host"], int(data["port"]), data["token"], path)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return result if result.host == "127.0.0.1" and result.port > 0 and result.token else None


def _write_endpoint(endpoint: BrokerEndpoint) -> None:
    endpoint.port_file.parent.mkdir(parents=True, exist_ok=True)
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


class ControlBroker:
    """Bind-wins TCP owner. Every connection must authenticate before a request."""

    def __init__(
        self, endpoint: BrokerEndpoint | Path | None = None, wire_factory: Callable[[], Any] | None = None
    ) -> None:
        # Path remains a test-only compatibility input while callers migrate;
        # it is a TCP endpoint discovery file, never a Unix socket path.
        if isinstance(endpoint, Path):
            endpoint = BrokerEndpoint("127.0.0.1", 0, "", endpoint)
        self._requested_endpoint, self._endpoint = endpoint or default_endpoint(), None
        factory = wire_factory if wire_factory is not None else platform_for(sys.platform).control_factory()
        self._wire_factory = factory
        self._wire: Any | None = None
        self._server: socket.socket | None = None
        self._shutdown = threading.Event()
        self._last_client_at, self._client_count, self._client_lock = 0.0, 0, threading.Lock()

    def bind(self) -> bool:
        existing = _read_endpoint(self._requested_endpoint.port_file)
        if existing and _endpoint_answers(existing):
            return False
        with contextlib.suppress(FileNotFoundError):
            self._requested_endpoint.port_file.unlink()
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if self._requested_endpoint.port != 0:
            excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if sys.platform == "win32" and excl is not None:
                server.setsockopt(socket.SOL_SOCKET, excl, 1)
            else:
                server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind((self._requested_endpoint.host, self._requested_endpoint.port))
        except OSError:
            server.close()
            return False
        try:
            if self._wire is None:
                self._wire = self._wire_factory()
        except Exception:
            server.close()
            raise
        server.listen(16)
        server.settimeout(1)
        host, port = server.getsockname()[:2]
        self._endpoint = BrokerEndpoint(
            host,
            port,
            self._requested_endpoint.token or secrets.token_hex(16),
            self._requested_endpoint.port_file,
        )
        _write_endpoint(self._endpoint)
        self._server, self._last_client_at = server, time.monotonic()
        return True

    def serve_forever(self) -> None:
        assert self._server is not None
        while not self._shutdown.is_set():
            try:
                conn, _ = self._server.accept()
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
        self.close()

    def close(self) -> None:
        if self._server:
            with contextlib.suppress(OSError):
                self._server.close()
            self._server = None
        if self._wire is not None:
            with contextlib.suppress(Exception):
                self._wire.close()
            self._wire = None
        with contextlib.suppress(FileNotFoundError):
            self._requested_endpoint.port_file.unlink()

    def _serve_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            with conn, _makefile_utf8(conn) as reader:
                auth_line = _readline_bounded(reader, MAX_BROKER_LINE_BYTES)
                if not auth_line or (len(auth_line) >= MAX_BROKER_LINE_BYTES and not auth_line.endswith("\n")):
                    return
                auth = json.loads(auth_line)
                allowed = isinstance(auth, dict) and auth.get("kind") == "broker_auth" and secrets.compare_digest(
                    str(auth.get("token", "")), self._endpoint.token if self._endpoint else ""
                )
                conn.sendall((json.dumps({"kind": "broker_auth", "ok": allowed}) + "\n").encode("utf-8"))
                if not allowed:
                    return
                conn.settimeout(MAX_CLIENT_TIMEOUT_SECONDS + 10.0)
                while True:
                    line = _readline_bounded(reader, MAX_BROKER_LINE_BYTES)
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
                return (
                    {"kind": "broker_hello", "version": broker_version()}
                    if req.get("version") == broker_version()
                    else {"kind": "broker_version_mismatch", "version": broker_version()}
                )
            if self._wire is None:
                self._wire = self._wire_factory()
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
            result = self._wire.send_request(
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
                "fix": "Check the broker log.",
                "retryable": True,
            }


def _endpoint_answers(endpoint: BrokerEndpoint) -> bool:
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=0.5) as conn:
            conn.settimeout(0.5)
            conn.sendall((json.dumps({"kind": "broker_auth", "token": endpoint.token}) + "\n").encode("utf-8"))
            with _makefile_utf8(conn) as reader:
                return json.loads(_readline_bounded(reader, 65536)).get("ok") is True
    except (OSError, ValueError):
        return False


def main() -> None:
    logs.configure("broker")
    broker = ControlBroker()
    try:
        bound = broker.bind()
    except ControlUnavailable:
        log.exception("control wire unavailable; broker cannot start")
        raise SystemExit(1)
    if bound:
        broker.serve_forever()


if __name__ == "__main__":
    main()
