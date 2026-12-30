#!/usr/bin/env bash
# Run the publisher offline with an empty environment, an empty HOME and an
# allowlisted PATH. No real git, gh, curl, uv, builds or verification scripts.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(mktemp -d "${TMPDIR:-/tmp}/publish-rehearsal.XXXXXX")"
trap 'rm -rf "$root"' EXIT
cd "$root"
mkdir -p bin home mirror.git/{scripts,mcp-server,docs/releases,native/bridge} scripts/oss native/scripts docs/oss files/release records harness/live
cp "$here"/{check_release.py,evidence.py,publish-public-mirror.sh} scripts/oss/
# Keep the real verifier and receipt checks. Replace only the two Mac inspections.
cp "$here/mac_bridge.py" scripts/oss/bridge_fixture.py
cat > scripts/oss/mac_bridge.py <<'VERIFY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge_fixture as bridge
assert sys.argv[1] == "verify"
bridge.check_original = lambda path, data: {"arm64": "linker ad hoc", "x86_64": "unsigned"}
def check_signed(path, data, team, identity):
    assert data == b"signed mac\n"
    with Path("events").open("a") as log:
        print("verified signed mac", file=log)
    return {"arm64": "time", "x86_64": "time"}
bridge.check_signed = check_signed
bridge.main(sys.argv[1:])
VERIFY
# The real suite is not published, so the publisher is rehearsed against a small one.
cat > harness/live/suite.py <<'SUITE'
BUILDS = {"1.0": "1.0.0.10", "2.0": "2.0.0.20"}
CASES = ("saving", "notes", "old-controller-script-still-loaded")
DIGEST = "suite"


def why_not_passed(result, controller_sha256, bridge_sha256):
    rightly = result and result.get("first", (silent := ["silent", controller_sha256, bridge_sha256])) == silent
    return [] if rightly and result["outcome"] == "passed" else ["did not pass"]
SUITE
touch docs/oss/history-removal-set.txt
cat > scripts/oss/verify-public-mirror.sh <<'VERIFY'
set -eu
mkdir "$OSS_VERIFIED_DIST"
cp files/test.whl "$OSS_VERIFIED_DIST/"
echo source > "$OSS_VERIFIED_DIST/test.tar.gz"
echo mac > "$OSS_VERIFIED_DIST/fl-mcp-bridge-macos-universal.dylib"
status=PASS
if [ "$CASE" = failed-report ]; then status=FAIL; fi
echo "Status: $status" > "$OSS_VERIFICATION_REPORT"
echo "Public commit: $FAKE_SHA" >> "$OSS_VERIFICATION_REPORT"
echo "Wheel SHA-256: $(cat files/digest)" >> "$OSS_VERIFICATION_REPORT"
if [ "$CASE" = tampered ]; then echo changed > "$OSS_VERIFIED_DIST/test.whl"; fi
if [ "$CASE" = released-other-mac ] || [ "$CASE" = signed-other-build ]; then echo other > "$OSS_VERIFIED_DIST/fl-mcp-bridge-macos-universal.dylib"; fi
VERIFY
# Stands in for the finished-library check, which needs macOS and a real library.
cat > native/scripts/check_shipped_bridge.sh <<'CHECK'
sha=$(shasum -a 256 "$1" | cut -d' ' -f1)
echo "check $sha" >> events
case "$CASE" in
  check-fails|resume-check-fails) echo "sha256 $sha"; exit 1 ;;
  check-cannot-run) exit 2 ;;
  signed-mutated) echo changed > "$1"; echo "sha256 $sha" ;;
  check-other-file) echo "sha256 ${sha//?/0}" ;;
  *) echo "sha256 $sha" ;;
