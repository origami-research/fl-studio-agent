# Adding a channel live: FL 26.1.6 has no way (2026-12-03)

**Scope.** Every route to a new channel in the channel rack that the controller script or the Bridge can reach, tried on the reserved Windows box with FL Studio 26.1.6.5639 (trial), controller API 45, the template project (28 channels).
Result: none adds a channel.
So a song's channels are the project's channels, and `Channel.load` (replace an instrument or sample) is the live way to change what one plays.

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
