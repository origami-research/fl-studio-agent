"""The device plan says which MCP clients pin an engine that the Bridge it installs cannot serve.
conftest.py points every client settings file at a disposable folder."""

from __future__ import annotations

import hashlib
import json
import logging
import tomllib

import pytest
from test_install_bridge import desktop_mac, fl, mac_release  # noqa: F401

from fl_mcp import __version__
from fl_mcp.fl import install

PY = ["--python", "3.12"]
OLD, NEW = "0.1.52", __version__
SECRET = "s3cr3t-token"


def uvx(*args, command="uvx"):
    return {"command": command, "args": [*PY, *args]}


def specs():
    return {spec.label: spec for spec in install.mcp_client_configs()}


def write(label, servers=None, *, text=None, document=None):
    spec = specs()[label]
    if text is None:
        if spec.fmt == "toml":
            text = "".join(
                f"[mcp_servers.{json.dumps(name)}]\n"
                + "".join(f"{key} = {install._toml_value(value)}\n" for key, value in entry.items())
                for name, entry in servers.items()
            )
            tomllib.loads(text)
        else:
            text = json.dumps(document if document is not None else {spec.root_key: servers})
    spec.path.parent.mkdir(parents=True, exist_ok=True)
    spec.path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return spec.path


@pytest.fixture
def plan(desktop_mac, mac_release, tmp_path, capsys):  # noqa: F811
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    for name, data in mac_release.files.items():
        (bundle / name).write_bytes(data)

    def run():
        install.main(["--json", "--plan-devices", "--bundle", str(bundle)])
        return json.loads(capsys.readouterr().out)

    return run


def found(report):
    engines = report["client_engines"]
    assert set(engines) == {"status", "engine_version", "clients"}
    assert engines["status"] == "OK" and engines["engine_version"] == __version__
    return [(c["app"], c["engine"], c["pin"]) for c in engines["clients"]]


