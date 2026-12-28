# Adapting to an FL Studio update

A producer should open the same saved song after updating FL. A new FL version installs and sets up like any other. A live check that fails must say why, preserve the last working installation and keep unsaved work open.

The compatibility lab owns observation, comparison and compilation. The client owns its selected runtime and active session. Setup accepts any FL Studio it can read; no list of approved builds exists. A reviewed profile states what was verified for one exact set of files. A discovery report cannot grant permission to edit.

## Check saved projects across releases

Run the reader on trusted local fixtures from as many installations as are available.

```sh
python -m fl_re.project_coverage --require 24 --require 25 --require 26 "/path/to/factory/projects"
```

The report groups distinct saved scores by the version stored in the file. It counts channels,
notes and clips after converting the score into scene rows. Decoder warnings mark a partial
read. Missing generations, empty inputs, partial reads and rejected files fail the check.
Use these counts to find gaps in the corpus. A file can predate the application that shipped
it. The report gives no evidence of live MIDI, plugin loading, editing or saving.

To test a suspected fixed-width change, add `--probe-event 172` to the command above.
Run it on a single authoring build at a time. The probe tries one, two and four bytes,
checks stream alignment, header channel count, tempo range and note framing, and groups
the surviving candidates by file count. It fails on absent evidence, conflicting widths
or any file with more than one interpretation. Files without that event cast no vote.
A successful probe is a lab hypothesis. It never changes a decoder or a live profile.

## Run the offline check

From a configured source checkout, with the root and server installed in the same environment, use an explicit application path. On Windows specify the path to `FL64.exe`. Output contains digests and structural facts. It omits filesystem paths and project contents.

```sh
python -m fl_re.compatibility "/Applications/FL Studio 2026.app"
```

The report has schema 1. Check `catalog`, `observation.gaps`, `action`, and `changes` together. An exact catalog match only establishes identity. A missing value cannot count as an observed change.
For a new measured Mac release, `matching_layout_builds` lists shipped controls with the same measured
fields and a compatible static comparison. Replay against those controls first. The list cannot grant
a new identity access to a Bridge or stand in for a live check.

| Finding | Lab action |
| --- | --- |
| Missing data, mixed files, ambiguous catalog or incomplete static facts | `unverified`. Reacquire the source and investigate. |
| A native layout, calling convention or safety rule changed | `rebuild`. Review the adapter and validate with the SDK. |
| Dispatcher changes or missing live evidence | `review`. Check affected capabilities on an isolated host. |
| Same measured interface and sufficient prior evidence | `validate`. Replay on the actual target before releasing. |

For a **new Mac release** the lab can type-check the measured layout against the local SDK and the actual Bridge source before the build has a reviewed profile.

```sh
python -m fl_re.compatibility "$FL_APP" --check-sdk
```

This uses Apple Clang in syntax-only mode and removes the temporary header. No plugin is produced. A successful `sdk_check.compile` still exits 1 for an unknown host. Preserve the review decision for a changed type, safety fact or dispatcher even if the structure sizes happen to match. Compiler errors on stderr are private.

A Mac lab with CMake, a C++17 compiler and the local SDK under `native/sdk` can run the full offline rehearsal. Specify a **new directory** under the lab scratch area. The lab records the observed host, checked header, compiled library digest and native test outcome. It never installs the plugin, runs FL or publishes artifacts.

```sh
python -m fl_re.compatibility "$FL_APP" --lab "$NEW_LAB_DIR"
```

An exact catalog match and complete measured layout are required for compilation. `--header` can instead write one new C++ header for inspection. The CLI exits 0 when compile input is available and any requested work succeeds, 1 for a report without compile input and 2 for a failed operation. Inspect `build.log` locally for a build failure. Only a completed `receipt.json` records a successful rehearsal. It still marks live testing pending. Keep the log private because compiler output can contain local paths.

## Review a newly advertised build

The daily workflow reads one official metadata page. Status 0 means both release labels have unique packaged profiles. It cannot detect new bytes under a reused label or prove the host is safe. Status 1 preserves the missing labels as a workflow artifact and keeps the check red. Status 2 means the check failed. Monitor the last successful run separately because a stopped scheduler cannot alert on itself.

Download the artifact from the run or request it locally. Use the same engine version, controller and reviewed profiles for the offline review. Keep each request filename unchanged. The caller supplies an independently acquired, vendor-verified application.

