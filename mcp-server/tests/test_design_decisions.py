"""docs/design-decisions.md: every decision names tests that exist, and the ones about what a model can reach hold."""

from __future__ import annotations

import ast
import contextlib
import json
import re
from functools import cache
from pathlib import Path

import anyio
import pytest
from mcp.client import Client

from fl_mcp import server

ROOT = Path(__file__).resolve().parents[2]
TESTS = Path(__file__).parent
RECORD = (ROOT / "docs" / "design-decisions.md").read_text(encoding="utf-8")
CODE = {"properties": {"code": {"title": "Code", "type": "string"}}, "required": ["code"], "title": "runArguments",
        "type": "object"}
NAMED_TEST = r"`(test_\w+\.py)::(test_\w+)`"
UNDO_COMMANDS = re.compile(r"undo(?:Up|Down|UpDown)\b|restoreUndo|setUndoHistory|FPT_Undo|general\.undo\b")


def accepted():
    section = RECORD.split("\n## Accepted\n")[1].split("\n## ")[0]
    return {part.partition("\n")[0]: part for part in section.split("\n### ")[1:]}


def test_every_decision_has_one_id_a_status_and_tests_that_exist():
    replaced = re.findall(r"^\| (ENGINE-[A-Z-]+) \|.*\| (ENGINE-[A-Z-]+) \|$", RECORD, re.MULTILINE)
    heads = re.findall(r"^### (.+)$", RECORD, re.MULTILINE)
    ids = heads + [old for old, _ in replaced]
    assert replaced and len(ids) == len(set(ids)) and all(re.fullmatch(r"ENGINE(-[A-Z]+)+", one) for one in ids)
    assert set(re.findall(r"\bENGINE(?:-[A-Z]+)+", RECORD)) == set(ids), "an ID nothing defines"
    assert {new for _, new in replaced} <= set(accepted()) == set(heads)
    for name, text in accepted().items():
        for part in ("Status:** owner, |Status:** engineering rule", "Decision:", "Why:", "Holds when:", "Tests:"):
            assert re.search(part.replace("**", r"\*\*"), text), f"{name}: {part}"
        assert re.search(NAMED_TEST, text.split("**Tests:**")[1]), name

    @cache
    def test_names(file):
        tree = ast.parse((TESTS / file).read_text(encoding="utf-8"), filename=file)
        return frozenset(node.name for node in tree.body if isinstance(node, ast.FunctionDef))

    for file, test in re.findall(NAMED_TEST, RECORD):
        assert test in test_names(file), f"{file}::{test}"


@pytest.mark.parametrize("workspace_only", [False, True])
def test_a_client_is_offered_run_and_nothing_else(monkeypatch, workspace_only):
    @contextlib.asynccontextmanager
    async def no_session(*_args, **_options):
        yield {}

    monkeypatch.setattr(server, "lifespan", no_session)

    async def ask():
        async with Client(server.create_server(workspace_only=workspace_only)) as client:
            return ((await client.list_tools()).tools, (await client.list_resources()).resources,
                    (await client.list_resource_templates()).resource_templates, (await client.list_prompts()).prompts)

    (run,), *others = anyio.run(ask)
    assert run.name == "run" and run.input_schema == CODE
    assert others == [[], [], []]
    for private in ("require_saved", "project_session", "saved_song"):  # a host's requests, not the model's
        assert private not in run.model_dump_json()


def test_nothing_in_the_engine_asks_fl_to_undo():
    sources = [path for folder, kinds in ((ROOT / "mcp-server" / "src", {".py"}), (ROOT / "native" / "bridge" / "src", {".cpp", ".h"}))
               for path in folder.rglob("*") if path.suffix in kinds]
    assert {"device_FLMCP.py", "bridge.cpp"} <= {path.name for path in sources}
    assert not [str(path) for path in sources if UNDO_COMMANDS.search(path.read_text(encoding="utf-8"))]


def test_no_text_offers_the_model_an_undo():
    contract = json.loads((ROOT / "contracts" / "fl-mcp.json").read_text(encoding="utf-8"))
    texts = {"contract": json.dumps([contract["tools"], contract["server"]]),
             "bundle": (ROOT / "mcpb" / "manifest.json").read_text(encoding="utf-8")}
    texts |= {path.name: path.read_text(encoding="utf-8")
              for path in (ROOT / "mcp-server" / "src" / "fl_mcp" / "guides").glob("*.md")}
    assert len(texts) > 2
    assert not [name for name, text in texts.items() if re.search(r"\bundo\b|\bdrafts?\b", text, re.IGNORECASE)]
