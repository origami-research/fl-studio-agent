#!/usr/bin/env bash
# Step 7 of docs/oss/launch-checklist.md: publish the VERIFIED mirror to the public repository and
# the engine to PyPI, for the first release or any later one. This is the one-way step. It
# refuses to run unless a verification it runs itself says PASS and the owner passes
# --i-approve-publication. It never touches the private repository's refs.
#
# Usage:
#   scripts/oss/publish-public-mirror.sh --repo owner/name --tag vX.Y.Z --commit SHA --wheel-sha256 DIGEST \
#     --windows-bridge FILE --mac-bridge FILE --evidence FILE --i-approve-publication [--mirror PATH] [--mac-signing-sha256 DIGEST] [--resume]
#
# The evidence is the record of the live suite (harness/live): this commit's wheel and Windows Bridge, every case
# passed in real FL Studio on every required version. Nothing is published without it.
#
# --mac-bridge is the Mac library already built from this mirror and tested. Those bytes are published. The library
# this run builds must reproduce the compiler output exactly. For a signed candidate, the independent
# --mac-signing-sha256 pins the owner's record of that output and the final timestamped file.
# native/scripts/check_shipped_bridge.sh asks the packed file, on both processors, before anything is pushed. It needs
# macOS. FL's song changes only when its controller script asks.
#
# Updates are fast-forward only. The mirror is rebuilt from the full private history every time;
# filter-repo is deterministic, so with unchanged rules the rebuilt mirror reproduces every
# published commit and the new main descends from the published main. If it does not (a rule
# changed what history looks like), the script refuses: rewriting public history would break
# every clone and fork, and is a separate owner decision.
#
# The downloads are published from here, so the Bridges users get are the files that were tested. Only
# upload Python after they read back. --resume takes the same files and rechecks what is already published.
set -euo pipefail
REPO=""; TAG=""; APPROVED=0; RESUME=0; MIRROR="${HOME}/Documents/Code/fl-studio-mcp-public.git"
DIST_NAME="fl-studio-agent"; MAIN_SHA=""; WHEEL_SHA=""; BRIDGE=""; MAC_BRIDGE=""; MAC_SIGNING=""; EVIDENCE=""
while [ $# -gt 0 ]; do case "$1" in
  --repo) REPO="$2"; shift 2 ;; --tag) TAG="$2"; shift 2 ;; --mirror) MIRROR="$2"; shift 2 ;;
  --commit) MAIN_SHA="$2"; shift 2 ;; --wheel-sha256) WHEEL_SHA="$2"; shift 2 ;;
  --windows-bridge) BRIDGE="$2"; shift 2 ;; --mac-bridge) MAC_BRIDGE="$2"; shift 2 ;;
  --mac-signing-sha256) MAC_SIGNING="${2:?missing Mac signing record digest}"; shift 2 ;;
  --evidence) EVIDENCE="$2"; shift 2 ;;
  --resume) RESUME=1; shift ;;
  --i-approve-publication) APPROVED=1; shift ;; *) echo "unknown argument: $1"; exit 2 ;; esac; done
[ -n "$REPO" ] && [ -n "$TAG" ] && [ -f "$BRIDGE" ] && [ -f "$EVIDENCE" ] && [[ "$MAIN_SHA" =~ ^[0-9a-f]{40}$ && "$WHEEL_SHA" =~ ^[0-9a-f]{64}$ ]] || {
  echo "usage: --repo owner/name --tag vX.Y.Z --commit SHA --wheel-sha256 DIGEST --windows-bridge FILE --mac-bridge FILE --evidence FILE --i-approve-publication [--mirror PATH] [--mac-signing-sha256 DIGEST] [--resume]"; exit 2; }