esac
CHECK
# Stands in for the macOS 14 check, which needs Apple's tools.
cat > scripts/oss/check-macos-bridge.sh <<'CHECK'
[ "$CASE" != newer-macos ] || { echo "arm64: expected MACOS 14.0, found MACOS 26.0"; exit 1; }
CHECK
fake_sha=1111111111111111111111111111111111111111
echo 'version = "1.2.3"' > mirror.git/mcp-server/pyproject.toml
echo notes > mirror.git/docs/releases/v1.2.3.md
echo notice > mirror.git/native/bridge/NOTICE.txt
echo 'mkdir -p "$1"; echo bundle > "$1/fl-studio-agent.mcpb"' > mirror.git/scripts/build-mcpb.sh
echo windows > tested.dll
echo mac > tested.dylib
for cmd in bash cat cut dirname grep ls shasum mkdir mktemp rm sed seq tr cp diff; do
  ln -s "$(type -P "$cmd")" "bin/$cmd"
done
# Resolve shims such as pyenv before dropping the host PATH.
ln -s "$(python3 -I -c 'import sys; print(sys.executable)')" bin/python3
python3 -I - "$fake_sha" <<'PY'
import hashlib, json, sys, zipfile
from pathlib import Path

files = Path("files")
manifest = []
for name, text in (("fl-mcp-bridge-macos-universal.dylib", "mac"), ("fl-mcp-bridge-windows-x64.dll", "windows"),
                   ("fl-studio-agent.mcpb", "bundle"), ("BRIDGE-NOTICE.txt", "notice"), ("SOURCE_COMMIT", sys.argv[1])):
    data = (text + "\n").encode()
    (files / "release" / name).write_bytes(data)
    manifest.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
(files / "release" / "SHA256SUMS").write_text("".join(manifest))
(files / "partial").write_text(manifest[0])
packed = {name: hashlib.sha256(name.encode()).hexdigest() for name in (
    "fl_mcp/__init__.py", "fl_mcp/fl_scripts/device_FLMCP.py", "fl_mcp/RECORD", "fl-1.dist-info/METADATA", "fl-1.dist-info/RECORD")}
controller = "fl_mcp/fl_scripts/device_FLMCP.py"
script = 'SCRIPT_VER = "0.1"\nSCRIPT_BUILD = "%s"\n'
build = hashlib.sha256((script % ("0" * 64)).encode()).hexdigest()
packed[controller] = hashlib.sha256((script % build).encode()).hexdigest()
with zipfile.ZipFile(files / "test.whl", "w") as z:
    for name in packed:
        z.writestr(name, script % build if name == controller else name)
wheel = dict(packagetype="bdist_wheel", filename="test.whl", yanked=False,
             digests={"sha256": hashlib.sha256((files / "test.whl").read_bytes()).hexdigest()})
(files / "digest").write_text(wheel["digests"]["sha256"])
source = dict(packagetype="sdist", filename="test.tar.gz", yanked=False,
              digests={"sha256": hashlib.sha256(b"source\n").hexdigest()})
for name, entries in [("wheel", [wheel]), ("sdist", [source]), ("both", [wheel, source]),
                      ("wrong", [dict(wheel, digests={"sha256": "bad"})])]:
    (files / name).write_text(json.dumps({"urls": entries}))

tested = dict(wheel_sha256=wheel["digests"]["sha256"], bridge_sha256=hashlib.sha256(b"windows\n").hexdigest())
seen = dict(script_ver="0.1", script_build=build, disk_sha256=packed[controller])
start = dict(start=dict(seen, fl_pid=1, controller_id="a"))
runtime = dict(start, stale=dict(seen, fl_pid=2, controller_id="b", script_build="9" * 64),
               reload=dict(seen, fl_pid=2, controller_id="c"))
installed = dict(packed, **{"fl-1.dist-info/RECORD": "e" * 64, "fl-1.dist-info/INSTALLER": "f" * 64})  # as uv leaves them
good = dict(tested, suite_sha256="suite", source_commit=sys.argv[1], passed=6, expected=6, machines={
    fl: [dict(tested, machine_id=f"i-{fl}-{n}", fl_build=build, controller_sha256=packed[controller], problem=None, installed=dict(tool=installed, cases=installed),
              cases={case: dict(outcome="passed", detail="") for case in share}, controller_runtime=ran)
         for n, (share, ran) in enumerate(((("saving", "old-controller-script-still-loaded"), runtime), (("notes",), start)))]
    for fl, build in (("1.0", "1.0.0.10"), ("2.0", "2.0.0.20"))})


