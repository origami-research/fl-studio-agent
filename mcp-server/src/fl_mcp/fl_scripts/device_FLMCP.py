# name=FLMCP Bridge Script
# receiveFrom=FLMCP Req
"""FL MCP - control-plane bridge. Runs inside FL Studio's embedded Python 3.9.

Thin, dumb executor: decode a SysEx frame -> call the named FL API function ->
encode the result back out. All intelligence (which op to call, how to
interpret the result) lives in the MCP server; see docs/05-controller-script.md
for its design and flmcp_codec.py for the wire format.

Every FL API call below is checked against the IL-Group FL Studio API Stubs
(github.com/IL-Group/FL-Studio-API-Stubs, `src/midi_controller_scripting/`)
during Spike 3. Corrections against docs/05's draft table are called out
inline as `# Spike 3:`.

This file is imported standalone (no FL modules present) by the pytest suite
(mcp-server/tests/test_controller_framing.py), so every FL-only name is imported through
a guarded block below and the pure framing/dispatch functions never touch it
at import time.
"""

import contextlib
import os
import re
import time
import traceback

try:
    # Real FL modules; only importable from inside FL's embedded interpreter.
    import arrangement
    import channels
    import device
    import general
    import midi
    import mixer
    import patterns
    import playlist
    import plugins
    import transport
    import ui
except ImportError:
    # Outside FL (pytest, the host probe script): framing/dispatch logic below
    # is still fully importable and testable; only OnInit/OnSysEx/etc need FL.
    arrangement = channels = device = general = midi = None
    mixer = patterns = playlist = plugins = transport = ui = None

SCRIPT_VER = "0.2.15"
# The sha256 of this file with these 64 characters as zeros: which script FL has in memory.
# Regenerate with `python -m fl_mcp.controller_version`.
SCRIPT_BUILD = "9056ed69fb31de3063bf689cfc83f1c05eb55be23e1feb63659b3759ce8ad504"
# Address one loaded song in one controller lifetime, even on PID reuse.
# This is a routing label on the shared wire, never a credential.
_INSTANCE = os.urandom(16).hex()
# The hold whose edits FL runs now, by the number its engine gave it; None: no engine may edit. Every other edit is
# refused here, on FL's main thread, also one that was sent before the hold changed and only runs after it.
_hold = None
NOT_THE_EDITOR = "this engine is not the one that edits FL Studio now"
_LOADED = time.monotonic()  # when FL loaded this script, which opening a song does not do again

# ---------------------------------------------------------------------------
# Wire codec (framing, chunking/reassembly) - flmcp_codec.py beside this file is the single
# source of truth; embedded verbatim below so this file
# stays a standalone, stdlib-only script FL can load with one file. Do not
# hand-edit the block between the markers - edit flmcp_codec.py and copy its
# contents in. tests/test_codec_sync.py fails if the two ever drift.
# ---------------------------------------------------------------------------
# === BEGIN flmcp_codec.py (embedded verbatim) ===
"""FLMCP wire codec - SysEx framing, chunking/reassembly, encode/decode.

Single source of truth for the wire format shared by the FL controller script
(fl_mcp/fl_scripts/device_FLMCP.py, which embeds this file verbatim
between BEGIN/END markers so it stays a standalone, stdlib-only script FL can
load) and the MCP server (fl_mcp/core/carriers/wire.py, which
imports this module directly). tests/test_codec_sync.py keeps the two copies
from drifting.
"""

import base64
import json

PROTO_VER = 1
MAGIC = (0x7D, 0x4D, 0x43)  # 0x7D (non-commercial/prototyping mfr ID) + "MC"
FRAME_START = 0xF0
FRAME_END = 0xF7

TYPE_REQUEST = 0x01
TYPE_RESPONSE = 0x02
TYPE_EVENT = 0x03
TYPE_CHUNK = 0x04

# SysEx frames are capped at 512 bytes: driver behavior on larger frames is
# unverified [ASSUMED cap holds].
MAX_FRAME_BYTES = 512
# base64 chars of the real payload carried per chunk frame. Comfortably under
# the cap after the chunk-envelope JSON scaffolding and the frame header are
# added back on: (300 + ~40 envelope chars) * 4/3 (base64) + 7 (frame header)
# ~= 460 bytes, verified empirically in tests/test_framing.py.
CHUNK_DATA_CHARS = 300


def is_unsafe_guard(message):
    """Only FL's exact refusal guarantees the operation never started."""
    guard = "operation unsafe at current time"
    return message.lower() in (guard, guard + ": mid-cycle", guard + " (mid-cycle)")


class FrameError(Exception):
    """Our traffic (magic matched), but malformed: bad version or payload."""


def encode_frame(frame_type, payload_obj):
    """One SysEx frame (bytes, F0..F7 inclusive) for a payload that already
    fits under MAX_FRAME_BYTES. Callers that might exceed the cap should go
    through encode_message instead."""
    json_bytes = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
    b64 = base64.b64encode(json_bytes)
    header = bytes([FRAME_START, MAGIC[0], MAGIC[1], MAGIC[2], PROTO_VER, frame_type])
    return header + b64 + bytes([FRAME_END])


def encode_message(frame_type, payload_obj, msg_id=None, max_bytes=MAX_FRAME_BYTES):
    """Every frame needed to send payload_obj, chunking into TYPE_CHUNK frames
    if the single-frame encoding would exceed max_bytes.

    Chunk envelopes carry a slice of the *base64* payload text (not raw JSON),
    so reassembly is one decode step regardless of whether chunking happened.
    """
    single = encode_frame(frame_type, payload_obj)
    if len(single) <= max_bytes:
        return [single]

    json_bytes = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
    b64_str = base64.b64encode(json_bytes).decode("ascii")
    if msg_id is None:
        msg_id = payload_obj.get("id", 0)
    pieces = [b64_str[i : i + CHUNK_DATA_CHARS] for i in range(0, len(b64_str), CHUNK_DATA_CHARS)]
    frames = []
    for seq, piece in enumerate(pieces):
        envelope = {"id": msg_id, "seq": seq, "of": len(pieces), "data": piece}
        frames.append(encode_frame(TYPE_CHUNK, envelope))
    return frames


