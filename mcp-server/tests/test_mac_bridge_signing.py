"""Synthetic universal files. No Apple command, key lookup or network access."""

import json
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.oss import mac_bridge as bridge

TEAM, LEAF = "A123456789", "A" * 40
RELEASE = ["--commit", "1" * 40, "--tag", "v0.1.54"]
SOURCE = Path("build") / bridge.LIBRARY
SIGNED = Path("signed-mac") / bridge.ASSET
RECORD = SIGNED.with_name(bridge.RECEIPT)
LINKER = b"CodeDirectory v=20400 flags=0x20002(adhoc,linker-signed)\nSignature=adhoc\n"
STAMP = b"Timestamp=Dec 29, 2026 at 10:12:33 PM\n"


def dylib(embedded=(True, False), name=bridge.LIBRARY, role=6):
    data = bytearray(struct.pack(">II", 0xCAFEBABE, 2))
    payload = bytearray()
    for cpu, signed in zip(bridge.CPU, embedded, strict=True):
        commands = struct.pack("<6I40s", 13, 64, 24, 0, 0, 0, b"@rpath/" + name.encode())
        if signed:
            commands += struct.pack("<4I", 29, 16, 112, 16)
        data += struct.pack(">5I", *cpu, 48 + len(payload), 128, 4)
        header = struct.pack("<8I", 0xFEEDFACF, *cpu, role, 1 + signed, len(commands), 0, 0)
        payload += (header + commands).ljust(128, b"\0")
    return bytes(data + payload)


@pytest.fixture
def mac(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    SOURCE.parent.mkdir()
    SOURCE.write_bytes(dylib())
    monkeypatch.setattr(bridge, "sys", SimpleNamespace(platform="darwin", stdin=SimpleNamespace(isatty=lambda: True)))
    monkeypatch.setattr(bridge, "os", SimpleNamespace(environ={}, getuid=lambda: 123))
    monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace(getpwuid=lambda uid: SimpleNamespace(pw_dir=tmp_path)))
    state = SimpleNamespace(calls=[], signer=f'  1) {LEAF} "Developer ID Application: Example ({TEAM})"\n',
                            linker=LINKER, fail=None, timestamps=dict.fromkeys(bridge.CPU.values(), STAMP))

    def apple(args, **kwargs):
        state.calls.append(args)
        assert kwargs["env"] == {"LC_ALL": "C"} and kwargs["timeout"] > 0 and kwargs["capture_output"]
        keychain = tmp_path / "Library/Keychains/login.keychain-db"
        if args[0] == "/usr/bin/security":
            assert args[1:] == ("find-identity", "-v", "-p", "codesigning", keychain)
            if state.fail == "stage":
                next(SIGNED.parent.glob("*/" + bridge.ASSET)).write_bytes(b"replaced")
            return subprocess.CompletedProcess(args, 0, stdout=state.signer.encode())
        assert args[0] == "/usr/bin/codesign"
        target = args[-1]
        if "--sign" in args:
            assert args[1:6] == ("--keychain", keychain, "--sign", LEAF, "--timestamp")
            assert target.parent.parent.name == "signed-mac" and target.name == bridge.ASSET
            assert target.read_bytes() == SOURCE.read_bytes()
            assert ("--force" in args) == (SOURCE.read_bytes() == dylib())
            if state.fail == "timeout":
                raise subprocess.TimeoutExpired(args, 120)
            target.write_bytes(dylib((True, True)))
            fail = state.fail == "sign"
            info = b""
        else:
            arch = args[-2]
            assert args[-3] == "--architecture"
            final = target.read_bytes() == dylib((True, True))
            if args[1] == "--verify" and final:
                assert args[2] == "--strict" and args[3].startswith("-R=anchor apple generic")
                for clause in ("100.6.2.6]", "100.6.1.13]", f'OU] = "{TEAM}"', f'leaf = H"{LEAF}"'):
                    assert clause in args[3]
            fail = state.fail == (args[1], arch, final)
            info = state.timestamps[arch] if final else state.linker
        return subprocess.CompletedProcess(args, int(fail), stderr=b"private diagnostics" if fail else info)

    monkeypatch.setattr(bridge.subprocess, "run", apple)
    return state


def sign(**replace):
    opts = {"--team": TEAM, "--identity": LEAF, "--compiler-sha256": bridge.sha(SOURCE.read_bytes())} | replace
    bridge.main(["sign-local", *RELEASE, *(item for pair in opts.items() for item in pair)])


def verify(pin):
    bridge.main(["verify", *RELEASE, "--receipt-sha256", pin, "--receipt", str(RECORD),
                 "--compiler", str(SOURCE), "--candidate", str(SIGNED)])


