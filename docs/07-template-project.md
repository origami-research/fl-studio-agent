# 07 - The Agent Project

The engine works on the song open in FL, and reads the file FL's Bridge names for it (`session/songfile.py`): no default file ever stands in for the open song.
`fl-mcp-install` also creates one starter song, the agent project: `Documents/Image-Line/FL Studio/Projects/FLMCP Agent.flp`, or the file `FLMCP_AGENT_PROJECT` names (`make_agent_project.py`).
Whoever launches FL opens it; the engine never opens a project itself.
It is either the packaged session template or a user's own project prepared for the engine.

Updated 2026-10-22: this page described a planned 16-channel, 32-pattern template with a manifest that was never built.
What follows is what ships.

## What the engine needs from the project

- **The FL MCP Bridge on the Master insert.**
  The engine adds it to the open song before the first edit, or on `fl-mcp-doctor --connect`, by opening FL's own preset file for the Bridge with the running FL (`session/attach.py`, [measurements](research/bridge-attach-live-2026-12-26.md)). It needs one free Master effect slot. This works for no other plugin: `ilmcp.addEffect` is unavailable from the controller interpreter, and no Bridge op loads plugins.
  The engine requires it: without a running Bridge, note writes and render are refused, `fl-mcp-doctor` reports `not_ready`, and the audio stream does not start (`check` still plays, but whatever song FL has open).
- **One Bridge, after every other Master effect.**
  Render records the Bridge's own input, so effects after it on Master are not heard; two Bridges sharing one spool ledger misbehave.
  FL stores it as an effect tuple whose internal name (event 201) is `FL MCP Bridge`; FL loads whatever binary sits in `Plugins/Fruity/Effects/FL MCP Bridge/`.
- **A file the engine can read.** Reads overlay the saved project (`channel_names`, `fl.scene()`, note state), parsed with flpkit.
  `fl.scene()` also reads the patterns and the mixer live from FL, and leaves them out, saying so, when FL does not answer.
- **Patterns that already exist.** The engine cannot create patterns; note writes target an existing pattern (default 1).
- **Something on the playlist for a song-mode render** (an empty playlist refuses).
- **A file FL's trial can open, when the box runs the trial.** A trial FL cannot reopen a project a trial saved ([35-platform-seams.md](35-platform-seams.md) "Trial mode").

`check()` assumes 4/4 bars (`session/check.py`); a project in another meter gets wrong bar spans.
PPQ and tempo are read from the project, never assumed.

## The session template

`fl_mcp/assets/session-template.flp`, resolved with `fl-mcp-template` (never copied by path); its SHA-256 is pinned in `mcp-server/tests/test_template.py`.
`make_agent_project.create(force=True)` copies it to the agent project path; the Windows box installer and the arena's FL launch do this before every start.

Updated 2026-11-02: the template was five channels (four 808 samplers and a FLEX bass, all on the master), and models had nothing to play chords, pads or leads on.
It is now a palette of FL's stock instruments on a mixed bus layout, and its own notes say what each channel holds.

### What it contains

- PPQ 48 (the stock template's), 120 BPM, 4/4, no notes; Pattern 1 on playlist track 1 with the auto-length clip window (below).
- 28 channels, each on its own named mixer track:
  seven drum samplers named after their parts (Kick, Snare, Clap, Hat, Open Hat, Perc, Crash), holding one stock series (ModeAudio HouseGen), which take any sample `fl.load_sample` loads ([sdk-reference](sdk-reference.md)), a pitched 808 cowbell sampler, an 808 (FLEX) into Fruity Fast Dist and Fruity Soft Clipper, electric bass, synth bass, piano, Rhodes, strings, pad, choir, brass, woodwinds, sax, guitar, lead and pluck, five spare channels for live loading (two synths, 3x Osc and Sytrus, and three samplers), and `Audition`, where `fl.audition` plays a preset alone and which nothing in the song plays.
  Updated 2026-11-12: the three FPC kits (808, house, acoustic jazz) were replaced by the drum samplers, because models picked FPC pads and stock samples blind by name and the listening test heard the result; the curated kits that first filled them were removed on 2026-11-13 for search by sound (`fl.sounds`), which replaces the guessing.
  The drums play through the base template's Kick, Snare and Overhead buses into the Drum Bus.
- The mixer of FL's "Advanced/Electronic/Trap" template: instrument tracks into drum, instrument, background, vocal and sub buses, a kick-driven sidechain (Fruity Peak Controller) feeding the sidechained and sub buses, a mid/side pre-master, and Maximus on the master.
  Measured 2026-11-09 on trial FL 2026 for Windows: a kick into the SideChain track left a pad on the Sidechained Bus unducked, so the palette guide's "ducked by the kick" does not hold on this build ([note](research/sidechain-samples-live-2026-11-09.md)). The builder no longer says it (2026-11-10); the guide is part of the built file, so the packaged template drops it at its next build. Pumping is drawn live with `Pattern.automate` ([note](research/live-pumping-2026-11-10.md)).
  Added: a Drum Bus with Parametric EQ 2 and a Fruity Limiter compressing, a Reverb Send (Fruity Reeverb 2) fed by the melodic tracks, a Delay Send (Fruity Delay Bank) fed by Lead and Pluck, and the FL MCP Bridge in Master slot 10, the last effect.
- The project's comments (FL's File > Project info) hold the palette guide: the pitch MIDI 60 sounds, one line `<channel name>: <what it holds>` per channel, then how the mixer routes.
  Updated 2026-11-16: the guide states facts only, each channel's instrument, the keys it plays where that is limited, and the pitch MIDI 60 sounds, all measured live on trial FL 2026 (every key 21-108 rendered alone; the pitch at MIDI 60 read with pyin and the spectrum).
  It no longer names genres ("the drift phonk lead"), a song structure ("the whole song lives in Pattern 1", which `fl.new_pattern` and `fl.place` contradict) or a workflow ("choose each part with fl.sounds"); the brief and the model own those.
  `fl.scene()` returns each channel's line as its `about` and the rest as `project_notes`, and `fl.channels` carries `about`, for this template or any project written the same way (`flp.project_guide`).

