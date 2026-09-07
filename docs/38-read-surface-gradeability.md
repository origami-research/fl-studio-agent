# 38 - Read-surface gradeability

An agent benchmark scores what can be **observed**, not what can be written. The
[coverage map](24-coverage-map.md) is written along the write axis - can the engine make X
happen. Grading asks the opposite question - can the engine observe that X happened,
independently of whatever performed it. The two axes disagree in both directions: notes are
written live and read only from the file, while an effect chain is barely writable and
readable on Master insert 0.

This document re-derives the coverage map along the read axis and states, per capability,
whether a task touching it can be scored today.

Scope is the engine's read primitives. Task suites, rubrics, and scoring belong to the
product repo: the [open-source launch decision](37-oss-launch-decision.md) keeps the arena on
the product side of the open-core boundary.

## What gradeable requires

Three things. Missing any one of them means a task is not scoreable, only demonstrable.

1. **A post-state read** of the field the task names, taken from FL's own state - not from
   the engine's record of what it asked for.
2. **A pre-state read** of the same field, so the score measures a change rather than a
   coincidence.
3. **Attribution**, so the change is the agent's. `observer.record_agent_write` and
   `observer.guard_write` already separate agent writes from user edits; a grader that skips
   attribution credits the agent for a human's edit.

Two of the engine's most convenient reads are **not** grader-safe:

- `FLSession.read_notes` (`mcp-server/src/fl_mcp/session/notes.py:90`) is store-first. It
  returns the engine's own shadow record when one exists and falls back to the project file
  otherwise. On the API track, where the engine did the writing, it returns the request
  rather than the result. The store does record provenance
  (`NoteSetRef.provenance` is `shadow` or `project`), but `read_notes` drops it, and the
  `get_notes` MCP tool inherits the behaviour. A grader must read
  `session.file_lane.read(target)` / `flpkit.notes_at()` directly, or assert
  `store.ref_at(target).provenance == "project"`.
- `get_scene` is file-based (`mcp-server/src/fl_mcp/scene.py`) and therefore grader-safe, but
  it is only as fresh as the last save.

## The four read paths

| Path | What it reads | Cost | Perturbs FL |
| --- | --- | --- | --- |
| Live wire snapshot (`state.snapshot`, `device_FLMCP.py:206`) | ppq, tempo, playing, song position, current pattern, pattern count; per channel name/mute/volume/pan/target mixer track; per mixer track name/volume/pan/mute/solo | one round trip | no |
| Push events (`bridge_events.jsonl` -> `observer.drain_pushes()`) | play/stop, song position, focus, context, routing-changed | ~0, FL-initiated | no |
| File parse (flpkit) | ppq, tempo, channels with levels/pitch/automation points, notes for every pattern, playlist clips, `effects_at(path, 0)` | needs a save first | **yes** |
| Rendered audio (`fl.render`, `fl.export_offline`, `fl.audio_stream`) measured by `analyze_wav` | bpm, key, integrated LUFS, true-peak dBFS, three-band spectral balance | ~9 s live capture, ~60 s offline, or continuous stream | playback only |

