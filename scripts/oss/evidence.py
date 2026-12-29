"""Does this record prove that this commit's wheel and Bridge passed in real FL Studio?

evidence.py RECORD COMMIT WHEEL BRIDGE

`python -m harness.live candidate` writes the record. This is the only judge of one. It counts the cases and opens the
wheel itself, so a case that crashed or never ran is a failure, and so is an engine file on any machine, the script in
FL's own folder included, that is missing, changed or not in this wheel, whatever the record says.

FL Studio sometimes starts and its controller script never answers. Only then, and only before the case did anything, may
a case be started once more and pass, and only one case in all. Its result says that it took two attempts and keeps the
crash as "first", with what was seen of FL. The suite's rule is applied to it here again.

Each FL version has MACHINES machines, and each of them runs its own share of the cases (SHARES) and no other. Everything
about the installed files is asked of every machine. That they were different machines shows in the ids AWS gave them.

FL goes on running the controller script it loaded, whatever is put on the disk later. So every machine records what the
running script said it was at its first normal start, which has to be the wheel's. The machine that runs SCRIPT_CASE also
records an older one beside the wheel's file, and the wheel's again once that same FL had loaded it. A script names itself
by SCRIPT_BUILD, the SHA-256 of its own bytes with those 64 characters set to 0.
"""
import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from harness.live.suite import BUILDS, CASES, DIGEST, why_not_passed

CONTROLLER = "fl_mcp/fl_scripts/device_FLMCP.py"  # the script FL itself runs, from its own settings folder
MACHINES = 2  # for each FL version. One more ends the run sooner and costs about 8 machine-minutes to set up
SHARES = tuple(CASES[n::MACHINES] for n in range(MACHINES))  # dealt in turn, so long cases that stand together are split
SCRIPT_CASE = "old-controller-script-still-loaded"  # the one that records the scripts FL ran
SCRIPT_MACHINE = CASES.index(SCRIPT_CASE) % MACHINES  # an error if the case is gone: then nothing would record them
COPIES = ("tool", "cases")  # the engine as install.ps1 leaves it, and as the cases start it
LOADS = ("start", "stale", "reload")
SEEN = {"fl_pid": int, "controller_id": str, "script_ver": str, "script_build": str, "disk_sha256": str}
# What an installer writes into dist-info itself.
REWRITTEN = {"RECORD", "INSTALLER", "REQUESTED", "direct_url.json", "uv_cache.json", "uv_build.json"}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read(text):
    """The JSON in this text. A name that stands twice in one object is an error: JSON would keep the last one only, so a
    pass could hide a failure."""
    def once(pairs):
        names = [name for name, _ in pairs]
        if twice := {name for name in names if names.count(name) > 1}:
            raise ValueError(f"recorded twice: {', '.join(sorted(twice))}")
        return dict(pairs)

    return json.loads(text, object_pairs_hook=once)


def packed(files):
    """The files that must be the wheel's own, byte for byte."""
    return {name: digest for name, digest in files.items()
            if not (name.partition("/")[0].endswith(".dist-info") and name.partition("/")[2] in REWRITTEN)}


def engine(wheel_file):
    """Every engine file in the wheel with its digest, and the version and build its controller script gives itself.
    Ends the program if the file is not an engine wheel."""
    try:
        with zipfile.ZipFile(wheel_file) as z:
            files = packed({name: sha256(z.read(name)) for name in z.namelist()})
            script = z.read(CONTROLLER) if CONTROLLER in files else None
    except (OSError, zipfile.BadZipFile) as error:
        sys.exit(f"{wheel_file} cannot be read as a wheel: {error}")
    if script is None:
        sys.exit(f"{wheel_file} has no engine in it")
    versions, builds = (re.findall(rb'(?m)^%s = "([^"\r\n]*)"' % name, script) for name in (b"SCRIPT_VER", b"SCRIPT_BUILD"))
    if len(versions) != 1 or len(builds) != 1 or sha256(script.replace(builds[0], b"0" * 64)).encode() != builds[0]:
        sys.exit(f"{wheel_file}: the controller script's SCRIPT_BUILD is not its own fingerprint")
    return files, versions[0].decode(), builds[0].decode()


def differences(have, want):
    for what, names in (("missing", want.keys() - have.keys()), ("not from this wheel", have.keys() - want.keys()),
                        ("changed", {name for name in want.keys() & have.keys() if want[name] != have[name]})):
        if names:
            yield f"{len(names)} engine files {what}: {', '.join(sorted(names)[:5])}"