[ -f "$MAC_BRIDGE" ] || { echo "refusing: no tested Mac Bridge file; pass --mac-bridge FILE (docs/oss/launch-checklist.md)"; exit 2; }
[ "$APPROVED" = 1 ] || { echo "refusing: publication is one-way; pass --i-approve-publication after the owner's explicit go"; exit 2; }
[ "$REPO" = origami-research/fl-studio-agent ] || { echo "refusing: this is not the installer's release repository"; exit 2; }
[ -d "$MIRROR" ] || { echo "refusing: no mirror at $MIRROR (run scripts/oss/build-public-mirror.sh first)"; exit 2; }
MIRROR="$(cd "$MIRROR" && pwd)"
[ "$(git -C "$MIRROR" rev-parse refs/heads/main)" = "$MAIN_SHA" ] || { echo "refusing: mirror differs from reviewed commit"; exit 2; }
HERE="$(cd "$(dirname "$0")/../.." && pwd)"
[ -e "$HERE/docs/oss/PUBLICATION-HOLD" ] && { echo "refusing: docs/oss/PUBLICATION-HOLD exists (owner hold, see the file); lift it in a reviewed commit first"; exit 2; }
WORK="$(mktemp -d "${TMPDIR:-/tmp}/fl-studio-agent-publish.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

# Verification is run HERE AND NOW against the mirror being published; a committed report from
# an earlier day proves nothing about this mirror (2026-09-06: a stale PASS report nearly let a
# mirror through whose fresh verification had just printed FAIL). The report checked is the one
# this run writes (2026-10-22: the old code read the newest committed docs/oss/verification-*.md).
echo "running verification against $MIRROR"
REPORT="$WORK/verification.md"
if ! OSS_VERIFIED_DIST="$WORK/dist" OSS_VERIFICATION_REPORT="$REPORT" bash "$HERE/scripts/oss/verify-public-mirror.sh" --mirror "$MIRROR"; then echo "refusing: verification did not pass"; exit 2; fi
grep -q "^Status: PASS" "$REPORT" || { echo "refusing: this run's verification report is not PASS"; exit 2; }
grep -Fxq "Public commit: $MAIN_SHA" "$REPORT" && grep -Fxq "Wheel SHA-256: $WHEEL_SHA" "$REPORT" || {
  echo "refusing: verification covered a different commit or wheel"; exit 2; }
echo "verification: PASS (run in this invocation)"
# The mirror must not contain any removal-set path in any reachable commit (belt and braces).
while IFS= read -r p; do case "$p" in ''|'#'*) continue ;; esac; if git -C "$MIRROR" log --all --format=%H -- "$p" | grep -q .; then echo "refusing: removal-set path still reachable in the mirror: $p"; exit 2; fi; done < "$HERE/docs/oss/history-removal-set.txt"
echo "removal set: clean"

