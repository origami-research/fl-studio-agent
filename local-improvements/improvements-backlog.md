# fl-studio-agent — local improvements backlog

Saved: 2026-12-15 (America/Chicago), from a live working session driving FL Studio 2026
(Windows) through OpenCode / Freebuff / Qwen Code / Qwen Chat Desktop / Codex, plus
Usual Suspects firmware installs. Base checkout: `main` @ `1011be8` (release 0.1.43).
This file is local-only working notes (untracked) — turn items into fork PRs when ready.

## P1 — do first (small, high impact)

### 1. Expose a `listen` tool (live master-mix capture)
- Internal plumbing already exists: `session/facade.py` `audio_stream()` (~line 457),
  `audio_stream.py` `AudioEndpoint` (UDP ingest + TCP fanout, `bridge_audio.json` publish),
  and the `fl-mcp-listen` proof CLI.
- Missing: any SDK/MCP surface. Agents must replicate the handshake by hand
  (a working standalone prototype exists at `C:\Users\soloa\fl-listen\listen.py`:
  tap mode for an already-published stream, own-stream mode when idle;
  returns WAV + peak/RMS/LUFS/bands/per-second envelope + spectrogram PNG).
- Proposed: `fl.listen(seconds=..., ...)` in the SDK/`run` tool, internally using
  `facade.audio_stream()`, returning metrics + spectrogram path. Gate with the existing
  `FLMCP_AUDIO_STREAM=1` lifecycle env; document one-stream-at-a-time (Bridge refuses
  a second `stream_start`; owner must `stream_stop` — killed runs leave the Bridge
  latched in `streaming=1` until a stop is sent).

### 2. Installer must set `RMC\PopupRec=1` itself
- `session/arrangement.py` (~line 60) refuses `place()` unless
  `fl_settings("RMC").get("PopupRec") == "1"`.
- `fl/install.py` docstring (~line 442) assumes ticking “Don’t show this in the
  future” in FL’s record dialog writes that key immediately. On FL 26.2.1 it did
  **not** (no registry value after ticking; dialog stopped reappearing from memory
  only). Placement stayed blocked until the key was set manually.
- Fix: add `RMC\PopupRec=1` to installer registry writes (`FL_OPTIONS` area,
  install.py ~line 407) and verify in the install/doctor flow. Also handle FL
  rewriting settings on clean exit.

### 3. Client adapters: Freebuff + Qwen, and Codex timeouts in generated config
- `fl-mcp-install` auto-configures Claude Desktop/Code, Codex, Antigravity,
  OpenCode, Cursor, VS Code, Windsurf (+ Conductor inheritance) via `McpClientSpec`
  entries (install.py ~line 121-142). Missing, both verified manually 2026-12-15:
  - **Freebuff**: global `~/.agents/mcp.json`, standard `mcpServers` stdio shape
    (`command` = full `uvx.EXE` path, args `--python <py312> fl-studio-agent`).
  - **Qwen Code**: `~/.qwen/settings.json` → `mcpServers.fl-studio` (same stdio shape,
    plus `env: {FLMCP_AUDIO_STREAM: "1"}`, `trust: true`, `timeout: 600000`).
  - **Qwen Chat/Studio Desktop**: GUI-managed (`%APPDATA%\Qwen\settings.json`,
    top key `mcp_config`, bundled uvx at `Programs\Qwen\resources\python\uvx.exe`,
    max 5 active servers). File edits while the app runs get overwritten — document
    the MCP-settings-screen JSON paste route (+ quit-app caveat) rather than auto-editing.
- **Codex timeouts**: generated `[mcp_servers.fl-studio]` should include
  `startup_timeout_sec = 60` (default 10s is routinely exceeded by `uvx` cold start
  on Windows → desktop UI shows server failed/disabled) and `tool_timeout_sec = 600`
  (renders run in real time). Also consider `cwd` + `HOME`/`USERPROFILE` env in the
  generated entry for packaged-app spawn reliability.

## P2 — robustness (observed live)

### 4. `place()` confirmation + clip mute visibility
- Bar-5 placements (`place([5])`) were recorded in the server model (`track=None`)
  while **no clip landed in FL’s arrangement** (verified by scrolling the Playlist);
  GUI Paint placement was the workaround. After placing, read back from the Bridge
  (track, start, muted?) and fail loudly if the clip didn’t land.
- Placed clips can start **muted** (silent renders until Ctrl+M). Surface clip mute
  state in `scene()`/playlist model so agents don’t debug silent patterns blind.

### 5. Full-song render span clamping
- `fl.render(bars=8)` stopped at 16 beats (last *confirmed* clip end) instead of the
  arrangement/model end (32). Rendering `bars=4` halves (`start_bar=1`, then `5`)
  was the workaround. Span should follow all model clips / arrangement length,
  or warn when clamped.

