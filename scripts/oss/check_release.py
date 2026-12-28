"""Check the public downloads against the verified mirror. No publishing credentials required."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

ASSETS = (
    "fl-mcp-bridge-macos-universal.dylib",
    "fl-mcp-bridge-windows-x64.dll",
    "fl-studio-agent.mcpb",
    "BRIDGE-NOTICE.txt",
    "SOURCE_COMMIT",
)


def check_release(tag, commit, windows_bridge, mac_bridge):
    # SHA256SUMS was uploaded with the files, so it cannot say that they are the tested ones.
    tested = {"fl-mcp-bridge-macos-universal.dylib": ("Mac", mac_bridge),
              "fl-mcp-bridge-windows-x64.dll": ("Windows", windows_bridge)}

    # An authenticated gh download can read drafts and private repos that installers cannot.
    def download(name):
        url = f"https://github.com/origami-research/fl-studio-agent/releases/download/{tag}/{name}"
        data = subprocess.check_output([
            "curl", "-q", "-fsSL", "--proto", "=https", "--retry", "3", "--retry-all-errors",
            "--max-time", "60", url,
        ])
        if not data:
            raise SystemExit(f"empty release asset {name}")
        return data

    # Compute the complete manifest ourselves. A partial manifest can pass sha256sum -c.
    sums = []
    for name in ASSETS:
        data = download(name)
        if name == "SOURCE_COMMIT" and data != f"{commit}\n".encode():
            raise SystemExit(f"release {tag} was built from a different commit")
        digest = hashlib.sha256(data).hexdigest()
        if name in tested and digest != tested[name][1]:
            raise SystemExit(f"release {tag} has another {tested[name][0]} Bridge than the one tested; "
                             "stop before PyPI and release a new version from tested files")
        sums.append(f"{digest}  {name}")
    if sorted(download("SHA256SUMS").decode("ascii").splitlines()) != sorted(sums):
        raise SystemExit(f"release {tag} assets do not match SHA256SUMS")


def missing_files(wheel, sdist):
    expected = {"bdist_wheel": Path(wheel), "sdist": Path(sdist)}
    for item in json.load(sys.stdin)["urls"]:
        path = expected.pop(item["packagetype"], None)
        if (path is None or item["yanked"] or item["filename"] != path.name
                or item["digests"]["sha256"] != hashlib.sha256(path.read_bytes()).hexdigest()):
            raise SystemExit("PyPI file does not match this build or was yanked")
    print(" ".join(expected))


if __name__ == "__main__":
    {"release": check_release, "missing": missing_files}[sys.argv[1]](*sys.argv[2:])
