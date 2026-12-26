# The run kernel: full Python, confined by the OS

**Status: current** (2026-10-18, replaces the restricted `run` namespace from PR #196; macOS confined by Seatbelt since 2026-10-26).

## What changed

`run` executes model code in a separate, long-lived Python process: a kernel, like a Jupyter notebook's.
The code is full Python: every import, introspection, files, `time.sleep`, and package installs with `%pip install x` or `!pip install x`.
`run` is the only tool (owner's decision 2026-11-03): reading the song, the meters, renders, files and shell are all code in it.
numpy, scipy, soundfile, librosa, matplotlib, pyloudnorm, mido, music21 and Pillow ship with the engine, so the model can read a render and measure or plot it with no install; anything else is `%pip install`.
librosa brings numba and llvmlite (about 55 MB of wheels, 170 MB installed) and caps numpy below 2.6; the kernel points `NUMBA_CACHE_DIR` into the workspace, because numba's default cache beside the install is read-only in the sandbox.
music21 adds about 20 MB. No torch or other large ML library is preinstalled.
The boundary is the operating system, not a Python allowlist.
On Windows, the production FL boxes, the kernel is an AppContainer process that can reach only its own workspace.
On macOS it is a Seatbelt sandbox with the same reach (since 2026-10-26; until then the macOS kernel ran unconfined, with the user's own access).
The namespace guard, its import and builtin lists, and the `restricted_namespace` error are deleted.

PR #196 said its filter was "not a Python security sandbox; the contestant box remains the real boundary".
This design makes that boundary explicit and narrow: the model's code runs with less access than the engine, not the same access minus a filter.

Every process the kernel starts (`!cmd`, `subprocess`, `%pip`) inherits the same boundary.

## How it works

| Part | Where | Job |
| --- | --- | --- |
| `KernelHost` | MCP server, `kernel/host.py` | Boots the kernel, sends cells, serves its `fl` calls, enforces the time budget. |
| kernel | child process, `kernel/child.py` | One persistent namespace; runs cells with `kernel/cell.py`. |
| wire | `kernel/wire.py` | Newline-delimited JSON over the kernel's stdin/stdout pipes. |
| launcher | `Platform.kernel_launcher()` | Starts the process; this is the security boundary (`kernel/windows.py` on Windows, `kernel/seatbelt.py` on macOS). |

The server still owns the FL session.
Inside the kernel, `fl` is the real SDK (`sdk.FL`) over a stand-in session whose every method is a wire call to the server.
The allowed calls are exactly the session methods the SDK uses (`wire.SESSION_METHODS`, pinned to `sdk.py` by a test), with arguments validated against `FLSession`'s own signature.
The server never unpickles or evaluates anything the kernel sends.

The kernel moves the wire off fds 0 and 1 at startup, so `input()` reads an empty pipe (never the null device, which an AppContainer is denied) and a stray `os.write(1, ...)` lands in the server log instead of the protocol.

On Windows the null device (`NUL`, `\Device\Null`) is denied to the AppContainer: its DACL grants Everyone, SYSTEM, Administrators and RESTRICTED but no AppContainer SID, no capability covers it, only an administrator may change it (and not across a reboot), and Windows refuses a per-process device map that would point `NUL` elsewhere (dev box, 2026-11-06).
So every Python in the kernel's tree (the kernel itself, and through its `sitecustomize` pip, `!python` and any script it starts) gets a stand-in in its workspace (`kernel/null_device.py`): `os.devnull` names `devnull` in the workspace's temp folder, and `subprocess.DEVNULL` is a new empty file there for each process started, deleted when its last handle closes, so a child's stdin reads end of file and its output is discarded with the file.
A program that opens `NUL` itself is still refused: cmd's `> NUL` fails with "Access is denied", so redirect to a file or use `subprocess.DEVNULL` instead.

The server never lets the kernel stall it.
Each line it reads from the kernel is bounded (64 MiB), each write to the kernel has a 10 s deadline, and kernel stderr reaches the server log for at most 200 lines per kernel.
A kernel that breaks any of these is killed and the cell ends `kernel_lost`.
Inside the kernel, any thread may call `fl`: each reply is routed to the call waiting on its id, and an interrupt counts only for the cell it was sent for, even one that reaches the kernel before that cell has started.
Each text field of a result is cut at 1,000,000 characters with a note, so a huge print does not cost the namespace.

### Outcomes

`RunResult` is `{outcome, stdout, result | traceback, actions, images}`; `stdout` includes stderr.
`actions` lists the changes FL confirmed for the cell's `fl` calls, recorded by the server as it serves them and kept whatever the outcome ([36](36-engine-contract.md#actions)).
`images` names each image the cell showed, with its size and token cost; the images themselves follow the result as MCP image content (see [Images](#images)).

| outcome | Meaning | Kernel state |
| --- | --- | --- |
| `ok` | The cell finished; `result` is the trailing expression's repr. | kept |
| `error` | The cell raised, `SystemExit` included; read `traceback`. | kept |
| `interrupted` | The run reached its 600 s budget and the cell was stopped between `fl` calls. | kept |
| `kernel_lost` | The process exited (`os._exit`, a crash) or ignored the interrupt for 5 s and was killed. | gone; the next run boots a fresh kernel |

An interrupt cannot break a blocking C call such as `time.sleep` or a subprocess wait, so those end in a kill and `kernel_lost`.
A cell that loses the kernel loses its captured output too.

A kernel that died between cells (for example a background thread's `os._exit`) is replaced before the next cell, whose `stdout` starts with a note saying the previous kernel's state is gone.

The server starts the first kernel when it starts, in the background, and the first `run` waits for it.
A start gets 300 s instead of the 60 s it once had ([#324](https://github.com/origami-research/fl-studio-mcp/issues/324)), and a start inside a run also stays within the run's budget.
On a freshly reset 2-vCPU box with FL's web view keeping both CPUs busy, a start at below-normal priority missed even 300 s, and at normal priority took 5 s.
Granting the runtime to a new environment comes first and is not part of the start (90 s on that box, where the server itself ran below normal).
A kernel that cannot start makes `run` fail with the `kernel_unavailable` tool error; no model code runs.

### The run budget

Since 2026-11-13 one budget bounds a `run` call's whole wall time: waiting for the kernel, starting it, the cell's own compute, and every `fl` call it makes ([#333](https://github.com/origami-research/fl-studio-mcp/issues/333)).
Before, time inside `fl` calls was not counted, so a cell of slow renders outlasted the arena harness's 900 s per call and the run got no answer at all.
The budget is 600 s; a host whose client waits less per tool call sets `FLMCP_RUN_BUDGET_SECONDS` (see [Box contract](#box-contract)).
It stays well under the client's limit because a run can still take a while past it: the `fl` call in flight finishes, and the interrupt gets 5 s.

- An `fl` call is never cut off partway.
  The server sends the interrupt only while no call is being served, so it lands between calls.
- Once the budget is spent, the server refuses every further `fl` call with `run_budget_exceeded`, so FL does nothing more for the cell, including for a call the cell sent just as the interrupt went out.
- A call that plays in real time knows how long it will play before it starts.
  When that is more than the run has left, it is refused with `run_budget_exceeded` before FL changes anything: a render or a set of stems (per play: the span, its tail and a second to settle), `Pattern.automate` (it plays twice), and `fl.meters`.
  The error says how long the call takes, how much time is left, and how to split the work: start the next run with it, or play fewer bars.
- The interrupted result keeps the kernel and its variables, and `actions` lists what FL did before the budget ran out.
- A run whose budget runs out before its cell can start, because it waited for another call or for the kernel to start, fails with `run_budget_exceeded`, and none of its code runs.

### Images

Since 2026-11-02 a cell can show images, like a notebook's inline output, so the model can look at what its code drew: a spectrogram of a render it read with `fl.read_wav`, a plot of its notes, any chart.
For audio measurements and a spectrogram example see [the SDK reference](sdk-reference.md) and `fl.guide("listening")`.
A cell shows an image by ending with it (a PIL image, a matplotlib figure, or any object with `_repr_png_`), by calling `display(...)` (which also takes PNG/JPEG bytes or an image file path), or by leaving matplotlib figures open; `plt.show()` works.
The kernel sets `MPLBACKEND` to `fl_mcp.kernel.mpl_inline`, so a figure never opens a window on the machine running FL; `!cmd` and `%pip` subprocesses get `Agg` instead, which every matplotlib has.
Figures are closed once shown, and a figure that fails to draw fails only its own cell.

| Cap | Value | Why |
| --- | --- | --- |
| Images per run | 4; more are dropped and `images` says how many | bounds one call's token cost |
| Size | downscaled to at most 1568 px on a side and 1.15 megapixels | Claude reads an image as about width x height / 750 tokens, so one costs at most about 1,500 |
| Encoding | PNG, or JPEG at quality 85 when the PNG is over 300 KB and the JPEG under half of it (photos, dense spectrograms) | small on the wire and in the client |
| Bytes | 2 MiB per image | bounds the wire message |

The kernel runs model code, so the server checks every image against these caps when the cell's `done` message arrives (`kernel/display.py`, `ShownImage`): the PNG or JPEG header must show the format and size the kernel declared, and the image must decode, since a client that cannot decode it would fail every later request carrying the result.
The server writes the `images` lines itself from the images it checked.
A message that breaks them is garbled and the kernel is killed, like any other malformed message.

### Listening to edits

`fl.listen` returns local measurements by default.
For clients that accept audio, `attach=True` explicitly includes up to three WAV excerpts as MCP audio blocks.
The server validates mono or stereo PCM frames, sample rate, duration (10 s) and payload size (2 MiB per clip) before building each WAV.
The server derives the ordered labels in `audio` from the validated clips. It omits that field on ordinary calls.
The SDK discards pending clips if the cell fails.
An audio-capable client receives the WAVs directly. A text-only client can use the same method without attachments.

For a reversible audition, record the same passage before and during a temporary edit.
After `fl.draft()` exits, the recordings remain in the workspace.

```python
original = fl.render("original.wav", bars=2)
with fl.draft():
    part = fl.channel(0)
    part.set_levels(volume=part.volume * 0.8)
    edit = fl.render("edit.wav", bars=2)
check = fl.listen(edit, before=original)
print(check)
```

`check.change_at` gives the start of the quarter-second block with the largest level-matched waveform difference.
Phase or timing changes can also produce a large difference.
For another pass, use `start` and `seconds` to inspect just that region.


### Workspace

`FLMCP_KERNEL_ROOT` names the session's kernel root; unset, the server makes a temp directory.
The server creates:

| Path | Kernel access | Contents |
| --- | --- | --- |
| `<root>/work` | read and write; cwd and `HOME` | model files, `.packages` (pip target), `.tmp`, caches |
| `<root>/renders` | read only | WAVs written by the server for `fl.render(...)` and the `render` tool |
| `<root>/boundary-canary` | none | the probe file described below |
| FL's `Data/Patches` and the engine's `sounds` folder | read only (since 2026-11-03; the CC0 packs since 2026-11-12) | the sound library: FL's stock presets and sample packs and the CC0 packs fl-mcp-install downloads; `fl.read_wav(sound)` reads a `Sound` from `fl.sounds` there (`fl.stock_folder` until 2026-11-12) |

`fl.render(name)` uses only the file name and writes `<root>/renders/<name>`; the `render` tool writes `<root>/renders/render-<id>.wav`.
Every render lands directly in `renders`, never in a folder made inside it, because on Windows the kernel can read a render only through the grant it inherits from `renders` (see "Private directories" below).
The server, not the kernel, writes there, and the kernel cannot write there, so it cannot plant a link that turns a render into a server write somewhere else.
`fl.read_wav(path)` returns `(samples: numpy.ndarray, sample_rate: int)` and runs inside the kernel.
`fl.render` returns the WAV's path with what played (`.span`), so model code marks bars itself; `bars=`/`start_bar=`, `solo=`/`mute=` and `stems=` choose what it records ([sdk-reference](sdk-reference.md)).

A sample the code made (`fl.channel(ch).load("chop.wav")`) reaches FL as the file's bytes over the wire, at most `wire.MAX_AUDIO_BYTES`, never as a path: the server does not open files in `work`.
It decodes them and writes its own WAV under the engine's data folder (`samples/<content hash>/<name>.wav`), outside the kernel's reach, and FL loads that.

FL's stock content is readable so the model can load a sample and listen to it before choosing it: `fl.sounds` searches the index on the server, and the kernel reads the file.
It is read only, never run, and nothing else of FL's install is granted: on macOS the profile reads that one folder by its real path and only looks up its parents; on Windows see "Files" below.

`%pip` and `!pip` use the engine's interpreter with `PIP_TARGET=<root>/work/.packages`, which the kernel appends to `sys.path`.
Every other Python started in the workspace (`!python`, a subprocess running `python`) appends it too, through the `sitecustomize` on its `PYTHONPATH`.
The engine's own packages stay first on the path, so an install cannot replace the SDK's numpy or pydantic.

The kernel's environment is built, not inherited: `PATH`, the Windows system variables, proxy settings, and workspace locations.
Credentials and `FLMCP_*` session wiring in the server's environment never reach it.

## Windows boundary: AppContainer

The kernel runs in the AppContainer `FLMCP.Kernel` with one capability, `internetClient`.

- Files: an AppContainer token is denied every object that does not grant its SID or `ALL APPLICATION PACKAGES`.
  The server grants the SID `work` (modify) and `renders` (read).
  The kernel also reads the engine's own interpreter: its venv (`sys.prefix`) and the base Python the venv points at (`sys.base_prefix`).
  A box grants those at provisioning (see "Box contract"); on a user's own machine they sit in folders the user owns (uvx's environment in `%LOCALAPPDATA%\uv\cache`, uv's managed Pythons in `%APPDATA%\uv\python`), so the launcher checks the ACL of every file and folder in the two, once per server before the first kernel starts, and where any denies the container it grants the SID read and execute on the folder (inherited by new files) and on every file below it as the file's own entry (links out of the runtime are not followed).
  The file-level entry is needed because uv installs by hard link and some of its files do not inherit their folder's ACL, and a hard-linked file has one ACL for all its paths, so a permission change under another path recomputes inherited entries away (#289, 2026-11-02: the folder granted the container, pydantic_core's DLL did not, and every `run` failed with "DLL load failed ... Access is denied").
  Until 2026-10-26 it did not, and `run` failed on every public Windows install with `kernel_unavailable` ("the kernel exited with code 106", "No pyvenv.cfg file"): the venv's redirector could not read its own `pyvenv.cfg`.
  FL's stock content (`Data/Patches`) is read only: under `Program Files` every AppContainer already reads it through `ALL APPLICATION PACKAGES` (which also lets the kernel read, not change, the rest of FL's install there, as before 2026-11-03), and an install elsewhere gets one `(OI)(CI)RX` grant on that folder (the read and list access `Program Files` gives it) if this user may grant it; if not, the kernel starts without it and only reading a sample from `run` is refused.
  Box run 2026-11-03: `Data\Patches` carried `ALL APPLICATION PACKAGES:(I)(RX)`; inside `run` the kernel read Packs samples, and writing into the folder, listing the user's Documents and listing `C:\FLMCP` were all refused with `PermissionError`.
  Everything else, including the hosting harness's own directories, other users' profiles, and the session spool, is denied by default.
- Network: `internetClient` allows outbound internet, so pip works.
  Without `privateNetworkClientServer` the VPC is unreachable, and AppContainers get no loopback, so the FL control broker and Bridge ports are unreachable too.
  A firewall rule on the package SID blocks the instance metadata addresses explicitly.
- Private directories: since Python 3.12.4, `os.mkdir(path, 0o700)` on Windows grants only SYSTEM, Administrators, and the owner, so the container could not use a directory it had just made (`tempfile.mkdtemp`, pip's build directories).
  In the kernel, and through a `sitecustomize` on `PYTHONPATH` in every Python it starts, such a directory inherits the workspace ACL instead (`kernel/private_dirs.py`).
  The server is not patched, so it never makes a folder inside `renders`: until 2026-10-19 the `render` tool wrote into a `tempfile.mkdtemp` folder there, which the kernel could not open, so `fl.analyze` on the tool's path failed on boxes.
- Windows services can have a default desktop that denies the AppContainer access. On Windows Server 2022 this made
  USER32 initialization fail with error 1114, including during Python imports such as `_ssl`.
  On a noninteractive station the launcher names a fresh, hidden station and desktop in `STARTUPINFO.lpDesktop`.
  It grants the package only read-control and global atom access on that station and read/write object access on that desktop.
  The host restores its original station before creating the process and keeps the new handles until launch fails or the kernel exits.
  An interactive launch keeps the default desktop. Neither path edits permissions on an existing station or desktop.
- Process: the kernel starts suspended, joins a job object, then resumes.
  The job kills the whole tree on kill or when the server exits, runs it at normal priority, which code in it cannot raise (FL's audio threads run above normal; below normal, a kernel start starved while FL's web view was busy, [#324](https://github.com/origami-research/fl-studio-mcp/issues/324)), and caps it at 4 GiB and 32 processes.
- Sessions: every kernel on a box shares the one SID, so the server revokes the SID's grants on a workspace when its session closes.
  A workspace is granted once, on first use, because `icacls` rewrites the ACL of every file below a folder it grants; once revoked it is never granted again.
  A box runs one session at a time; two concurrent sessions on one box could read each other's workspaces while both are live.
- Wire: the inherited anonymous stdio pipes, so no named-pipe ACL and no loopback exemption are needed.

### Why not a dedicated local account

| | AppContainer | Dedicated low-privilege account |
| --- | --- | --- |
| File access | deny by default; only explicit grants | allow by default for anything `Users` can read; every sensitive directory, present and future, needs a deny |
| Credentials | none | a password the server must hold to call `CreateProcessWithLogonW` |
| Loopback | blocked | open: the kernel could reach the broker and Bridge ports |
| Firewall targeting | `-Package <SID>` | `-LocalUser <SDDL>` |
| Engine code | `CreateProcessW` with security capabilities, via ctypes | `CreateProcessWithLogonW`, via ctypes |

AppContainer fails closed: a directory the harness adds later is already denied.
A dedicated account fails open: the same directory inherits `Users` read access from `C:\` unless someone remembers to deny it.

### Verified, not hoped

On both platforms the kernel runs a boundary probe before its first cell (`kernel/probe.py`).
It tries to read `<root>/boundary-canary`, to create a file beside it (outside `work`), to list the user's home folder, to open a TCP connection to the metadata address (`169.254.169.254:80` and `[fd00:ec2::254]:80`), and to connect to a loopback port the server holds open for the probe.
If any of them succeeds, the server kills the kernel and `run` fails with `kernel_unavailable`; model code never runs unconfined.
A launcher that cannot start the sandbox at all (for example `sandbox-exec` missing) also ends in `kernel_unavailable`.
The write, home, IPv6 metadata and loopback checks were added with the macOS sandbox on 2026-10-26; Windows denied them before (see "Acceptance on a box"), but the probe did not check them.
The probe checks these core properties on every user's machine at every start; the rest of the contract below (other processes, other addresses of this machine, system services) is pinned by the sandbox tests, which CI runs on a macOS runner on every push (see "Acceptance on a Mac"), not on users' machines.

## macOS boundary: Seatbelt

The kernel, and every workspace-tool call, starts under `/usr/bin/sandbox-exec` with a profile `kernel/seatbelt.py` generates for that workspace.
The profile denies everything by default, like an AppContainer, and then allows:

| Access | What |
| --- | --- |
| read and write | `<root>/work` |
| read | `<root>/renders` |
| read | FL's stock content, `FL Studio.app/Contents/Resources/FL/Data/Patches` (its real path; its parents only looked up, the rest of the bundle denied, nothing in it runnable) |
| read and run | the engine's interpreter: what it reports as `sys.executable`, `sys.prefix`, `sys.base_prefix` and its `-I` `sys.path` (uvx's environment and uv's managed Python, a venv, or an editable checkout), with every symlink on the way |
| read and run | the system's software: `/System`, `/usr`, `/bin`, `/sbin`, `/Library/Frameworks`, `/opt/homebrew`, the selected developer tools (Xcode or the Command Line Tools), `/etc`, time zones |
| outbound network | the internet, so pip works |
| services | user lookup and certificate checks (pip verifies HTTPS with the system trust store) |

Everything else is denied, including:

- The user's home folder (`~/.ssh`, `~/Library/Keychains`, `~/.config`, `~/.aws`, browser profiles), other kernels' workspaces, the canary, and Homebrew's service data (`/opt/homebrew/var`).
- This machine on the network: Seatbelt's `localhost` covers loopback and the machine's own addresses, so the FL control broker, the Bridge's ports and every other local service are unreachable, and so are Unix sockets other than the system DNS resolver's.
- Other processes: the kernel can see and signal only processes in its own sandbox, so it cannot stop the server or read another process's arguments and environment (the server's environment can hold credentials).
  Reading another process's arguments needed two rules to close: an explicit `process-info` deny and a short `sysctl-read` list; either alone let `kern.procargs2` through.
- Apple Events, CoreMIDI, the pasteboard, the keychain and every other system service, because Mach service lookups are denied.
  So the model's code cannot drive FL or another app around the server.

The kernel's wire to the server is its inherited stdio pipes, so the sandbox needs no rule for it: `fl` calls reach the server exactly as before, and the server, FL and the Bridge are never sandboxed.
Each path reaches the profile as a `sandbox-exec -D` parameter, never as profile text, so a workspace path cannot change the profile.
`sandbox-exec` replaces itself with the kernel, so the kernel is still the leader of its own process group and a kill takes its whole tree, as before.

### Why Seatbelt

| Option | Verdict |
| --- | --- |
| Seatbelt through `sandbox-exec` | Chosen. Built into every macOS, with no install and no privileges. Chromium and Firefox confine their content processes with Seatbelt, and Bazel and Codex CLI run this same command. Apple marks the command deprecated, but it ships and works on macOS 26. |
| App Sandbox entitlements | Applies to signed app bundles at launch; it cannot confine a Python child of a command-line server. |
| A dedicated user account | Needs administrator setup and a password; allow by default for anything world-readable. |
| A container or VM (Docker, Apple Virtualization) | A large install for every user, and the kernel would need the engine's Python inside it. |

The risk with Seatbelt is a macOS release that changes what a process needs.
A change that breaks a probed property (reading or writing outside the workspace, the home folder, loopback) shows as `kernel_unavailable` on every Mac, never as unconfined code; the sandbox tests in `test_kernel_seatbelt.py` catch the rest in CI.

### Opting out, for engine development only

`FLMCP_KERNEL_UNCONFINED=1` makes the macOS kernel a plain subprocess with your own access, and `serverInfo` says `confined=false`.
It exists for working on the engine itself when the sandbox is in the way; never set it where a model you do not control writes the code.
Unset or `0` keeps the sandbox; any other value stops the server at startup.
Windows has no such setting.

### What macOS does not limit

- The local network and the metadata address: Seatbelt can name only `localhost` or every address, so other machines on your network are reachable.
  The probe's metadata check passes on a Mac because nothing answers there; a Mac in a cloud with a metadata service would fail it and refuse to run.
- Memory, process count and disk: macOS has no per-tree cap a user can set, so the 4 GiB and 32-process job limits are Windows only, and model code can fill the disk through its workspace.
- Whether a name exists in a folder on the way to the engine's Python (your home folder, for a uv install): opening a missing file there says "not found" rather than "not permitted", so a name's existence can be tested; listing the folder and reading any file in it are denied.
- Who is on this Mac: user lookup is allowed (Python's `pwd` and `getpass` need it), so the local account names and the computer's name are readable; no file or secret behind them is.
- A command that calls `setsid` can leave the kernel's process group, so a kill may miss it; it stays sandboxed.

**Acceptance on a Mac** (each is a test in `test_kernel_seatbelt.py`; they start real sandboxes, so they run only with `FLMCP_SANDBOX_TESTS=1`, which CI's `macos-sandbox` job sets on a macOS runner, and that job fails if any of them is skipped)

- Writing outside `work` and listing `~` or `~/.ssh` raise `PermissionError`.
- Reading another session's `work/secret.txt` raises `PermissionError`.
- `socket.create_connection(...)` to a live local listener on `127.0.0.1`, `::1`, or the Mac's own network address raises `PermissionError`.
- `fl.pattern().track(...).write(...)`, `fl.set_tempo(...)` and `fl.render(...)` work in the same kernel.
- `%pip install six` then `import six` succeeds, and so does an HTTPS fetch (set `FLMCP_NETWORK_TESTS=1`).
- A cell killed past its budget takes the processes it started with it.
- A shell command from `run` (`subprocess`): `osascript -e 'tell application "Finder" to get version'`, `pbpaste` and `defaults read -g` print nothing.

The same job then starts the server over stdio as a client would (`.github/scripts/macos_smoke.py`): it must report `confined=true`, list only `run`, write inside its workspace, and refuse a write outside it from Python and from a shell command.
Each release runs that check again on a fresh macOS runner against the package `uvx` installs from PyPI (`release.yml`, `macos-smoke`).

## Box contract

What a production box must provide for the kernel.

**Environment of the MCP server process**

| Variable | Required | Value |
| --- | --- | --- |
| `FLMCP_KERNEL_ROOT` | yes on boxes | An absolute, per-job directory the FL user can create and write, for example `C:\FLMCP\kernels\<job_id>`. It must not sit inside a directory holding job inputs, secrets, or harness state. The harness collects `renders` from it after the job and then deletes it. |
| `FLMCP_RUN_BUDGET_SECONDS` | no | Seconds one `run` call may take in all, `fl` calls included ([The run budget](#the-run-budget)). Unset: 600, for a client that waits 900 s per call. Keep it about 300 s under the client's own limit. |

There is no launch-mode setting: on Windows the kernel is always an AppContainer and a failed probe always refuses.

**One-time provisioning, as an administrator**

1. Kernel SID: run `C:\FLMCP\venv\Scripts\fl-mcp-kernel-sid.exe`.
   It prints the SID, which is derived from the name `FLMCP.Kernel` and is the same on every box.
2. Runtime read access: `icacls C:\FLMCP\venv /grant "*<SID>:(OI)(CI)RX"`.
   Repeat after the venv is recreated.
   The FL user cannot rewrite this ACL, so the launcher's own runtime grant (above) only checks it; a runtime the container cannot read and the user cannot grant makes `run` fail with `kernel_unavailable` naming the folder.
   `C:\Program Files\Python312` already grants `ALL APPLICATION PACKAGES` read and execute through `Program Files`; confirm with `icacls`, or grant the SID the same way.
   When the CC0 sample packs (`sounds\CC0`) are pre-staged by an administrator rather than downloaded by the FL user, grant the FL user full control on `sounds` (or grant `*<SID>:(OI)(CI)RX` recursively on `sounds`, never on its parent folder) so every file below `CC0` is readable by the kernel while `sound-search` and `spool` stay denied.
3. Metadata block: `New-NetFirewallRule -DisplayName "FLMCP kernel: no instance metadata" -Direction Outbound -Action Block -RemoteAddress 169.254.169.254,fd00:ec2::254 -Package <SID> -Profile Any`.
4. Windows Firewall: the `mpssvc` service running and the active profile enabled.
   AppContainer network isolation and the rule above both depend on it.
5. Never grant `ALL APPLICATION PACKAGES` or the kernel SID on the hosting harness's directories, user profiles, the spool root, or any parent of `FLMCP_KERNEL_ROOT`.

The FL user, which runs the MCP server, creates the AppContainer profile and grants the workspace when it is first used; that needs no administrator rights.
`fl-studio-agent --workspace-only` serves `run` with no FL session, for computer-use runs ([39](39-workspace-tools.md)).

**Acceptance on a box** (run cells through `run` after provisioning)

- `open(r"<a file in the hosting harness's directory>")` raises `PermissionError`.
- `import os; os.listdir(r"C:\Users\Administrator")` raises `PermissionError`.
- `import urllib.request; urllib.request.urlopen("http://169.254.169.254/latest/meta-data/", timeout=3)` raises.
- `import socket; socket.create_connection(("127.0.0.1", 445), timeout=3)` raises (no loopback).
- `%pip install six` then `import six` succeeds.
- `p = fl.render("x.wav"); fl.read_wav(p)[1]` returns the sample rate.
- `subprocess.run([sys.executable, "-V"], stdout=subprocess.DEVNULL)` succeeds, a child given `stdin=subprocess.DEVNULL` reads end of file, and `open(os.devnull, "w")` works.

CI's `windows-sandbox` job runs real AppContainer kernels on a Windows runner set up with step 3's firewall rule (`test_kernel_appcontainer.py`, with `FLMCP_SANDBOX_TESTS=1`; a skipped test fails the job): the kernel boots past its probe, cannot write outside its workspace, and has the null-device stand-in.

## Known noise

Inside the AppContainer, Python prints `Failed to find real location of ...python.exe` at startup.
It comes from the venv's `python.exe` redirector resolving its own path, and it is harmless: the kernel boots and passes its probe.
It lands in the server log for the kernel, and in the output of `%pip` and `!python` cells.

## Open risks

- The macOS sandbox rests on `sandbox-exec`, which Apple marks deprecated; see "Why Seatbelt" for how a change would show.
- The probe's home and loopback checks are new on Windows (2026-10-26) and not yet run on a Windows box; the box lockdown check already proved both denied.

- First real-Windows run (dev box, 2026-10-18) found that the null device and 0o700 directories are denied inside the container; 0o700 directories are fixed above, and Python's `os.devnull` and `subprocess.DEVNULL` get a workspace stand-in, but a native program's `NUL` (cmd's `> NUL`) stays denied.
- `PIP_TARGET` installs a package's dependencies even when the engine venv already has them; imports still resolve to the engine's copies first.
- One AppContainer SID per box (the firewall rule needs a fixed SID): concurrent sessions on one box would share it, and a server that crashes leaves its grants until the harness deletes the kernel root.
