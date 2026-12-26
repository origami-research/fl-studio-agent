"""Only structured release identities may claim packaged profile coverage."""

import hashlib
import json
from unittest.mock import Mock

import pytest
from fl_re import release_watch as watch


def entry(os, version):
    return {
        "@type": "SoftwareApplication",
        "@id": f"https://www.image-line.com/#fl-studio-{os.lower()}",
        "operatingSystem": f"{os} or later",
        "softwareVersion": version,
        "downloadUrl": "https://example.invalid/installer",
    }


MAC = entry("macOS", "26.2.2.5735")
WINDOWS = entry("Windows", "26.1.6.5639")


def page(*entries):
    graph = {"@graph": [{"@id": "other", "softwareVersion": "99.1.0"}, *entries]}
    return f'<script type="application/ld+json">{json.dumps(graph)}</script>Version 26.2.2.5735'


def test_checks_packaged_profiles_only_and_never_follows_installer_links(monkeypatch, capsys):
    connection = Mock()
    monkeypatch.setattr(watch, "HTTPSConnection", connection)
    response = connection.return_value.getresponse.return_value
    response.status = 200
    response.headers.get_content_type.return_value = "text/html"
    response.read.return_value = page(WINDOWS, MAC).encode()
    monkeypatch.setenv("FLMCP_PROFILE", "/must-never-be-read")
    assert watch.main() == 0
    assert capsys.readouterr().out.count("profile found") == 2
    connection.assert_called_once()
    assert connection.call_args.args == ("www.image-line.com",)
    connection.return_value.request.assert_called_once()
    assert connection.return_value.request.call_args.args == ("GET", "/fl-studio/download")


@pytest.mark.parametrize("status", [200, 302, 503])
def test_fetch_rejects_non_html_redirects_and_server_errors(monkeypatch, status):
    connection = Mock()
    monkeypatch.setattr(watch, "HTTPSConnection", connection)
    response = connection.return_value.getresponse.return_value
    response.status = status
    response.headers.get_content_type.return_value = "application/octet-stream"
    assert watch.main() == 2
    response.read.assert_not_called()


def test_distinguishes_unprofiled_release_from_feed_failure(monkeypatch, capsys):
    # Same version and build as Mac, but no such Windows profile.
    monkeypatch.setattr(watch, "fetch_page", lambda: page(MAC, entry("Windows", "26.2.2.5735")))
    assert watch.main() == 1
    report = capsys.readouterr().out
    assert "macOS FL 26.2.2 build 5735 (arm64) profile found" in report
    assert "Windows FL 26.2.2 build 5735 (x86_64) needs verification" in report
    monkeypatch.setattr(watch, "fetch_page", Mock(side_effect=TimeoutError))
    assert watch.main() == 2
    assert not capsys.readouterr().out


@pytest.mark.parametrize("html", [
    page(WINDOWS),
    page(WINDOWS, MAC, MAC),
    page(WINDOWS, MAC | {"operatingSystem": "Windows"}),
    page(WINDOWS, MAC | {"softwareVersion": "26.2.2"}),
    '<script type="application/ld+json">{</script>',
])
def test_incomplete_feed_cannot_claim_coverage(monkeypatch, capsys, html):
    monkeypatch.setattr(watch, "fetch_page", lambda: html)
    assert watch.main() == 2
    assert not capsys.readouterr().out


@pytest.mark.parametrize("version", ["26.2.2.05735", "026.2.2.5735", "26.2.2.0", "26.2.2.4294967296", "20000000000.1.0.11"])
def test_noncanonical_version_cannot_create_a_request(monkeypatch, tmp_path, version):
    monkeypatch.setattr(watch, "fetch_page", lambda: page(WINDOWS, entry("macOS", version)))
    assert watch.main(["--requests", str(tmp_path / "out")]) == 2
    assert not list(tmp_path.iterdir())


def test_duplicate_version_key_cannot_hide_a_new_release(monkeypatch):
    html = page(MAC, WINDOWS).replace(
        '"softwareVersion": "26.1.6.5639"', '"softwareVersion":"26.9.0.8888","softwareVersion":"26.1.6.5639"'
    )
    monkeypatch.setattr(watch, "fetch_page", lambda: html)
    assert watch.main() == 2