def decode_frame(sysex):
    """Parse one raw SysEx frame.

    Returns ``(frame_type, payload_dict)``, or ``None`` if this isn't our
    traffic at all (wrong envelope shape or magic - some other device sharing
    the port). Raises FrameError if the magic matches but the frame is
    otherwise broken (wrong version, bad base64/JSON) - that case is ours to
    report an error for, not silently ignore.
    """
    b = bytes(sysex)
    if len(b) < 7 or b[0] != FRAME_START or b[-1] != FRAME_END:
        return None
    if tuple(b[1:4]) != MAGIC:
        return None
    ver = b[4]
    frame_type = b[5]
    if ver != PROTO_VER:
        raise FrameError(f"unsupported protocol version {ver} (script speaks {PROTO_VER})")
    body = b[6:-1]
    try:
        json_bytes = base64.b64decode(bytes(body))
        payload = json.loads(json_bytes.decode("utf-8"))
    except Exception as exc:
        raise FrameError(f"malformed payload: {type(exc).__name__}: {exc}") from exc
    if not isinstance(payload, dict):
        raise FrameError(f"payload is not a JSON object: {type(payload).__name__}")
    return frame_type, payload


class Reassembler:
    """Buffers TYPE_CHUNK frames by message id until all pieces arrive.

    Feed every decoded (frame_type, payload) here. Non-chunk frames pass
    through unchanged (returned immediately); chunk frames return None until
    the last piece lands, then return the reassembled payload dict.
    """

    MAX_PENDING = 32
    MAX_CHUNKS = 4096

    def __init__(self):
        self._pending = {}  # msg_id -> {seq: data_piece}

    def feed(self, frame_type, payload):
        if frame_type != TYPE_CHUNK:
            return payload
        try:
            msg_id, seq, of, data = payload["id"], payload["seq"], payload["of"], payload["data"]
        except (KeyError, TypeError) as exc:
            raise FrameError(f"missing chunk envelope field: {exc}") from exc
        if (
            isinstance(seq, bool)
            or isinstance(of, bool)
            or not isinstance(seq, int)
            or not isinstance(of, int)
            or not isinstance(data, str)
            or of <= 0
            or of > self.MAX_CHUNKS
            or seq < 0
            or seq >= of
        ):
            raise FrameError(f"invalid chunk envelope seq={seq!r} of={of!r}")
        if msg_id not in self._pending and len(self._pending) >= self.MAX_PENDING:
            oldest = next(iter(self._pending))
            del self._pending[oldest]
        parts = self._pending.setdefault(msg_id, {})
        parts[seq] = data
        if len(parts) < of:
            return None
        del self._pending[msg_id]
        try:
            b64_str = "".join(parts[i] for i in range(of))
            json_bytes = base64.b64decode(b64_str.encode("ascii"))
            assembled = json.loads(json_bytes.decode("utf-8"))
        except Exception as exc:
            raise FrameError(f"malformed chunked payload: {type(exc).__name__}: {exc}") from exc
        if not isinstance(assembled, dict):
            raise FrameError(f"chunked payload is not a JSON object: {type(assembled).__name__}")
        return assembled
# === END flmcp_codec.py ===

# ControlResponse.id is a required `int` (not Optional) in schemas.py. A frame
# corrupted badly enough that we can't recover the sender's id (bad version,
# unparseable base64/JSON, or a request missing/lying about "id") still needs
# a schema-valid id to respond with. -1 is outside the server's
# id range, reserved here to mean "framing-level error, not correlated to any request."
UNKNOWN_ID = -1


# ---------------------------------------------------------------------------
# Dispatch - whitelist of FL modules, table lookup only, never getattr on
# attacker-controlled strings against builtins/globals. docs/05.
# ---------------------------------------------------------------------------

ALLOWED = {
    "transport": transport,
    "mixer": mixer,
    "channels": channels,
    "patterns": patterns,
    "playlist": playlist,
    "plugins": plugins,
    "ui": ui,
    "general": general,
    "arrangement": arrangement,
}


# Channels are always FL's global index (the trailing 1 / GLOBAL below): without it FL
# counts only the channel rack's active filter group, so an index means a different
# channel than in the song file. The server's direct calls get the same flag
# (session/link.py GLOBAL_INDEX_FLAG_AT).
GLOBAL = 1


def _state_snapshot():
    """`state.snapshot` - the one composite read the server calls most; see
    docs/11 §"Composite ops"."""
    return {
        "ppq": general.getRecPPQ(),
        "tempo": mixer.getCurrentTempo(),
        "playing": bool(transport.isPlaying()),
        "song_pos": transport.getSongPos(),
        "current_pattern": patterns.patternNumber(),
        "pattern_count": patterns.patternCount(),
        "channels": [
            {
                "idx": i,
                "name": channels.getChannelName(i, GLOBAL),
                "muted": bool(channels.isChannelMuted(i, GLOBAL)),
                "vol": channels.getChannelVolume(i, False, GLOBAL),
                "pan": channels.getChannelPan(i, GLOBAL),
                "target_mixer_track": channels.getTargetFxTrack(i, GLOBAL),
            }
            for i in range(channels.channelCount(GLOBAL))
        ],
        "mixer": [
            {
                "idx": i,
                "name": mixer.getTrackName(i),
                "vol": mixer.getTrackVolume(i),
                "pan": mixer.getTrackPan(i),
                "muted": bool(mixer.isTrackMuted(i)),
                "solo": bool(mixer.isTrackSolo(i)),
            }
            for i in range(mixer.trackCount())
        ],
    }


MIXER_SLOTS = 10


def _mixer_tracks():
    """`state.mixer` - the mixer tracks in use, with their effects and sends, in one
    round trip: fl.mixer. A track is in use when it is the master, a channel plays
    into it, it holds an effect, it was renamed from FL's "Insert N" (FL names its last
    track nothing, which is not a rename), or a track in use sends to it. Sends are scanned only from tracks in use (each scan is one
    getRouteSendActive per track), so a 127-track mixer costs a few thousand calls
    inside FL rather than sixteen thousand."""
    count = mixer.trackCount()
    rows = {}

    def row(i):
        if i not in rows:
            rows[i] = {
                "idx": i,
                "name": mixer.getTrackName(i),
                "vol": mixer.getTrackVolume(i),
                "pan": mixer.getTrackPan(i),
                "muted": bool(mixer.isTrackMuted(i)),
                "solo": bool(mixer.isTrackSolo(i)),
                "effects": [
                    [slot, plugins.getPluginName(i, slot)]
                    for slot in range(MIXER_SLOTS)
                    if mixer.isTrackPluginValid(i, slot)
                ],
                "sends": [],
            }
        return rows[i]

    used = {0}
    used.update(channels.getTargetFxTrack(c, GLOBAL) for c in range(channels.channelCount(GLOBAL)))
    for i in range(1, count):
        name = mixer.getTrackName(i)
        if (name and name != "Insert %d" % i) or any(mixer.isTrackPluginValid(i, s) for s in range(MIXER_SLOTS)):
            used.add(i)
    pending = sorted(t for t in used if 0 <= t < count)
    scanned = set()
    while pending:
        i = pending.pop()
        if i in scanned:
            continue
        scanned.add(i)
        sends = row(i)["sends"]
        for target in range(count):
            if target != i and mixer.getRouteSendActive(i, target):
                sends.append([target, mixer.getRouteToLevel(i, target)])
                if target not in scanned:
                    pending.append(target)
    return [rows[i] for i in sorted(rows)]


