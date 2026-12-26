#!/usr/bin/env bash
# Run the publisher offline with an empty environment, an empty HOME and an
# allowlisted PATH. No real git, gh, curl, uv, builds or verification scripts.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(mktemp -d "${TMPDIR:-/tmp}/publish-rehearsal.XXXXXX")"
trap 'rm -rf "$root"' EXIT
cd "$root"
mkdir -p bin home mirror.git/{scripts,mcp-server,docs/releases} scripts/oss docs/oss files
cp "$here"/{check_release.py,publish-public-mirror.sh} scripts/oss/
touch docs/oss/history-removal-set.txt
cat > scripts/oss/verify-public-mirror.sh <<'VERIFY'
set -eu
mkdir "$OSS_VERIFIED_DIST"
echo wheel > "$OSS_VERIFIED_DIST/test.whl"
echo source > "$OSS_VERIFIED_DIST/test.tar.gz"
status=PASS
if [ "$CASE" = failed-report ]; then status=FAIL; fi
echo "Status: $status" > "$OSS_VERIFICATION_REPORT"
echo "Public commit: $FAKE_SHA" >> "$OSS_VERIFICATION_REPORT"
echo "Wheel SHA-256: $(cat files/digest)" >> "$OSS_VERIFICATION_REPORT"
if [ "$CASE" = tampered ]; then echo changed > "$OSS_VERIFIED_DIST/test.whl"; fi
VERIFY
fake_sha=1111111111111111111111111111111111111111
echo 'version = "1.2.3"' > mirror.git/mcp-server/pyproject.toml
echo notes > mirror.git/docs/releases/v1.2.3.md
echo 'exit 0' > mirror.git/scripts/build-mcpb.sh
for cmd in bash cat cut dirname grep ls shasum mkdir mktemp rm sed seq tr cp; do
  ln -s "$(type -P "$cmd")" "bin/$cmd"
done
# Resolve shims such as pyenv before dropping the host PATH.
ln -s "$(python3 -I -c 'import sys; print(sys.executable)')" bin/python3
python3 -I - "$fake_sha" <<'PY'
import hashlib, json, sys
from pathlib import Path

files = Path("files")
manifest = []
for name in ("fl-mcp-bridge-macos-universal.dylib", "fl-mcp-bridge-windows-x64.dll",
             "fl-studio-agent.mcpb", "BRIDGE-NOTICE.txt", "SOURCE_COMMIT"):
    data = (sys.argv[1] + "\n").encode() if name == "SOURCE_COMMIT" else name.encode()
    (files / name).write_bytes(data)
    manifest.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
(files / "SHA256SUMS").write_text("".join(manifest))
(files / "partial").write_text(manifest[0])
wheel = dict(packagetype="bdist_wheel", filename="test.whl", yanked=False,
             digests={"sha256": hashlib.sha256(b"wheel\n").hexdigest()})
(files / "digest").write_text(wheel["digests"]["sha256"])
source = dict(packagetype="sdist", filename="test.tar.gz", yanked=False,
              digests={"sha256": hashlib.sha256(b"source\n").hexdigest()})
for name, entries in [("wheel", [wheel]), ("sdist", [source]), ("both", [wheel, source]),
                      ("wrong", [dict(wheel, digests={"sha256": "bad"})])]:
    (files / name).write_text(json.dumps({"urls": entries}))
PY

