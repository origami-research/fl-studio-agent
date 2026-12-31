# Shared surfaces

These are the stable contracts still cited by code and tests. They are not a separate plan; the plan lives in [docs/26](26-master-plan.md), and the acquisition rule lives in [docs/33](33-capability-acquisition-model.md).

## 1. Note writer

```python
class NoteWriter:
    def write(self, target: Target, data: Sequence[Note], mode: NoteWriteMode, *, channel: ChannelRef | None = None,
              seen: list[Note] | None = None, expected_revision: str | None = None) -> list[Note] | None: ...
```

The Bridge is the only note writer (`fl_mcp/session/notes.py`).
`write` needs a live Bridge that passes the breaker's check, selects the target pattern and channel, confirms both and the name the channel was read with, then sends one command.
When the Bridge cannot take notes it raises `note_plane_unavailable` before anything reaches FL, and that error is retryable. When a command was sent and its answer never came, the edit may be in the song, so that error is not retryable. There is no second path: the song's file is never edited and FL is never closed.

`write` returns the target's notes as FL confirmed them, never an echo.
The facade turns the confirmed notes into the model-facing `WriteResult(wrote, track, pattern, mode, total)`.

## 1a. Note state

FL has no live note getter.
PROBE_VERDICT Q1 (2026-08-30) found none, and a re-check on 2026-10-18 found nothing newer: the Bridge's `wp_*` getters read time, context, colors, and project info, and the controller's FL API has no piano-roll read.
So the engine's record of applied writes is the source of truth for the notes it wrote.

- **Write.** FL acknowledging a Bridge command means FL applied it, so the acknowledged edit is the confirmed state at that boundary: `replace` leaves exactly the sent notes, and `merge` leaves the track's known notes plus the sent ones.
  Where FL can save (licensed FL with a readable project), the writer saves and re-reads the project instead, which is stronger evidence.
  A refusal or a timeout raises and records nothing.
- **Record.** The store keeps that state per (pattern, channel), in memory for this session only: a later server must not inherit claims about an FL that has since been reset.
  The action log stays durable history.
- **Read.** `read_notes`, `fl.scene()`, and `Track.notes()` overlay the record on the project FL loaded (`fl.scene()` reads the patterns and the mixer live from FL as well).
  A target this session never wrote reads from the project, which still describes it.
  A save of the project newer than a record (FL saving its live state, including a person's Cmd+S) supersedes that record, because the save holds everything FL had then.
  Tempo is read live from FL whenever FL is connected.
  So are channel names, which `fl.channel` and every method that takes a channel resolve against: FL renames channels itself (loading a sample or a preset, stepping a preset), and the project keeps the names it was saved with.
- **Unknown.** A merge onto a track whose earlier notes the session never saw (no project to read) has no knowable total: the result says `total=None` and nothing is recorded.
- **Undo.** The user's, in FL. `fl.undo()` and `fl.draft()` always refuse, before FL is asked anything: FL does not say who made its newest undo step.
- **Overwrites.** A replace or clear deletes only notes read from the song's file, and the controller checks in the turn of the edit that FL has nothing the file lacks (`ctl.edit` in [the controller script](05-controller-script.md)). A licensed FL saves first when it must. A trial cannot, so there it works only until the song's first change. Which file is open is known only from the Bridge, which sees the file FL itself reads the song from and writes it to ([ENGINE-OPEN-FILE](design-decisions.md#engine-open-file)).

Model-facing text (tool descriptions, results, error messages and fixes, SDK docstrings) never names these internals; `tests/test_clean_traces.py` replays the live runs that motivated this and scans every such string.

## 2. When the Bridge can take notes

There is no `FL_MCP_BRIDGE` flag. `FLSession.bridge_problem()` decides on evidence: a fresh heartbeat with a matching protocol, then the breaker, which pings when it needs to.

## 3. BridgeBreaker

```python
class BridgeBreaker:
    def record_success(self) -> None: ...
    def record_soft_failure(self) -> None: ...
    def record_hard_failure(self, fingerprint: str) -> None: ...
    @property
    def closed(self) -> bool: ...
```

The breaker protects FL from repeated live-write failures: while it is open, note writes are refused. It re-arms on a heartbeat newer than the failure, and the next write is checked with a ping first.

## 4. CapabilityProfile

```python
@dataclass(frozen=True)
class CapabilityProfile:
    meta: ProfileMeta
    dispatcher: DispatcherFacts
    structs: dict[str, StructLayout]
    getters: tuple[GetterFact, ...]
    push_events: frozenset[str]
    flp: FlpFacts
    fst: FstFacts
    ppq_default: int
    tick: TickFacts
```

The profile is the single home for version-specific facts. Loading order is explicit profile override, discovered spool profile, packaged profile, then warned builtin fallback.

## 5. Edits by the user

FL has no push for score edits.
`Seen` (`store.py`) keeps the notes the caller last read or wrote in each roll. A replace or clear compares them with FL's notes now, as FL stores them, and is refused when they differ, until the caller reads the roll again. No clock is involved. Any edit, adding included, is refused after a change `fl` has no record of making, until a new run reads the song ([ENGINE-CHECK-SONG-BEFORE-USE](design-decisions.md#engine-check-song-before-use)).

## 6. Bridge wire additions

- Heartbeat carries `proto=` for detection. It equals the number on song-changing commands, so a server and Bridge that disagree refuse to edit.
- FL push callbacks append typed events to the bridge event log.
- `wp_*` discovery ops ride the same executor as ordinary commands.
- `native/abi/fl_dispatch_ledger.h` is the safety authority for fatal, hanging, modal, and pointer-deref dispatcher ids.
- Generated ABI facts belong under the profile-generated native header, with warned fallback only when a profile is missing.

## 7. Facade seam

`from fl_mcp.session import FLSession, create_session, NotePlaneUnavailable, WriteRejected` remains the public API. Internal package movement must preserve that seam.

## Invariants

- No feature flags for how notes are written.
- Version facts come from the profile or data-derived detection.
- Boundaries verify by readback; where no readback exists, FL's acknowledgement is the confirmation and the session records it.
- A write that cannot be made is refused, never made another way.
- Superseded mechanisms are deleted when the canonical path ships.
