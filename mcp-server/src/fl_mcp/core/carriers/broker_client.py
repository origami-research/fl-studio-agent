"""Client for the machine's authenticated loopback-TCP control broker."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep
from typing import Any, TextIO

from fl_mcp.core.carriers.control_broker import (
    MAX_BROKER_LINE_BYTES,
    _read_endpoint,
    authenticate,
    broker_version,
    default_endpoint,
)
from fl_mcp.errors import ToolError, control_outcome_unknown, control_plane_unavailable, several_fl_studios
from fl_mcp.fl.process import bridged_pids, fl_pids, pid_alive
from fl_mcp.platform.runtime import BrokerEndpoint
from fl_mcp.schemas import ControlResponse, HelloEvent

_BROKER_START_TIMEOUT = 10.0


class BrokerControl:

    def __init__(self, session_spool_root: Path | None, endpoint: BrokerEndpoint | Path | None = None) -> None:
        self._session_spool_root = session_spool_root
        # The unscoped Mac connection still needs the cold virtual-port
        # identity checks in ControlLink, even though the broker owns the ports.
        self.announces_hello = session_spool_root is None
        self._endpoint = default_endpoint(endpoint)
        self._hello: HelloEvent | None = None
        self._pid: int | None = None
        self._broker_spawned = False

    def hold(self, pid: int) -> None:
        """Address this FL and no other."""
        self._pid = pid

    def target_pid(self) -> int | None:
        if self._pid is not None:
            return self._pid if pid_alive(self._pid) else None
        if self._session_spool_root is None:
            pids = fl_pids()
            return pids[0] if len(pids) == 1 else None
        pids = bridged_pids(self._session_spool_root)
        return pids[0] if len(pids) == 1 else None

    def announced_controller(self, pid: int) -> str | None:
        """Ask only an existing broker for what arrived before this run. Never start one."""
        try:
            endpoint = _read_endpoint(self._endpoint.port_file)
            if endpoint is None:
                return None
            with (
                socket.create_connection((endpoint.host, endpoint.port), timeout=0.5) as conn,
                conn.makefile("r", encoding="utf-8") as reader,
            ):
                if not authenticate(conn, reader, endpoint):
                    return None
                conn.sendall((json.dumps({"kind": "announcement", "pid": pid}) + "\n").encode())
                reply = json.loads(reader.readline(MAX_BROKER_LINE_BYTES))
                if isinstance(reply, dict) and reply.get("kind") == "announcement":
                    load = reply.get("controller_id")
                    return load if isinstance(load, str) else None
        except (OSError, ValueError, RecursionError):
            return None
        return None

    def is_live(self) -> bool:
        return self._hello is not None and self.target_pid() == self._pid

    def await_hello(self, timeout: float = 5.0) -> HelloEvent:
        if not self.is_live():
            response = self.send_request("ctl.hello", timeout=timeout)
            if not response.ok or not isinstance(response.ret, dict):
                raise control_plane_unavailable("ctl.hello", timeout)
            self._hello = HelloEvent.model_validate(response.ret)
        assert self._hello is not None
        return self._hello

    def send_request(
        self, op: str, args: list | None = None, kwargs: dict | None = None, timeout: float = 2.0
    ) -> ControlResponse:
        pid = self.target_pid()
        if self._pid is not None and pid != self._pid:
            raise control_plane_unavailable(op, timeout)
        if pid is None:
            if self._session_spool_root is None and len(fl_pids()) > 1:
                raise several_fl_studios()
            raise ToolError(
                "control_plane_unavailable",
                f"FL Studio did not answer {op!r}: it has not finished starting.",
                "Wait for FL to finish loading, then retry.",
                retryable=True,
            )
        self._pid = pid
        conn, reader = self._connect()
        try:
            with conn, reader:
                request = {"pid": pid, "op": op, "args": args or [], "kwargs": kwargs or {}, "timeout": timeout}
                conn.sendall((json.dumps(request) + "\n").encode("utf-8"))
                conn.settimeout(timeout + 5)
                data = json.loads(reader.readline())
            if isinstance(data, dict) and data.get("kind") == "response":
                return ControlResponse.model_validate(data["response"])
            if (isinstance(data, dict) and data.get("kind") == "error"
                    and type(data.get("retryable")) is bool
                    and all(isinstance(data.get(k), str) for k in ("category", "message", "fix"))):
                raise ToolError(data["category"], data["message"], data["fix"], retryable=data["retryable"])
        except (OSError, ValueError, KeyError, RecursionError) as exc:
            # No reconnect after sendall. The broker may have applied the edit.
            raise control_outcome_unknown() from exc
        raise control_outcome_unknown()

    def _connect(self) -> tuple[socket.socket, TextIO]:
        deadline = monotonic() + _BROKER_START_TIMEOUT
        while monotonic() < deadline:
            endpoint = _read_endpoint(self._endpoint.port_file) or (
                self._endpoint if self._endpoint.port else None
            )
            authenticated = False
            if endpoint:
                conn: socket.socket | None = None
                reader: TextIO | None = None
                try:
                    conn = socket.create_connection((endpoint.host, endpoint.port), timeout=0.5)
                    conn.settimeout(1.0)
                    reader = conn.makefile("r", encoding="utf-8")
                    authenticated = authenticate(conn, reader, endpoint)
                    if authenticated and self._matches_broker_version(conn, reader):
                        self._broker_spawned = False
                        return conn, reader
                except (OSError, ValueError):
                    pass
                if reader is not None:
                    reader.close()
                if conn is not None:
                    conn.close()
            # A mismatched owner retires after the handshake. Wait for it
            # to release the port before starting its replacement.
            if not authenticated:
                self._start_broker()
            sleep(0.1)
        self._broker_spawned = False
        raise ToolError(
            "control_plane_unavailable",
            f"The control broker did not come up from {self._endpoint.port_file} within {_BROKER_START_TIMEOUT:g}s.",
            "Check that the configured MIDI ports are available.",
            retryable=True,
        )

    def _start_broker(self) -> None:
        if not self._broker_spawned:
            subprocess.Popen(
                [sys.executable, "-m", "fl_mcp.core.carriers.control_broker"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._broker_spawned = True

    @staticmethod
    def _matches_broker_version(conn: Any, reader: TextIO) -> bool:
        conn.sendall((json.dumps({"kind": "broker_hello", "version": broker_version()}) + "\n").encode("utf-8"))
        try:
            data = json.loads(reader.readline(MAX_BROKER_LINE_BYTES))
        except ValueError:
            return False
        return data == {"kind": "broker_hello", "version": broker_version()}

    @property
    def dropped_frames(self) -> int:
        return 0

    def close(self) -> None:
        return None
