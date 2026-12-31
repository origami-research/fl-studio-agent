"""The checked-in contract is exactly what the engine publishes."""

from __future__ import annotations

import contextlib
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import get_type_hints

import anyio
from mcp.client._memory import InMemoryTransport
from mcp.client.session import ClientSession

from fl_mcp import contract, server
from fl_mcp.contract import BRIDGE_PORT_FILE, ENV_AGENT_PROJECT, ENV_SPOOL_ROOT, build_contract, contract_json
from fl_mcp.errors import ToolError
from fl_mcp.server import create_server, tool_definitions

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "contracts" / "fl-mcp.json"


def test_diagnostic_and_install_imports_do_not_load_the_mcp_server():
    probe = """
import sys
import fl_mcp.session, fl_mcp.fl.install
assert 'mcp.server' not in sys.modules
"""
    subprocess.run([sys.executable, "-c", probe], check=True)


def test_only_a_source_checkout_uses_git_for_provenance(tmp_path, monkeypatch):
    monkeypatch.setattr(contract, "__version__", "1.0.0")
    (tmp_path / ".git").touch()  # Worktrees use a file here.
    calls = []

    def git(argv, *, cwd, **kwargs):
        calls.append((argv[1], cwd))
        return "abc123\n"

    monkeypatch.setattr(subprocess, "check_output", git)
    monkeypatch.setattr(contract, "__file__", str(tmp_path / "lib/site-packages/fl_mcp/contract.py"))
    assert contract.build_version() == "1.0.0"
    assert calls == []
    monkeypatch.setattr(contract, "__file__", str(tmp_path / "mcp-server/src/fl_mcp/contract.py"))
    assert contract.build_version() == "1.0.0+abc123"
    assert calls == [("show", tmp_path.resolve()), ("log", tmp_path.resolve())]


def test_checked_in_contract_is_current():
    checked_in = json.loads(CONTRACT_PATH.read_text())
    generated = build_contract()
    assert checked_in == generated, (
        "contract changed, regenerate and bump: uv run fl-mcp-contract > ../contracts/fl-mcp.json"
    )


def test_desktop_install_contract_matches_the_exact_shipped_controller():
    from fl_mcp.controller_version import (
        CONTROLLER_BUILD,
        CONTROLLER_PROTOCOL_VERSION,
        computed_build,
        controller_script_bytes,
    )

    # FL runs the script it loaded until it restarts: the same id on changed bytes hides that it is the old one.
    assert computed_build() == CONTROLLER_BUILD, "From mcp-server, run uv run python -m fl_mcp.controller_version."
    script = controller_script_bytes()
    assert script.splitlines().count(f'SCRIPT_VER = "{CONTROLLER_PROTOCOL_VERSION}"'.encode()) == 1
    assert build_contract()["desktop"] == {
        "protocol": 1,
        "controller_version": CONTROLLER_PROTOCOL_VERSION,
        "controller_sha256": hashlib.sha256(script).hexdigest(),
    }


def test_contract_configuration_vocabulary_is_centralized():
    contract = contract_json()
    assert ENV_SPOOL_ROOT in contract
    assert ENV_AGENT_PROJECT in contract
    assert BRIDGE_PORT_FILE in contract
    assert "FLMCP_UDP_PORT" not in contract


def test_live_tool_schemas_match_the_published_contract():
    published = {tool["name"]: tool["outputSchema"] for tool in build_contract()["tools"]}
    live = anyio.run(create_server().list_tools)

    assert {tool.name: tool.model_dump(by_alias=True)["outputSchema"] for tool in live} == published


def test_tool_output_schemas_are_their_flat_success_models():
    """Errors use MCP isError results, so successful tool schemas never wrap a union."""
    published = {tool["name"]: tool["outputSchema"] for tool in build_contract()["tools"]}

    for fn in tool_definitions():
        success_model = get_type_hints(fn)["return"]
        expected = success_model.model_json_schema()
        actual = published[fn.__name__]
        assert actual.get("properties", {}) == expected.get("properties", {}), fn.__name__
        assert "result" not in actual.get("properties", {}) or "result" in success_model.model_fields


def test_tool_error_reaches_an_mcp_client_as_parseable_is_error(monkeypatch):
    """An anticipated engine failure remains structured after the MCP boundary."""

    class FailingKernel:
        checkpoint = require_saved = None

        def serve(self, app):
            pass

        def run(self, code, *, hold, song):
            raise ToolError("operation_unsafe", "FL is busy", "retry", retryable=True)

    @contextlib.asynccontextmanager
    async def fake_lifespan(_mcp_server, **_options):
        yield {"kernel": FailingKernel()}

    monkeypatch.setattr(server, "lifespan", fake_lifespan)

    async def call() -> None:
        async with InMemoryTransport(create_server()) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            result = await client.call_tool("run", {"code": "fl.meters()"})

        assert result.is_error
        assert json.loads(result.content[0].text) == {
            "status": "error",
            "error": "operation_unsafe",
            "message": "FL is busy",
            "fix": "retry",
            "retryable": True,
            "candidates": None,
        }

    anyio.run(call)


def test_unexpected_tool_error_reaches_an_mcp_client_as_structured_internal_error(monkeypatch):
    """The SDK must never replace an engine exception with plain-text isError content."""

    class FailingKernel:
        checkpoint = require_saved = None

        def serve(self, app):
            pass

        def run(self, code, *, hold, song):
            raise RuntimeError("run exploded")

    @contextlib.asynccontextmanager
    async def fake_lifespan(_mcp_server, **_options):
        yield {"kernel": FailingKernel()}

    monkeypatch.setattr(server, "lifespan", fake_lifespan)

    async def call() -> None:
        async with InMemoryTransport(create_server()) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            result = await client.call_tool("run", {"code": "1"})

        assert result.is_error
        payload = json.loads(result.content[0].text)
        assert payload["error"] == "internal_error"
        assert payload["message"] == "run exploded"
        assert payload["fix"] == "Report this; the engine kept running."
        assert payload["retryable"] is False

    anyio.run(call)


def test_tools_list_validates_through_the_mcp_layer_and_every_output_schema_is_an_object(monkeypatch):
    """The SDK validates its own tools/list result; a root-level union schema made
    that fail (INTERNAL_ERROR "Handler returned an invalid result"), so no client
    could list tools. Drive tools/list through a real client to guard it."""

    @contextlib.asynccontextmanager
    async def fake_lifespan(_mcp_server, **_options):
        yield {}

    monkeypatch.setattr(server, "lifespan", fake_lifespan)

    async def call():
        async with InMemoryTransport(create_server()) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            return await client.list_tools()

    listed = anyio.run(call)
    tools = {tool.name: tool.model_dump(by_alias=True) for tool in listed.tools}
    assert set(tools) == {"run"}  # the one tool (owner's decision 2026-11-03)
    for name, tool in tools.items():
        schema = tool["outputSchema"]
        assert schema.get("type") == "object", (
            f"{name}: output schema must be an object, got {schema.get('type')!r}"
        )
        assert "properties" in schema, f"{name}: output schema has no properties"