### 6. Song-mode solo renders don’t isolate
- Pattern-mode solos worked (Kick solo ≠ full mix). Song-mode solos returned
  ≈ full-mix LUFS for every group (Pad/drums/808 all ≈ −21…−23 LUFS, peak −0.2).
  Investigate the song-mode solo/mute path in render.

### 7. Singleton / process hygiene
- Desktop chat apps spawn a fresh agent per chat and leak them (dozens of
  `fl-studio-agent.exe` instances observed, all holding MIDI ports).
  A per-spool singleton lock (second instance attaches or exits with a clear
  message) + installer/doctor duplicate detection would prevent port contention.

## P3 — capability/docs

### 8. VST preset/parameter limits — document, then extend if possible
- Host-visible params only (~40 for Vital VST3; `presets()` empty — internal
  `.vitalpreset` library not host-loadable). Document in SDK reference; investigate
  Bridge-side preset-file/chunk loading for VST2-style programs where FL API allows.

### 9. Multi-CLI setup matrix in README/docs
- Document verified configs for Freebuff, Qwen Code, Qwen Chat Desktop, and
  ChatGPT/Codex desktop (shared `~/.codex/config.toml`, Settings → MCP servers,
  60s startup timeout, `/mcp` check), including the web/Classic trap:
  chatgpt.com Plugins only accept remote HTTPS/Tunnel servers — local stdio
  belongs in the desktop app / Codex config.

## Session reference (what “good” looked like, 2026-12-15)
- Working configs verified end-to-end (handshake + live `run` call): OpenCode
  (`~/.config/opencode/opencode.json`), Freebuff (`~/.agents/mcp.json`),
  Qwen Code (`~/.qwen/settings.json`, trust + stream env), Qwen Chat Desktop
  (`%APPDATA%\Qwen\settings.json` mcp_config, bundled uvx), Codex/ChatGPT desktop
  (`~/.codex/config.toml`, 60s/600s timeouts set after a failed-enable diagnosis).
- Prereqs that matter: loopMIDI running (FLMCP Req/Res), Bridge plugin on Master
  (heartbeat fresh; now favorited in FL’s FX picker), `RMC\PopupRec=1`.
- Live-listen prototype: `C:\Users\soloa\fl-listen\listen.py` (tap vs own-stream;
  idle capture validated; live capture pending a stable FL playback window).


## Spike results (2026-12-15): sampler settings + instructions patch
- **Server instructions expanded** with Channel Rack recipes (probe channel type;
  `sounds(kind="sample")` + `channels.add/load`; sampler glide alternatives;
  read-back verification). Patched in `mcp-server/src/fl_mcp/server.py`
  (`SERVER_INSTRUCTIONS`), handshake-verified against a local `--from` build
  (initialize returned the new text). Not yet upstreamed.
- **Sampler glide/polyphony/envelope:** not exposed by FL scripting API,
  FL's own `MCPTools.pyc`, or installed SDK headers (all verified zero hits).
  Feasible only via Bridge native struct work — full spike in
  `sampler-settings-spike.md` (this folder). Next step when scheduled:
  live-probe correlation session (GUI knob moves ↔ struct diffs), then
  Bridge op + SDK methods + tests.


## Implementation status (2026-12-15, workspace clone, uncommitted)
- **Server instructions** expanded with Channel Rack recipes
  (`mcp-server/src/fl_mcp/server.py`); handshake-verified from a local build.
- **Installer**: `RMC\PopupRec=1` added to `FL_OPTIONS`; Codex entries now get
  `startup_timeout_sec=60` / `tool_timeout_sec=600` as *defaults* (user values
  still win on reinstall); new client specs for **Freebuff**
  (`~/.agents/mcp.json`) and **Qwen Code** (`~/.qwen/settings.json` with
  `FLMCP_AUDIO_STREAM=1`, `trust: true`, `timeout: 600000`) in `fl/install.py`.
- **`fl.listen(seconds, output)`** implemented: facade `listen()` over the
  existing `audio_stream()` context (writes WAV to spool captures, clean
  `stream_stop`), `SessionMethod` registry entry, SDK wrapper with arg
  validation. Unit test with a fake stream passes; dispatch verified
  end-to-end (clean `audio_stream_unavailable` outside a match session).
  Live match-session capture still to confirm when FL is idle for it.
- Tests: `test_install_clients` + `test_audio_stream` + `test_carrier_wire` +
  `test_session_audio_lifecycle` = 67 passed. (`test_install_midi*` failures
  on this machine are environmental: FL running ⇒ `configure_midi()` WARNs.)
- Local deployment: workspace build installed as uv tool
  (`~/.local/bin/fl-studio-agent.exe`); OpenCode/Freebuff/Qwen Code/Codex/
  Qwen Chat Desktop configs all point at it (per-config backups
  `*.bak-flglobal-*`). Upstream PRs not yet sent.
- **Sampler native spike:** see `sampler-settings-spike.md`. Next session:
  live-probe correlation (GUI glide moves ↔ struct diffs) once FL is idle.