CASES = {
    "exact": (uvx(f"fl-studio-agent=={OLD}"), "incompatible", "==0.1.52"),
    "exact, @ form": (uvx(f"fl-studio-agent@{OLD}"), "incompatible", "==0.1.52"),
    "exact, --from": (uvx("--from", f"fl-studio-agent=={OLD}", "fl-studio-agent"), "incompatible", "==0.1.52"),
    "exact, --from=@": (uvx(f"--from=fl-studio-agent@{OLD}", "fl-studio-agent"), "incompatible", "==0.1.52"),
    "full path to uvx": (uvx("fl-studio-agent==0.1.51", command="/opt/homebrew/bin/uvx"), "incompatible", "==0.1.51"),
    "Windows uvx": (uvx("fl-studio-agent==0.1.51", command=r"C:\Users\me\.local\bin\uvx.EXE"), "incompatible", "==0.1.51"),
    "uv tool run": ({"command": "uv", "args": ["tool", "run", *PY, f"fl-studio-agent=={OLD}"]}, "incompatible", "==0.1.52"),
    "extras": (uvx(f"fl-studio-agent[x]=={OLD}"), "incompatible", "==0.1.52"),
    "extras, @ form": (uvx(f"fl-studio-agent[x]@{OLD}"), "incompatible", "==0.1.52"),
    "spelling": (uvx("FL_Studio.Agent == v0.1.52"), "incompatible", "==0.1.52"),
    "range below": (uvx("--from", "fl-studio-agent>=0.1.50,<0.1.53", "fl-studio-agent"), "incompatible", "<0.1.53,>=0.1.50"),
    "compatible release below": (uvx("fl-studio-agent~=0.0.1"), "incompatible", "~=0.0.1"),
    "wildcard below": (uvx("fl-studio-agent==0.0.*"), "incompatible", "==0.0.*"),
    "exact current": (uvx(f"fl-studio-agent=={NEW}"), "compatible", f"=={NEW}"),
    "open range": (uvx("--from", "fl-studio-agent>=0.1.50", "fl-studio-agent"), "compatible", ">=0.1.50"),
    "compatible release": (uvx("fl-studio-agent~=0.1.50"), "compatible", "~=0.1.50"),
    "as setup writes it": (uvx("fl-studio-agent"), "unpinned", None),
    "@latest": (uvx("fl-studio-agent@latest"), "unpinned", None),
    "other options": (uvx("--with", "numpy==1.0", "--refresh", "fl-studio-agent"), "unpinned", None),
    "newer": (uvx("fl-studio-agent==99.0"), "unknown", None),
    "newer range": (uvx("fl-studio-agent>=99"), "unknown", None),
    "prerelease": (uvx("fl-studio-agent==0.1.52rc1"), "unknown", None),
    "local version": (uvx(f"fl-studio-agent=={OLD}+{SECRET.replace('-', '.')}"), "unknown", None),
    "excludes only": (uvx(f"fl-studio-agent!={NEW}"), "unknown", None),
    "arbitrary equality": (uvx(f"fl-studio-agent==={SECRET}"), "unknown", None),
    "wrapper script": ({"command": "/Users/me/bin/start-fl.sh", "args": []}, "unknown", None),
    "installed command": ({"command": "/Users/me/.local/bin/fl-studio-agent", "args": []}, "unknown", None),
    "Git address": (uvx("--from", "git+https://example.invalid/fl.git@v0.1.52", "fl-studio-agent"), "unknown", None),
    "address form": (uvx("fl-studio-agent@git+https://example.invalid/fl.git"), "unknown", None),
    "local folder": ({"command": "uv", "args": ["run", "--directory", "/Users/me/fl", "fl-studio-agent"]}, "unknown", None),
    "a version in other text": ({"command": f"/Users/me/fl-studio-agent=={OLD}/run.sh", "args": []}, "unknown", None),
    "shell": ({"command": "cmd", "args": ["/c", f"uvx fl-studio-agent=={OLD}"]}, "unknown", None),
    "another index": (uvx("--index-url", "https://example.invalid", f"fl-studio-agent=={OLD}"), "unknown", None),
    "constraints": (uvx("--constraints", "c.txt", "fl-studio-agent"), "unknown", None),
    "second rule": (uvx("--with", f"fl-studio-agent=={OLD}", "fl-studio-agent"), "unknown", None),
    "no command": ({"url": "https://example.invalid/mcp"}, "unknown", None),
    "not an entry": ("fl-studio-agent==0.1.52", "unknown", None),
}


@pytest.mark.parametrize("case", CASES)
def test_each_way_of_starting_the_engine(plan, case):
    entry, engine, pin = CASES[case]
    write("Cursor", {install.MCP_SERVER_KEY: entry})

    assert found(plan()) == [("Cursor", engine, pin)]


def test_no_settings_and_no_registration_give_no_entry(plan):
    assert found(plan()) == []
    write("Cursor", {"files": {"command": "npx", "args": ["server-fs"]},
                     "search": {"command": "npx", "args": ["find", "fl-studio-agent"]},
                     "other": uvx("another-package==1.0")})
    write("Claude Code", document={"numStartups": 1})
    write("Codex", text="")

    assert found(plan()) == []


def test_every_app_and_every_registration_is_listed_and_nothing_is_changed(plan):
    old = uvx(f"fl-studio-agent=={OLD}")
    paths = [
        write("Claude Desktop", {install.MCP_SERVER_KEY: old}),
        write("Claude Code", document={
            "mcpServers": {install.MCP_SERVER_KEY: uvx("fl-studio-agent")},
            "projects": {"/Users/me/beat": {"mcpServers": {"beat": old}}, "/Users/me/other": {"mcpServers": {}}},
        }),
        write("Codex", {install.MCP_SERVER_KEY: old}),
        write("Antigravity", {"mine": uvx("fl-studio-agent@latest")}),
        write("OpenCode", {install.MCP_SERVER_KEY: {"type": "local", "command": ["uvx", f"fl-studio-agent=={OLD}"]}}),
        write("Cursor", {install.MCP_SERVER_KEY: old, "second": uvx(f"fl-studio-agent=={NEW}"),
                         "third": {"command": "/x/fl-studio-agent"}}),
        write("VS Code", {"mine": old}),
        write("Windsurf", {install.MCP_SERVER_KEY: old}),
    ]
    before = [(path.read_bytes(), path.stat().st_mtime_ns, sorted(path.parent.iterdir())) for path in paths]

    old_pin = ("incompatible", "==0.1.52")
    assert found(plan()) == [
        ("Claude Desktop", *old_pin),
        ("Claude Code", "unpinned", None), ("Claude Code", *old_pin),
        ("Codex", *old_pin),
        ("Antigravity", "unpinned", None),
        ("OpenCode", *old_pin),
        ("Cursor", *old_pin), ("Cursor", "compatible", f"=={NEW}"), ("Cursor", "unknown", None),
        ("VS Code", *old_pin),
        ("Windsurf", *old_pin),
    ]
    assert [(path.read_bytes(), path.stat().st_mtime_ns, sorted(path.parent.iterdir())) for path in paths] == before