# The release is built from exactly what is published: a clone of the mirror's main.
git clone --quiet --branch main "$MIRROR" "$WORK/public"
[ "$(git -C "$WORK/public" rev-parse HEAD)" = "$MAIN_SHA" ] || { echo "mirror moved during clone"; exit 2; }
VERSION="$(sed -n 's/^version = "\([^"+]*\)"$/\1/p' "$WORK/public/mcp-server/pyproject.toml")"
[ "$TAG" = "v$VERSION" ] || { echo "refusing: tag $TAG does not match the package version $VERSION in mcp-server/pyproject.toml"; exit 2; }
[ -s "$WORK/public/docs/releases/$TAG.md" ] || { echo "refusing: no release notes at docs/releases/$TAG.md"; exit 2; }
# Use the exact distribution that passed installed-wheel verification.
ARTIFACTS=("$WORK/dist/"*.whl "$WORK/dist/"*.tar.gz)
for artifact in "${ARTIFACTS[@]}"; do [ -f "$artifact" ] || { echo "refusing: missing release artifact $artifact"; exit 2; }; done
[ "${#ARTIFACTS[@]}" = 2 ] && [ "$(shasum -a 256 "${ARTIFACTS[0]}" | cut -d' ' -f1)" = "$WHEEL_SHA" ] || {
  echo "refusing: release differs from reviewed wheel"; exit 2; }
echo "release artifacts: $(cd "$WORK/dist" && ls *.whl *.tar.gz | tr '\n' ' ')"
(cd "$WORK/public" && bash scripts/build-mcpb.sh "$WORK/assets" >/dev/null) || { echo "refusing: the Claude Desktop bundle does not validate and pack"; exit 2; }
echo "Claude Desktop bundle: validates and packs"
# Asset names are fl/bridge.py RELEASE_ASSETS; fl-mcp-install verifies against SHA256SUMS. Each Bridge is judged as
# packed here, and its download must have the same hash.
MAC=fl-mcp-bridge-macos-universal.dylib; WIN=fl-mcp-bridge-windows-x64.dll
sha256() { shasum -a 256 "$1" | cut -d' ' -f1; }
cp "$MAC_BRIDGE" "$WORK/assets/$MAC"
cp "$BRIDGE" "$WORK/assets/$WIN"
MAC_SHA="$(sha256 "$WORK/assets/$MAC")"; BRIDGE_SHA="$(sha256 "$WORK/assets/$WIN")"
python3 -I "$HERE/scripts/oss/evidence.py" "$EVIDENCE" "$MAIN_SHA" "${ARTIFACTS[0]}" "$WORK/assets/$WIN" || { echo "refusing: run the live suite on this wheel and Bridge (docs/oss/launch-checklist.md)"; exit 2; }
MAC_RECORD="$(dirname "$MAC_BRIDGE")/mac-signing.json"
if [ -n "$MAC_SIGNING" ]; then
  python3 -I "$HERE/scripts/oss/mac_bridge.py" verify --tag "$TAG" --commit "$MAIN_SHA" \
    --compiler "$WORK/dist/$MAC" --candidate "$WORK/assets/$MAC" \
    --receipt "$MAC_RECORD" --receipt-sha256 "$MAC_SIGNING" || exit 2
else
  [ ! -e "$MAC_RECORD" ] || { echo "refusing: supply the reviewed --mac-signing-sha256"; exit 2; }
  [ "$(sha256 "$WORK/dist/$MAC")" = "$MAC_SHA" ] || { echo "refusing: --mac-bridge is not what this source builds with these tools; publish the file built and tested from this commit, with the tools that built it"; exit 2; }
fi
bash "$HERE/native/scripts/check_shipped_bridge.sh" "$WORK/assets/$MAC" > "$WORK/check.txt" 2>&1 || {
  cat "$WORK/check.txt"; echo "refusing: the Mac Bridge did not pass native/scripts/check_shipped_bridge.sh, or it could not run; fix what it printed above"; exit 2; }
grep -qx "sha256 $MAC_SHA" "$WORK/check.txt" || { cat "$WORK/check.txt"; echo "refusing: the check did not say it tested $MAC_SHA; run it again on the file you pass"; exit 2; }
bash "$HERE/scripts/oss/check-macos-bridge.sh" "$WORK/assets/$MAC" || {
  echo "refusing: the Mac Bridge does not run on macOS 14, or that could not be checked; build it with the command in docs/oss/launch-checklist.md"; exit 2; }
[ "$(sha256 "$WORK/assets/$MAC")" = "$MAC_SHA" ] || { echo "refusing: Mac Bridge changed during checks"; exit 2; }
echo "Mac Bridge $MAC_SHA: passed its checks, both processors"
cp "$WORK/public/native/bridge/NOTICE.txt" "$WORK/assets/BRIDGE-NOTICE.txt"
echo "$MAIN_SHA" > "$WORK/assets/SOURCE_COMMIT"
(cd "$WORK/assets" && shasum -a 256 *.dylib *.dll *.mcpb BRIDGE-NOTICE.txt SOURCE_COMMIT > SHA256SUMS)

# PyPI can accept the first file and then disconnect. Only reuse byte-identical files.
check_release() { python3 -I "$HERE/scripts/oss/check_release.py" "$@"; }
missing_files() {
  local code
  code="$(curl -q -sS --max-time 30 -o "$WORK/pypi.json" -w '%{http_code}' "https://pypi.org/pypi/$DIST_NAME/$VERSION/json")"
  case "$code" in
    404) echo "bdist_wheel sdist" ;;
    200) check_release missing "${ARTIFACTS[@]}" < "$WORK/pypi.json" ;;
    *) echo "PyPI unavailable (HTTP $code)" >&2; exit 2 ;;
  esac
}
missing="$(missing_files)"
if [ "$missing" != "bdist_wheel sdist" ] && [ "$RESUME" != 1 ]; then
  echo "refusing: $DIST_NAME $VERSION already exists on PyPI"; exit 2