def _patterns():
    """`state.patterns` - all non-default patterns plus the selected one, in one round trip."""
    total = patterns.patternCount()
    last = patterns.patternMax()
    selected = patterns.patternNumber()
    found = []
    number = 1
    while len(found) < total and number <= last:
        if not patterns.isPatternDefault(number):
            found.append(number)
        number += 1
    numbers = set(found)
    if 1 <= selected <= last:
        numbers.add(selected)
    return {
        "selected": selected,
        "patterns": [
            {
                "number": number,
                "name": patterns.getPatternName(number),
                "length_beats": patterns.getPatternLength(number) / 4.0,
            }
            for number in sorted(numbers)
        ],
    }


_edits = 0
_outside = 0  # those of them made outside this script's turns: by hand, or by the Bridge
_seen = None  # FL's undo history at the last look
_flag = None  # FL's changed flag then
_steps = None  # the selected pattern and its steps, as last read
_redrawn = False  # whether FL has drawn a pattern again since
_clean = False  # whether FL said, at the last look, that a file holds everything
_unflagged = None  # the Bridge's count of saves when this script last made a change of UNFLAGGED
_bridge_at = (-1, -1)  # the mixer track and slot the Bridge was last found in

UNFLAGGED = ("patterns.setPatternName",)  # changes that FL saves, but not one its changed flag shows (live)
UNDO_STEPS = 100  # the steps FL's undo history keeps, in a ring


def _history():
    return general.getUndoHistoryPos(), general.getUndoHistoryCount(), general.getUndoHistoryLast()


def _undo_position():
    """The steps in FL's undo history, less those undone."""
    return (general.getUndoHistoryPos() - general.getUndoHistoryLast()) % UNDO_STEPS


def _ask_saves():
    """The Bridge's own number and the saves of FL's it has seen, or None when the song has no Bridge that says."""
    try:
        number, saves = plugins.getName(*_find_bridge(), 0, 0).split()
        return [int(number), int(saves)]
    except ValueError:
        return None


def _read_steps():
    """The selected pattern and which steps of its channels are set."""
    number = patterns.patternNumber()
    length = patterns.getPatternLength(number)
    return number, [[channels.getGridBit(c, s, GLOBAL) for s in range(length)] for c in range(channels.channelCount(GLOBAL))]


def _look(own=False, closely=True):
    """Count a change since the last look: one by hand, unless this script just made it. FL's undo history shows
    it, or its changed flag going up. A step set through ``channels.setGridBit``, as the pads of some keyboards
    do, adds nothing to the history, and in a song with unsaved changes nothing to the flag (live), so the steps
    themselves are read: on a close look, and once FL has drawn a pattern again. Selecting a pattern raises the flag
    too (live) and is no change. An undo and a new edit made between two looks, or such a step in a pattern
    that was left before a look, can leave all as it was, so a count that did not move proves nothing:
    no overwrite may rest on it alone."""
    global _edits, _outside, _seen, _flag, _steps, _redrawn, _clean, _unflagged
    seen, flag, steps = _history(), general.getChangedFlag(), _steps
    if _unflagged is not None and _ask_saves() != _unflagged:
        _unflagged = None
    _clean = type(flag) is int and flag == 0 and _unflagged is None  # False, 0.0 and None are not FL saying so
    if closely or _redrawn or _steps is None or (seen, flag) != (_seen, _flag):
        steps, _redrawn = _read_steps(), False
    if _seen is not None and _steps is not None:
        selected = steps[0] != _steps[0]
        raised = _flag == 0 and type(flag) is int and flag != 0
        if seen != _seen or (steps != _steps and not selected) or (raised and (own or not selected)):
            _edits, _outside = _edits + 1, _outside + (not own)
    _seen, _flag, _steps = seen, flag, steps


def _own(change, op=None):
    """Make a change of this script's, and count the steps it adds as its own."""
    global _unflagged
    _look()
    try:
        return change()
    finally:
        if op in UNFLAGGED:
            _unflagged = _ask_saves()
        _look(own=True)


def _undo_probe():
    """`state.undo_probe` - every undo-history *getter* FL exposes, the count of their changes and of those
    made outside this script's turns, whether the song has no unsaved change, and what its Bridge says of FL's
    saves, in one round trip."""
    _look()
    pos, count, last = _history()
    return {
        "history_pos": pos,
        "history_count": count,
        "history_last": last,
        "history_hint": general.getUndoLevelHint(),
        "edits": _edits,
        "outside": _outside,
        "clean": _clean,
        "saves": _ask_saves(),
    }


def _saved(outside, saves, path, size, modified):
    """`state.saved` - whether the open song is the file at ``path`` as the engine read it: nothing was edited or
    saved since the engine looked, FL has no unsaved change, and the file is that size and time still. This
    shares the turn with the edit that relies on it. FL names no folder, so that ``path`` is the file FL has
    open is for the engine to know (session/live.py OpenFile).
    -> {"saved": True, "path", "size", "modified_ns"}, or {"saved": False, "why": what stands against it}."""
    _look()
    if _outside != outside or not _clean:
        return {"saved": False, "why": "the song may have changes that its file does not"}
    if saves is None or _ask_saves() != saves:
        return {"saved": False, "why": "the song may have been saved into another folder"}
    try:
        found = os.stat(path)  # noqa: PTH116 - FL's Python; no other use of pathlib here
    except OSError:  # moved, deleted or locked: nothing says the song is that file
        return {"saved": False, "why": "the song's file could not be found"}
    if (found.st_size, found.st_mtime_ns) != (size, modified):
        return {"saved": False, "why": "the song's file was just saved or replaced"}
    return {"saved": True, "path": path, "size": size, "modified_ns": modified}


def _save(saves):
    """`ctl.save` - have FL save the open song, unless it saved since the engine looked: a Save As would make
    this one write another file. FL does it later, in a turn of its own, and only the Bridge shows that it has
    (session/controls.py still_saving), so a song without one is not saved. -> whether FL was asked."""
    if saves is None or _ask_saves() != saves:
        return False
    # 1 is the pressed value [ASSUMED - live-verify]
    transport.globalTransport(midi.FPT_Save, 1, midi.PME_System, midi.GT_All)
    return True