def running(seen, loads, version, build, disk):
    """What is wrong with the record of the controller scripts that FL ran at these loads."""
    if not isinstance(seen, dict) or seen.keys() != set(loads):
        yield f"the record is not of the scripts FL ran at {', '.join(loads)}"
        return
    for when, one in seen.items():
        if not (isinstance(one, dict) and one.keys() == SEEN.keys() and all(type(one[k]) is t and one[k] for k, t in SEEN.items())
                and re.fullmatch("[0-9a-f]{64}", one["script_build"])):
            yield f"what FL ran at {when} is incomplete: {one}"
            return
        if one["disk_sha256"] != disk:
            yield f"at {when} the controller script on the disk was {one['disk_sha256']}, not {disk}"
        if one["script_ver"] != version:
            yield f"at {when} FL ran controller {one['script_ver']}, not {version}"
        if when != "stale" and one["script_build"] != build:
            yield f"at {when} FL ran controller build {one['script_build']}, not {build}"
    if "stale" not in loads:
        return
    if seen["stale"]["script_build"] == build:
        yield "the stale script was the wheel's own, so nothing was tested"
    if seen["stale"]["fl_pid"] != seen["reload"]["fl_pid"]:
        yield "the script was loaded again in another FL than the stale one"
    if len({one["controller_id"] for one in seen.values()}) != len(LOADS):
        yield "the controller script was not loaded anew each time"


def problems(record, commit, wheel_file, bridge_file):
    found = []
    wheel, bridge = sha256(wheel_file.read_bytes()), sha256(bridge_file.read_bytes())
    wheel_files, version, script_build = engine(wheel_file)
    if record.get("source_commit") != commit:
        found.append(f"the Bridge was built from another commit: {record.get('source_commit')}")
    if record["suite_sha256"] != DIGEST:
        found.append("the cases have changed since this run")
    if record["wheel_sha256"] != wheel:
        found.append(f"another wheel was tested: {record['wheel_sha256']}")
    if record["bridge_sha256"] != bridge:
        found.append(f"another Bridge was tested: {record['bridge_sha256']}")
    everything = len(CASES) * len(BUILDS)
    for count in ("passed", "expected"):
        if type(record.get(count)) is not int or record[count] != everything:
            found.append(f"{count} is {record.get(count)!r}, not {everything}")
    if record["machines"].keys() != BUILDS.keys():
        found.append(f"tested on FL {', '.join(record['machines'])}, not on exactly {', '.join(BUILDS)}")
    ids = [machine.get("machine_id") for machines in record["machines"].values() for machine in machines]
    if not all(type(one) is str and one for one in ids) or len(set(ids)) != len(ids):
        found.append(f"these are not the ids of {len(ids)} different machines: {ids}")
    for fl, build in BUILDS.items():
        machines = record["machines"].get(fl, [])
        if len(machines) != MACHINES:
            found.append(f"FL {fl}: tested on {len(machines)} machines, not {MACHINES}")
            continue
        for n, (machine, share) in enumerate(zip(machines, SHARES)):
            where = f"FL {fl}, machine {n + 1}"
            if machine.get("problem", "not recorded") is not None:
                found.append(f"{where} had a problem: {machine.get('problem', 'not recorded')!r}")
            for key, want in (("fl_build", build), ("wheel_sha256", wheel), ("bridge_sha256", bridge),
                              ("controller_sha256", wheel_files[CONTROLLER])):
                if machine.get(key) != want:
                    found.append(f"{where} had {key} {machine.get(key)}, not {want}")
            found += [f"{where}: {what}" for what in running(
                machine.get("controller_runtime"), LOADS if n == SCRIPT_MACHINE else LOADS[:1], version, script_build, wheel_files[CONTROLLER])]
            for copy in COPIES:
                have = packed(machine.get("installed", {}).get(copy, {}))
                found += [f"{where}, {copy} copy: {what}" for what in differences(have, wheel_files)]
            for case in share:
                found += [f"{where}: {case} {why}" for why in why_not_passed(machine["cases"].get(case), wheel_files[CONTROLLER], bridge)]
            if others := machine["cases"].keys() - set(share):
                found.append(f"{where} ran cases of another machine: {', '.join(sorted(others))}")
    if len(again := started_again(record)) > 1:
        found.append(f"{len(again)} cases were started again and only one may be: {'; '.join(again)}")
    return found


def started_again(record):
    return [f"FL {fl}: {case}" for fl, machines in record["machines"].items() for machine in machines
            for case, result in machine["cases"].items() if isinstance(result, dict) and "first" in result]


def judge(record, commit, wheel_file, bridge_file):
    found = problems(record, commit, wheel_file, bridge_file)
    if found:
        sys.exit("NOT PROVEN in real FL Studio:\n" + "\n".join(f"- {x}" for x in found))
    print(f"passed in real FL Studio: {len(CASES)} of {len(CASES)} cases on each of FL {', '.join(BUILDS)}")
    for case in started_again(record):
        print(f"  {case} passed when started again. At first FL's controller never answered")


if __name__ == "__main__":
    record, commit, wheel_file, bridge_file = sys.argv[1:]
    try:
        facts = read(Path(record).read_text(encoding="utf-8"))
    except ValueError as error:
        sys.exit(f"NOT PROVEN in real FL Studio:\n- {record} cannot be read: {error}")
    judge(facts, commit, Path(wheel_file), Path(bridge_file))
