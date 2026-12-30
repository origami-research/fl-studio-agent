"""The operating-system adapters the session and server start from."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from fl_mcp.core.carriers.wire import MidiControl, windows_midi_control
from fl_mcp.kernel.launch import Launcher, PosixLauncher
from fl_mcp.kernel.seatbelt import SeatbeltLauncher

# macOS only: "1" runs model code unconfined, with the developer's own access,
# for working on the engine where the sandbox gets in the way (docs/38).
ENV_KERNEL_UNCONFINED = "FLMCP_KERNEL_UNCONFINED"

if TYPE_CHECKING:
    from fl_mcp.session.link import ControlCarrier


class PlatformUnsupportedError(RuntimeError):
    """Raised when an OS-specific FL operation has no supported adapter."""


@dataclass(frozen=True)
class BrokerEndpoint:
    """One authenticated loopback-TCP broker endpoint, shared by every OS."""

    host: str
    port: int
    token: str
    port_file: Path


@runtime_checkable
class Platform(Protocol):
    """OS-owned capabilities needed by the runtime boundary."""

    def control_factory(self, root: Path | None = None) -> Callable[[], "ControlCarrier"]: ...

    def wire_factory(self) -> Callable[[], "ControlCarrier"]: ...

    def kernel_launcher(self) -> Launcher:
        """How the run kernel starts; on a production OS this is its security boundary (docs/38)."""
        ...


@dataclass(frozen=True)
class BrokerFactory:
    """Constructing a client opens no ports. An existing broker may already have heard this FL."""

    root: Path | None

    def __call__(self) -> "ControlCarrier":
        from fl_mcp.core.carriers.broker_client import BrokerControl

        return BrokerControl(self.root)


class MacPlatform:
    """CoreMIDI virtual ports and the Seatbelt sandbox."""

    def control_factory(self, root: Path | None = None) -> Callable[[], "ControlCarrier"]:
        # CoreMIDI binds the first device of each name. A private pair for a
        # doctor, editor or SDK client can silently steal or miss FL's replies.
        return BrokerFactory(root)

    def wire_factory(self) -> Callable[[], "ControlCarrier"]:
        return MidiControl

    def kernel_launcher(self) -> Launcher:
        value = os.environ.get(ENV_KERNEL_UNCONFINED, "0")
        if value not in ("0", "1"):
            raise ValueError(f"{ENV_KERNEL_UNCONFINED} must be 0 or 1; got {value!r}")
        return PosixLauncher() if value == "1" else SeatbeltLauncher()


class WindowsPlatform:
    """Provisioned MIDI ports and the AppContainer sandbox."""

    def control_factory(self, root: Path | None = None) -> Callable[[], "ControlCarrier"]:
        if root is None:
            return windows_midi_control
        return BrokerFactory(root)

    def wire_factory(self) -> Callable[[], "ControlCarrier"]:
        return windows_midi_control

    def kernel_launcher(self) -> Launcher:
        # Only the host creates the AppContainer. Loading its Win32 bindings
        # inside the confined child can fail before that child reports Ready.
        from fl_mcp.kernel.windows import AppContainerLauncher, CtypesWin32, icacls_path

        return AppContainerLauncher(CtypesWin32(icacls_path(os.environ)))


class UnsupportedPlatform:
    """A fail-closed adapter that names the unsupported platform and remedy."""

    def __init__(self, sys_platform: str) -> None:
        self.sys_platform = sys_platform

    def _unsupported(self) -> None:
        raise PlatformUnsupportedError(
            f"FL MCP does not support platform {self.sys_platform!r}; use darwin or win32."
        )

    def control_factory(self, root: Path | None = None) -> Callable[[], "ControlCarrier"]:
        self._unsupported()

    def wire_factory(self) -> Callable[[], "ControlCarrier"]:
        self._unsupported()

    def kernel_launcher(self) -> Launcher:
        self._unsupported()


def platform_for(sys_platform: str) -> Platform:
    """Select the sole concrete adapter from the caller's one platform read."""
    if sys_platform == "darwin":
        return MacPlatform()
    if sys_platform == "win32":
        return WindowsPlatform()
    return UnsupportedPlatform(sys_platform)
