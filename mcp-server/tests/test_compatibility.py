"""The offline comparison produces lab inputs without ever granting runtime access."""

import json
import shutil
import sys
from dataclasses import replace

import pytest
from fl_re import compatibility as lab
from fl_re.gen_layout import generate
from fl_re.observe import Observation

from fl_mcp.profile import FLBuild, packaged_profiles, parse_profile

DOCUMENTS = packaged_profiles()
ORIGINAL = DOCUMENTS["fl-26.1.5-5384-arm64.json"]
LATER = DOCUMENTS["fl-26.2.2-5735-arm64.json"]
HEADER = generate(ORIGINAL)


def observed(document=LATER):
    profile = parse_profile(document)
    meta = profile.meta
    build = FLBuild(meta.fl_version, meta.fl_build, meta.arch)
    return Observation(build, meta.engine_dylib_sha256, None, profile)


def test_reconstructs_header_and_only_compares_measured_fields():
    item = observed()
    report, candidate = lab.plan(item, header=HEADER)
    assert report["reference_build"] == 5384
    assert report["catalog"] == "exact"
    assert report["action"] == "review"
    assert report["changes"] == {"dispatcher.handled_max_id": {"before": 109, "after": 111}}
    assert candidate == generate(LATER)
    assert lab.plan(observed(ORIGINAL), header=HEADER)[1] == HEADER


def test_an_unseen_build_gets_triage_but_no_header():
    old = observed()
    newer = replace(old.profile, meta=replace(old.profile.meta, fl_build=7777, engine_dylib_sha256="a" * 64))
    item = replace(old, build=replace(old.build, build=7777), engine_sha256="a" * 64, profile=newer)
    report, output = lab.plan(item, header=HEADER)
    assert report["catalog"] == "unknown" and report["action"] == "review"
    assert report["matching_layout_builds"] == [5735]
    assert output is None
    changed = replace(newer, dispatcher=replace(newer.dispatcher, vmt_first_method_offset=208))
    report, output = lab.plan(replace(item, profile=changed), header=HEADER)
    assert report["action"] == "rebuild" and output is None
    assert report["matching_layout_builds"] == []


@pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("clang++")
    or not (lab.HEADER.parents[1] / "sdk" / ("fp_" + "plugclass.h")).is_file(),
    reason="requires Mac SDK lab",
)
def test_uncatalogued_sdk_check_compiles_only_and_rejects_shifted_host_method(monkeypatch, capsys):
    item = observed()
    profile = replace(item.profile, meta=replace(item.profile.meta, fl_build=7777, engine_dylib_sha256="a" * 64))
    item = replace(item, build=replace(item.build, build=7777), engine_sha256="a" * 64, profile=profile)
    monkeypatch.setattr(lab, "observe", lambda _: item)
    args = ["private.app", "--check-sdk"]
    assert lab.main(args) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["sdk_check"]["compile"] == "passed" and not result["header_available"]
    shifted = replace(profile, dispatcher=replace(profile.dispatcher, vmt_first_method_offset=208))
    item = replace(item, profile=shifted)
    assert lab.main(args) == 2
    assert json.loads(capsys.readouterr().out)["sdk_check"]["compile"] == "failed"