def record(name, change):
    broken = json.loads(json.dumps(good))  # not a deep copy: that would keep one file list for every machine
    change(broken, broken["machines"]["2.0"][0])
    Path("records", name).write_text(json.dumps(broken))


def ran(name, when, n=0, **change):
    record(f"record-{name}", lambda r, m: r["machines"]["2.0"][n]["controller_runtime"][when].update(change))


def same_wrong_file_everywhere(r, m):
    """The record agrees with itself. Only the wheel can say that it is wrong."""
    wrong = {"fl_mcp/__init__.py": "0" * 64}
    r["wheel_files"] = packed | wrong
    for machine in sum(r["machines"].values(), []):
        machine["installed"] = dict(tool=installed | wrong, cases=installed | wrong)


def other_bridge(r, m):
    for item in (r, *sum(r["machines"].values(), [])):
        item["bridge_sha256"] = hashlib.sha256(b"untested\n").hexdigest()


record("good", lambda r, m: None)
record("other-good", other_bridge)
record("record-other-commit", lambda r, m: r.update(source_commit="2" * 40))
record("record-no-commit", lambda r, m: r.update(source_commit=None))
record("record-other-wheel", lambda r, m: r.update(wheel_sha256="0" * 64))
record("record-other-bridge", lambda r, m: r.update(bridge_sha256="0" * 64))
record("record-other-wheel-on-machine", lambda r, m: m.update(wheel_sha256="0" * 64))
record("record-missing-case", lambda r, m: m["cases"].pop("saving"))
record("record-failed-case", lambda r, m: m["cases"]["saving"].update(outcome="failed"))
record("record-crashed-case", lambda r, m: m["cases"]["saving"].update(outcome="crashed"))
record("started-again", lambda r, m: m["cases"]["saving"].update(first=["silent", packed[controller], tested["bridge_sha256"]]))
record("record-two-started-again", lambda r, m: [
    case.update(first=["silent", packed[controller], tested["bridge_sha256"]]) for case in m["cases"].values()])
record("record-wrongly-started-again", lambda r, m: m["cases"]["saving"].update(first=["silent", "0" * 64, tested["bridge_sha256"]]))
record("record-missing-fl", lambda r, m: r["machines"].pop("2.0"))
record("record-missing-machine", lambda r, m: r["machines"]["2.0"].pop())
record("record-one-machine-twice", lambda r, m: r["machines"].update({"2.0": [m, m]}))
record("record-machine-too-many", lambda r, m: r["machines"]["2.0"].append(m))
record("record-machines-swapped", lambda r, m: r["machines"]["2.0"].reverse())
record("record-case-on-both-machines", lambda r, m: m["cases"].update(notes=dict(outcome="passed", detail="")))
record("record-missing-second-case", lambda r, m: m["cases"].pop("old-controller-script-still-loaded"))
record("record-missing-case-on-the-second-machine", lambda r, m: r["machines"]["2.0"][1]["cases"].clear())
record("record-other-fl-on-the-second-machine", lambda r, m: r["machines"]["2.0"][1].update(fl_build="1.0.0.10"))
record("record-file-changed-on-the-second-machine", lambda r, m: r["machines"]["2.0"][1]["installed"]["tool"].update({"fl_mcp/__init__.py": "0" * 64}))
record("record-one-started-again-on-each-machine", lambda r, m: [next(iter(x["cases"].values())).update(
    first=["silent", packed[controller], tested["bridge_sha256"]]) for x in r["machines"]["2.0"]])
record("record-extra-fl-with-a-failed-machine", lambda r, m: r["machines"].update({"3.0": [
    dict(x, machine_id=f"i-3-{n}", problem="FL never opened") for n, x in enumerate(r["machines"]["2.0"])]}))
