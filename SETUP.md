# Setup

The [README quick start](README.md#quick-start) sets up the released package in one command: `curl -fsSL https://raw.githubusercontent.com/origami-research/fl-studio-agent/main/install.sh | sh` on macOS, or `irm https://raw.githubusercontent.com/origami-research/fl-studio-agent/main/install.ps1 | iex` in PowerShell on Windows (it prompts for Administrator privileges if needed, installs uv and loopMIDI if missing, adds the `FLMCP Req` and `FLMCP Res` ports, runs `fl-mcp-install`, and configures detected MCP clients: Claude Desktop, Claude Code, Codex, Antigravity, OpenCode, Cursor, VS Code, and Windsurf), then open `FLMCP Agent.flp` in FL Studio.
This page covers what `fl-mcp-install` does on each OS, the Bridge plugin the server requires, and working from a source checkout.

**Requirements:** FL Studio on macOS or Windows, and [uv](https://docs.astral.sh/uv/). Setup reads the installed build. FL Studio 2026 is the version we test.
The server works on the live session, so FL must be open.

## What `fl-mcp-install` does

Run it with FL Studio closed (start FL once first if you never have, so its settings folder exists); on Windows, run it in a terminal opened as administrator, because the Bridge goes into FL's folder under Program Files.
Use **Run as administrator** on your own account: the scripts and MIDI settings go into the profile of the account that runs the command, so a separate administrator account would set up its own FL instead of yours.

```bash
uvx --python 3.12 --from fl-studio-agent@latest fl-mcp-install
```

With several versions installed, setup puts the Bridge in each application and assigns MIDI once per major version. It ignores settings left by uninstalled versions. Run `fl-mcp-install --json --list-hosts` to inspect the detected apps without closing FL or changing files. A `ready` entry means the setup prerequisites on disk are present. Check the running song with `fl-mcp-doctor` to verify a connection.

To set up only one installation or use a custom location, set `FL_APP` to the absolute path of its `.app` or `FL64.exe`. Versions sharing the same settings still share their MIDI assignment and controller script.

Each step reports `OK`, `WARN` or `FAIL`. Any failure or a warning on a required step leaves setup incomplete and the command exits nonzero. Resolve the reported issue and rerun the installer. Warnings for sound packs, sound search and MCP client registration are optional and do not block controller installation.

1. `agent_project`: creates `FLMCP Agent.flp` in FL's Projects folder from the packaged template, only if it is missing.
   It is the only project the agent modifies; your own work is never touched, and a backup is written before every change.
2. `controller_script`: copies the FLMCP controller script into FL's Settings folder. `retired_script` deletes the piano-roll script older versions installed, unless you changed it.
   The server derives its expected controller version from the exact controller source this deploys, so to update, rerun `uvx --python 3.12 --from fl-studio-agent@latest fl-mcp-install` (`@latest` makes uvx fetch the newest release instead of reusing its cached one) and restart FL and your client.
   Until then the server sends a stale controller nothing: every live call says which version is installed and which it needs, and `fl-mcp-doctor` reports it.
   A controller older than 0.2.9 could freeze FL.
3. `midi_assignment`: assigns the controller to the `FLMCP Req` / `FLMCP Res` ports in FL's MIDI settings, in `reg.xml` on macOS (a `reg.xml.bak` is written before any change) or in `HKCU\Software\Image-Line\FL Studio <N>` on Windows.
   It refuses while FL is running, because FL rewrites these settings when it exits.
4. `midi_ports` (Windows only): opens the two loopMIDI ports the way the server will.
   macOS needs no step here: the server opens virtual MIDI ports itself, and FL picks them up while it runs.
5. `bridge`: downloads the prebuilt Bridge plugin for this OS from the GitHub release matching the package version, checks it against that release's `SHA256SUMS`, and installs it into FL's plugin folder (below).
   `--bridge PATH` installs your own build instead.
   `--no-bridge` skips this step; it is only for hosts that install their own Bridge build (CI and the provisioned boxes below), because the server needs a Bridge in FL.
6. `sound_packs` and `sound_search`: downloads the CC0 sample packs (`fl.sounds` lists them under `CC0/...`), the LAION CLAP sound-search model and stock-sound index (`fl.sounds`), and the Spleeter 4-stem separation model (`fl.separate`), checking every file against its pinned SHA-256 ([NOTICE.md](NOTICE.md)).
7. `warm`: runs a session's first imports, sound search, and numba time-stretch compile once so the server's first `fl.playlist.place` call does not wait.
8. `mcp_clients`: registers `fl-studio` in every detected MCP client on this machine — **Claude Desktop** (`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS, `%APPDATA%\Claude\claude_desktop_config.json` on Windows), **Claude Code** (`~/.claude.json`, when `~/.claude.json` or `~/.claude/` exists), **Codex** (`~/.codex/config.toml` under `[mcp_servers.fl-studio]`, when `~/.codex/` exists), **Antigravity** (`~/.gemini/config/mcp_config.json`, when `~/.gemini/` exists), **OpenCode** (`~/.config/opencode/opencode.json` under `"mcp"`, when `~/.config/opencode/` exists), **Cursor** (`~/.cursor/mcp.json`, when `~/.cursor/` exists), **VS Code** (`~/Library/Application Support/Code/User/mcp.json` on macOS, `%APPDATA%\Code\User\mcp.json` on Windows, under `"servers"`), and **Windsurf** (`~/.codeium/windsurf/mcp_config.json`, when `~/.codeium/windsurf/` exists; **Conductor** automatically inherits your Claude Code `~/.claude.json` and Codex `~/.codex/config.toml` setup) — never creating a client's home or app folder when the client is absent.
   It records the full path `uvx` resolves to on `PATH` so GUI apps never fail with `spawn uvx ENOENT`, preserves all other keys, comments, and servers, writes a `.bak` backup before changing an existing file, and warns without overwriting if a file contains invalid JSON or TOML.
   `--no-clients` skips this step.

`--json` prints the same results as one JSON object.

Then open FL Studio with any song, and start or restart your MCP client, which launches the server. Either can start first.
The engine never opens a project itself, and only a project carrying the Bridge takes notes and renders: with FL's default song open, `fl-mcp-doctor` reports that no Bridge is running.
Check everything with `fl-mcp-doctor` while FL is open: its `status` is `ok` only when every part, the Bridge included, is connected, and `not_ready` otherwise, with a `fix` for each part that is not.

For intermittent MIDI failures, run `fl-mcp-doctor --trace` with FL open. It checks the first
tempo read before rechecking the connection. A failed first read still exits with code 1 if
the recheck succeeds. The JSON includes the last 24 connection steps, timing in milliseconds
and counts of malformed, unmatched and duplicate replies. It omits the tempo, project paths,
device names and controller IDs. Share only this JSON if you want support to inspect it.
An `attach` failure means no greeting was obtained. A `settle` failure follows a greeting but
precedes stable replies. A `request` timeout leaves the outcome unknown. Check the song
before repeating an edit.

## Your own sample folders

Register external sample libraries (Splice, drum kits, recordings) so `fl.sounds` searches them by sound and name under `User/<Alias>/...` and `fl.read_wav`, `Channel.load`, `fl.channels.add`, and `fl.playlist.place` can load them directly:

```bash
uvx --python 3.12 --from fl-studio-agent fl-mcp-samples add ~/Music/Splice --name Splice
uvx --python 3.12 --from fl-studio-agent fl-mcp-samples list
uvx --python 3.12 --from fl-studio-agent fl-mcp-samples sync
uvx --python 3.12 --from fl-studio-agent fl-mcp-samples remove Splice
```

`fl-mcp-samples` stores its folder list (`roots.json`) and incremental CLAP + acoustic index (`user-index.npz`) outside the `run` workspace and grants the sandbox read-only access only to each registered sample folder (refusing `/`, your home folder itself, system roots, and the engine's app-data folder).

## Windows

Windows has no built-in virtual MIDI ports, so [loopMIDI](https://www.tobias-erichsen.de/software/loopmidi.html) provides the `FLMCP Req` and `FLMCP Res` ports the controller talks over.

The one-command PowerShell bootstrap handles all of this automatically (with FL Studio closed):

```powershell
irm https://raw.githubusercontent.com/origami-research/fl-studio-agent/main/install.ps1 | iex
```

`install.ps1` prompts for Administrator privileges under your current Windows user if needed, installs `uv` and `loopMIDI` (checking the `loopMIDISetup_1_0_16_27.zip` SHA-256 before running it) when absent, adds `FLMCP Req` and `FLMCP Res` under `HKCU\Software\Tobias Erichsen\loopMIDI\Ports` without touching any ports you already created, registers loopMIDI under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` so the ports come back after a reboot, starts (or restarts) loopMIDI minimized, and runs `fl-mcp-install`.

If you prefer to set up loopMIDI manually before running `fl-mcp-install` yourself:

1. Install loopMIDI (`winget install TobiasErichsen.loopMIDI` on Windows 10 and 11, or the installer from its site; Windows Server has no winget) and start it.
2. Add two ports named `FLMCP Req` and `FLMCP Res`: type each name into "New port-name" and click **+**.
3. Tick **Autostart loopMIDI** in its tray menu: loopMIDI does not start with Windows otherwise, and without it the ports are gone after a restart.
4. Keep loopMIDI running whenever FL runs, then run `fl-mcp-install` from an Administrator PowerShell; its `midi_ports` step confirms both ports open.

Production boxes are provisioned unattended by `scripts/windows/provision.ps1` and `session-install.ps1`, which run the same `fl-mcp-install` (with `--no-bridge --no-clients`: the box pins its own Bridge DLL and runs no desktop MCP client) and pin the DLL and loopMIDI by sha256.

## The Bridge plugin

**After updating**, restart FL Studio and reconnect your assistant so the engine, controller and Bridge all run the matching release. Keep one Bridge in the open project. Run `fl-mcp-doctor` before editing. If you switch songs, reconnect before asking for another edit. If a reply says the outcome is unknown, inspect the last change in FL first. Retrying immediately can add the same notes twice.

The Bridge is a native FL effect that performs live host operations: targeted live note writes and `render` (it records the mix while FL plays).
The server requires it: with no Bridge running in FL, note writes and `render` are refused with a fix, and `fl-mcp-doctor` reports `not_ready`.

`fl-mcp-install` installs it for you: each release carries a universal macOS library (Apple Silicon and Intel) and a Windows x64 DLL, built by the release workflow, with `SHA256SUMS` and a `BRIDGE-NOTICE.txt`.
The installer downloads the one for your OS from the release matching the installed package version and installs it only if its SHA-256 matches; `fl-mcp-doctor` reports what is installed (`bridge.source`, `bridge.sha256`).

FL loads native plugins only from inside its own install (the app bundle on macOS, Program Files on Windows), which is where the installer puts it; `FL_APP` points it at an FL installed somewhere unusual.
The first edit adds the Bridge to a free Master effect slot of the open song; `fl-mcp-doctor --connect` adds it at once.
If it does not appear, use Options > Manage plugins > Find installed plugins.

The libraries are not code-signed:

- macOS: FL ships with library validation disabled, so it loads the (ad-hoc signed) library.
  A file downloaded by the installer carries no quarantine flag, and the installer clears `com.apple.quarantine` anyway, so Gatekeeper does not prompt.
  If you copy the library in by hand from a browser download, run `xattr -d com.apple.quarantine` on it.
- Windows: the DLL is loaded by FL, not run by you, and a file the installer downloads carries no "downloaded from the internet" mark, so SmartScreen does not prompt.
  Antivirus software may still inspect a new unsigned DLL, and Windows 11 Smart App Control, when it is on, can block unsigned code regardless of where it came from.
- macOS may ask to let your terminal modify apps (System Settings > Privacy & Security > App Management), because the Bridge goes inside FL Studio.app; the installer says so if the write is refused.

The Bridge is built with Image-Line's FL Studio plugin SDK headers; FL Studio is a trademark of Image-Line, and this project is not affiliated with Image-Line (see [native/bridge/NOTICE.txt](native/bridge/NOTICE.txt)).

### Build the Bridge yourself

For contributors, or an FL build the release does not support.
From a checkout of this repository, with CMake and a C++ toolchain:

```bash
native/scripts/fetch_sdk.sh
cmake -S native -B native/build -DCMAKE_BUILD_TYPE=Release -DCMAKE_OSX_DEPLOYMENT_TARGET=14.0
cmake --build native/build --target bridge
uvx --python 3.12 --from fl-studio-agent@latest fl-mcp-install --bridge "native/build/FL MCP Bridge_x64.dylib"
```

On Windows, build from an x64 Native Tools prompt for Visual Studio 2022 (`fetch_sdk.sh` runs in Git Bash), and install from an administrator terminal:

```powershell
cmake -S native -B native\build-windows -G "Visual Studio 17 2022" -A x64
cmake --build native\build-windows --config Release --target bridge
uvx --python 3.12 --from fl-studio-agent@latest fl-mcp-install --bridge "native\build-windows\Release\FL MCP Bridge_x64.dll"
```

The Windows build details are in [native/bridge/WINDOWS.md](native/bridge/WINDOWS.md).

## From a source checkout

```bash
cd mcp-server
uv sync
uv run fl-mcp-install
claude mcp add fl-studio -- "$(pwd)/.venv/bin/python" -m fl_mcp
```

The registration needs the absolute path; restart the client session afterwards.
`native/scripts/install_bridge.sh` installs a Bridge built in `native/build` the same way.

## Honest notes

- It drives **your** FL on **your** machine, live in the open agent project; an edit FL could take only by reopening the song is refused instead.
- It runs local code that opens FL: a local setup, not a hosted product.
- The code the model writes runs in a sandbox limited to its own folder, on macOS and Windows ([README: Security](README.md#security)).