cat > bin/fake <<'SH'
#!/bin/bash
set -eu
last="${!#}"
case "${0##*/}:${1-}" in
  git:-C)
    case "$3" in
      rev-parse) echo "$FAKE_SHA" ;;
      remote|fetch|merge-base|rev-list) ;;
      push) echo "push $5" >> events; echo "$FAKE_SHA" > "${5##*/}" ;;
      *) exit 99 ;;
    esac ;;
  git:clone) cp -R mirror.git "$last" ;;
  git:ls-remote)
    ref="${last##*/}"
    if [ "$CASE" = moved ] && [ -e checked ]; then echo other
    elif [ -f "$ref" ]; then cat "$ref"; fi ;;
  gh:repo) echo PUBLIC ;;
  gh:api)
    if [ "$last" = .default_branch ]; then echo main
    elif [ "$CASE" = failed ]; then echo false
    else echo true; fi ;;
  gh:run)
    if [ "$2" = list ]; then echo 123
    elif [ "$last" = .status ]; then echo completed
    elif [ "$CASE" = registry ]; then echo failure
    else echo success; fi ;;
  curl:-q)
    case "$last" in
      https://pypi.org/*)
        if [ -e pypi ]; then cp "files/$(cat pypi)" "$6"; echo 200; else echo 404; fi ;;
      https://github.com/origami-research/fl-studio-agent/releases/download/v1.2.3/*)
        asset="${last##*/}"
        echo "get $asset" >> events
        case "$CASE:$asset" in
          missing:*.dll) exit 22 ;;
          corrupt:*.dylib|foreign:SOURCE_COMMIT) echo bad ;;
          partial:SHA256SUMS) cat files/partial ;;
          *) cat "files/$asset" ;;
        esac
        if [ "$asset" = SHA256SUMS ]; then echo checked > checked; fi ;;
      *) exit 99 ;;
    esac ;;
  uv:publish)
    shift
    for file in "$@"; do echo "upload ${file##*/}" >> events; done
    echo both > pypi ;;
  uv:venv)
    mkdir -p "$last/bin"
    for cmd in python fl-mcp-contract fl-studio-agent fl-mcp-doctor fl-mcp-install; do
      cp "$0" "$last/bin/$cmd"
    done ;;
  uv:pip|python:*) ;;
  fl-mcp-contract:*) echo contract ;;
  sleep:*) ;;
  *) echo "unexpected command $0 $*" >&2; exit 99 ;;
esac
SH
chmod +x bin/fake
for cmd in git gh curl uv sleep; do ln -s fake "bin/$cmd"; done

rehearse() {
  local scenario=$1 expected=$2 uploads=$3 code=0
  shift 3
  rm -f events checked
  : > events
  local sha="$fake_sha" pin
  pin=$(cat files/digest)
  case "$scenario" in
    other-commit) sha=2222222222222222222222222222222222222222 ;;
    other-wheel) pin=0000000000000000000000000000000000000000000000000000000000000000 ;;
    malformed) pin=bad ;;
    unpinned) pin= ;;
  esac
  env -i FAKE_SHA="$fake_sha" HOME="$root/home" PATH="$root/bin" TMPDIR="$root" CASE="$scenario" UV_PUBLISH_TOKEN=fake \
    bash scripts/oss/publish-public-mirror.sh --mirror mirror.git --repo origami-research/fl-studio-agent \
    --tag v1.2.3 --commit "$sha" --wheel-sha256 "$pin" --i-approve-publication "$@" > log 2>&1 || code=$?
  if { [ "$expected" = pass ] && [ "$code" -ne 0 ]; } ||
     { [ "$expected" = fail ] && [ "$code" -eq 0 ]; } ||
     [ "$(sed -n 's/^upload //p' events | tr '\n' ' ')" != "$uploads" ]; then
    echo "failed scenario $scenario"; cat log events; exit 1
  fi
  if [ "$scenario" != fresh ] && grep -q '^push ' events; then
    echo "unexpected push on $scenario"; cat events; exit 1
  fi
  echo "passed $scenario"
}
echo previous > main
for scenario in other-commit other-wheel malformed unpinned tampered failed-report; do
  rehearse "$scenario" fail ""
  test ! -s events
done
rehearse fresh pass "test.whl test.tar.gz "
diff -u - events <<EVENTS
push $fake_sha:refs/heads/main
push $fake_sha:refs/tags/v1.2.3
get fl-mcp-bridge-macos-universal.dylib
get fl-mcp-bridge-windows-x64.dll
get fl-studio-agent.mcpb
get BRIDGE-NOTICE.txt
get SOURCE_COMMIT
get SHA256SUMS
upload test.whl
upload test.tar.gz
EVENTS
rehearse complete pass "" --resume
rehearse registry fail "" --resume
echo wrong > pypi
rehearse mismatch fail "" --resume
echo wheel > pypi
rehearse wheel pass "test.tar.gz " --resume
echo sdist > pypi
rehearse sdist pass "test.whl " --resume
rm pypi
rehearse duplicate fail ""
echo other > v1.2.3
rehearse wrongtag fail "" --resume
echo "$fake_sha" > v1.2.3
for scenario in failed missing corrupt partial foreign moved; do
  rehearse "$scenario" fail "" --resume
done
rehearse interrupted pass "test.whl test.tar.gz " --resume