record("record-extra-fl-without-machines", lambda r, m: r["machines"].update({"3.0": []}))
record("record-one-machine-for-both-shares", lambda r, m: r["machines"]["2.0"][1].update(machine_id=m["machine_id"]))
record("record-one-machine-for-both-fls", lambda r, m: m.update(machine_id=r["machines"]["1.0"][0]["machine_id"]))
record("record-no-machine-id", lambda r, m: m.pop("machine_id"))
for name, wrong in (("empty", ""), ("null", None), ("list", ["i-1"]), ("number", 7)):
    record(f"record-machine-id-{name}", lambda r, m: m.update(machine_id=wrong))
for name, wrong in (("empty", ""), ("false", False), ("zero", 0), ("list", [])):
    record(f"record-machine-problem-{name}", lambda r, m: m.update(problem=wrong))
record("record-machine-problem-missing", lambda r, m: m.pop("problem"))
for count in ("passed", "expected"):
    record(f"record-no-{count}", lambda r, m: r.pop(count))
    for wrong in (0, 5, 7, "6", 6.0, None):
        record(f"record-{count}-{wrong!r}", lambda r, m: r.update({count: wrong}))
record("record-other-fl", lambda r, m: m.update(fl_build="2.0.0.19"))
record("record-machine-problem", lambda r, m: m.update(problem="FL never opened"))
record("record-same-wrong-file-everywhere", same_wrong_file_everywhere)
record("record-other-controller", lambda r, m: m.update(controller_sha256="0" * 64))
record("record-no-controller", lambda r, m: m.pop("controller_sha256"))
for n in (0, 1):
    record(f"record-no-runtime-{n}", lambda r, m: r["machines"]["2.0"][n].pop("controller_runtime"))
record("record-three-loads-on-the-second-machine", lambda r, m: r["machines"]["2.0"][1].update(controller_runtime=runtime))
record("record-only-a-start-on-the-first-machine", lambda r, m: m.update(controller_runtime=start))
for name, change in (("old-script", dict(script_build="9" * 64)), ("script-without-build", dict(script_build=None)), ("other-version", dict(script_ver="0.0")),
                     ("other-script-on-disk", dict(disk_sha256="0" * 64)), ("no-fl", dict(fl_pid=None)), ("something-more", dict(more=1))):
    ran(f"{name}-on-the-second-machine", "start", 1, **change)
for when in runtime:
    record(f"record-no-{when}", lambda r, m: m["controller_runtime"].pop(when))
    record(f"record-no-build-field-at-{when}", lambda r, m: m["controller_runtime"][when].pop("script_build"))
    ran(f"other-script-on-disk-at-{when}", when, disk_sha256="0" * 64)
    ran(f"other-version-at-{when}", when, script_ver="0.0")
    ran(f"no-fl-at-{when}", when, fl_pid=None)
for when in ("start", "reload"):
    ran(f"old-script-at-{when}", when, script_build="9" * 64)
    ran(f"script-without-build-at-{when}", when, script_build=None)
for name, wrong in (("list", []), ("null", None), ("empty", ""), ("text", "older"), ("number", 9), ("capitals", "A" * 64), ("short", "9" * 63), ("line", "9" * 64 + "\n")):
    ran(f"stale-build-{name}", "stale", script_build=wrong)
ran("stale-was-the-wheels", "stale", script_build=build)
ran("reload-in-another-fl", "reload", fl_pid=3)
ran("reload-that-loaded-nothing", "reload", controller_id="b")
record("record-no-installed", lambda r, m: m.pop("installed"))
record("record-no-tool-copy", lambda r, m: m["installed"].pop("tool"))
record("record-file-changed", lambda r, m: m["installed"]["tool"].update({"fl_mcp/__init__.py": "0" * 64}))
record("record-file-missing", lambda r, m: m["installed"]["cases"].pop("fl_mcp/__init__.py"))
record("record-file-left-over", lambda r, m: m["installed"]["cases"].update({"fl_mcp/old.py": "0" * 64}))
record("record-package-file-named-record", lambda r, m: m["installed"]["cases"].update({"fl_mcp/RECORD": "0" * 64}))
record("record-old-suite", lambda r, m: r.update(suite_sha256="older"))


