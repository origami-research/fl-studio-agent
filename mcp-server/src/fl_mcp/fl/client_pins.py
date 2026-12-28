"""Which engine version each MCP client's settings ask for. Reads only.

A client pinned below BRIDGE_PROTO_SINCE keeps starting an engine that cannot work with the Bridge
this setup installs. The result holds app names, verdicts and version rules parsed as versions:
never a path, command, server name or any other settings text.
"""

from __future__ import annotations

import re
import stat
from collections.abc import Iterator

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from fl_mcp import __version__
from fl_mcp.schemas import BRIDGE_PROTO_SINCE

from . import install

PACKAGE = "fl-studio-agent"
# `uvx` options that do not change which engine version runs. Anything else (another index,
# constraints, --offline, --exclude-newer) leaves the version unknown.
_UVX_FLAGS = frozenset({
    "-q", "--quiet", "-v", "--verbose", "-n", "--no-cache", "--refresh", "--reinstall", "-U", "--upgrade",
    "--isolated", "--no-config", "--no-progress", "--native-tls", "--managed-python", "--no-managed-python",
    "--no-python-downloads",
})
_UVX_VALUES = frozenset({
    "-p", "--python", "--python-preference", "--from", "-w", "--with", "--refresh-package",
    "--reinstall-package", "--cache-dir", "--color", "--directory", "--link-mode",
})
# Programs whose arguments can clearly name the package although the version cannot be told.
_LAUNCHERS = frozenset({"uv", "uvx", "pipx", "cmd", "sh", "bash", "zsh", "powershell", "pwsh"})


def _program(command: str) -> str:
    return re.split(r"[\\/]", command)[-1].lower().removesuffix(".exe")


def _requirement(text: str) -> tuple[bool, SpecifierSet | None]:
    """Whether ``text`` asks for the engine package, and its version rule (None: cannot be told)."""
    # uv's own tool form, name[extras]@version, is not PEP 508, where @ starts an address.
    at = re.fullmatch(r"\s*([A-Za-z0-9._-]+)(?:\[[^\]]*\])?@\s*([^\s/:]+)\s*", text)
    if at:
        if canonicalize_name(at[1]) != PACKAGE:
            return False, None
        if at[2] == "latest":
            return True, SpecifierSet()
        try:
            return True, SpecifierSet(f"=={Version(at[2])}")
        except ValueError:
            return True, None
    try:
        requirement = Requirement(text)
    except InvalidRequirement:
        return False, None
    if canonicalize_name(requirement.name) != PACKAGE:
        return False, None
    return True, None if requirement.url or requirement.marker else requirement.specifier


def _uvx(args: list[str]) -> tuple[bool, SpecifierSet | None] | None:
    """Read ``uvx [options] package``. None: an option here means the package cannot be told."""
    source, others, rest = None, [], list(args)
    while rest and rest[0].startswith("-"):
        option, joined, value = rest.pop(0).partition("=")
        if option in _UVX_VALUES and (joined or rest):
            value = value if joined else rest.pop(0)
            if option == "--from":
                source = value
            elif option in ("-w", "--with"):
                others.append(value)
        elif option not in _UVX_FLAGS or joined:
            return None
    if not rest:
        return None
    named, rule = _requirement(rest[0] if source is None else source)
    # `--from <address or folder> fl-studio-agent` names the engine but not its version.
    named = named or (source is not None and rest[0] == PACKAGE)
    if any(_requirement(other)[0] for other in others):
        rule = None
    return named, rule


def _registration(entry: object) -> tuple[bool, SpecifierSet | None]:
    """Whether a server entry's command names the engine package, and the version rule it gives."""
    if not isinstance(entry, dict):
        return False, None
    command, args = entry.get("command"), entry.get("args", [])
    # OpenCode writes the program and its arguments as one list.
    words = command if isinstance(command, list) else [command, *args] if isinstance(args, list) else [command]
    if not words or not all(isinstance(word, str) for word in words):
        return False, None
    program, rest = _program(words[0]), words[1:]
    if program == PACKAGE:
        return True, None
    if program == "uvx" or (program == "uv" and rest[:2] == ["tool", "run"]):
        read = _uvx(rest if program == "uvx" else rest[2:])
        if read is not None:
            return read
    named = program in _LAUNCHERS and any(_requirement(part)[0] for word in rest for part in word.split())
    return named, None


def _verdict(rule: SpecifierSet | None) -> tuple[str, str | None]:
    """(engine, pin) for a version rule."""
    if rule is None:
        return "unknown", None
    if not list(rule):
        return "unpinned", None
    since, clauses, older = Version(BRIDGE_PROTO_SINCE), [], False
    for clause in rule:
        operator, text = clause.operator, clause.version
        wildcard = text.endswith(".*")
        if operator == "===":
            return "unknown", None
        version = Version(text.removesuffix(".*"))
        if version.is_prerelease or version.local:
            return "unknown", None
        clauses.append(f"{operator}{version}{'.*' if wildcard else ''}")
        # Does this clause alone keep every version it allows below `since`?
        if operator == "~=" or wildcard:
            prefix = version.release[:-1] if operator == "~=" else version.release
            older |= operator in ("~=", "==") and prefix < since.release[: len(prefix)]
        else:
            older |= (operator == "<" and version <= since) or (operator in ("<=", "==") and version < since)
    pin = ",".join(sorted(clauses))
    if rule.contains(__version__, prereleases=True):
        return "compatible", pin
    return ("incompatible", pin) if older else ("unknown", None)


def _rules(spec: install.McpClientSpec) -> Iterator[SpecifierSet | None]:
    """The version rule of every engine registration in one client's settings file."""
    try:
        info = spec.path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Not a settings file")
    _, doc = install._read_client_config(spec)
    maps = [install._client_servers(spec, doc)[2]]
    # Claude Code also keeps one project's own servers in the same file.
    projects = doc.get("projects") if spec.label == "Claude Code" else None
    if isinstance(projects, dict):
        maps += [p["mcpServers"] for p in projects.values() if isinstance(p, dict) and isinstance(p.get("mcpServers"), dict)]
    for servers in maps:
        for name, entry in servers.items():
            named, rule = _registration(entry)
            # Setup's own name is the engine's whatever starts it; any other name must name the package.
            if named or name == install.MCP_SERVER_KEY:
                yield rule


def client_engines() -> dict:
    """The device plan's ``client_engines``. Never fails: settings that cannot be read are unknown."""
    clients = []
    for spec in install.mcp_client_configs():
        try:
            found = [_verdict(rule) for rule in _rules(spec)]
        except (OSError, ValueError, RecursionError):
            found = [("unknown", None)]  # the cause can quote a path or the file's text, so it goes nowhere
        clients += [{"app": spec.label, "engine": engine, "pin": pin} for engine, pin in found]
    return {"status": "OK", "engine_version": __version__, "clients": clients}
