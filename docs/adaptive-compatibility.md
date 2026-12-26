# Adapting to an FL Studio update

A producer should open the same saved song after updating FL. If the host is new, the app must explain which capability is waiting for verification, preserve the last working installation and keep unsaved work open.

The compatibility lab owns observation, comparison and compilation. The client owns its selected runtime and active session. Only a reviewed release can add support. A discovery report cannot grant permission to edit.

## Run the offline check

From a configured source checkout, with the root and server installed in the same environment, use an explicit application path. On Windows specify the path to `FL64.exe`. Output contains digests and structural facts. It omits filesystem paths and project contents.

```sh
python -m fl_re.compatibility "/Applications/FL Studio 2026.app"
```

The report has schema 1. Check `catalog`, `observation.gaps`, `action`, and `changes` together. An exact catalog match only establishes identity. A missing value cannot count as an observed change.

| Finding | Lab action |
| --- | --- |
| Missing data, mixed files, ambiguous catalog or incomplete static facts | `unverified`. Reacquire the source and investigate. |
| A native layout, calling convention or safety rule changed | `rebuild`. Review the adapter and validate with the SDK. |
| Dispatcher changes or missing live evidence | `review`. Check affected capabilities on an isolated host. |
| Same measured interface and sufficient prior evidence | `validate`. Replay on the actual target before releasing. |

For a **new Mac release** the lab can already type-check the measured layout against the local SDK and the actual Bridge source, even before catalog admission.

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

Deduplicate notices by filename (system, architecture, version and build). The source page fingerprint records provenance only. A request has no authority to fetch, execute or admit a binary. Offline review exits 1 for a matching new observation with verification pending. Exit 2 rejects inconsistent inputs or an unverified host. An unknown Windows pair leaves two fingerprints without a build label. Verify its identity separately. Keep different binary fingerprints as separate cases even when the notice is the same.

## Where facts come from

1. **Notice.** `fl_re.release_watch` compares Image-Line's build numbers with the checked-in catalog. The daily job runs in private repositories that are not forks. Set `WATCH_FL_BUILDS=0` to pause it. Manual dispatch remains available. The watcher never follows an installer URL. A malformed feed is an error, never a green coverage check.
2. **Identify.** `fl_re.observe` reads a specified bundle directly, without user overrides, spool data or an FL session. Mac requires a readable plist and ARM64 image. Windows matches both launcher and engine hashes. The Windows path currently identifies reviewed pairs only. Its SDK defaults cannot establish native layout compatibility.
3. **Measure.** `fl_re.scrape_rtti` reads record sizes, offsets, field types, the virtual method table and dispatch bound. Field labels come from SDK positions. The safety ledger and file-format defaults come from the package. The scanner cannot establish live getter semantics, timing, new safe calls or the foreground song.
4. **Compare.** `fl_re.compatibility` finds exactly one profile that regenerates the repository's reference header. It compares the new facts against that baseline. Movement in private addresses alone does not require a rebuild. An unknown host can produce a difference report but cannot emit an installable profile. Live discovery results are scoped to the binary identity, pass and exact request.
5. **Rehearse.** `fl_re.gen_layout` rejects incomplete measurements, duplicate hazards or lost safety exclusions. An explicit `FL_LAB_PROFILE_DIR` selects the generated header in an isolated CMake build. The normal build keeps its checked-in header. Before writing a receipt the lab re-reads both the installation and the generated input.
6. **Admit.** On Mac the runtime checks the engine library digest as well as the bundle version. The process caches one digest by path, device, inode, length and nanosecond change and modification times. Windows checks both files. A session must still match the reviewed profile and the running controller. A changed local override cannot add live capabilities.

## Desktop contract

The machine-readable contract has a `desktop` object with integer `protocol`, `controller_version` and lowercase `controller_sha256`. Protocol 1 covers the current deferred installer format. The script in the candidate package owns its version. An installer protocol change requires a compatible client. A compatible script revision alone does not.

The client validates the script header, unique version and bytes before device changes. The deferred plan must match this snapshot, the expected destination and the previous file or verified absence. Recheck before committing. Keep the journal until the selected engine and controller agree. Recovery cannot overwrite a later user edit. The contract establishes consistency within a candidate. The delivery channel must independently authenticate it.

The doctor reports `fl_build_supported` and a positive `fl_build` when known. A missing, malformed or contradictory report cannot authorize a write. Never use human-facing wording as a compatibility decision. Installation, connectivity, project identity, license and checkpoint readiness remain separate checks. A missing manual piano-roll script cannot veto a healthy native Bridge heartbeat. The managed installation protocol still requires its declared steps.

## Guarded repair and its limits