fi
if [ -n "$missing" ]; then
  if [ -z "${UV_PUBLISH_TOKEN:-}" ] && [ -r "$HOME/.config/pypi/token" ]; then
    UV_PUBLISH_TOKEN="$(tr -d '[:space:]' < "$HOME/.config/pypi/token")"; export UV_PUBLISH_TOKEN
  fi
  [ -n "${UV_PUBLISH_TOKEN:-}" ] || { echo "refusing: no PyPI token (UV_PUBLISH_TOKEN or ~/.config/pypi/token)"; exit 2; }
  echo "PyPI: $DIST_NAME $VERSION needs $missing; token present"
fi

[ "$(gh repo view "$REPO" --json visibility --jq .visibility)" = PUBLIC ] || { echo "refusing: $REPO is not public"; exit 2; }
REMOTE="https://github.com/$REPO.git"
remote_ref() { git ls-remote "$REMOTE" "refs/$1" | cut -f1; }
tag_sha="$(remote_ref "tags/$TAG")"
public_sha="$(remote_ref heads/main)"
if [ -n "$tag_sha" ] || [ "$missing" != "bdist_wheel sdist" ]; then
  [ "$RESUME" = 1 ] && [ "$tag_sha" = "$MAIN_SHA" ] && [ "$public_sha" = "$MAIN_SHA" ] || {
    echo "refusing: resuming requires $TAG and public main at $MAIN_SHA"; exit 2; }
fi
git -C "$MIRROR" remote remove public 2>/dev/null || true
git -C "$MIRROR" remote add public "$REMOTE"
MAIN_DONE=0
if [ "$public_sha" = "$MAIN_SHA" ]; then
  [ "$RESUME" = 1 ] || { echo "refusing: $REPO main is already $MAIN_SHA; nothing new to publish (--resume finishes an interrupted run)"; exit 2; }
  MAIN_DONE=1
  echo "public main already equals the mirror's main (resuming)"
elif [ -z "$public_sha" ]; then
  [ "$(gh api "repos/$REPO/tags" --jq 'length')" = 0 ] || { echo "refusing: $REPO has tags but no main"; exit 2; }
  echo "first publication into the empty repository $REPO"
else
  git -C "$MIRROR" fetch --quiet public "+refs/heads/main:refs/remotes/public/main"
  if ! git -C "$MIRROR" merge-base --is-ancestor "$public_sha" "$MAIN_SHA"; then
    echo "refusing: the rebuilt mirror's main ($MAIN_SHA) does not descend from the published main ($public_sha)."
    echo "  The rewrite rules changed what published history looks like (an allowlist entry removed or narrowed,"
    echo "  a replacement or redaction rule changed). Restore the rule, or get the owner's decision on a history rewrite."
    exit 2
  fi
  echo "fast-forward: $(git -C "$MIRROR" rev-list --count "$public_sha..$MAIN_SHA") new commit(s) on top of the published main $public_sha"
fi

resume_hint="rerun with --resume once fixed"
if [ "$MAIN_DONE" = 0 ]; then
  git -C "$MIRROR" push public "$MAIN_SHA:refs/heads/main" || { echo "pushing main failed; $resume_hint"; exit 1; }
fi
if [ -z "$tag_sha" ]; then
  git -C "$MIRROR" push public "$MAIN_SHA:refs/tags/$TAG" || { echo "pushing $TAG failed; $resume_hint"; exit 1; }
fi

if ! gh release view "$TAG" -R "$REPO" >/dev/null 2>&1; then
  gh release create "$TAG" -R "$REPO" --verify-tag --title "$TAG" --notes-file "$WORK/public/docs/releases/$TAG.md" \
    "$WORK/assets/"* || { echo "publishing the downloads failed; $resume_hint"; exit 1; }
fi
check_release release "$TAG" "$MAIN_SHA" "$BRIDGE_SHA" "$MAC_SHA"
[ "$(remote_ref heads/main)" = "$MAIN_SHA" ] && [ "$(remote_ref "tags/$TAG")" = "$MAIN_SHA" ] &&
  [ "$(gh api "repos/$REPO" --jq .default_branch)" = main ] || {
    echo "refusing: public main or $TAG changed during the release"; exit 1; }