The file path is the one that costs something. Reaching it means `FPT_Save` (live-verified,
#164/#167) or Cmd+S, which writes the project file - and E6 confirmed FL's save clobbers
concurrent file edits. Snapshotting notes is itself a write.

## Verdict table

Class **A** is gradeable now, **B** means the read exists but is not surfaced (plumbing, no
FL evidence needed), **C** means no read exists yet.

| Capability | Write coverage | Grader-safe read | Class |
| --- | --- | --- | --- |
| Tempo | live | wire snapshot; also flpkit | A |
| Transport / playing / song position | live | wire snapshot + push | A |
| Current pattern | live | wire snapshot | A |
| Channel names | live | wire snapshot | A |
| Channel levels (vol/pan) | file | wire snapshot; flpkit | A |
| Channel pitch | file | flpkit only (not on the wire) | A (post-save) |
| Notes | live (bridge) | flpkit, post-save; **not** `read_notes` | A (post-save) |
| Playlist clips | file | flpkit | A (post-save) |
| Automation points on an existing clip | file | flpkit `FlpChannel.automation` | A (post-save) |
| Master-bus audio | n/a | render / stream + `analyze_wav` | A |
| Plugin params, channel generator | live (wire) | `plugins.getParamValue`, slot -1 | A |
| Pattern count | partial | sent on the wire, dropped by the server | B |
| Channel -> mixer insert routing | none | `getTargetFxTrack` sent, dropped by the server | B |
| Mixer track solo | none | sent on the wire, dropped by the server | B |
| Effect chain, Master insert 0 | file, one reference | `flpkit.effects_at`, not re-exported | B |
| Plugin params, insert effect slots | none | FL's API takes a slot; engine hardcodes -1 | B |
| Undo position | undo via wire | `state.undo_probe`, no caller | B |
| Effect chain, inserts other than Master | none | `EffectFormat.locate` refuses insert != 0 | C |
| Mixer sends / insert routing graph | none | routing-changed fires; no state decoder | C |
| Mixer track levels (as file state) | none | wire only; no file decode | C |
| Add / remove instruments, channel lifecycle | none | none | C |
| Presets / channel state | none | none | C |
| New automation clip + target link | none | none | C |
| Piano-roll transforms (quantize, arp) | none | inferable from note diffs only | C |
| Stems / per-source audio | none | none | C |

## Class B - the read exists and is not surfaced

Six items. None of them need FL evidence; they are schema fields, a re-export, and one
hardcoded argument.

| # | What | Where it stops | Unlocks |
| --- | --- | --- | --- |
| 1 | `target_mixer_track` | the controller sends `channels.getTargetFxTrack(i)` (`device_FLMCP.py:223`); `SessionState.from_wire` never parses it and `schemas.Channel` (`schemas.py:341`) has no field | channel -> insert routing tasks |
| 2 | mixer `solo` | sent at `device_FLMCP.py:234`; `schemas.MixerTrack` (`schemas.py:349`) has no field | solo/mute state tasks |
| 3 | `pattern_count`, `song_pos` | sent at `device_FLMCP.py:213,215`; no consumer anywhere in `mcp-server/src` | pattern-lifecycle tasks, position assertions |
| 4 | `flpkit.effects_at` | flpkit exports it and the tests import it (`tests/test_sdk.py:26`), but `fl_mcp.flp.__all__` omits it and no SDK method reads an insert's chain | grading "add an EQ" on Master insert 0 |
| 5 | insert-effect parameters | every `plugins.*` call passes `GENERATOR_SLOT = -1` (`session/controls.py:53`); FL's API takes the slot argument | reading effect parameters, not just generator parameters |
| 6 | `state.undo_probe` | the controller returns history position/count/last/hint (`device_FLMCP.py:241`); nothing calls it | action-economy metrics, "did it undo" |

Items 1-3 are the same bug three times: the controller already measures more than
`SessionState` carries.

## Class C - the real backlog

These need new evidence through the [capability acquisition model](33-capability-acquisition-model.md):
either an FL-authored minimal pair for the codec, or a discovery pass for a host call.

One candidate path is known and currently blocked, recorded here so it is not rediscovered.
FL Studio 2026 ships `System/Tools/MCP/MCPTools.pyc` for its own Gopher assistant, and its
~50 tools include `get_mixer_routing`, `get_plugin_parameter_value`, `add_channel`,
`add_effect`, `quantize_channel`, and `run_piano_roll_script` - close to the whole class-C
list. The controller script cannot import it: the `.pyc` carries CPython 3.12 bytecode magic
while the MIDI scripting interpreter is 3.9, proven offline without FL
(`fl-scripts/controller/NOTES.md`, "MCPTools bridge"). FL bundles a 3.12 framework
separately, so the wall is the interpreter boundary rather than the module. Nothing in this
document assumes it opens.

## The proposed Level 1 task list, scored

| Task | Class | Note |
| --- | --- | --- |
| Set project BPM to 142 | A | wire snapshot |
| Create a four-on-the-floor kick | A | flpkit, post-save |
| Change plugin parameter X | A | generator plugins only |
| Add automation | A / C | points on an existing clip are readable; a new clip is not |
| Add an EQ | A / C | only Fruity Parametric EQ 2 on Master insert 0 |
| Route channels correctly | B / C | channel -> insert is plumbing; sends between inserts are not |
| Add FLEX | C | no instrument-add read |
| Build a sidechain routing graph | C | no routing-state read |
| Quantize notes | C | inferable from a note diff, but no transform read |

Three of the nine are gradeable as written. Two more are gradeable only in the narrow shape
the current evidence supports, and one more becomes gradeable after class-B plumbing.

## Audio grading is master-bus only

There is no stem export, and the Bridge captures the master mix. Every audio-side criterion
is therefore a whole-mix aggregate over five measured quantities: bpm, key, integrated LUFS,
true-peak dBFS, and three-band spectral balance.

"Keep the peak below -1 dBFS" is checkable. "The vocal is buried" and "the bass masks the
kick" are not - they need per-source audio, which needs stems or per-insert capture, neither
of which exists. Constrained-production tasks should be written against those five
quantities or against project state, never against a source-relative claim that nothing can
measure.

## Observation cost, and what an episode can record

Observability is not uniform across fields, so an episode cannot be one state snapshot per
action.

| Field group | When observable | Cost |
| --- | --- | --- |
| transport, position, focus, context, routing-changed | continuously | ~0, FL pushes it |
| tempo, current pattern, channel and mixer names/levels/mutes | on demand | one wire round trip |
| notes, playlist, automation, channel pitch, effect chain | **only at a save boundary** | the save is itself a write |
| master audio | continuously, or per render | stream, ~9 s, or ~60 s |

The observer states the hard case in its own docstring: score edits have no push and no live
readback, so between saves a user's edit is invisible by hardware fact, not by choice.

Consequence for the episode record: it needs per-field provenance and an observed-at
timestamp, not a uniform tick. The existing skeleton is `store.history()` - an append-only
`actions.jsonl` of `ActionEntry` rows carrying op, target, backend, before/after hashes and a
note delta - and it is note-only. Nothing equivalent records tempo, levels, parameters, or
effects.

## Ordering consequence

Grading an agent on capability X requires a read for X, whatever interface the agent used. So
every class-C row is a prerequisite for exactly the tasks that would most stress a
computer-use agent - routing, instrument creation, presets, transforms. The read side of the
existing capability backlog is the benchmark's critical path, and it is the same work the
capability acquisition model already prescribes.

Order that falls out of this:

1. Close class B. Schema fields, one re-export, one slot argument.
2. Record one end-to-end episode on a class-A task, with per-field provenance. This tests the
   harness, not the agent.
3. Close class-C reads in the coverage map's care order: routing state, then instrument add,
   then presets.

## Related

- [24-coverage-map.md](24-coverage-map.md) - the same capabilities along the write axis.
- [33-capability-acquisition-model.md](33-capability-acquisition-model.md) - how a class-C read gets acquired.
- [11-interface-spec.md](11-interface-spec.md) - the readback contract this builds on.
- [27-shared-surfaces.md](27-shared-surfaces.md) - the observer and the concurrency rule.
- [37-oss-launch-decision.md](37-oss-launch-decision.md) - why scoring lives in the product repo.
