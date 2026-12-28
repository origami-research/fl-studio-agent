"""One object owning the connection to FL: control wire + note spool + project.

The public seam (docs/27 §7) is exactly these names, byte-identical for
sdk.py, server.py, and every caller:

- facade.py    - FLSession (thin delegation) + create_session()
- link.py      - ControlLink: wire liveness, hot-plug self-heal
- detect.py    - the Bridge's heartbeat + BridgeBreaker
- notes.py     - NoteWriter (the Bridge is the only note writer) + read_notes
- controls.py  - tempo, levels, plugin params
- routing.py   - channel-to-mixer routing, mixer sends
- presets.py   - a plugin channel's presets
- loading.py   - stock samples and presets loaded into a channel (the Bridge)
- songfile.py  - which file on disk is the song FL has open
- state.py     - snapshot, channel_names, doctor
"""

from fl_mcp.errors import ConcurrentWrite, NotePlaneUnavailable, WriteRejected

from .facade import FLSession, create_session

__all__ = [
    "ConcurrentWrite",
    "FLSession",
    "NotePlaneUnavailable",
    "WriteRejected",
    "create_session",
]