### How it is built

`scripts/build_session_template.py`, run on a machine with FL Studio 2026 installed, writes it from FL's own stock content; the script's palette table is the one list of facts about each channel.
Each channel starts with a stock FL channel and takes its instrument from a stock preset or project.
The generator shell comes from Trap's Sub 1. The builder clears its cut groups, voice limit and mono/portamento flags so the rack lets instruments sustain chords together. Each plugin still controls its own voices.
Effects are FL-saved mixer-slot tuples from stock templates and demo projects, spliced with flpkit's `EffectFormat`; insert names, routes and fader levels are single-event edits; channel volumes go through flpkit.
The build reads every edit back, flpkit re-reads the result, and building twice gives the same bytes.

Legal to ship: no audio is copied; every sample stays in FL's factory folders and is referenced by `%FLStudioFactoryData%` or `%FLStudioData%` paths that FL resolves in its own install, and the instruments and effects are FL's own plugin states, as in any shared project (a test checks for paths and the absence of WAV or Ogg data).

### FL trial and editions

A trial FL cannot reopen a project a trial saved; the template is written by tools from files a licensed FL saved, so a trial opens it (verified on trial FL 2026 for Windows, 26.1.6, 2026-11-02: all 23 channels loaded and sounded under `check`, and a render recorded every one).
The palette uses plugins of FL's full editions (DirectWave, Sytrus, FPC, FLEX, 3x Osc, Maximus); an edition without one runs it in demo mode.

### The playlist clip

Pattern 1 sits on playlist track 1 with its clip window the `0xFFFFFFFF` auto-length sentinel, so the clip grows with the pattern and a Full-song render covers everything written into Pattern 1.
Measured on trial FL 2026 for Windows (26.1.6): with an explicit `0..1536` window the song stayed 4 bars (7.9 s at 130 BPM) after 16 bars were written; with the sentinel it grew to 16 bars (29.54 s).

## A user's project as the agent project

A host may start a session from a user's own project, as the arena does when a user uploads one for a matchup.
It prepares the file before FL ever opens it, so the engine sees an ordinary agent project:

- flpkit splices FL's own captured Bridge tuple (`flpkit.add_effect(path, 0, "FL MCP Bridge", slot=...)`, captured from an FL 26.1.5 GUI insertion) into the Master insert's last free slot, or keeps a Bridge already on Master; the wrapper event's insert and slot are rewritten the way FL writes them.
- It turns off the project's "show info on open" panel (`flpkit.hide_info_on_open`), which otherwise holds FL's foreground at load.
- It refuses projects a trial FL saved, projects from a newer FL than the box's, FL 11 and older (no slot events to place the Bridge in), and a Master insert with every slot in use.
- The host copies the prepared file to the agent project path, with a zipped loop package's samples beside it (FL looks for a missing sample in the project's folder), and launches FL on it.

Verified live on trial FL 2026 for Windows (26.1.6, 2026-10-23): FL opened the spliced file and the Bridge's heartbeat came up fresh with one instance, for a stock demo song, an FL 12 project, a project with a missing VST, and a project with a missing sample (FL then shows "Problems loading the project", which the launcher acknowledges).
A trial-saved project opened empty behind a Buy dialog instead.
