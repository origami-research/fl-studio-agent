# OSS launch checklist

Use this only after the owner gives written approval. The dry run did not make
any public change.

## flpkit on PyPI

flpkit 0.8.1 was published on 2026-09-06; the engine now depends on the released package `flpkit==0.9.0` (published 2026-10-26) with no git source. The release smoke check can run unskipped.

## Approvals

- 2026-09-05: the owner approved the public allowlist, the MIT license, and the history removal set (orchestrator chat, "all approved"). Step 1 is complete. The rewrite still runs only on a fresh mirror, after the freeze window the owner names, and publication needs the target repository name.

## Step 7, mechanised: every release

Releases run on a fresh macOS runner, not on a developer Mac (owner rule of 2026-10-27: no test suites on the owner's Mac).
For an independently authorized signed candidate, follow [the owner step](#owner-step-for-a-new-signed-mac-bridge) at the compiler boundary below.
After the release commit is merged, build what will be published and try it in real FL Studio. The publisher refuses to publish anything else, and has no option to skip this:

```bash
scripts/oss/build-public-mirror.sh /tmp/release/mirror.git
git clone --branch main /tmp/release/mirror.git /tmp/release/public
bash /tmp/release/public/scripts/build-wheel.sh --release --out /tmp/release/dist
live candidate /tmp/release/public /tmp/release/dist/*.whl --installer flstudio_win64_26.2.3.5893.exe \
  --out /tmp/release/live                                                          # `live`: harness/live/README.md
# The Mac Bridge users get: build it once, from the same tree, on macOS, then ask that exact file.
bash /tmp/release/public/native/scripts/fetch_sdk.sh
cmake -S /tmp/release/public/native -B /tmp/release/mac -DCMAKE_BUILD_TYPE=Release -DCMAKE_OSX_DEPLOYMENT_TARGET=14.0
cmake --build /tmp/release/mac --target bridge
# Unsigned example. For a signed candidate stop here, before Mac checks or release hashes.
# Follow the owner step and skip the copy below. Transfer the signed dylib and adjacent
# mac-signing.json to /tmp/release/live/ and verify the pair there before running both checks.
cp "/tmp/release/mac/FL MCP Bridge_x64.dylib" /tmp/release/live/fl-mcp-bridge-macos-universal.dylib
bash /tmp/release/public/native/scripts/check_shipped_bridge.sh /tmp/release/live/fl-mcp-bridge-macos-universal.dylib
bash scripts/oss/check-macos-bridge.sh /tmp/release/live/fl-mcp-bridge-macos-universal.dylib
# Signed variant only. Add /tmp/release/live/mac-signing.json after the dylib, before the trailing comment.
# Upload it only with this private candidate. Keep it out of public assets and SHA256SUMS.
gh release create candidate-vX.Y.Z --prerelease --notes "Tested, not published" /tmp/release/live/evidence.json \
  /tmp/release/live/fl-mcp-bridge-windows-x64.dll /tmp/release/live/fl-mcp-bridge-macos-universal.dylib  # in the private repository
```

Then start the `publish` workflow by hand; starting it is the publication approval:

```bash
# After review of the filtered main commit and the Desktop wheel pin
# Signed variant only. Use the independently reviewed record digest, never a digest
# from the downloaded candidate. This workflow input requires no new secret.
# Append one of these argument lists to the same dispatch. Reuse all files and pins on resume.
# Initial publish   -f mac_signing_sha256="$REVIEWED_MAC_SIGNING_SHA256"
# Resume            -f mac_signing_sha256="$REVIEWED_MAC_SIGNING_SHA256" -f resume=true
gh workflow run publish.yml --ref main -f tag=vX.Y.Z \
  -f commit="$REVIEWED_PUBLIC_COMMIT" -f wheel_sha256="$REVIEWED_WHEEL_SHA256"
```

For the preview, build the mirror from a clean checkout of merged private main. Record the full result of `git -C <mirror.git> rev-parse refs/heads/main` and the digest from Desktop's `release/engine-wheel.sha256` with the release notes. Review those values before dispatch. To resume the same interrupted release add `-f resume=true` and reuse both approved values. A different commit or wheel requires a fresh review.

It needs two repository Actions secrets: `PYPI_API_TOKEN` (the PyPI token for fl-studio-agent) and `PUBLIC_REPO_TOKEN` (a fine-grained GitHub token for origami-research/fl-studio-agent with Contents and Workflows read/write and Actions read).
For an offline rehearsal run `bash scripts/oss/test-publish.sh`. It runs the publisher with a synthetic mirror, isolated credentials and fake Git, GitHub, network and upload commands. The workflow runs this rehearsal before using the release secrets.
The verification needs macOS: the native Bridge build fetches a Windows/macOS SDK, and a Linux box fails it (tried 2026-10-27).
The workflow runs the same two commands a release machine would:

```bash
scripts/oss/build-public-mirror.sh <mirror.git>
# Signed variant only. Keep mac-signing.json beside the --mac-bridge file.
# Append one of these argument lists to the same publisher command.
# Initial publish   --mac-signing-sha256 "$REVIEWED_MAC_SIGNING_SHA256"
# Resume            --mac-signing-sha256 "$REVIEWED_MAC_SIGNING_SHA256" --resume
scripts/oss/publish-public-mirror.sh --repo origami-research/fl-studio-agent --tag vX.Y.Z --mirror <mirror.git> \
  --commit "$REVIEWED_PUBLIC_COMMIT" --wheel-sha256 "$REVIEWED_WHEEL_SHA256" \
  --windows-bridge fl-mcp-bridge-windows-x64.dll --mac-bridge fl-mcp-bridge-macos-universal.dylib \
  --evidence evidence.json --i-approve-publication
```

`--mac-bridge` is required, also with `--resume`. The verification builds the library again only to compare: the compiler outputs must be equal byte for byte, so build the file with the compiler and SDK of the machine that publishes it (the `publish` workflow's runner, if that is where it runs). After packing and before the first push the publisher runs `native/scripts/check_shipped_bridge.sh` on the packed file, for both processors: FL's song changes only when its controller script asks. A missing file, other bytes, or a check that fails or cannot run stops the release with nothing pushed.

Before a release, bump `version` in `mcp-server/pyproject.toml`, run `python3 scripts/install_links.py` (it regenerates `server.json` and the bundle manifest with the new version) and `uv run fl-mcp-contract > ../contracts/fl-mcp.json` from `mcp-server/` (the contract carries the version), relock with `uv lock`, and add the release notes at `docs/releases/vX.Y.Z.md`, all merged on main.

The publish script first runs the verifier on the mirror in the same invocation, which builds and smoke-tests the release wheel and sdist. It then checks the live record against that wheel: the record must name this exact public commit, wheel and Windows Bridge, come from the current cases, show every case passed on every required FL version (one case in all may have been started once more, only if FL's controller script never answered before the case did anything, and the record then keeps that crash too), and list on each machine exactly the engine files that are in the wheel (`scripts/oss/evidence.py`). It then packs the Claude Desktop bundle from the mirror's `main`, confirms the PyPI version is free and a token is present (`UV_PUBLISH_TOKEN` or `~/.config/pypi/token`, never printed), and checks the target repository (the tag is new and its `main` is an ancestor).

1. The publisher pushes the verified commit to public `main` and its lightweight tag. That tag starts `.github/workflows/release.yml`. Keep announcements on hold while the new version is visible on GitHub ahead of PyPI.
2. The publisher creates the GitHub release with the Windows DLL that was tested in FL Studio, the `--mac-bridge` file that passed its check, the Claude Desktop bundle, Bridge notice, `SOURCE_COMMIT` and `SHA256SUMS`. The public workflow no longer builds the Bridge: another build has other bytes, which nobody would have tried in FL. Retries leave published assets untouched.
3. The publisher downloads each asset anonymously using the same URLs as `fl-mcp-install`. It checks the entire manifest, that each downloaded Bridge has the hash of the tested file (`SHA256SUMS` agreeing is not enough), the source commit, public main and tag before uploading any Python file.
4. The publisher compares both PyPI file digests with the verified builds and checks a clean install, installed commands and `fl-mcp-contract`. In the public run a Linux job waits for both Python files. A fresh Mac then exercises the published package over stdio before the registry job publishes `server.json` using GitHub OIDC. The publisher waits for this run to pass.

Updates are fast-forward only.
The mirror is rebuilt from the full private history every time, and `git filter-repo` is deterministic: with unchanged rules the rebuild reproduces every published commit (checked 2026-10-22: rebuilding from main de37cb9 reproduced the published 735c35d as an ancestor of the new main).
The rewrite also maps commit hashes quoted in messages ("This reverts commit ...") to their rewritten hashes, so it needs every quoted commit present: build from the default source, a fresh `git clone --mirror` of the private GitHub repository, which keeps the pull-request refs those commits can live on.
A source without them (a plain local clone) produces different hashes from the first such message on.
So the script refuses when the rebuilt `main` does not descend from the published `main`, which means a rule changed published history, for example a removed or narrowed allowlist entry or a changed replacement or redaction rule.
Only add allowlist entries for paths that never existed in history; rewriting public history is a separate owner decision.

The publisher requires a fresh PASS, a clean removal set, release notes, a matching version tag, the approval flag and no `docs/oss/PUBLICATION-HOLD`. It never touches the private repository's refs.

### Owner step for a new signed Mac Bridge

Development only. Signing needs separate approval and contacts Apple's timestamp service. Use a new matched release after 0.1.53 and a fresh private folder. Never sign a download, an installed file or a previously qualified candidate. Leave the builder and publisher without signing credentials.

1. Stop after `cmake --build`, before the copy, final hashes or proof. Review the new tag, public commit and original SHA-256 from the trusted build record. Independently approve the Bridge team's ten-character ID and the exact Developer ID Application leaf fingerprint (40 uppercase hex digits). Keep the key in the owner's login Keychain.
2. On the owner's Mac, place only the original at `build/FL MCP Bridge_x64.dylib` under that folder. From there, in a local terminal, use the reviewed script with Python 3.11 or newer.

   ```bash
   python3 -IB "$SOURCE/scripts/oss/mac_bridge.py" sign-local --tag "$TAG" --commit "$REVIEWED_PUBLIC_COMMIT" \
     --compiler-sha256 "$REVIEWED_COMPILER_SHA256" --team "$BRIDGE_TEAM" --identity "$CERTIFICATE_SHA1"
   ```

3. Retain the original and `signed-mac/`. Review `mac-signing.json` there and record its SHA-256 separately with the release approvals. It binds the pre- and post-signing hashes, source, tag and publisher. Never derive approval from a received candidate. On failure stop, inspect the attempt and use a fresh directory for any authorized retry.
4. Transfer the two output files together. Before proof, run the same script's `verify` command on the recipient. Here `$MAC` names the final `fl-mcp-bridge-macos-universal.dylib` and `$ORIGINAL` the compiler file.

   ```bash
   python3 -IB "$SOURCE/scripts/oss/mac_bridge.py" verify --tag "$TAG" --commit "$REVIEWED_PUBLIC_COMMIT" \
     --compiler "$ORIGINAL" --candidate "$MAC" --receipt "$(dirname "$MAC")/mac-signing.json" \
     --receipt-sha256 "$REVIEWED_MAC_SIGNING_SHA256"
   ```

5. Use that final file at the live candidate path for both Mac checks above, all qualification, the release manifest and Desktop evidence. Include the adjacent record **only** in the private candidate. Supply the separately reviewed digest as the manual workflow input `mac_signing_sha256` or the publisher argument `--mac-signing-sha256`. Resume with the same files and pins. Never re-sign on resume. The publisher checks the original against its fresh rebuild and rechecks each final slice against the pinned leaf, team and secure timestamp. Keep the wheel pin, Windows evidence, public download and source checks unchanged.

### Recover an interrupted release

- Run the same publication with `-f resume=true` (script flag `--resume`). Keep main at the release commit until it finishes. An existing tag must match that exact public commit and main. A matching main with no tag can resume the tag push.
- If the tag push started no public run, a public maintainer can run `gh workflow run release.yml -R origami-research/fl-studio-agent --ref vX.Y.Z` and resume the publisher. For failed jobs, inspect the run and use `gh run rerun RUN_ID -R origami-research/fl-studio-agent --failed`. This includes a timed-out wait for PyPI. The publisher token needs only Actions read.
- Resume accepts only byte-identical, unyanked Python files. If PyPI accepted just the wheel or sdist, it sends the missing file. A mismatched commit or conflicting public file stops the run. Investigate before choosing a new version. Never move a public tag or overwrite downloads.
- A release that stopped while its downloads were being uploaded can be left as a draft, which the anonymous download check refuses. Delete the draft (`gh release delete vX.Y.Z -R origami-research/fl-studio-agent`, without `--cleanup-tag`) and resume with the same Bridges and record.

## How the mirror is built

Only paths in `docs/oss/public-allowlist.txt` are published; `AGENTS.md`, `taste.md` and the rest of the repository are not, so a public file must never link to or depend on a private one.
`scripts/oss/build-public-mirror.sh <dest.git>` rewrites a fresh mirror clone of the private repository:

1. Paths: the history removal set goes first, then only the public allowlist stays.
   A test file that imports `harness/` at its top goes in the removal set; the private suite still runs it, and the public tree, which has no `harness/`, never gets it.
2. Public HEAD must already satisfy the history redactions; the build refuses otherwise, so the published `main` is exactly what was reviewed.
   CI runs this same check (`build-public-mirror.sh --check-head`) on every pull request, so a change that would make the build refuse fails before it merges.
3. File contents: the private product's name and links into its repository are rewritten in every file version.
4. History redactions: every historical Markdown version loses the lines the redaction rules name (licensing analysis, hosting and cloud-infrastructure notes, FL Studio binary offsets and addresses).
5. Commit messages: the private product's name is rewritten.
6. Identities: every author and committer becomes a GitHub no-reply address.

The rules for steps 3, 4 and 6 live in `docs/oss/private/`, which is itself in the removal set.

## Package name

The PyPI name `fl-studio-mcp` is owned by a third party (rosasynthesiz, 1.0.0, May 2026). The engine's distribution is `fl-studio-agent`, matching the public repository name; the import package stays `fl_mcp` and the `fl-mcp*` commands keep their names.

## Hold

2026-09-07: the owner put publication on hold until the platform is up and running.
2026-10-22: the owner lifted the hold ("publish please"); `docs/oss/PUBLICATION-HOLD` is deleted.
The publish script still refuses while that file exists, so a future hold is one reviewed commit that re-adds it.

## Owner decisions of 2026-10-22

- The private product is not named in any public file version, and two research documents about it and about OSS readiness leave history.
- Licensing analysis and hosting notes moved to private-only `docs/private/`; history versions lose those lines.
- Documents of FL Studio binary internals stay private (see the removal set); the code that needs the offsets stays public.
- `.gitignore`, `native/abi/`, `native/generated/` and `native/scripts/` are public, so the Bridge builds from the public tree with the fetched SDK.
- Commit identities are GitHub no-reply addresses.
- Publication waits for the co-author's MIT consent.

## Owner decision of 2026-10-22: ship the Bridge prebuilt

- The owner: "just ship the bridge, do your best but it's ok, don't make it private and DIY".
- The owner accepts the uncertainty: the FL plugin SDK carries no redistribution grant and Image-Line states no terms.
  The Bridge compiles against the SDK headers for structure layouts and links no SDK code (`native/CMakeLists.txt`).
- Each release therefore carries the macOS (universal) and Windows x64 Bridge, `SHA256SUMS`, and a best-effort attribution notice (`native/bridge/NOTICE.txt`); `fl-mcp-install` installs the matching one.
- No signing identity exists, so the libraries are unsigned; SETUP.md says what users see.

## Published 2026-10-23

- The co-author (ky11001) consented to MIT; the owner relayed it and gave the publish go.
- `scripts/oss/publish-public-mirror.sh` ran from merged main 14887fb: verification PASS in the same invocation (13 checks, 0 skipped), then it pushed `main` (735c35d) and tag `v0.1.0` to https://github.com/origami-research/fl-studio-agent and uploaded `fl-studio-agent` 0.1.0 to https://pypi.org/project/fl-studio-agent/0.1.0/.
- Read-back: the public default branch is `main` with `main` and `v0.1.0` at 735c35d; a clean-venv `pip install fl-studio-agent==0.1.0` installs the `fl-mcp*` commands and `fl-mcp-contract` runs.
- Then the script published only into an empty repository; since the one-step-install change it also updates a published repository by fast-forward (Step 7 above).

## Released 0.1.1 on 2026-10-22

- First release through the update path (#265, #266).
- The mirror was rebuilt from merged main ef6d30e and reproduced the published `735c35d`.
- `scripts/oss/publish-public-mirror.sh` verified it in the same run: Status PASS, including the full suite, the native build with ctest, and the release artifact.
- It then uploaded `fl-studio-agent` 0.1.1 to PyPI and read it back, fast-forwarded the public `main` from 735c35d to f8c62a4 (4 commits), and pushed tag `v0.1.1`.
- The tag's release workflow created https://github.com/origami-research/fl-studio-agent/releases/tag/v0.1.1 with `fl-studio-agent.mcpb`.
  It also published `io.github.origami-research/fl-studio-agent` 0.1.1 to the MCP Registry through GitHub OIDC; the registry lists it as active.
- User-view read-back:
  - From a clean uv cache, `uvx --python 3.12 fl-studio-agent --version` prints 0.1.1, and the same command answers MCP `initialize` with the five tools.
  - `claude mcp add --scope local fl-studio -- uvx --python 3.12 fl-studio-agent` shows Connected in `claude mcp list`.
  - The published Cursor link decodes to `{"command":"uvx","args":["--python","3.12","fl-studio-agent"]}`, and the VS Code link redirects to `vscode:mcp/install` with the same entry.
  - The released bundle, run as `uv run --directory <bundle> src/server.py`, serves 0.1.1.
  - The README renders on GitHub with the five badges and the five client sections.
- Not verified: installing the bundle in the Claude Desktop app (no Claude Desktop on the release machine), and the Windows install path on a real Windows FL.

## Released 0.1.2 on 2026-10-22: the prebuilt Bridge

- The release shipped from merged main 4ef3e52 (#268, #270). The rebuilt mirror's main descended from the published f8c62a4.
- The publish script's verification passed in the same run. It uploaded 0.1.2 to PyPI, then stopped at the clean-venv read-back: the JSON API already showed 0.1.2, but uv's index did not yet.
  `--resume` finished the release: PyPI read-back, `main` fast-forwarded to 3556e69, tag `v0.1.2`, and the release workflow passed.
  The script now retries the install until the index catches up.
- https://github.com/origami-research/fl-studio-agent/releases/tag/v0.1.2 carries `fl-mcp-bridge-macos-universal.dylib` (Mach-O universal: x86_64, arm64), `fl-mcp-bridge-windows-x64.dll` (PE32+ x86-64 DLL), `fl-studio-agent.mcpb`, `SHA256SUMS` and `BRIDGE-NOTICE.txt`; every asset matches `SHA256SUMS`.
- The MCP Registry lists 0.1.2 as active and latest.
- User-view read-back: from a clean uv cache, `uvx --python 3.12 --from fl-studio-agent==0.1.2 fl-mcp-install --help` works.
  Against a mock FL (temporary HOME, `FL_APP` pointing at a mock app bundle), `fl-mcp-install` downloaded the macOS Bridge from v0.1.2. The installed library's SHA-256 (c4d4f50f...) equals the release's `SHA256SUMS`.
  A rerun reported `already current`, and `fl-mcp-doctor` reported `bridge.installed: true` with source `fl-studio-agent v0.1.2 release` and the same SHA-256.
  During a network outage the rerun reported a WARN with the build-yourself path, not a traceback.
- Not verified: loading the prebuilt Bridge in a real FL on macOS or Windows from this release, and the Windows download and administrator-terminal path.