def twice(name, first, then):
    """The good record with this written before what it says. JSON's own rule would keep only the good one."""
    text = json.dumps(good)
    assert then in text
    Path("records", f"record-{name}-twice").write_text(text.replace(then, f"{first}, {then}", 1))


failed = json.dumps(dict(good["machines"]["2.0"][0], problem="FL never opened"))
twice("case", '"saving": {"outcome": "failed", "detail": ""}', '"saving": {')
twice("fl", f'"2.0": [{failed}]', '"2.0": [')
twice("outcome", '"outcome": "failed"', '"outcome": "passed"')
twice("problem", '"problem": "FL never opened"', '"problem": null')
twice("machines", '"machines": {}', '"machines": {')
Path("records/record-cut-short").write_text(json.dumps(good)[:-1])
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
    if [ "$last" = .default_branch ]; then echo main; else exit 99; fi ;;
  gh:run)
    if [ "$2" = list ]; then echo 123
    elif [ "$last" = .status ]; then echo completed
    elif [ "$CASE" = registry ]; then echo failure
    else echo success; fi ;;
  gh:release)
    if [ "$2" = view ]; then [ -e release ]
    else
      [ "$2 $3" = "create v1.2.3" ]
      echo "release $3" >> events
      mkdir release
      while [ $# -gt 0 ]; do case "$1" in */assets/*) cp "$1" release/ ;; esac; shift; done
      diff -r files/release release
    fi ;;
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
          *) cat "files/release/$asset" ;;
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
  local sha="$fake_sha" pin bridge=tested.dll record=records/good mac=(--mac-bridge tested.dylib) refusal=""
  pin=$(cat files/digest)
  case "$scenario" in
    other-commit) sha=2222222222222222222222222222222222222222 ;;
    other-wheel) pin=0000000000000000000000000000000000000000000000000000000000000000 ;;
    malformed) pin=bad ;;
    unpinned) pin= ;;
    no-record) record=records/none ;;
    no-bridge) bridge=none.dll ;;
    complete) record=records/started-again ;;
    untested-bridge) bridge=other.dll ;;
    record-*) record="records/$scenario" ;;
    released-other-bridge) bridge=other.dll record=records/other-good ;;
    released-other-mac) mac=(--mac-bridge other.dylib) ;;
    no-mac-bridge) mac=() ;;
    no-mac-file) mac=(--mac-bridge none.dylib) ;;
    swapped-mac|resume-swapped-mac) mac=(--mac-bridge other.dylib) ;;
    other-build) echo other > tested.dylib ;;
    signed-unpinned) mac=(--mac-bridge signed/tested.dylib) ;;
    signed-*) mac=(--mac-bridge signed/tested.dylib --mac-signing-sha256 "$receipt_pin") ;;
  esac
  case "$scenario" in
    signed-unpinned) refusal="supply the reviewed --mac-signing-sha256" ;;
    signed-other-build) refusal="Mac rebuild differs" ;;
    signed-swapped) refusal="different signed Mac Bridge" ;;
    signed-mutated) refusal="Mac Bridge changed during checks" ;;
    record-*|untested-bridge) refusal="^NOT PROVEN in real FL Studio" ;;
    no-mac-*) refusal="^refusing: no tested Mac Bridge file" ;;
    swapped-mac|resume-swapped-mac|other-build) refusal="^refusing: --mac-bridge is not what this source builds" ;;
    check-fails|check-cannot-run|resume-check-fails) refusal="^refusing: the Mac Bridge did not pass" ;;
    newer-macos) refusal="^refusing: the Mac Bridge does not run on macOS 14" ;;
    check-other-file) refusal="^refusing: the check did not say it tested" ;;
    released-other-mac) refusal="another Mac Bridge than the one tested" ;;
    released-other-bridge) refusal="another Windows Bridge than the one tested" ;;
  esac
  env -i FAKE_SHA="$fake_sha" HOME="$root/home" PATH="$root/bin" TMPDIR="$root" CASE="$scenario" UV_PUBLISH_TOKEN=fake \
    bash scripts/oss/publish-public-mirror.sh --mirror mirror.git --repo origami-research/fl-studio-agent \
    --tag v1.2.3 --commit "$sha" --wheel-sha256 "$pin" --windows-bridge "$bridge" --evidence "$record" \
    ${mac[@]+"${mac[@]}"} --i-approve-publication "$@" > log 2>&1 || code=$?
  if { [ "$expected" = pass ] && [ "$code" -ne 0 ]; } ||
     { [ "$expected" = fail ] && [ "$code" -eq 0 ]; } ||
     [ "$(sed -n 's/^upload //p' events | tr '\n' ' ')" != "$uploads" ]; then
    echo "failed scenario $scenario"; cat log events; exit 1
  fi
  if [ "$scenario" != fresh ] && grep -q '^push ' events; then
    echo "unexpected push on $scenario"; cat events; exit 1
  fi
  # A refusal must be the one under test, not an accident before it.
  if [ -n "$refusal" ] && ! grep -q "$refusal" log; then
    echo "$scenario was refused for another reason"; cat log; exit 1
  fi
  echo mac > tested.dylib
  echo "passed $scenario"
}
# Refused before anything public: the check may have run, nothing else.
unpublished() { ! grep -qE '^(push|release|upload) ' events; }
echo previous > main
echo untested > other.dll
echo other > other.dylib
for scenario in other-commit other-wheel malformed unpinned tampered failed-report \
    no-record no-bridge untested-bridge $(cd records && ls | grep '^record-'); do
  rehearse "$scenario" fail ""
  test ! -s events
