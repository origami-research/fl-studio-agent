"""Compare Image-Line release metadata with the installed wheel's profiles.

A notice is only a lab request. It cannot supply an installer, header or profile.
Exit 0 means label coverage, 1 means verification pending, 2 means a failed check.
"""

import argparse
import hashlib
import json
import re
import sys
from contextlib import closing
from dataclasses import asdict
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from pathlib import Path

from fl_mcp import __version__
from fl_mcp.controller_version import controller_script_bytes
from fl_mcp.profile import FLBuild, packaged_profiles, parse_profile, windows_pair_build

HOST = "www.image-line.com"
PAGE = "/fl-studio/download"
# Only the OS-specific SoftwareApplication records carry four-part versions.
TARGETS = {
    f"https://{HOST}/#fl-studio-macos": ("macOS", "arm64"),
    f"https://{HOST}/#fl-studio-windows": ("Windows", "x86_64"),
}


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return result


def _release(system: str, arch: str, version: str) -> FLBuild:
    if (system, arch) not in TARGETS.values() or not re.fullmatch(r"[1-9][0-9]{0,9}(?:\.(?:0|[1-9][0-9]{0,9})){3}", version):
        raise ValueError("Invalid release label")
    release, _, build = version.rpartition(".")
    if not 0 < int(build) <= 0xFFFFFFFF:
        raise ValueError("Invalid build number")
    return FLBuild(release, int(build), arch, system)


class ReleasePage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.structured = False
        self.builds: dict[str, FLBuild] = {}

    def handle_starttag(self, tag, attrs):
        self.structured = tag == "script" and dict(attrs).get("type") == "application/ld+json"

    def handle_endtag(self, tag):
        self.structured = False

    def close(self):
        super().close()
        if self.structured or self.builds.keys() != TARGETS.keys():
            raise ValueError("Incomplete macOS or Windows release metadata")

    def handle_data(self, data):
        if not self.structured:
            return
        document = json.loads(data, object_pairs_hook=_unique)
        if not isinstance(document, dict):
            return
        for row in document.get("@graph", []):
            key = row.get("@id") if isinstance(row, dict) else None
            if key not in TARGETS:
                continue
            system, arch = TARGETS[key]
            if (
                key in self.builds
                or row.get("@type") != "SoftwareApplication"
                or str(row.get("operatingSystem")).partition(" ")[0] != system
            ):
                raise ValueError(f"Invalid or duplicate {system} release metadata")
            self.builds[key] = _release(system, arch, row.get("softwareVersion"))


def fetch_page() -> str:
    # A single GET. Do not follow redirects or fetch links in the response.
    with closing(HTTPSConnection(HOST, timeout=5)) as client:
        client.request("GET", PAGE, headers={"Accept": "text/html", "Cache-Control": "no-cache"})
        response = client.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "text/html":
            raise ValueError(f"Expected the download page, received HTTP {response.status}")
        # The current page is ~690 kB. Refuse a payload outside a 1 MiB metadata budget.
        body = response.read(2**20 + 1)
        if len(body) > 2**20 or (isinstance(response.length, int) and response.length):
            raise ValueError("Oversized or truncated download page")
        return body.decode("utf-8")


def target_digest(packaged: dict) -> str:
    """Bind a request to this package version, controller and reviewed profiles."""
    document = {
        "version": __version__,
        "controller": hashlib.sha256(controller_script_bytes()).hexdigest(),
        "templates": packaged,
    }
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _digest(value: str) -> bool:
    return bool(re.fullmatch("[a-f0-9]{64}", value)) and value != "0" * 64


def _covered(build: FLBuild, catalog: dict) -> bool:
    labels = [parse_profile(doc).meta for doc in catalog.values()]
    matches = [meta for meta in labels if build.matches(meta)]
    if not matches:
        return False
    if len(matches) != 1:
        raise ValueError("Ambiguous catalog label")
    meta = matches[0]
    if not _digest(meta.engine_dylib_sha256):
        raise ValueError("Invalid engine digest")
    if build.system == "macOS" and (
        meta.launcher_sha256 is not None
        or sum(label.engine_dylib_sha256 == meta.engine_dylib_sha256 for label in labels) != 1
    ):
        raise ValueError("Ambiguous macOS engine")
    if build.system == "Windows" and (
        not _digest(meta.launcher_sha256)
        or windows_pair_build(meta.launcher_sha256, meta.engine_dylib_sha256, catalog) != build
    ):
        raise ValueError("Invalid Windows pair")
    return True


def _filename(build: FLBuild) -> str:
    return f"{build.system}-{build.arch}-{build.version}.{build.build}.json"


def _request(build: FLBuild, page_sha256: str, catalog: dict) -> dict:
    if not _digest(page_sha256):
        raise ValueError("Invalid source fingerprint")
    return {
        "schema": 1, "source": f"https://{HOST}{PAGE}", "page_sha256": page_sha256,
        "target_sha256": target_digest(catalog), **asdict(build),
    }


def _review(request: Path, app: Path, catalog: dict) -> int:
    from . import compatibility

    with request.open("rb") as stream:
        body = stream.read(4097)
    if len(body) > 4096:
        raise ValueError("Oversized request")
    data = json.loads(body.decode(), object_pairs_hook=_unique)
    build = _release(data["system"], data["arch"], f'{data["version"]}.{data["build"]}')
    if (
        type(data["schema"]) is not int or request.name != _filename(build)
        or data != _request(build, data["page_sha256"], catalog) or _covered(build, catalog)
    ):
        raise ValueError("Invalid or stale request")
    observed = compatibility.observe(app)
    if observed.build is None:
        # An unseen Windows pair has no trusted label. Preserve its independent
        # fingerprints, without attaching a release number from the notice.
        print(json.dumps({"schema": 1, "action": "unverified", "observation": observed.report()}, indent=2))
        return 2
    if observed.build != build:
        raise ValueError("Installation differs from requested release")
    report, _ = compatibility.plan(observed)
    if report["catalog"] != "unknown" or report["header_available"]:
        raise ValueError("Unexpected catalog decision")
    print(json.dumps(report | {"request": data}, indent=2, sort_keys=True))
    return 1


def main(argv=()) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--requests", type=Path, metavar="NEW_DIR", help="write uncovered labels for offline review")
    mode.add_argument("--review", nargs=2, type=Path, metavar=("REQUEST", "APP"), help="compare offline")
    args = parser.parse_args(argv)
    try:
        catalog = packaged_profiles()
        if args.review:
            return _review(*args.review, catalog)
        source = fetch_page()
        page = ReleasePage()
        page.feed(source)
        page.close()
        builds = [page.builds[key] for key in TARGETS]
        missing = [build for build in builds if not _covered(build, catalog)]
        if args.requests:
            args.requests.mkdir()
            digest = hashlib.sha256(source.encode()).hexdigest()
            for build in missing:
                path = args.requests / _filename(build)
                with path.open("x", encoding="utf-8") as stream:
                    json.dump(_request(build, digest, catalog), stream, sort_keys=True, indent=2)
                    stream.write("\n")
    except (HTTPException, OSError, TypeError, ValueError, KeyError, RecursionError, OverflowError) as error:
        # Do not echo untrusted data or local paths into the CI summary.
        check = "request, wheel and installation identity" if args.review else "feed, catalog and output directory"
        print(f"Release check failed ({type(error).__name__}). Verify {check}.", file=sys.stderr)
        return 2
    for build in builds:
        print(build.system, build.label(), "needs verification" if build in missing else "profile found")
    return int(bool(missing))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