def _edit(args, kwargs):
    """`ctl.edit` - [command, its text's hash, target]: put FL on the target and have the Bridge run the
    command there, all in this turn of FL's main thread, where edits by hand are made too, so none comes
    between the check and the edit. A target with ``saved`` is overwritten, so the song must still be the
    file its notes were read from (_saved).
    The Bridge answers two questions about a command, asked by its number through FL's own
    ``plugins.getName``: first which text it holds, then, asked once more, it runs that text.
    -> {"ran": whether the Bridge ran it, None when FL did not say, "why": what stopped it, or None}."""
    if kwargs or len(args) != 3:
        raise ValueError("edit requires a command, its hash and a target")
    command, wanted, target = args
    pattern, channel, name, start, saved = [target[k] for k in ("pattern", "channel", "name", "start", "saved")]
    if saved is not None:
        song = _saved(*saved)
        if song["saved"] is not True:
            return {"ran": False, "why": song["why"]}
    track, slot = _find_bridge()
    # The pattern comes first: a song can store a channel with a pattern, and FL selects it on every
    # switch to that pattern (live, FL 2026).
    if pattern is not None:
        patterns.jumpToPattern(pattern)
    if channel is not None:
        channels.selectOneChannel(channel, GLOBAL)
    number, _, held = plugins.getName(track, slot, 0, command).partition(" ")
    if not number or held != wanted:
        return {"ran": False, "why": "the FL MCP plugin did not have this edit"}
    if pattern is not None and patterns.patternNumber() != pattern:
        return {"ran": False, "why": "FL Studio stayed on pattern %d" % patterns.patternNumber()}
    if channel is not None:
        selected = _selected_channels()
        if selected != [channel] or type(selected[0]) is not int:  # True and 1.0 are not FL naming channel 1
            return {"ran": False, "why": "FL Studio selected channels %s" % selected}
        if name is not None:
            now = channels.getChannelName(channel, GLOBAL) or "Channel %d" % channel  # as the engine shows one without a name
            if now != name:
                return {"ran": False, "why": "channel %d is now %s" % (channel, now)}
    if start is not None and arrangement.selectionStart() != start:
        return {"ran": False, "why": "the playlist selection moved"}
    try:
        ran = plugins.getName(track, slot, 0, int(number)) == "ran"
    except Exception as exc:  # not raised: the engine repeats a call FL refused, and this one may have run
        return {"ran": None, "why": "FL Studio did not say whether the edit ran: %s" % exc}
    return {"ran": ran, "why": None if ran else "the FL MCP plugin refused this edit"}


def _selected_channels():
    """Every channel selected in FL; [-1] when none is."""
    found = [channels.selectedChannel(1, 0, 1)]
    # selectedChannel(canBeNone, offset) is the selected channel after the first ``offset``, or the
    # last one when fewer are selected (live, API 45).
    while (channel := channels.selectedChannel(1, len(found), 1)) not in found:
        found.append(channel)
    return found


def _set_mutes(args, kwargs):
    """`ctl.set_mutes` - set many channels' mutes in one round trip, each explicitly (1 mutes,
    0 unmutes; never a toggle, so a repeat is harmless), and read every one back:
    [[index, 0 or 1], ...] -> [[index, muted], ...]. A solo render on a 23-channel song
    sent each change as its own pair of requests around playback, and FL stopped
    answering midway (issue #309)."""
    if kwargs or len(args) != 1 or not isinstance(args[0], list):
        raise ValueError("set_mutes requires one list of [channel index, 0 or 1] pairs")
    for index, value in args[0]:
        channels.muteChannel(index, value, GLOBAL)
    return [[index, bool(channels.isChannelMuted(index, GLOBAL))] for index, _ in args[0]]


def _set_hold(args, kwargs):
    """`ctl.hold` - [the number now, the next one or None]: from here on only edits with the next number run. The
    engine that asks has first made sure that no other is alive with the number now (session/editor.py), and a
    request that came late finds another number and changes nothing. A job runs on between requests, so it has to
    end first."""
    global _hold
    if kwargs or len(args) != 2:
        raise ValueError("hold requires the number now and the next one")
    if args[0] != _hold:
        raise ValueError("another engine has taken over")
    if _jobs["current"] is not None:
        raise RuntimeError("FL is still playing or recording for the last one")
    _hold = args[1]
    return True


def _plugin_params(args, kwargs):
    """`state.plugin_params` - a plugin's parameters in one round trip: [index, slot, query,
    limit] -> [[param, name, value, shown], ...], the first ``limit`` whose name holds
    ``query`` (case-insensitive; None takes every one). ``index`` is a channel with slot -1,
    else a mixer track; ``shown`` is FL's text for the value, or None where the plugin gives
    none. A request per name, value and text took about 20 s for 40 parameters (arena runs,
    2026-12-04)."""
    if kwargs or len(args) != 4:
        raise ValueError("plugin_params requires [index, slot, query or None, limit]")
    index, slot, query, limit = args
    needle = query.lower() if query else None
    rows = []
    for param in range(plugins.getParamCount(index, slot, GLOBAL)):
        if len(rows) >= limit:
            break
        name = plugins.getParamName(param, index, slot, GLOBAL)
        if needle is not None and needle not in name.lower():
            continue
        try:
            shown = plugins.getParamValueString(param, index, slot, GLOBAL) or None
        except Exception:  # FL gives this text for some plugins only
            shown = None
        rows.append([param, name, plugins.getParamValue(param, index, slot, GLOBAL), shown])
    return rows


# ---------------------------------------------------------------------------
# Jobs. Recording is the documented way FL writes automation and puts a pattern in the
# playlist live (docs/research/arrangement-automation-live-2026-11-09.md). FL records a
# control's moves into the selected pattern while it records, and in song mode it adds
# that pattern's clip where playback started (FL manual, "Recording automation" and
# "Note / MIDI recording"). A job runs on OnIdle, one step per tick, because the record
# question FL may ask is a modal that froze FL when raised inside OnSysEx (live). Listening
# is a job too: read over MIDI, the meters came every 150 ms and 40 ms late, so a hit at the
# end of a bar was missed and one after it was heard (issue #501).
# ---------------------------------------------------------------------------

# Name FL gives the Bridge effect; its slot's mix level is the inert control a placement
# records (the Bridge passes audio through unchanged, so its mix changes nothing heard).
BRIDGE_PLUGIN_NAME = "FL MCP Bridge"
# FL's transport state (recording armed, playing) shows a few ticks after the call.
JOB_STEP_SECONDS = 3.0
# A playhead that gets no further through the job's window for this long ends the job.
JOB_STALLED_SECONDS = 5.0
# A listen fails when this much of its bars passes between two readings, because FL was too busy
# or someone moved it: a clap's meter falls from 0.63 to 0.05 in that time (live), so a hit there
# may have gone unheard. FL reads every 50 ms when it is well.
UNREAD_SECONDS = 0.5
# getTrackPeaks mode: the louder of left and right (IL API stubs, midi.PEAK_LR).
PEAK_LR = 2
# A failed job keeps FL stopped and not recording this long before reporting.
JOB_CLEANUP_SECONDS = 1.0
# A play job listens for active playlist tracks from this tick on: before it, FL may still show the last playback's.
ACTIVITY_SETTLE_TICKS = 3
# A playback keeps at most this many samples, evenly spaced, and reports them only once
# it ends: a status carrying every tick's sample (about 400 for 16 beats), asked for
# five times a second while FL played, was followed by FL no longer answering (take,
# 2026-11-09), the kind of flood #317 removed from the meters.
SAMPLE_ROWS_MAX = 64

