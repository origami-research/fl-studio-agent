# 05 - The Controller Script (control plane)

`device_FLMCP.py` - a MIDI Controller Scripting device script running on FL's embedded
Python 3.9. It is a thin, dumb executor: decode SysEx → call the named API function →
encode the result. All intelligence lives in the MCP server.

## Environment constraints (design inputs)

- **Python 3.9**, embedded. No pip, no venv. Extra modules can be placed in FL's shared
  Python library folder [VERIFIED - manual], but v1 targets **zero dependencies
  beyond stdlib**, and treats even stdlib availability (`json`, `base64`) as
  [ASSUMED - Spike 3 verifies; both are pure-Python-representable if absent].
- **Threads**: FL calls `OnSysEx` on its MIDI input thread and `OnIdle` (about every 20 ms) on
  its main thread. So `OnSysEx` only queues the request it reassembled, and `OnIdle` runs every
  queued request and sends every response.
  A response sent from `OnSysEx` (`device.midiOutSysex`) waited for the main thread while the
  main thread waited on the MIDI thread, and FL never answered again while its window stayed
  responsive (py-spy on a frozen FL, #328).
  It struck automation takes, renders and meters, more often the more frames a request or
  response took; the traffic cuts of #311, #318 and #325 made it rarer, not impossible.
  A request is answered within one idle tick, and not while FL shows a modal dialog (FL does
  not call `OnIdle` then).
  Each request says how long the engine waits for it (`wait`, seconds); one still queued after
  that is dropped, so a change the engine already gave up on cannot land late.
  Slow handlers delay the whole app. Budget: <1 ms typical, hard-decompose anything larger.
- **No note read/write** - by design this plane never touches note data (see 01).
- The script survives project switches. Starting with controller 0.2.13, each
  `OnProjectLoad` invalidates the current controller ID, pending frames, deferred
  calls and jobs. Only `PL_LoadOk` assigns a fresh ID and announces
  `hello`. An old session cannot address the next song through `ctl.bound`,
  even when FL keeps its PID. Saving requires a bound request.

## Desktop checkpoint continuity

With a fresh matching numeric controller reply and one healthy Bridge on the
same PID, doctor can supply an opaque local `project_session` before a file is
chosen. A detected or configured Trial, failed load or uncertain match yields
`null`. The value identifies one loaded song in one controller lifetime. It
cannot prove a path, distinguish Save As without a load event or authenticate
the Bridge receiving a separate native request. No value changes only when FL
loads a song: loading the script again, or adding the Bridge again, changes this one too. The open file comes from the
Bridge's heartbeat (`song_file=`), and a checkpoint is refused while that is not
the file the host opened (`FLMCP_AGENT_PROJECT`).

Desktop sends `fl.save()` with the 64 lowercase hex value in
`params._meta["origamiresearch.co/project_session"]` on `tools/call`. The host
checks it before and after the bound save. Only success returns the value in
`result._meta` under the same key. Never supply a missing key, expose the key
to a model or log it. Calls without that metadata keep ordinary kernel semantics.

`fl.require_saved()`, sent the same way, succeeds only when FL has nothing its file lacks and that file is known to
be the one FL has open (`state.saved`); any other answer is an error. It never saves or edits. It holds for the
moment it was asked, so Desktop compares its copy with the file before it puts another version in place. Only a
host sends it: the SDK reference does not list it.

Both calls then name that file in `result._meta`, next to the key:
`"origamiresearch.co/saved_song": {"saved": true, "path": …, "size": …, "modified_ns": …}`, with the size and time FL's
own side compared in that turn. `modified_ns` is larger than the integers JavaScript holds exactly. An error carries
neither the key nor this.

Every other `run` after the first such save answers in `result._meta["origamiresearch.co/song_changed"]` whether the
song has a change since the save that `fl` has no record of making. It is `true` or `false`, and absent when FL did not
answer or its count began again since the save. Desktop goes on with its message only on `false`.

FL and the Bridge name the open song without its folder, and Save As into another folder keeps the name. So a name, a
time or the file the host opened never shows which file is open. The Bridge does: it sees the `.flp` that FL reads the
song from or writes it to, and reports its path, size and time with its own number and the count of saves it has seen
(`saves=`). No other Bridge has that number while FL runs, also not after FL has unloaded this one with its song. The controller asks the Bridge of the open song for the same number and count, so equal answers are about
the open song as it is now. While they differ, or the Bridge saw no file, or the file is no longer as FL left it, both
calls, every overwrite and every read of notes from the file are refused. In a song the host opened FL is not asked to
save then either. In any other song a save the model asked for shows the file, and fl follows FL to it.
`ctl.save(saves)` saves only while the song's Bridge counts saves and FL has made no other since the engine looked, in that
same turn, and returns whether it did. FL makes the save later. The engine, not the script, remembers that it asked, because FL can load the script again meanwhile. See ENGINE-OPEN-FILE and ENGINE-SAVES in [design-decisions.md](design-decisions.md).

## Structure

```
Settings/Hardware/FLMCP/
└── device_FLMCP.py     # single file, no imports beyond stdlib + FL modules
```

```python
# name=FLMCP Bridge Script
# receiveFrom=FLMCP Req

import transport, mixer, channels, patterns, playlist
import plugins, ui, general, arrangement, device
import json, base64   # availability validated in Spike 3

PROTO_VER = 1
MAGIC = (0x7D, 0x4D, 0x43)   # 0x7D + "MC"

def OnInit():
    _send_event({"op": "hello",
                 "script_ver": "0.1.0",
                 "fl_ver": ui.getVersion(),
                 "ppq": general.getRecPPQ()})   # [ASSUMED name - Spike 3]

def OnSysEx(event):                      # FL's MIDI input thread: queue only
    frame = _decode(event.sysex)          # validate magic+version, reassemble chunks
    if frame is not None:
        _inbox.append((frame, time.time()))

def OnIdle():                             # FL's main thread: run and answer
    while _inbox:
        frame, arrived = _inbox.pop(0)
        if time.time() - arrived > frame.get("wait", inf):
            continue                      # the engine stopped waiting: never run it late
        result = _dispatch(frame)         # table lookup, execute, capture errors
        if result is not None:            # None: deferred, answered when it lands
            _send_response(result)        # chunked if >512B
```

### The dispatch table

The wire `op` is `<module>.<function>`. Dispatch is a **whitelist**, not
`getattr` on arbitrary strings:

```python
ALLOWED = {
    "transport": transport, "mixer": mixer, "channels": channels,
    "patterns": patterns, "playlist": playlist, "plugins": plugins,
    "ui": ui, "general": general, "arrangement": arrangement,
}

def _dispatch(frame):
    mod_name, _, fn_name = frame["op"].partition(".")
    if mod_name == "state":  return _composite(frame)       # snapshot ops
    if mod_name == "ping":   return {"id": frame["id"], "ok": True, "ret": "pong"}
    mod = ALLOWED.get(mod_name)
    fn = getattr(mod, fn_name, None) if mod else None
    if fn is None:
        return {"id": frame["id"], "ok": False, "err": f"unknown op {frame['op']}"}
    try:
        return {"id": frame["id"], "ok": True, "ret": fn(*frame.get("args", []))}
    except Exception as e:
        return {"id": frame["id"], "ok": False, "err": f"{type(e).__name__}: {e}"}
```

Passing raw FL API calls over the wire (rather than bespoke commands) means new
capability = server-side change only. The whitelist plus FL's own API surface is the
security boundary; there is no `eval`, no `exec`, no arbitrary code execution. (This is
where we deliberately diverge from Flapi, which is a general remote REPL. An MCP server
driven by a model should expose named functions, not an interpreter.)

### Channel indices are global

Every channel index on the wire is FL's global index, the one the song file uses.
FL's channel functions otherwise count only the channels in the channel rack's active filter group, so with a group showing, channel 0 can be any channel and a write lands on the wrong one.
The composites pass FL's `useGlobalIndex` flag themselves (`channelCount(1)`, `getChannelName(i, 1)`, ...), and the server's `ControlLink.request` appends it to every direct `channels.*` and `plugins.*` call (`GLOBAL_INDEX_FLAG_AT` in `session/link.py`), whose caller passes every argument before it.

### Composite ops (`state.*`)

Round trips are the expensive resource, so common read patterns get single-frame
composites executed script-side:

- `state.snapshot` → `{ppq, tempo*, playing, song_pos, current_pattern, pattern_count,
  channels: [{idx, name, muted, vol, pan, target_mixer_track}], mixer: [{idx, name,
  vol, pan, muted, solo}] }` (*tempo read via `mixer.getCurrentTempo()`
  [ASSUMED name - Spike 3]).
- `ctl.set_mutes([[channel, 0|1], ...])` → `[[channel, muted], ...]`: sets many channel
  mutes explicitly in one round trip and reads each back; a solo or mute render uses it
  once each way (issue #309).
- `ctl.record(spec)` → `{job}`, `ctl.job()` → its phase and, once it is "done" or "failed",
  what it measured, `ctl.cancel()`: one job at a time, run on `OnIdle`, that plays FL over a
  window of ticks and leaves it stopped. It records a control's moves, plays the song back
  sampling a control, or listens: the loudest `mixer.getTrackPeaks` of each track asked for,
  read only while the playhead is inside the window (`fl.meters`, issue #501).
- `ctl.edit(command, hash, target)` → `{ran, why}`: selects the target and has the Bridge run the command there,
  in one turn of FL's main thread, where edits by hand are made too. A target with `saved`, which every
  overwrite of notes has, is first held to `state.saved`.
- `state.saved(outside, saves, path, size, mtime_ns)` → `{"saved": true, "path", "size", "modified_ns"}`, or
  `{"saved": false, "why"}` when the open song may not be that file as it was read: it must be `clean`
  (below), no change may have come from outside this script since `outside` was counted, FL must have saved nothing
  since `saves` was, and the file must still have that size and time.
- `state.undo_probe()` → FL's undo position, `edits` (how often it changed), `outside` (how
  many of those changes came between this script's turns: the Bridge's or the user's), `clean` (whether
  FL's changed flag is the integer 0 and FL has saved since this script last named a pattern, which that flag does not
  show) and `saves` (`[number, count]`: the number of the Bridge in the open song and the saves it has seen; null
  with no Bridge). The Bridge's heartbeat repeats the two (`saves=`) beside the file FL has open (`song_file=`,
  `song_size=`, `song_modified_ns=`), so an equal answer shows that the file is the open song's.
- `state.plugin_params([index, slot, query or None, limit])` → `[[param, name, value,
  shown], ...]`: a plugin's parameters, filtered by a case-insensitive part of the name
  and capped at `limit`, read with `plugins.getParamCount/getParamName/getParamValue/
  getParamValueString` in one round trip (`shown` is None where FL gives no display
  text); `params()` and `effect.params()` are one call each.

## Control-plane capability inventory (v1)

What the MCP server may call through this script, grouped by FL module - the concrete
subset we commit to wiring and testing, chosen against the API Stubs docs:

| Module | v1 functions |
|---|---|
| `transport` | `start`, `stop`, `record`, `isPlaying`, `getSongPos`, `setSongPos`, `setLoopMode`, `globalTransport` |
| `patterns` | `patternNumber`, `patternCount`, `jumpToPattern`, `getPatternName`, `setPatternName`, `getPatternLength` |
| `channels` | `channelCount`, `selectOneChannel`, `getChannelName`, `setChannelName`, `getChannelVolume/Pan` + setters, `muteChannel`, `getGridBit`, `setGridBit`, `getTargetFxTrack` |
| `mixer` | `trackCount`, `getTrackName/setTrackName`, `getTrackVolume/setTrackVolume`, `getTrackPan/setTrackPan`, `muteTrack`, `soloTrack`, `getRouteSendActive/setRouteTo`, `getCurrentTempo` |
| `plugins` | `isValid`, `getPluginName`, `getParamCount`, `getParamName`, `getParamValue`, `setParamValue`, `getPresetCount`, `nextPreset`, `prevPreset` |
| `general` | `getRecPPQ`, `getChangedFlag`, `saveUndo`, `getVersion`, `processRECEvent` (tempo set - see below) |
| `ui` | `setHintMsg`, `crDisplayRect`*, window show/hide for piano roll & mixer, `showWindow`, keyboard emulation for Ctrl+S (used only by `sync_from_project`) |
| `arrangement` | `jumpToMarker`, `getMarkerName`, `currentTime`, `selectionStart/End` |

(*Exact function names are normalized against the API Stubs during Spike 3; this table
fixes the *capability* commitment, not the final spelling.*)

### Known tricky operations

- **Set tempo**: no direct setter exists. The known technique is
  `general.processRECEvent(midi.REC_Tempo, bpm*1000, midi.REC_Control | midi.REC_UpdateControl)`
  [REPORTED - community scripts]. Validated in Spike 3; if unstable we fall back to
  `transport.globalTransport(FPT_TempoJog, …)` stepping.
- **Save project** (`sync_from_project` support): no `general.save()`. Route:
  `ui` keyboard emulation of Ctrl+S [ASSUMED - Spike 3; fallback: instruct user +
  detect mtime change on the project file].
- **Selecting mixer track for `plugins.*`**: plugin addressing is `(index, slotIndex)`
  where index is channel # or mixer track # - the server tracks which addressing form
  each target needs (channel rack instrument vs mixer effect).

## Registration & handshake UX

FL requires the user to (once): enable the script under MIDI settings - set `FLMCP Req`
input to controller type "FLMCP Bridge Script" with a port number, and add `FLMCP Res`
as output with the matching port. The installer documents this with screenshots; the
`hello` event doubles as the "it worked" signal, which the MCP server surfaces as a
green check in its startup diagnostics (`doctor` tool).

FL's "Update MIDI scripts" button does not reload a modified script; disabling and re-enabling the input does (seen on FL 2026.1.5, macOS).