def test_sdk_check_refuses_missing_changed_or_contradictory_evidence(monkeypatch):
    original = observed()
    other = replace(original, build=replace(original.build, build=7777))
    assert lab.plan(other, header=HEADER)[0]["catalog"] == "identity_mismatch"
    monkeypatch.setattr(lab.sys, "platform", "darwin")
    monkeypatch.setattr(lab, "observe", lambda _: other)
    monkeypatch.setattr(lab.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected compiler call"))
    with pytest.raises(ValueError, match="complete"):
        lab.check_sdk(None)
    inputs = iter([original, other])
    monkeypatch.setattr(lab, "observe", lambda _: next(inputs))
    monkeypatch.setattr(lab.subprocess, "run", lambda *a, **kw: None)
    with pytest.raises(ValueError, match="changed"):
        lab.check_sdk(None)


def test_unknown_or_unmeasured_identity_cannot_supply_a_header():
    item = observed()
    for invalid, reason in [
        (replace(item, engine_sha256="b" * 64), "digest_mismatch"),
        (replace(item, build=None, profile=None), "unverified"),
        (replace(item, profile=replace(item.profile, structs={})), "measurement_mismatch"),
        (replace(item, profile=replace(item.profile, ppq_default=1)), "safety_mismatch"),
        (replace(item, profile=observed(ORIGINAL).profile), "identity_mismatch"),
    ]:
        report, output = lab.plan(invalid, header=HEADER)
        assert report["catalog"] == reason
        assert report["action"] == "unverified" and output is None
    win = parse_profile(DOCUMENTS["fl-26.1.6-5639-x86_64.json"]).meta
    pair = Observation(FLBuild(win.fl_version, win.fl_build, win.arch, "Windows"),
                       win.engine_dylib_sha256, win.launcher_sha256, None)
    report, output = lab.plan(pair, header=HEADER)
    assert report["catalog"] == "exact" and report["action"] == "unverified"
    assert output is None


def test_no_guess_if_native_header_drifted_or_ambiguous():
    with pytest.raises(ValueError, match="unique"):
        lab.native_baseline(DOCUMENTS, HEADER + "drift")
    with pytest.raises(ValueError, match="unique"):
        lab.native_baseline({**DOCUMENTS, "duplicate": ORIGINAL}, HEADER)


def test_cli_only_creates_a_new_local_header(tmp_path, monkeypatch, capsys):
    ref = tmp_path / "reference.h"
    ref.write_text(HEADER, encoding="utf-8")
    monkeypatch.setattr(lab, "HEADER", ref)
    path = tmp_path / "candidate.h"
    monkeypatch.setattr(lab, "observe", lambda _: observed())
    args = ["private.app", "--header", str(path)]
    assert lab.main(args) == 0
    result = capsys.readouterr().out
    assert json.loads(result)["header_available"] and "private.app" not in result
    assert path.read_bytes() == generate(LATER).encode()
    path.write_text("preserve")
    assert lab.main(args) == 2
    assert path.read_text() == "preserve"
    monkeypatch.setattr(lab, "observe", lambda _: replace(observed(), engine_sha256="c" * 64))
    assert lab.main(args) == 1
    assert path.read_text() == "preserve"


@pytest.mark.parametrize("case", ["success", "bad-input", "interrupted", "moved", "missing", "changed-header"])
def test_lab_receipt_requires_current_inputs_and_completed_tests(tmp_path, monkeypatch, case):
    ref = tmp_path / "ref.h"
    ref.write_text(HEADER, encoding="utf-8")
    monkeypatch.setattr(lab, "HEADER", ref)
    monkeypatch.setattr(lab.sys, "platform", "darwin")
    directory = tmp_path / "rehearsal"
    current = observed()
    if case == "bad-input":
        current = replace(current, engine_sha256="b" * 64)
    monkeypatch.setattr(lab, "observe", lambda _: current)
    calls = []

    def run(command, **kwargs):
        nonlocal current
        assert kwargs["check"]
        calls.append(command[0])
        if command[0] == "ctest":
            if case == "interrupted":
                raise lab.subprocess.CalledProcessError(1, "ctest")
            if case == "moved":
                current = observed(ORIGINAL)
            if case == "changed-header":
                (directory / "fl_profile_generated.h").write_text("unexpected")
            if case != "missing":
                (directory / "build").mkdir()
                (directory / "build/FL MCP Bridge_x64.dylib").write_bytes(b"fixture")

    monkeypatch.setattr(lab.subprocess, "run", run)
    code = lab.main(["private.app", "--lab", str(directory)])
    assert calls == ([] if case == "bad-input" else ["cmake", "cmake", "ctest"])
    receipt = directory / "receipt.json"
    if case == "success":
        assert code == 0
        assert json.loads(receipt.read_text())["lab"]["live_test"] == "pending"
        assert lab.main(["private.app", "--lab", str(directory)]) == 2
    else:
        assert code == 2 and not receipt.exists()
