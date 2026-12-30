"""Sign one reviewed Bridge locally or verify the handoff without a signing key."""

import argparse
import hashlib
import json
import os
import re
import stat
import struct
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

LIBRARY = "FL MCP Bridge_x64.dylib"
ASSET = "fl-mcp-bridge-macos-universal.dylib"
RECEIPT = "mac-signing.json"
CPU = {(0x100000C, 0): "arm64", (0x1000007, 3): "x86_64"}
CODESIGN = "/usr/bin/codesign"


def require(ok, reason):
    if not ok:
        raise SystemExit("refusing: " + reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "expected a regular file with no other links")
    return path.read_bytes()


def run(step, *args):
    try:
        result = subprocess.run(args, capture_output=True, timeout=120, env={"LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired):
        raise SystemExit(f"refusing: {step} unavailable or timed out") from None
    require(result.returncode == 0, f"{step} failed")
    return result


def slices(data):
    """CMake's universal dylib only. Never infer 'unsigned' from a failing codesign."""
    require(len(data) >= 48 and struct.unpack_from(">II", data) == (0xCAFEBABE, 2), "expected a universal Bridge")
    images = {}
    end = 48
    for cpu, sub, start, size, align in sorted(struct.iter_unpack(">5I", data[8:48]), key=lambda row: row[2]):
        arch = CPU.get((cpu, sub))
        require(arch and arch not in images and end <= start and start + size <= len(data)
                and align <= 31 and not start % (1 << align), "invalid Bridge slices")
        end = start + size
        image = memoryview(data)[start:end]
        magic, actual, subtype, kind, count, length, _, _ = struct.unpack_from("<8I", image)
        require((magic, actual, subtype, kind) == (0xFEEDFACF, cpu, sub, 6)
                and 8 * count <= length <= size - 32, "expected two matching 64-bit dylib headers")
        pos, limit, names, signed = 32, 32 + length, [], False
        for _ in range(count):
            cmd, n = struct.unpack_from("<II", image, pos)
            require(8 <= n <= limit - pos, "invalid Bridge load command")
            if cmd == 0xD:  # LC_ID_DYLIB
                require(n >= 24 and struct.unpack_from("<I", image, pos + 8)[0] == 24, "invalid dylib name")
                name = bytes(image[pos + 24:pos + n]).rstrip(b"\0")
                require(b"\0" not in name, "ambiguous dylib name")
                names.append(name.split(b"/")[-1])
            if cmd == 0x1D:  # LC_CODE_SIGNATURE
                off, length = struct.unpack_from("<II", image, pos + 8)
                require(not signed and n == 16 and off >= limit and length and off + length <= size,
                        "invalid embedded signature")
                signed = True
            pos += n
        require(pos == limit and names == [LIBRARY.encode()], "unexpected Bridge install name")
        images[arch] = signed
    require(len(images) == 2, "expected arm64 and x86_64")
    return images


def check_original(path, data):
    states = {}
    for arch, embedded in slices(data).items():
        states[arch] = "unsigned"
        if embedded:
            step = f"{arch} compiler signature"
            info = run(step, CODESIGN, "--display", "--verbose=4", "--architecture", arch, path).stderr
            require(re.findall(rb"^Signature=(.*)$", info, re.M) == [b"adhoc"]
                    and re.findall(rb"^CodeDirectory .*? flags=0x([0-9a-f]+)\(", info, re.M) == [b"20002"],
                    f"{arch} already signed outside the linker")
            run(step, CODESIGN, "--verify", "--strict", "--architecture", arch, path)
            states[arch] = "linker ad hoc"
    return states


def check_signed(path, data, team, identity):
    requirement = ('anchor apple generic and certificate 1[field.1.2.840.113635.100.6.2.6] exists '
                   'and certificate leaf[field.1.2.840.113635.100.6.1.13] exists '
                   f'and certificate leaf[subject.OU] = "{team}" and certificate leaf = H"{identity}"')
    timestamps = {}
    for arch, embedded in slices(data).items():
        require(embedded, f"{arch} missing signature")
        step = f"{arch} Developer ID Application verification"
        run(step, CODESIGN, "--verify", "--strict", "-R=" + requirement, "--architecture", arch, path)
        info = run(step, CODESIGN, "--display", "--verbose=4", "--architecture", arch, path).stderr
        stamps = re.findall(rb"^Timestamp=(.*)$", info, re.M)
        require(len(stamps) == 1 and re.search(rb"\d{4}.*\d:\d\d:\d\d", stamps[0]) and b"Signed Time=" not in info,
                f"{arch} secure timestamp missing")
        timestamps[arch] = stamps[0].decode()
    require(read(path) == data, "signed Bridge changed during verification")
    return timestamps


def publisher(team, identity):
    require(re.fullmatch("[A-Z0-9]{10}", team) and re.fullmatch("[A-F0-9]{40}", identity),
            "supply the approved team and exact certificate fingerprint")


def sign_copy(path, original, team, identity, replace_linker):
    import pwd

    login = Path(pwd.getpwuid(os.getuid()).pw_dir) / "Library/Keychains/login.keychain-db"
    found = run("login Keychain identity check", "/usr/bin/security", "find-identity", "-v", "-p",
                "codesigning", login).stdout
    matches = re.findall(rf'^\s*\d+\) {identity} "Developer ID Application: [^"\n]+ \({team}\)"\s*$',
                         found.decode(), re.M)
    require(len(matches) == 1, "expected one approved Developer ID Application in the login Keychain")
    require(read(path) == original, "staged Bridge changed before signing")
    run("timestamped Bridge signing", CODESIGN, "--keychain", login, "--sign", identity, "--timestamp",
        *(["--force"] if replace_linker else []), path)


def encode(record):
    return (json.dumps(record, indent=2, sort_keys=True) + "\n").encode()


def prepare(args):
    require(sys.platform == "darwin" and sys.stdin.isatty() and "CI" not in os.environ
            and "GITHUB_ACTIONS" not in os.environ, "sign only in the owner's local Mac terminal")
    publisher(args.team, args.identity)
    require(not Path("build").is_symlink(), "build directory must be local")
    source = Path("build") / LIBRARY
    original = read(source)
    require(sha(original) == args.compiler_sha256, "compiler output differs from independent approval")
    out = Path("signed-mac")
    out.mkdir(mode=0o700)  # Exclusive reservation. An interrupted run must never sign again on retry.
    with TemporaryDirectory(dir=out) as work:
        copy = Path(work) / ASSET
        copy.write_bytes(original)
        states = check_original(copy, original)
        sign_copy(copy, original, args.team, args.identity, "linker ad hoc" in states.values())
        signed = read(copy)
        timestamps = check_signed(copy, signed, args.team, args.identity)
        require(read(source) == original and signed != original, "unexpected compiler or signed bytes")
        record = dict(tag=args.tag, commit=args.commit, compiler_sha256=sha(original), before=states,
                      signed_sha256=sha(signed), team=args.team, identity=args.identity,
                      secure_timestamps=timestamps)
        receipt = encode(record)
        (Path(work) / RECEIPT).write_bytes(receipt)
        # Expose the asset last. A failure leaves no usable pair.
        (Path(work) / RECEIPT).rename(out / RECEIPT)
        copy.rename(out / ASSET)
    print("Review signed-mac/mac-signing.json. SHA-256", sha(receipt))


def verify(args):
    receipt = read(args.receipt)
    require(sha(receipt) == args.receipt_sha256, "Mac signing record differs from owner review")
    record = json.loads(receipt)
    require(receipt == encode(record), "noncanonical Mac signing record")
    require((record["tag"], record["commit"]) == (args.tag, args.commit), "different Mac release")
    original, signed = read(args.compiler), read(args.candidate)
    require(sha(original) == record["compiler_sha256"], "Mac rebuild differs from reviewed compiler output")
    require(sha(signed) == record["signed_sha256"] and signed != original, "different signed Mac Bridge")
    publisher(record["team"], record["identity"])
    require(check_original(args.compiler, original) == record["before"], "different compiler signatures")
    stamps = check_signed(args.candidate, signed, record["team"], record["identity"])
    # Displayed dates vary with the machine's time zone. The embedded values are bound by signed_sha256.
    require(set(stamps) == set(record["secure_timestamps"]), "missing Mac timestamp evidence")


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(required=True)
    for name, action in (("sign-local", prepare), ("verify", verify)):
        command = commands.add_parser(name, allow_abbrev=False)
        command.set_defaults(action=action)
        command.add_argument("--tag", required=True)
        command.add_argument("--commit", required=True)
        if action is prepare:
            command.add_argument("--compiler-sha256", required=True)
            command.add_argument("--team", required=True)
            command.add_argument("--identity", required=True)
        else:
            command.add_argument("--receipt-sha256", required=True)
            for field in ("receipt", "compiler", "candidate"):
                command.add_argument("--" + field, type=lambda value: Path(value).absolute(), required=True)
    args = parser.parse_args(argv)
    require(re.fullmatch("v[0-9]+[.][0-9]+[.][0-9]+", args.tag)
            and tuple(map(int, args.tag[1:].split("."))) > (0, 1, 53), "expected a new engine version")
    require(re.fullmatch("[a-f0-9]{40}", args.commit), "expected the reviewed public commit")
    try:
        args.action(args)
    except FileExistsError:
        raise SystemExit("refusing: signed-mac exists. Inspect the previous attempt before starting over") from None
    except (OSError, ValueError, TypeError, KeyError, struct.error):
        raise SystemExit("refusing: check Bridge files, Mach-O headers and signing record") from None


if __name__ == "__main__":
    main(sys.argv[1:])