_jobs = {"current": None, "last": None, "seq": 0}


def _now():
    return time.time()


def _is_bridge(track, slot):
    return mixer.isTrackPluginValid(track, slot) and plugins.getPluginName(track, slot) == BRIDGE_PLUGIN_NAME


def _find_bridge():
    global _bridge_at
    if _bridge_at[0] in range(mixer.trackCount()) and _is_bridge(*_bridge_at):
        return _bridge_at
    for track in range(mixer.trackCount()):
        for slot in range(MIXER_SLOTS):
            if _is_bridge(track, slot):
                _bridge_at = track, slot
                return _bridge_at
    raise ValueError("no mixer track holds the FL MCP plugin")


def _target_event(target):
    """FL's REC event id for a control: a channel's volume, pan or plugin parameter, a
    mixer track's volume or pan, an effect's parameter or mix level, or the Bridge's mix."""
    kind, param = target.get("kind"), target.get("param")
    if kind == "channel":
        base = channels.getRecEventId(target["channel"], GLOBAL)
        named = {"volume": midi.REC_Chan_Vol, "pan": midi.REC_Chan_Pan}
        if param in named:
            return base + named[param]
        if isinstance(param, int) and param >= 0:
            return base + midi.REC_Chan_Plugin_First + param
    elif kind == "mixer":
        base = mixer.getTrackPluginId(target["track"], 0)
        named = {"volume": midi.REC_Mixer_Vol, "pan": midi.REC_Mixer_Pan}
        if param in named:
            return base + named[param]
    elif kind == "effect":
        base = mixer.getTrackPluginId(target["track"], target["slot"])
        if param == "mix":
            return base + midi.REC_Plug_MixLevel
        if isinstance(param, int) and param >= 0:
            return base + midi.REC_Plug_Plugin_First + param
    elif kind == "bridge":
        track, slot = _find_bridge()
        return mixer.getTrackPluginId(track, slot) + midi.REC_Plug_MixLevel
    raise ValueError("cannot automate %r" % (target,))


def _value_at(points, tick):
    """The straight-line value of ``points`` ([[tick, 0..1], ...], sorted) at ``tick``."""
    if tick <= points[0][0]:
        return points[0][1]
    for i in range(1, len(points)):  # FL's Python 3.9 has no itertools.pairwise
        (t0, v0), (t1, v1) = points[i - 1], points[i]
        if tick <= t1:
            return v0 + (v1 - v0) * (tick - t0) / max(1, t1 - t0)
    return points[-1][1]


def _start_job(args, kwargs):
    """`ctl.record` - start one job: a recording or a playback of the song, or a listen to
    whichever of the song and the pattern FL is set to play; `ctl.job` reports it.

    spec: {"mode": "record" | "play" | "listen", "start": abs tick, "length": ticks,
    "pattern": record into (record), "target": control (record: what is recorded; play:
    what is sampled, optional), "points": [[tick from start, 0..1], ...] (record; None
    holds the control's current value), "tracks": play reads which playlist tracks are
    active at any tick (FL shows a clip's only while a note of it sounds), "marker": the name of the time marker FL needs to start past the
    song's end, "meters": the mixer tracks a listen keeps the loudest peak of, "lap": the
    looping pattern's length in ticks (listen in pattern mode)}."""
    if kwargs or len(args) != 1 or not isinstance(args[0], dict):
        raise ValueError("a job takes one spec object")
    if _jobs["current"] is not None:
        raise RuntimeError("a job is already running")
    spec = dict(args[0])
    if spec.get("mode") not in ("record", "play", "listen"):
        raise ValueError("mode must be record, play or listen")
    event = _target_event(spec["target"]) if spec.get("target") else None
    if transport.isRecording():  # toggling record would end the person's own recording
        raise RuntimeError("FL is already recording")
    if spec["mode"] == "record":
        if event is None:
            raise ValueError("a recording needs a target")
        points = spec.get("points") or [[0, device.getLinkedValue(event)]]
    else:
        points = None
    _jobs["seq"] += 1
    _jobs["current"] = {
        "id": _jobs["seq"], "spec": spec, "event": event, "points": points, "phase": "prepare",
        "since": _now(), "events": 0, "first": None, "last": None, "gaps": [0] * SAMPLE_ROWS_MAX, "rows": [],
        "tracks": None, "ticks": 0, "laps": 0, "peaks": [[track, 0.0] for track in spec.get("meters", [])],
        "loop": transport.getLoopMode() if spec["mode"] == "listen" else 1,
        "owed": None,  # the undo position FL's step for this take will have, until FL makes it
    }
    return {"job": _jobs["seq"]}


def _job_status(args, kwargs):
    job = _jobs["current"] or _jobs["last"]
    if job is None:
        return None
    keys = ("id", "phase", "events", "first", "last", "tracks", "error")
    status = {key: job.get(key) for key in keys}
    if job["phase"] in ("done", "failed"):
        status["rows"] = job["rows"]
        status["peaks"] = job["peaks"]
        status["gaps"] = job["gaps"]
    return status


def _finish(job, error=None):
    job["phase"] = "failed" if error is not None else "done"
    if error is not None:
        job["error"] = error
    _jobs["last"], _jobs["current"] = job, None


def _fail(job, error):
    """Stop the job and leave FL stopped and not recording before reporting it failed:
    an arm FL shows a tick or more later is undone too (JOB_CLEANUP_SECONDS)."""
    job["error"], job["phase"], job["since"], job["disarm_sent"] = error, "cleanup", _now(), False


def _cleanup_step(job):
    for step in (_cleanup_stop, _cleanup_disarm):
        with contextlib.suppress(Exception):  # one failing call must not skip the other
            step(job)
    settled = not job.get("playing_seen") and not job.get("recording_seen")
    waited = _now() - job["since"]
    if (settled and waited >= JOB_CLEANUP_SECONDS) or waited >= 3 * JOB_CLEANUP_SECONDS:
        _finish(job, job["error"])


def _cleanup_stop(job):
    job["playing_seen"] = bool(transport.isPlaying())
    if job["playing_seen"]:
        transport.stop()