~~~sh
python -m fl_re.release_watch --requests "$NEW_DIRECTORY"
python -m fl_re.release_watch --review "$REQUEST_JSON" "$FL_APP"
~~~

Deduplicate notices by filename (system, architecture, version and build). The source page fingerprint records provenance only. A request has no authority to fetch or execute a binary. Offline review exits 1 for a matching new observation with verification pending. Exit 2 rejects inconsistent inputs or an observation it cannot verify. An unknown Windows pair leaves two fingerprints without a build label. Verify its identity separately. Keep different binary fingerprints as separate cases even when the notice is the same.

## Where facts come from

1. **Notice.** `fl_re.release_watch` compares Image-Line's build numbers with the checked-in catalog. The daily job runs in private repositories that are not forks. Set `WATCH_FL_BUILDS=0` to pause it. Manual dispatch remains available. The watcher never follows an installer URL. A malformed feed is an error, never a green coverage check.
2. **Identify.** `fl_re.observe` reads a specified bundle directly, without user overrides, spool data or an FL session. Mac requires a readable plist and ARM64 image. Windows matches both launcher and engine hashes. The Windows path currently identifies reviewed pairs only. Its SDK defaults cannot establish native layout compatibility.
3. **Measure.** `fl_re.scrape_rtti` reads record sizes, offsets, field types, the virtual method table and dispatch bound. Field labels come from SDK positions. The safety ledger and file-format defaults come from the package. The scanner cannot establish live getter semantics, timing, new safe calls or the foreground song.
4. **Compare.** `fl_re.compatibility` finds exactly one profile that regenerates the repository's reference header. It compares the new facts against that baseline. Movement in private addresses alone does not require a rebuild. An unknown host can produce a difference report but cannot emit an installable profile. Live discovery results are scoped to the binary identity, pass and exact request.
5. **Rehearse.** `fl_re.gen_layout` rejects incomplete measurements, duplicate hazards or lost safety exclusions. An explicit `FL_LAB_PROFILE_DIR` selects the generated header in an isolated CMake build. The normal build keeps its checked-in header. Before writing a receipt the lab re-reads both the installation and the generated input.
6. **Record.** `fl_mcp.profile.read_installation` reads the installed version and hashes the engine library on Mac, or the launcher and engine on Windows. It reports nothing if a file changes while it is read. Setup records these facts and refuses only when it cannot read an FL Studio. A packaged profile supplies measured record layouts only when the version and every hash match. Any other build uses the built-in layout. Whether an edit may run is decided from the running FL Studio and its Bridge, never from a profile.

## Desktop contract

The machine-readable contract has a `desktop` object with integer `protocol`, `controller_version` and lowercase `controller_sha256`. Protocol 1 covers the current deferred installer format. The script in the candidate package owns its version. An installer protocol change requires a compatible client. A compatible script revision alone does not.

The client validates the script header, unique version and bytes before device changes. The deferred plan must match this snapshot, the expected destination and the previous file or verified absence. Recheck before committing. Keep the journal until the selected engine and controller agree. Recovery cannot overwrite a later user edit. The contract establishes consistency within a candidate. The delivery channel must independently authenticate it.

The doctor reports `fl_build_supported`, false only when no FL Studio has answered and none can be read, and a positive `fl_build` when known. A missing, malformed or contradictory doctor report cannot authorize a write. Never use human-facing wording as a compatibility decision. Installation, connectivity, project identity, license and checkpoint readiness remain separate checks. A missing manual piano-roll script cannot veto a healthy native Bridge heartbeat. The managed installation protocol still requires its declared steps.

## Guarded repair and its limits

Managed Mac setup and the Windows Bridge step take a snapshot of the resolved destination, installed version and file hashes, existing plugin digest and provenance before downloading. They repeat the checks before placing the plugin and verify the installed digest, path and source afterward. Any change to FL Studio at the same path, such as an update, cancels this attempt. A local replacement observed during the download survives. The user can retry with the new facts.