def test_opencode_v2_shape(plan):
    write("OpenCode", {"servers": {"mine": {"type": "local", "command": ["uvx", f"fl-studio-agent=={OLD}"]}}})

    assert found(plan()) == [("OpenCode", "incompatible", "==0.1.52")]


@pytest.mark.parametrize("label,text", [
    ("Cursor", "{not json " + SECRET),
    ("Cursor", b"\xff\xfe\x00" + SECRET.encode()),
    ("Cursor", "[]"),
    ("Cursor", '{"mcpServers": ["' + SECRET + '"]}'),
    ("Cursor", '{"mcpServers": null}'),
    ("Cursor", "[" * 200_000),
    ("Codex", "not = = toml " + SECRET),
    ("OpenCode", '{"mcp": {"servers": "' + SECRET + '"}}'),
])
def test_settings_that_cannot_be_read_are_unknown_and_never_fail_the_plan(plan, label, text):
    path = write(label, text=text)
    before = path.read_bytes()
    write("Windsurf", {install.MCP_SERVER_KEY: uvx(f"fl-studio-agent=={OLD}")})

    report = plan()

    assert found(report) == [(label, "unknown", None), ("Windsurf", "incompatible", "==0.1.52")]
    assert report["controller_plan"]["status"] == "OK" and path.read_bytes() == before
    assert SECRET not in json.dumps(report)


@pytest.mark.parametrize("kind", ["folder", "no permission"])
def test_a_settings_path_that_cannot_be_opened_is_unknown(plan, kind):
    path = specs()["Cursor"].path
    if kind == "folder":
        path.mkdir(parents=True)
    else:
        write("Cursor", {})
        path.chmod(0)
    try:
        assert found(plan()) == [("Cursor", "unknown", None)]
    finally:
        path.chmod(0o700)


def test_the_plan_carries_no_settings_text(plan, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    entry = {**uvx(f"fl-studio-agent=={OLD}", command=f"/Users/{SECRET}/uvx"), "env": {"API_KEY": SECRET}}
    write("Cursor", {SECRET: entry, install.MCP_SERVER_KEY: {"command": f"/{SECRET}/run.sh", "env": {"K": SECRET}}})

    report = plan()

    assert [engine for _, engine, _ in found(report)] == ["incompatible", "unknown"]
    assert SECRET not in json.dumps(report) and SECRET not in caplog.text + capsys.readouterr().err


def test_clients_are_read_before_the_plan_writes(plan, monkeypatch):
    path = write("Cursor", {install.MCP_SERVER_KEY: uvx(f"fl-studio-agent=={OLD}")})
    retired = install.piano_roll_scripts_dir() / install.RETIRED_SCRIPT
    retired.write_bytes(b"ours")
    monkeypatch.setattr(install, "RETIRED_SCRIPT_SHA256", hashlib.sha256(b"ours").hexdigest())
    remove = install.remove_retired_script

    def remove_then_change_the_settings():
        path.write_text("{}")  # a reader that runs after the first write sees no pin
        return remove()

    monkeypatch.setattr(install, "remove_retired_script", remove_then_change_the_settings)

    assert found(plan()) == [("Cursor", "incompatible", "==0.1.52")]
    assert not retired.exists()