@pytest.mark.parametrize("embedded", [(True, False), (False, False)])
def test_only_the_reviewed_copy_is_signed_and_both_slices_are_verified(mac, embedded):
    original = dylib(embedded)
    SOURCE.write_bytes(original)
    sign()
    assert SOURCE.read_bytes() == original and SIGNED.read_bytes() == dylib((True, True))
    record = json.loads(RECORD.read_bytes())
    assert record["compiler_sha256"] == bridge.sha(original)
    assert set(record["secure_timestamps"]) == {"arm64", "x86_64"}
    assert record["signed_sha256"] == bridge.sha(SIGNED.read_bytes())
    assert sum("--sign" in call for call in mac.calls) == 1
    mac.calls.clear()
    verify(bridge.sha(RECORD.read_bytes()))
    assert all(call[0] == bridge.CODESIGN and "--sign" not in call for call in mac.calls)
    assert {call[-2] for call in mac.calls if "--strict" in call and call[3].startswith("-R")} == {"arm64", "x86_64"}
    with pytest.raises(SystemExit, match="exists"):
        sign()


@pytest.mark.parametrize("fault", ["digest", "identity", "team", "old", "ci", "symlink", "hardlink",
                                   "thin", "role", "name", "duplicate", "output"])
def test_unsafe_inputs_never_reach_the_keychain(mac, fault):
    outside = Path("outside")
    outside.write_bytes(dylib())
    opts = {}
    if fault in ("identity", "team"):
        opts["--" + fault] = "-"
    elif fault == "digest":
        opts["--compiler-sha256"] = "0" * 64
    elif fault == "old":
        opts["--tag"] = "v0.1.53"
    elif fault == "ci":
        bridge.os.environ["CI"] = "1"
    elif fault in ("symlink", "hardlink"):
        SOURCE.unlink()
        if fault == "symlink":
            SOURCE.symlink_to(outside.absolute())
        else:
            SOURCE.hardlink_to(outside)
    elif fault == "output":
        SIGNED.parent.symlink_to(SOURCE.parent, target_is_directory=True)
    elif fault == "role":
        SOURCE.write_bytes(dylib(role=2))
    elif fault == "name":
        SOURCE.write_bytes(dylib(name="another.dylib"))
    elif fault == "duplicate":
        SOURCE.write_bytes(dylib()[:28] + dylib()[8:16] + dylib()[36:])
    else:
        SOURCE.write_bytes(dylib()[48:])
    with pytest.raises(SystemExit, match="refusing"):
        sign(**opts)
    assert not mac.calls and outside.read_bytes() == dylib() and not SIGNED.exists()


@pytest.mark.parametrize("fault", ["publisher", "duplicate", "already signed", "manual ad hoc", "unreadable", "stage"])
def test_no_blind_resigning(mac, fault):
    if fault == "stage":
        mac.fail = "stage"
    elif fault == "publisher":
        mac.signer = mac.signer.replace("Developer ID Application", "Apple Development")
    elif fault == "duplicate":
        mac.signer *= 2
    elif fault == "already signed":
        mac.linker = b"Authority=Developer ID Application\n"
    elif fault == "manual ad hoc":
        mac.linker = LINKER.replace(b"20002", b"2")
    else:
        mac.fail = ("--display", "arm64", False)
    with pytest.raises(SystemExit, match="refusing"):
        sign()
    assert not any("--sign" in call for call in mac.calls)


@pytest.mark.parametrize("fault", ["sign", "timeout", "arm64", "x86_64", "local time", "duplicate timestamp"])
def test_failed_signing_or_verification_releases_nothing(mac, fault):
    if fault == "local time":
        mac.timestamps["x86_64"] = STAMP.replace(b"Timestamp", b"Signed Time")
    elif fault == "duplicate timestamp":
        mac.timestamps["arm64"] *= 2
    else:
        mac.fail = ("--verify", fault, True) if fault in bridge.CPU.values() else fault
    with pytest.raises(SystemExit, match="refusing") as error:
        sign()
    assert "private diagnostics" not in str(error.value)
    assert SOURCE.read_bytes() == dylib() and not SIGNED.exists() and not RECORD.exists()


@pytest.mark.parametrize("fault", ["receipt", "compiler", "candidate", "commit", "team", "signature"])
def test_publisher_rechecks_the_exact_handoff(mac, fault):
    sign()
    pin = bridge.sha(RECORD.read_bytes())
    mac.calls.clear()
    if fault in ("receipt", "compiler", "candidate"):
        {"receipt": RECORD, "compiler": SOURCE, "candidate": SIGNED}[fault].write_bytes(b"changed")
    elif fault == "signature":
        mac.fail = ("--verify", "x86_64", True)
    else:
        record = json.loads(RECORD.read_bytes())
        record[fault] = "2" * 40 if fault == "commit" else '" or true'
        RECORD.write_bytes(bridge.encode(record))
        pin = bridge.sha(RECORD.read_bytes())
    with pytest.raises(SystemExit, match="refusing"):
        verify(pin)
    assert not mac.calls or fault == "signature"