def _cleanup_disarm(job):
    job["recording_seen"] = bool(transport.isRecording())
    if job["recording_seen"] and not job["disarm_sent"]:
        transport.record()
        job["disarm_sent"] = True
    elif not job["recording_seen"]:
        job["disarm_sent"] = False


def _cancel_job(args, kwargs):
    """`ctl.cancel` - the engine stopped waiting: stop the job, leave FL stopped, not recording."""
    job = _jobs["current"]
    if job is None or job["phase"] == "cleanup":
        return None
    _fail(job, "the engine stopped waiting for it")
    return job["id"]


def _take_landed():
    """Whether what changed since the last look is the one step FL makes when a take stops. FL 26.1.6 makes it
    in the turn that stops the take, 26.2.3 after it (live). Any other change, or one more, is by hand."""
    job = _jobs["current"]
    if job is not None and _history() == _seen:
        return job["spec"]["mode"] == "record"  # FL can mark the song changed while it records
    if job is None or job["owed"] is None:
        return False
    owed, job["owed"] = job["owed"], None
    return (_undo_position(), general.getUndoHistoryLast()) == (owed, 0)


def _job_tick():
    job = _jobs["current"]
    if job is None:
        return
    if job["phase"] == "cleanup":
        _cleanup_step(job)
    else:
        try:
            _job_step(job)
        except Exception as exc:
            _fail(job, "%s: %s" % (type(exc).__name__, exc))
    _look(own=True, closely=False)


def _playhead(job):
    """Where FL is playing, in ticks from the start of the song or of the pattern's first pass.
    In song mode getSongPos stops at the song's end; in pattern mode currentTime stays 0 and
    getSongPos starts over with each pass (live)."""
    if job["loop"] == 1:
        return arrangement.currentTime(0)
    pos, lap = job["laps"] + transport.getSongPos(midi.SONGLENGTH_ABSTICKS), job["spec"]["lap"]
    if job["last"] is not None and pos < job["last"] and _ended(job, job["laps"] + lap):
        job["laps"] += lap
        pos += lap
    return pos


def _ended(job, end):
    """Whether FL going back is its loop at ``end``: it had played to within a tick or two of there."""
    return end - job["last"] <= 2 * max(job["gaps"])


def _unread(job, pos):
    """The seconds of the bars FL played since the last reading, at its tempo now."""
    since = job["spec"]["start"] if job["last"] is None else job["last"]
    return (pos - since) / general.getRecPPQ() * 60000.0 / mixer.getCurrentTempo()


