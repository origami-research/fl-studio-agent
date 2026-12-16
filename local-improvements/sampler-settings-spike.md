# Spike: native sampler settings (glide / polyphony / envelope) via the Bridge

Date: 2026-12-15 · Checkout: `main` @ `1011be8` (0.1.43) · FL Studio 2026 (Windows, 26.2.1)

## Question
Can any MCP model tweak **inside** a native FL Sampler channel (glide/portamento
time, mono/polyphony/legato mode, pitch+volume envelopes, filter, loop/slice),
the way it already tweaks plugin channels (`params()`/`set_param()`)?

## Verified facts (this machine, live FL)
- FL’s scripting API exposes **none** of it: `channel.params(...)` on a sampler
  raises “sampler channel, not a plugin, so it has no parameters” (only
  `set_levels` volume/pan/pitch, sample swap `load`, mixer effects).
  `pattern.automate` likewise only offers volume/pan/instrument params.
- FL’s own built-in `System\Tools\MCP\MCPTools.pyc` (122 KB) contains **zero**
  sampler/glide/portamento/polyphony strings — FL’s Gopher MCP doesn’t expose
  sampler internals either (at least not by name).
- Installed FL SDK headers (`.h/.hpp/.pas/.inc` across the install tree):
  **zero** glide/portamento hits. Fruity Sampler is internal; its settings
  struct is not in the public SDK.
- Repo-wide search (`glide|portamento|polyphon|sampler.*envelope` in `*.py`+docs):
  **zero hits**. Never investigated upstream; docs/12 never mentions sampler.
- `fl_re/scrape_rtti.py` is built for the **macOS arm64** engine dylib
  (vmaddr-0/file-offset assumptions). Windows profile facts come from the
  **live discovery passes** (`fl_re/discovery.py` + `passes/`: getters, sweep,
  plugins, timing, target, map_align) — crash-resuming probes that learn
  version-specific facts against a running FL via the Bridge itself.

## Feasible path (how the Bridge team would do it)
1. **Locate the struct:** adapt the getters-pass pattern to dump candidate
   sampler-channel structs from a live sampler channel (Bridge already reads
   RTTI-profiled structs for notes/patterns in `native/generated/fl_profile_generated.h`).
2. **Correlate:** record struct bytes; move the Glide knob in the sampler GUI
   (user-driven, 0 → 25% → 50% …) and diff; repeat for Mono/Poly mode and
   envelope points. Field *names* aren’t in RTTI (positional labels only), so
   correlation is the identification method — same as `TNoteParams` was mapped.
3. **Validate:** write candidate fields back via a Bridge op, confirm audible
   glide change + render measurement, confirm persistence across save/reload
   (FL rewrites channel settings on save; ensure the write survives).
4. **Ship:** add profile fields (per-version, generated header), Bridge dispatch
   ops, controller-script framing, SDK `Channel` methods
   (e.g. `set_sampler_glide(ms)`, `set_polyphony("mono")`, envelope get/set),
   unit + live E2E tests per RUNBOOK_E2E. Crash-safety via the existing
   quarantine/write-guard machinery; never write unvalidated offsets.

## Risks / unknowns
- Windows x64 struct layouts differ from the documented macOS arm64 research;
  offsets are per-build (profile system mitigates, but discovery is required).
- Wrong-offset writes can crash FL (user is mid-session) — probe read-only
  first, writes only behind draft/write-guard with undo available.
- FL may recompute/overwrite sampler settings from its own preset state on
  load; persistence must be proven, not assumed.

## Interim guidance shipped (no native code needed)
- Server `instructions` now teach the Channel Rack recipes + probe-first rule
  (patched in `mcp-server/src/fl_mcp/server.py`, verified by handshake 2026-12-15).
- `QWEN.md`/`AGENTS.md` in the workspace root carry the same recipes for
  Qwen Code / Freebuff sessions.
- Workaround hierarchy for glide-dependent patterns on samplers today:
  stepped non-overlapping pitches → plugin channel with portamento params
  (verified: Vital exposes Portamento Time/Force/Slope/Scale) → user GUI toggle.