For managed setup the staged installer returns a plan through `fl-mcp-install --json --plan-devices --bundle <directory>`. It verifies the local release without publishing a controller, device settings, piano-roll script, project or plugin. Desktop verifies the staged server separately. Bundled planning skips sound downloads and audio cache warmup. The first loop placed at a different tempo can take longer while the server compiles time stretching. Its `client_engines` lists each FL Studio engine registration in the MCP clients' settings as `incompatible`, `compatible`, `unpinned` or `unknown`, with the app's name and its version rule and no other settings text. Planning only reads those files. The plan contains private configuration data. Never log its contents or send it with a fault report. The standalone installer still performs direct writes, warms the cache and supports an explicit developer build.

The paired Desktop validates the plan and stores the original bytes or absence before replacing its resources. The engine selection is the commit point. Until selection, a subsequent launch must reconcile both journals. A conflict blocks recovery. On Windows the copy helper and MIDI writer must hold a permit for the transaction. Recovery invalidates abandoned permits before attempting rollback. A running helper can block recovery until it exits.

These checks assume a trusted filesystem, a single installer, FL closed and stable observations between each comparison and write. They cover managed device changes. They cannot undo the loopMIDI driver, its ports, cache downloads or writes by another program.

### Reproducing a release without its profile

A useful holdout test starts with 5384 as the reference and hides 5735 from the packaged profiles. Against an extracted 5735 bundle, require an unknown identity, `review`, a changed maximum dispatch ID of 109 to 111, unchanged measured note layouts and a successful syntax check. No installable header may be returned. Setup must still read that build, with every profile capability off. Restore the profile and repeat the SDK check, native build, installation rehearsal and live gates separately. A different field type with the same width still needs review.

## Next delivery boundary

The following targets include work that still needs integration or supervised validation before unattended updates.

- **Lab queue.** Deduplicate release notices and consented requests by OS, architecture, version, build and binary digests. Treat different bytes with the same label as different cases. Acquire vendor artifacts from an approved source into a clean disposable host. Record provenance and verify distribution signatures before executing anything. Never accept customer executables into the release process.
- **Independent verification.** Reproduce the difference from a second extraction. Test only existing, reviewed operations on a disposable project. Require proof of the loaded host, controller and Bridge, targeted edit readback, audible preview, save, re-open, exact restore and Trial refusal. Require standard-user Windows elevation approval and refusal. A new dispatch ID alone never enables a call.
- **Immutable delivery unit.** Sign one entry per verified host and platform. Bind a monotonic release sequence, minimum client protocol, OS and architecture, engine and embedded interpreter, dependencies, controller, Bridge and profile digests, capability evidence and rollback eligibility. Verify signatures against a client trust root before extracting or executing any candidate. Reject duplicate entries, mixed assets and revoked packages. Ship a complete offline starter runtime with Desktop, then update independent immutable runtime directories. Remove the external tool installer only after parity on both platforms.
- **Reconciliation.** One owner handles startup, setup, update and repair. Observe, choose an exact compatible bundle, compare installed receipts, stage missing bytes, preflight, commit and re-probe. Never close a user's project. Queue device replacements until FL is closed. Journal prior bytes or verified absence for every mutable resource, including Bridge and MIDI configuration. Verify a resource still belongs to this transaction before restoring it. On an ambiguous result stop and preserve the journal. A live handoff requires new evidence after restart.
- **Capability policy.** Bind each operation to its required evidence. Reading a saved file need not depend on live audio. Live note edits require a running host that passed its live checks, a confirmed target, current controller, compatible Bridge, sufficient license and a confirmed checkpoint. A lost response cannot authorize a second edit. Preview only when the audio path is available. Preserve safe read-only operations during a failed update.
- **Support loop.** With consent, send a coarse stage, reason, build identity, release and anonymized outcome. Exclude song files, local paths, session identifiers and credentials. Deduplicate reports against the same lab case. A request receipt can resume after a restart. Notify a producer only when an independently verified compatible bundle is available.

## Acceptance criteria

For each supported platform exercise a clean machine, prior installation, stale executable on PATH, custom library, interrupted download, offline start and driver denial. Kill between every durable write and restart twice. Check for the exact old pair, exact new pair or an explicit unresolved conflict. No edit may run with mixed evidence. Repeat setup must leave identical resources untouched.

Measure first verified edit per eligible new install, time to that edit, recovery after a failed attempt, unwanted repeat writes and release-to-verified-support latency. Report denominators by OS, build and edition. Synthetic command histories establish bounded behavior and cannot predict a field failure rate.
