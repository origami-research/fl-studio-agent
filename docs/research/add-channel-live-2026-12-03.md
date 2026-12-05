# Adding a channel live: FL 26.1.6 has one way, an audio clip turned into an instrument (2026-12-03)

**Scope.** Every route to a new channel in the channel rack that the controller script or the Bridge can reach, tried on the reserved Windows box with FL Studio 26.1.6.5639 (trial), controller API 45, the template project (28 channels).
Result: none of these adds a channel; the one that does is `FHD_LoadAudioClip` (host id 42, PR #398's `load_audio_clip` op), below.

## What adds one

`FHD_LoadAudioClip` with a stock WAV (`808 Kick.wav`) sent to the playlist makes a new audio-clip channel (type 4) at the end of the rack, named after the file, twice in a row (29 to 30 channels).
Then `Channel.load` of `Plugin presets/Generators/Sytrus/X Olbaid/Percussion/Snare 80s.fst` into it turned it into a generator (type 2) named "Snare 80s" playing Sytrus.
`fl.pattern(1).track(new).write(...)` wrote 4 notes (read back: 4) and a render with only that channel soloed had RMS 0.149, against 0.0 before the notes.
Checked after (`fl.channels.add`, same day): the op adds the channel with no time marker or playlist selection; the clip is inert once the channel is an instrument (a stock kick clip soloed rendered RMS 0.2916 before the preset load and 0.0 after), and the engine now loads its own 10 ms silent WAV, so a render of bars 1 to 8 stays silent (0.0 every bar) and the channel's notes at bar 12 render at RMS 0.1326.
Not checked: a sampler with a sample (the clip channel is not a sampler, so `Channel.load` of a sample into it is refused); deleting the channel.
Run with PR #398's Bridge DLL on the box and the op sent past the engine's op list (the engine does not know `load_audio_clip` yet).

## Routes that add nothing

| Route | What was done | Channel count after |
| --- | --- | --- |
| Controller API surface | `dir()` of `channels`, `ui`, `general`, `plugins`, `transport`, `patterns`, `mixer`, `playlist`, `arrangement` read live through a temporary controller op: no function adds, clones or removes a channel | 28 |
| `ilmcp.addChannel` | `import ilmcp` in the controller: `ModuleNotFoundError`. FLEngine's own strings put `addChannel`, `removeChannel` and `addEffect` only with `TMCPServer` / `TMCPPythonSession`, FL's built-in assistant | 28 |
| `FHD_LoadInChannel` with no channel selected | `channels.deselectAll` (selection read back empty), then the Bridge's `load_in_channel` of `808 Kick.wav`: FL acknowledged, loaded nothing (its handler loads only into selected channels) | 28 |
| FL's browser, driven by the controller | `ui.navigateBrowserMenu(midi.FPT_Down/Up, False)` walks the tree and `ui.toggleBrowserNode()` expands it (reached `Packs/Drums/Kicks/808 Kick.wav`, file type 7); then `ui.selectBrowserMenuItem()`, `ui.enter()`, `FPT_Enter`, `ui.right(1)` | 28 |
| Insert key | `ui.insert()` and `FPT_Insert` with the channel rack and with the browser focused | 28 |
| REC events | `channels.processRECEvent` with event ids 64, 65 and 96 and update flags: answered 0, nothing changed | 28 |

Not tried: the other `FHD_*` ids; the documented ones that open a plugin selector or a menu are modal (`native/abi/fl_dispatch_ledger.h`) and FL stops answering the controller under a modal dialog (controller-deadlock-2026-11-12.md).
The remaining ways are outside FL's live API: write the channel into the `.flp` (the corpus has no add-instrument pair yet, [checklist](plugin-add-minimal-pair-capture-checklist.md)) or drive FL's UI by screen, as the hybrid mode does.

## A sampler channel that plays a sample (2026-12-04)

Same box (fl-mcp-03), FL 26.1.6.5639, the Bridge DLL on the box, the template project; a stock `808 Kick.wav` as the sample, notes `x...x...x...x...` on C5 in pattern 1, a render of bar 1 with only the new channel soloed.
Each route starts with `load_audio_clip` of the engine's silent WAV (a type 4 channel named "silence"), then `load_in_channel` with that channel selected.

| Route | Read-back after | Soloed render, before notes / with notes |
| --- | --- | --- |
| The sample loaded into the clip channel | still type 4 (audio clip), named "808 Kick #3"; not a sampler, so `Channel.load` refuses it afterwards | 0.0 / 0.1817 |
| `Channel presets/Sampler/Default.fst` loaded into it, then the sample | after the preset: type 0 (sampler), named "Default"; after the sample: type 0, named "808 Kick #4" | 0.0 / 0.1817 |

Both play; the second leaves a real sampler channel, which the first does not, so `fl.channels.add` uses it.
Checked through the engine's own `fl.channels.add` (this PR) in `run` cells: a stock sample (channels 33 to 34, "808 Kick #6", 0.0 over 4 silent bars, 0.1817 with notes) and a workspace WAV (a 0.5 s 440 Hz tone, named "tone", 0.0 before notes, 0.2856 with notes), then `Channel.load` of the kick into the tone channel (named "808 Kick #7").
A new channel's mixer track is 0 (the master), as for the preset route.