echo "Both public Bridge downloads and the bundle verified for $TAG at $MAIN_SHA"

# The tag started a run that waits for PyPI, then tries the package on a fresh Mac and registers it.
# Include manual starts for missed tag events.
run_id=""
for _ in $(seq 1 30); do
  run_id="$(gh run list -R "$REPO" --workflow release.yml --commit "$MAIN_SHA" --json databaseId,headBranch \
    --jq "map(select(.headBranch == \"$TAG\"))[0].databaseId // empty" 2>/dev/null || true)"
  [ -n "$run_id" ] && break
  sleep 10
done
[ -n "$run_id" ] || {
  echo "no release run for $TAG; gh workflow run release.yml -R $REPO --ref $TAG then $resume_hint"; exit 1; }
workflow_failed() {
  echo "check gh run view $run_id -R $REPO --log-failed; gh run rerun $run_id -R $REPO --failed then $resume_hint"
  exit 1
}

# Repeat the package check. Never accept a conflicting upload.
pending="$(missing_files)"
[ "$pending" = "$missing" ] || { echo "PyPI changed during the release; $resume_hint"; exit 1; }
case "$pending" in
  "bdist_wheel sdist") upload=("${ARTIFACTS[@]}") ;;
  bdist_wheel) upload=("${ARTIFACTS[0]}") ;;
  sdist) upload=("${ARTIFACTS[1]}") ;;
  "") ;;
  *) exit 2 ;;
esac
if [ -n "$pending" ]; then
  uv publish "${upload[@]}" || { echo "PyPI upload failed; $resume_hint"; exit 1; }
fi
for _ in $(seq 1 30); do
  pending="$(missing_files)"
  [ -z "$pending" ] && break
  sleep 10
done
[ -z "$pending" ] || { echo "PyPI is missing $pending; $resume_hint"; exit 1; }
uv venv --quiet --python 3.12 "$WORK/clean"
# The JSON API can show a new version minutes before the simple index installers read
# (2026-10-22: 0.1.2 was 200 on /json while uv still found no such version), so the
# install itself is retried until the index catches up.
installed=0
for _ in $(seq 1 30); do
  if (cd "$WORK" && uv pip install --quiet --no-cache --python "$WORK/clean/bin/python" "$DIST_NAME==$VERSION" 2>/dev/null); then installed=1; break; fi
  sleep 10
done
[ "$installed" = 1 ] || { echo "read-back failed: pip install $DIST_NAME==$VERSION (5 minutes); $resume_hint"; exit 1; }
(cd "$WORK" && "$WORK/clean/bin/python" -I -c "import fl_mcp, sys; assert fl_mcp.__version__ == sys.argv[1], fl_mcp.__version__" "$VERSION") || { echo "read-back failed: installed version; $resume_hint"; exit 1; }
(cd "$WORK" && "$WORK/clean/bin/fl-mcp-contract" > "$WORK/contract.json" && test -s "$WORK/contract.json") || { echo "read-back failed: fl-mcp-contract; $resume_hint"; exit 1; }
for command in fl-studio-agent fl-mcp-doctor fl-mcp-install; do [ -x "$WORK/clean/bin/$command" ] || { echo "read-back failed: $command not installed; $resume_hint"; exit 1; }; done
echo "PyPI read-back: pip install $DIST_NAME==$VERSION in a clean venv works; fl-mcp-contract runs"

# Poll with Actions read permission. No dispatch or rerun authority is needed.
for _ in $(seq 1 180); do
  result="$(gh run view "$run_id" -R "$REPO" --json status,conclusion --jq 'if .status == "completed" then .conclusion else "waiting" end')"
  [ "$result" = waiting ] || break
  sleep 10
done
[ "$result" != waiting ] || { echo "release workflow still pending; $resume_hint"; exit 1; }
[ "$result" = success ] || workflow_failed
echo "Public Mac installation and registry publication passed"
echo "published: https://github.com/$REPO/releases/tag/$TAG and https://pypi.org/project/$DIST_NAME/$VERSION/"