done
for scenario in no-mac-bridge no-mac-file swapped-mac other-build check-fails check-cannot-run check-other-file newer-macos; do
  rehearse "$scenario" fail ""
  unpublished
done
rehearse fresh pass "test.whl test.tar.gz "
diff -u - events <<EVENTS
check $(shasum -a 256 tested.dylib | cut -d' ' -f1)
push $fake_sha:refs/heads/main
push $fake_sha:refs/tags/v1.2.3
release v1.2.3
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
for scenario in resume-swapped-mac resume-check-fails; do
  rehearse "$scenario" fail "" --resume
  unpublished
  ! grep -q '^get ' events
done
for scenario in released-other-mac released-other-bridge missing corrupt partial foreign moved; do
  rehearse "$scenario" fail "" --resume
done
rm -r release
rehearse interrupted pass "test.whl test.tar.gz " --resume

# An interrupted release packages only the approved final bytes. The record stays private.
mkdir signed
echo 'signed mac' > signed/tested.dylib
python3 -I - "$fake_sha" <<'PY'
import hashlib, json, sys
from pathlib import Path

asset = Path("files/release/fl-mcp-bridge-macos-universal.dylib")
before = hashlib.sha256(asset.read_bytes()).hexdigest()
asset.write_bytes(Path("signed/tested.dylib").read_bytes())
after = hashlib.sha256(asset.read_bytes()).hexdigest()
sums = asset.with_name("SHA256SUMS")
sums.write_text(sums.read_text().replace(before, after))
Path("signed/mac-signing.json").write_text(json.dumps(dict(
    tag="v1.2.3", commit=sys.argv[1], compiler_sha256=before, signed_sha256=after,
    team="A123456789", identity="A" * 40, before={"arm64": "linker ad hoc", "x86_64": "unsigned"},
    secure_timestamps={"arm64": "time", "x86_64": "time"}), indent=2, sort_keys=True) + "\n")
PY
receipt_pin=$(shasum -a 256 signed/mac-signing.json | cut -d' ' -f1)
for scenario in signed-unpinned signed-other-build signed-mutated; do
  rehearse "$scenario" fail "" --resume
  unpublished
done
echo swapped > signed/tested.dylib
rehearse signed-swapped fail "" --resume
unpublished
echo 'signed mac' > signed/tested.dylib
rm -r release
rehearse signed-resume pass "" --resume
grep -qx "verified signed mac" events
grep -qx "check $(shasum -a 256 signed/tested.dylib | cut -d' ' -f1)" events
