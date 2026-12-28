"""Which controller script this package ships, read from the script itself.

The controller script ships inside this package (``fl_mcp.fl_scripts``). FL keeps the script it loaded
until it restarts, whatever is on disk by then, so the script says in its hello which one it is:
``SCRIPT_BUILD``, the sha256 of its own bytes with those 64 characters as zeros.

    python -m fl_mcp.controller_version    # after a change to the script: writes its SCRIPT_BUILD
"""

from __future__ import annotations

import hashlib
import re
from importlib.resources import files
from pathlib import Path

_SCRIPT = files("fl_mcp.fl_scripts").joinpath("device_FLMCP.py")


def controller_script_bytes() -> bytes:
    """The controller bytes that ``fl-mcp-install`` deploys."""
    return _SCRIPT.read_bytes()


def _constant(name: str) -> re.Match[bytes]:
    # \r?: a Windows checkout may give the script CRLF line ends.
    match = re.search(rb'(?m)^%s = "([^"]+)"\r?$' % name.encode(), controller_script_bytes())
    if match is None:
        raise RuntimeError(f"controller script has no {name}")
    return match


def computed_build() -> str:
    """The SCRIPT_BUILD the script's bytes call for."""
    script, (start, end) = controller_script_bytes(), _constant("SCRIPT_BUILD").span(1)
    return hashlib.sha256(script[:start] + b"0" * 64 + script[end:]).hexdigest()


CONTROLLER_PROTOCOL_VERSION = _constant("SCRIPT_VER")[1].decode()
CONTROLLER_BUILD = _constant("SCRIPT_BUILD")[1].decode()


if __name__ == "__main__":
    text, (first, last) = controller_script_bytes(), _constant("SCRIPT_BUILD").span(1)
    Path(str(_SCRIPT)).write_bytes(text[:first] + computed_build().encode() + text[last:])
