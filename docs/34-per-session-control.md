# 34 - Per-session control broker

## Current design

FL Studio exposes one machine-wide MIDI control wire. Messages on that wire
broadcast to every running controller script, so a session request includes the
target FL process id. Each controller compares that id with its own process id;
only the matching controller executes the request and replies. The broker rejects
requests without a positive process id.

`ControlBroker` owns the one `MidiControl` instance and relays requests over a
local newline-delimited JSON socket. Socket binding decides ownership: the first
broker binds and serves, while a concurrent starter exits. This bind-wins rule
makes automatic startup race-free and prevents competing MIDI owners.

The handshake negotiates the wire protocol. Compatible engine versions share
the same listener. A protocol mismatch retires the listener before a replacement
binds. An idle broker exits after five minutes.

Scoped sessions use only their own Bridge process id. Ordinary Mac clients,
including Desktop checks, use the same broker and require a single FL process
at first contact. They pin it for the connection. Starting another project does
not transfer editing permission. Windows standalone clients use their provisioned
ports directly.

On this Mac, FL must launch before the broker opens its ports: FL binds ports
that hot-plug after launch, while ports present at launch left the wire silent.
`fl-mcp-install` therefore runs only with FL closed and removes numbered
`FLMCP Req #N` / `FLMCP Res #N` registry duplicates before retaining the
canonical controller assignment. It writes `reg.xml.bak` first, because the
registry is user data and virtual-port instances otherwise accumulate on every
broker restart.

A session-mode FL process is never killed by the engine. FL 2026 exposes no
verified controller-script operation that reloads the current `.flp` in place,
so the engine never edits the open song's file. During a match use the Bridge for notes and the
control wire for tempo, plugin parameters, and channel levels; an effect is added
live by loading its preset, and automation is written live by `Pattern.automate`.

The note plane also requires a tick from a live Bridge process in the last 10
seconds. `fl-mcp-doctor` reports a stopped tick as not ready instead of treating its
published port as a connection. Unlock the Mac or close an FL modal dialog,
then retry; the Bridge heartbeat is written from its GUI-thread tick, not a
separate timer.

## Failure model

The broker preserves the control carrier's typed failure boundary:

- `control_plane_busy` means FL is attached but could not complete the request
  within its operation window. Nothing was sent, so it can be retried.
- `control_plane_unavailable` means the broker, wire, or target session cannot
  currently answer. The caller should restore that boundary before retrying.

An FL response is returned as a response, including an FL-level error. Transport
failures retain their category while crossing the broker socket, so a busy
controller is never reported as disconnected.

## Superseded

The earlier `CtlSpoolControl` lane used `ctl_cmd_*.json` and `ctl_resp_*.json`
files in the spool. It was refuted on 2026-09-01 because FL MIDI device scripts
cannot write files (`SystemError: FileIO returned NULL`), making a response
channel impossible. The lane from #150 was removed after the broker replacement
landed in #158.