def _job_step(job):
    spec, phase = job["spec"], job["phase"]
    start, end = spec["start"], spec["start"] + spec["length"]
    waited = _now() - job["since"]

    def advance(next_phase):
        job["phase"], job["since"] = next_phase, _now()

    if phase == "prepare":
        if transport.isPlaying():  # start() would pause it, not play from the start
            transport.stop()
        if spec["mode"] == "record":
            patterns.jumpToPattern(spec["pattern"])
        if transport.getLoopMode() != job["loop"]:
            transport.setLoopMode()
        advance("song")
    elif phase == "song":
        # The song position means the song's only once FL is in song mode, and FL moves
        # it no further than the song's end; a time marker extends the song (live).
        if transport.getLoopMode() == job["loop"] and not transport.isPlaying():
            if job["loop"] == 1 and start > transport.getSongLength(midi.SONGLENGTH_ABSTICKS) + 1:
                if spec["mode"] != "record":  # nothing plays past the song's end
                    job["tracks"] = []
                    _finish(job)
                    return
                arrangement.addAutoTimeMarker(start, spec.get("marker") or "")
            transport.setSongPos(start, midi.SONGLENGTH_ABSTICKS)
            if spec["mode"] == "record":
                transport.record()
                advance("arming")
            else:
                advance("placed")
        elif waited > JOB_STEP_SECONDS:
            _fail(job, "FL did not stop and switch to song mode")
    elif phase == "arming":
        if transport.isRecording():
            advance("placed")
        elif waited > JOB_STEP_SECONDS:
            _fail(job, "FL did not arm recording")
    elif phase == "placed":
        if abs(_playhead(job) - start) <= 1:
            transport.start()
            advance("starting")
        elif waited > JOB_STEP_SECONDS:
            _fail(job, "FL did not move to the start position")
        else:  # the song's new end (a marker) may show a tick later
            transport.setSongPos(start, midi.SONGLENGTH_ABSTICKS)
    elif phase == "starting":
        if transport.isPlaying():
            advance("running")
        elif waited > JOB_STEP_SECONDS:
            _fail(job, "FL did not start playing")
    elif phase == "running":
        # Only a person stops FL mid-take, and a stop rewinds, so nothing below may read it as the end.
        if not transport.isPlaying():
            done = max(0, (job["last"] or start) - start) / general.getRecPPQ()
            total = spec["length"] / general.getRecPPQ()
            _fail(job, "playback was stopped %.1f beats into the %.1f being %s" % (
                done, total, "recorded" if spec["mode"] == "record" else "played"))
            return
        pos = _playhead(job)
        # FL went back to the song's start: from bar 1 that is not before the start, so
        # any step backwards counts (a take from bar 1 to the song's end played on).
        looped = job["last"] is not None and pos < job["last"]
        if spec["mode"] == "listen" and _unread(job, min(pos, end)) > UNREAD_SECONDS:
            _fail(job, "%.1f s of the bars passed between two readings" % _unread(job, min(pos, end)))
            return
        if start <= pos < end and not looped:
            job["first"] = pos if job["first"] is None else job["first"]
            if job["last"] is None or pos > job["last"]:
                job["since"] = _now()
            # The widest step between ticks in each of SAMPLE_ROWS_MAX spans of the take: a
            # recorded value holds that long on playback, and one slow tick widens only its span.
            if job["last"] is not None:
                span = min(SAMPLE_ROWS_MAX - 1, int((pos - start) * SAMPLE_ROWS_MAX // max(1, spec["length"])))
                job["gaps"][span] = max(job["gaps"][span], pos - job["last"])
            job["last"] = pos
            job["ticks"] += 1
            if spec["mode"] == "record":
                value = _value_at(job["points"], pos - start)
                general.processRECEvent(job["event"], round(value * midi.FromMIDI_Max), midi.REC_MIDIController)
                job["events"] += 1
            elif spec["mode"] == "listen":
                job["peaks"] = [[t, max(peak, mixer.getTrackPeaks(t, PEAK_LR))] for t, peak in job["peaks"]]
            else:
                spacing = spec["length"] / SAMPLE_ROWS_MAX
                if job["event"] is not None and (not job["rows"] or pos - job["rows"][-1][0] >= spacing):
                    job["rows"].append([pos, device.getLinkedValue(job["event"])])
        listening = pos < end and not looped and job["ticks"] >= ACTIVITY_SETTLE_TICKS
        if spec.get("tracks") and (listening or (pos >= end and job["tracks"] is None)):
            active = {t for t in range(1, playlist.trackCount() + 1) if playlist.getTrackActivityLevel(t) > 0}
            job["tracks"] = sorted(active.union(job["tracks"] or ()))
        if looped and not _ended(job, end):
            _fail(job, "playback jumped back before the take ended")
        elif pos >= end or looped:
            before = _undo_position()
            transport.stop()
            if spec["mode"] == "record" and _undo_position() == before:
                job["owed"] = (before + 1) % UNDO_STEPS
            advance("stopping")
        elif _now() - job["since"] > JOB_STALLED_SECONDS:
            _fail(job, "FL's playhead stood still or left the bars asked for")
    elif phase == "stopping":
        if not transport.isPlaying():
            if spec["mode"] == "record":
                transport.record()
                advance("disarming")
            else:
                transport.setSongPos(start, midi.SONGLENGTH_ABSTICKS)
                _finish(job)
        elif waited > JOB_STEP_SECONDS:
            _fail(job, "FL did not stop")
    elif phase == "disarming":
        if not transport.isRecording():
            transport.setSongPos(start, midi.SONGLENGTH_ABSTICKS)
            _finish(job)
        elif waited > JOB_STEP_SECONDS:
            _fail(job, "FL did not stop recording")


COMPOSITE_OPS = {
    "state.snapshot": lambda args, kwargs: _state_snapshot(),
    "state.undo_probe": lambda args, kwargs: _undo_probe(),
    "state.saved": lambda args, kwargs: _saved(*args),
    "state.mixer": lambda args, kwargs: _mixer_tracks(),
    "state.patterns": lambda args, kwargs: _patterns(),
    "state.plugin_params": _plugin_params,
    "ctl.save": lambda args, kwargs: _save(*args),
    "ctl.edit": lambda args, kwargs: _own(lambda: _edit(args, kwargs)),
    "ctl.set_mutes": lambda args, kwargs: _own(lambda: _set_mutes(args, kwargs)),
    "ctl.record": _start_job,
    "ctl.job": _job_status,
    "ctl.hold": _set_hold,
    "ctl.cancel": _cancel_job,
    "ctl.hello": lambda args, kwargs: _hello_fields(),
}
COMPOSITE_NAMESPACES = ("state.", "ctl.")
QUESTIONS = ("ctl.hello", "ctl.job", "ctl.hold")  # with every state.: what an engine may ask without the hold


# ---------------------------------------------------------------------------
# OnIdle deferral for FL's "unsafe at current time" guard. FL sometimes refused
# a mutating engine call (`mixer.setCurrentTempo` observed) when it was dispatched from the OnSysEx callback
# mid-engine-cycle, and the same call succeeded moments later from OnIdle.
# Requests now run from OnIdle (_serve_inbox); should FL still refuse one,
# rather than fail the request, park it and retry on each OnIdle tick until
# it lands or a bounded number of ticks pass, then report the original error.
# This is scoped to the direct ALLOWED-module passthrough below (where every
# mutating op lives); composite/read ops are unaffected.
# ---------------------------------------------------------------------------

# FL can remain busy for about 4s after loading a song at ~20ms per tick.
DEFER_MAX_TICKS = 200
_deferred_ops = []



# FL's names for calls that only read. Any other may add steps to its undo history.
READS = re.compile(r"\w+\.((get|is)[A-Z]|selectedChannel$|currentTimeHint$|liveSelection$|\w+(Count|Number|Max)$)")


def _resolve_fn(op):
    mod_name, _, fn_name = op.partition(".")
    mod = ALLOWED.get(mod_name)
    return getattr(mod, fn_name, None) if mod is not None and fn_name and not fn_name.startswith("_") else None


def _error_response(req_id, exc):
    return {
        "id": req_id,
        "ok": False,
        "err": f"{type(exc).__name__}: {exc}",
        "trace": traceback.format_exc(),
    }


def _retry_deferred_ops():
    """Consume once before dispatch. A failed reply cannot requeue a completed edit."""
    for _ in range(len(_deferred_ops)):
        if not _deferred_ops:  # OnProjectLoad may have retired this batch
            break
        entry = _deferred_ops.pop(0)
        _serve("run", entry["message"], entry.get("arrived"), entry["ticks"] + 1)


def _dispatch(message, arrived=None, ticks=0):
    # Per-session addressing (#150): the shared MIDI wire broadcasts to every
    # FL instance; a request tagged for another FL's process id is not ours.
    # Returning None sends no response, so the addressed FL is the only voice.
    target_pid = message.get("pid")
    if target_pid is not None and target_pid != os.getpid():
        return None
    req_id = message.get("id")
    if type(req_id) is not int or req_id < 0:
        return {"id": UNKNOWN_ID, "ok": False, "err": "invalid request id"}
    op = message.get("op", "")
    args = message.get("args", [])
    kwargs = message.get("kwargs", {})
    hold = None

    # A failed or incomplete load has no write recipient. Never accept a
    # broadcast save, even if it happened to arrive at the intended PID.
    if op == "ctl.save" or (_INSTANCE is None and op not in ("ping", "ctl.hello")):
        return None
    if op == "ctl.bound":
        # Old controllers don't know this operation and cannot execute its
        # payload. Other current controllers must not answer for the recipient.
        if not isinstance(args, list) or len(args) != 4 or args[0] != _INSTANCE:
            return None
        _, hold, op, args = args
        if not isinstance(op, str) or not isinstance(args, list):
            return {"id": req_id, "ok": False, "err": "invalid bound request"}
        # Keep the original envelope so a deferred retry rechecks the recipient and the hold.

    if op == "ping":
        return {"id": req_id, "ok": True, "ret": "pong"}

    may_edit = hold is not None and hold == _hold
    composite = COMPOSITE_OPS.get(op)
    if composite is not None:
        if not (may_edit or op in QUESTIONS or op.startswith("state.")):
            return {"id": req_id, "ok": False, "err": NOT_THE_EDITOR}
        try:
            return {"id": req_id, "ok": True, "ret": composite(args, kwargs)}
        except Exception as exc:
            return {"id": req_id, "ok": False, "err": f"{type(exc).__name__}: {exc}"}
    if op.startswith(COMPOSITE_NAMESPACES):
        return {"id": req_id, "ok": False, "err": f"unknown composite op {op!r}"}

    fn = _resolve_fn(op)
    if fn is None or not callable(fn):
        return {"id": req_id, "ok": False, "err": f"unknown op {op!r}"}
    reads = READS.match(op)
    if not (may_edit or reads):
        return {"id": req_id, "ok": False, "err": NOT_THE_EDITOR}
    owner = _INSTANCE
    try:
        ret = fn(*args, **kwargs) if reads else _own(lambda: fn(*args, **kwargs), op)
    except RuntimeError as exc:
        # A nested error can quote the guard after an edit already took effect.
        if owner == _INSTANCE and ticks < DEFER_MAX_TICKS and is_unsafe_guard(str(exc)):
            _deferred_ops.append({"message": message, "req_id": req_id, "ticks": ticks, "arrived": arrived})
            return None  # no response yet - OnIdle retries and replies when it lands or gives up
        return _error_response(req_id, exc)
    except Exception as exc:
        return _error_response(req_id, exc)
    return {"id": req_id, "ok": True, "ret": ret}


# ---------------------------------------------------------------------------
# Wire I/O
# ---------------------------------------------------------------------------

_reassembler = Reassembler()
_event_seq = [0]


def _send_frames(frame_type, payload_obj, msg_id=None):
    if device is None:
        return  # no MIDI out assigned yet, or running outside FL (tests)
    for frame in encode_message(frame_type, payload_obj, msg_id=msg_id):
        device.midiOutSysex(frame)  # device.midiOutSysex(message: bytes) - VERIFIED


def _send_response(response_dict):
    _send_frames(TYPE_RESPONSE, response_dict, msg_id=response_dict.get("id"))


def _send_event(op, fields=None):
    payload = {"op": op}
    if fields:
        payload.update(fields)
    _event_seq[0] += 1
    _send_frames(TYPE_EVENT, payload, msg_id=_event_seq[0])


def _hello_fields():
    return {
        "script_ver": SCRIPT_VER,
        "script_build": SCRIPT_BUILD,
        # ui.getVersion(mode=4) is the FL Studio version string. general.getVersion()
        # returns the *API* version (an int) - docs/05's draft table conflated the
        # two; corrected here.
        "fl_ver": ui.getVersion(),
        "fl_version": [ui.getVersion(mode) for mode in range(4)],
        "fl_pid": os.getpid(),
        "controller_id": _INSTANCE,
        "hold": _hold,
        "loaded_for": round(time.monotonic() - _LOADED, 3),
        "ppq": general.getRecPPQ(),
    }


# ---------------------------------------------------------------------------
# FL callbacks
# ---------------------------------------------------------------------------


def OnInit():
    _send_event("hello", _hello_fields())


# FL calls OnSysEx on its MIDI input thread and OnIdle on its main thread. A response sent
# from OnSysEx (device.midiOutSysex) waits for FL's main thread, and the main thread can
# itself be waiting on that MIDI input thread: FL then never answers again while its window
# stays responsive. A frozen FL showed exactly that (py-spy, fl-mcp-03, 2026-11-12, #328):
# the MIDI thread in OnSysEx -> midiOutSysex, waiting; the main thread in winmm's MIDI input,
# waiting on a lock. It struck automation takes, renders and meters alike, more often the
# more frames a request or a response took. So OnSysEx only queues what arrived, and OnIdle
# runs every request and sends every response, all on FL's main thread.
_inbox = []  # [("run", request, arrived) | ("answer", response, arrived), ...], in arrival order


def OnSysEx(event):
    try:
        decoded = decode_frame(event.sysex)
        if decoded is None:
            return  # not our traffic
        frame_type, payload = decoded
        if frame_type not in (TYPE_REQUEST, TYPE_CHUNK):
            return  # we only expect requests (and chunks of them) on our input port
        message = _reassembler.feed(frame_type, payload)
    except FrameError as exc:
        _inbox.append(("answer", {"id": UNKNOWN_ID, "ok": False, "err": str(exc)}, _now()))
        return
    except Exception as exc:
        _inbox.append(("answer", {"id": UNKNOWN_ID, "ok": False, "err": f"{type(exc).__name__}: {exc}"}, _now()))
        return
    if message is not None:  # None: a chunk buffered, awaiting the rest of this message
        _inbox.append(("run", message, _now()))


def _expired(message, arrived):
    """The engine stopped waiting: a request says how long it waits ("wait", seconds), and
    one that waited longer in the queue (FL skips OnIdle under a modal dialog) is dropped,
    so a change the engine already reported as failed cannot land late, or twice on a retry."""
    wait = message.get("wait")
    return isinstance(wait, (int, float)) and _now() - arrived > wait


def _serve(kind, item, arrived, ticks=0):
    try:
        if kind == "run":
            if not isinstance(item, dict) or (arrived is not None and _expired(item, arrived)):
                return
            response = _dispatch(item, arrived, ticks)
        else:
            response = item
        if response is not None:
            _send_response(response)
    except Exception:  # Keep serving the rest even if the output port failed.
        traceback.print_exc()


def _serve_inbox():
    """Run the requests OnSysEx queued and send their responses, on FL's main thread."""
    while _inbox:
        _serve(*_inbox.pop(0))


def OnIdle():
    """Count what was edited since the last turn, serve the queued requests, retry deferred operations and
    step the job."""
    try:
        if general is not None:
            _look(own=_take_landed(), closely=False)
    finally:
        _serve_inbox()
        _retry_deferred_ops()
        _job_tick()


def OnProjectLoad(status):
    """Retire the previous song before any queued work can reach the next."""
    global _INSTANCE, _reassembler, _edits, _outside, _seen, _hold
    _INSTANCE = _hold = None  # no request for the last song reaches this one, so its hold ends too
    _edits, _outside, _seen = 0, 0, None  # the counts are of one song, and each of its controller IDs begins them at 0
    _inbox.clear()
    _reassembler = Reassembler()
    # These have already passed ctl.bound. Even job cleanup can stop the
    # new song's transport, so discard it without making another FL call.
    _deferred_ops.clear()
    _jobs["current"] = _jobs["last"] = None
    if midi is not None and status == midi.PL_LoadOk:
        _INSTANCE = os.urandom(16).hex()
    _send_event("project_load", {"status": status})
    if _INSTANCE is not None:
        _send_event("hello", _hello_fields())


def OnRefresh(flags):
    """FL drew something again. This only leaves a mark for the next look: FL calls it for every change it shows, which
    while automation plays a mixer track's volume is every few milliseconds, so nothing may be sent or read here."""
    global _redrawn
    if flags & midi.HW_Dirty_Patterns:
        _redrawn = True


# No OnDirtyChannel or OnDirtyMixerTrack, and nothing sent from OnRefresh: a SysEx event for each call
# (which the engine never read) went out while FL played.
# After the first 16-bar take of a mixer-volume automation FL stopped answering for good
# (fl-mcp-03, 2026-11-10; docs/research/live-pumping-2026-11-10.md).