@pytest.mark.parametrize("variant", ["label", "binary", "mac_binary", "malformed"])
def test_unusable_catalog_cannot_be_covered(monkeypatch, capsys, variant):
    catalog = watch.packaged_profiles()
    windows = next(doc for doc in catalog.values() if doc["meta"]["os"] == "Windows")
    if variant == "mac_binary":
        mac = next(doc for doc in catalog.values() if doc["meta"]["fl_build"] == 5735)
        catalog["copy.json"] = mac | {"meta": mac["meta"] | {"fl_build": 9999}}
    elif variant == "malformed":
        windows["meta"]["launcher_sha256"] = ""
    else:
        other = {"fl_build": 9999} if variant == "binary" else {"launcher_sha256": "a" * 64}
        catalog["copy.json"] = windows | {"meta": windows["meta"] | other}
    monkeypatch.setattr(watch, "packaged_profiles", lambda: catalog)
    monkeypatch.setattr(watch, "fetch_page", lambda: page(WINDOWS, MAC))
    assert watch.main() == 2
    assert not capsys.readouterr().out


def test_uncovered_requests_are_stable_and_exclude_publisher_links(monkeypatch, tmp_path):
    monkeypatch.setattr(watch, "fetch_page", lambda: page(entry("Windows", "26.3.0.7001"), MAC))
    out = tmp_path / "pending"
    assert watch.main(["--requests", str(out)]) == 1
    (request,) = out.iterdir()
    assert request.name == "Windows-x86_64-26.3.0.7001.json"
    assert "example.invalid" not in request.read_text()
    original = request.read_bytes()
    assert watch.main(["--requests", str(out)]) == 2
    assert request.read_bytes() == original
    monkeypatch.setattr(watch, "fetch_page", lambda: page(WINDOWS, MAC))
    clear = tmp_path / "covered"
    assert watch.main(["--requests", str(clear)]) == 0
    assert not list(clear.iterdir())


def test_review_matches_installation_independently_and_never_produces_a_header(monkeypatch, tmp_path, capsys):
    from fl_re import compatibility
    from fl_re.observe import Observation

    html = page(WINDOWS, entry("macOS", "26.4.0.7000"))
    monkeypatch.setattr(watch, "fetch_page", lambda: html)
    out = tmp_path / "pending"
    assert watch.main(["--requests", str(out)]) == 1
    capsys.readouterr()
    (request,) = out.iterdir()
    args = ["--review", str(request), "private.app"]
    monkeypatch.setattr(watch, "fetch_page", Mock(side_effect=AssertionError))
    wrong = Observation(watch.FLBuild("26.4.0", 7000, "x86_64", "Windows"), "a" * 64, None, None)
    monkeypatch.setattr(compatibility, "observe", lambda _: wrong)
    assert watch.main(args) == 2
    assert not capsys.readouterr().out
    candidate = Observation(watch.FLBuild("26.4.0", 7000, "arm64"), "a" * 64, None, None)
    monkeypatch.setattr(compatibility, "observe", lambda _: candidate)
    assert watch.main(args) == 1
    report = json.loads(capsys.readouterr().out)
    assert not report["header_available"] and report["catalog"] == "unknown"
    assert report["observation"]["engine_sha256"] == "a" * 64
    assert report["request"] == json.loads(request.read_text())
    monkeypatch.setattr(compatibility, "observe", Mock(side_effect=AssertionError))
    data = json.loads(request.read_text())
    request.write_text(" " * 4096 + json.dumps(data))
    assert watch.main(args) == 2
    for change in [
        {"schema": True},
        {"target_sha256": "0" * 64},
        {"version": "26.2.2"},
        {"build": True},
        {"source": "file:///tmp"},
        {"path": "/tmp"},
        {"page_sha256": None},
    ]:
        request.write_text(json.dumps(data | change))
        assert watch.main(args) == 2


def test_unknown_windows_bytes_cannot_borrow_the_feed_label(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(watch, "fetch_page", lambda: page(MAC, entry("Windows", "26.4.0.7000")))
    out = tmp_path / "requests"
    assert watch.main(["--requests", str(out)]) == 1
    capsys.readouterr()
    (request,) = out.iterdir()
    launcher = tmp_path / "FL64.exe"
    launcher.write_bytes(b"synthetic launcher")
    engine = tmp_path / "FLEngine_x64.dll"
    engine.write_bytes(b"unreviewed engine")
    monkeypatch.setattr(watch, "fetch_page", Mock(side_effect=AssertionError))
    assert watch.main(["--review", str(request), str(launcher)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert "request" not in report and report["action"] == "unverified"
    assert report["observation"]["build"] is None
    assert report["observation"]["launcher_sha256"] == hashlib.sha256(launcher.read_bytes()).hexdigest()
    assert report["observation"]["engine_sha256"] == hashlib.sha256(engine.read_bytes()).hexdigest()


def test_truncated_http_response_cannot_cover_both_targets(monkeypatch):
    response = Mock(status=200, length=500)
    response.headers.get_content_type.return_value = "text/html"
    response.read.return_value = page(WINDOWS, MAC).encode()
    connection = Mock()
    connection.return_value.getresponse.return_value = response
    monkeypatch.setattr(watch, "HTTPSConnection", connection)
    assert watch.main() == 2