Managed Mac setup and the Windows Bridge step take a snapshot of the resolved destination, approved build number, existing plugin digest and provenance before downloading. They repeat the checks before placing the plugin and verify the installed digest, path and source afterward. Even a transition from one approved build to another at the same path cancels this attempt. A local replacement observed during the download survives. The user can retry with the new facts.

For managed setup the staged installer returns a plan through `fl-mcp-install --json --plan-devices`. It prepares the checked release and caches without publishing a controller, device settings, piano-roll script, project or plugin. The plan contains private configuration data. Never log its contents or send it with a fault report. The standalone installer still performs direct writes and supports an explicit developer build.

The paired Desktop validates the plan and stores the original bytes or absence before replacing its resources. The engine selection is the commit point. Until selection, a subsequent launch must reconcile both journals. A conflict blocks recovery. On Windows the copy helper and MIDI writer must hold a permit for the transaction. Recovery invalidates abandoned permits before attempting rollback. A running helper can block recovery until it exits.

These checks assume a trusted filesystem, a single installer, FL closed and stable observations between each comparison and write. They cover managed device changes. They cannot undo the loopMIDI driver, its ports, cache downloads or writes by another program.

The [signed host catalog](signed-compatibility.md) can approve an exact identity for a reviewed adapter or withdraw it. It ships disabled without a pinned root. A new adapter or an executable change still needs a separate trusted release.

### Reproducing a release before admission

A useful holdout test starts with 5384 as the reference and hides 5735 from the in-memory catalog. Against an extracted 5735 bundle, require an unknown identity, `review`, a changed maximum dispatch ID of 109 to 111, unchanged measured note layouts and a successful syntax check. No installable header may be returned. The runtime must still refuse that build. Restore the approved entry and repeat the SDK check, native build, installation rehearsal and live gates separately. A different field type with the same width still needs review.

## Next delivery boundary

The following targets include work that still needs integration or supervised validation before unattended updates.

- **Lab queue.** Deduplicate release notices and consented requests by OS, architecture, version, build and binary digests. Treat different bytes with the same label as different cases. Acquire vendor artifacts from an approved source into a clean disposable host. Record provenance and verify distribution signatures before executing anything. Never accept customer executables into the release process.
- **Independent verification.** Reproduce the difference from a second extraction. Test only existing, reviewed operations on a disposable project. Require proof of the loaded host, controller and Bridge, targeted edit readback, audible preview, save, re-open, exact restore and Trial refusal. Require standard-user Windows elevation approval and refusal. A new dispatch ID alone never enables a call.
- **Immutable delivery unit.** Use one signed catalog entry per verified host and platform. Bind a monotonic release sequence, minimum client protocol, OS and architecture, engine and embedded interpreter, dependencies, controller, Bridge and profile digests, capability evidence and rollback eligibility. Verify signatures against a client trust root before extracting or executing any candidate. Reject duplicate entries, mixed assets and revoked packages. Ship a complete offline starter runtime with Desktop, then update independent immutable runtime directories. Remove the external tool installer only after parity on both platforms.
- **Reconciliation.** One owner handles startup, setup, update and repair. Observe, choose an exact compatible bundle, compare installed receipts, stage missing bytes, preflight, commit and re-probe. Never close a user's project. Queue device replacements until FL is closed. Journal prior bytes or verified absence for every mutable resource, including Bridge and MIDI configuration. Verify a resource still belongs to this transaction before restoring it. On an ambiguous result stop and preserve the journal. A live handoff requires new evidence after restart.
- **Capability policy.** Bind each operation to its required evidence. Reading a saved file need not depend on live audio. Live note edits require a verified host and target, current controller, compatible Bridge, sufficient license and a confirmed checkpoint. A lost response cannot authorize a second edit. Preview only when the audio path is available. Preserve safe read-only operations during a failed update.
- **Support loop.** With consent, send a coarse stage, reason, build identity, release and anonymized outcome. Exclude song files, local paths, session identifiers and credentials. Deduplicate reports against the same lab case. A request receipt can resume after a restart. Notify a producer only when an independently verified compatible bundle is available.

## Acceptance criteria

For each supported platform exercise a clean machine, prior installation, stale executable on PATH, custom library, interrupted download, offline start and driver denial. Kill between every durable write and restart twice. Check for the exact old pair, exact new pair or an explicit unresolved conflict. No edit may run with mixed evidence. Repeat setup must leave identical resources untouched.

Measure first verified edit per eligible new install, time to that edit, recovery after a failed attempt, unwanted repeat writes and release-to-verified-support latency. Report denominators by OS, build and edition. Synthetic command histories establish bounded behavior and cannot predict a field failure rate.
