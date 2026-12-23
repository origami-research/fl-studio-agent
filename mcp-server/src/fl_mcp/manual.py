"""The model's manual, generated: the run tool's description and docs/sdk-reference.md.

The SDK's docstrings (sdk.py, theory.py, schemas.Note) and the guides' front matter
(guides/) are the only source. This module only arranges them: the run description is
run's own contract plus a one-line index per SDK area and the guide index, short enough
that no client cuts it (Claude Code cuts a tool description loaded upfront at 4,096
characters); the reference page is every member's signature and full docstring, the
same text ``help()`` shows in run.

Regenerate the page with ``uv run python -m fl_mcp.manual > ../docs/sdk-reference.md``
from mcp-server/; a test fails when the checked-in page or contract is stale.
"""

from __future__ import annotations

import inspect
import re
from typing import Any, get_args

from pydantic import BaseModel

from fl_mcp import contract, guides, sampling, schemas, sdk, theory
from fl_mcp.contract import FLLicense
from fl_mcp.kernel.cell import new_namespace
from fl_mcp.kernel.display import MAX_IMAGES
from fl_mcp.schemas import Note

# Claude Code's limit on a tool description loaded upfront and on server instructions.
DESCRIPTION_MAX_CHARS = 4_096

# Which area each SDK member is listed under, in the order the model meets them. A test
# fails when a public member of FL, Pattern, Track, Channel, MixerTrack, Effect or theory is missing here, so a new
# method cannot be left out of the index.
AREAS: dict[str, tuple[str, ...]] = {
    "Read": ("fl.scene", "fl.tempo", "fl.channels", "fl.mixer", "fl.playlist", "fl.patterns"),
    "Notes": (
        "fl.pattern", "Pattern.notes", "Pattern.edit", "Pattern.midi", "Pattern.track", "Track.write", "Track.notes",
        "Track.clear", "Note",
        "theory.chord", "theory.scale", "theory.drums", "theory.transpose", "theory.quantize",
    ),
    "Sound": (
        "fl.sounds", "fl.search_sfx", "fl.audition", "fl.separate", "fl.channel", "Channels.add", "Channel.load",
        "Channel.presets", "Channel.set_preset", "Channel.params", "Channel.set_param",
    ),
    "Sample": (
        "fl.sample", "Sample.profile", "Sample.notes", "Sample.groove", "Sample.chop", "Sample.edit",
        "fl.preview_samples", "fl.replace_samples", "fl.collect_samples", "fl.open_bank",
    ),
    "Mix": (
        "Channel.set_levels", "Channel.route", "MixerTrack.set_levels", "MixerTrack.send", "MixerTrack.effect",
        "Effect.params", "Effect.set_param",
    ),
    "Song": (
        "fl.set_tempo", "fl.new_pattern", "Pattern.rename", "Pattern.clear", "Pattern.place", "Playlist.place",
        "fl.arrange", "Arrangement.sections", "Arrangement.midi", "Arrangement.place", "Pattern.automate",
    ),
    "Hear": ("fl.meters", "fl.render", "fl.read_wav", "fl.listen", "fl.analyze", "fl.compare", "fl.level_match", "fl.match_reference", "fl.duck"),
    "Project": ("fl.attach_project", "fl.save", "fl.undo", "fl.draft"),
    "Guides": ("fl.guide",),
}

# Members only a licensed FL can use: a trial FL cannot save. The run description lists
# them only for a session on a licensed FL; the reference page and help() keep them.
LICENSED_ONLY = frozenset({"fl.save"})

# What each prefix in AREAS names, and how the model writes it in a cell.
_OWNERS: dict[str, tuple[Any, str]] = {
    "fl": (sdk.FL, "fl"),
    "Arrangement": (sdk.Arrangement, "plan"),
    "Sample": (sdk.Sample, "sample"),
    "Track": (sdk.Track, "track"),
    "Pattern": (sdk.Pattern, "pattern"),
    "Channel": (sdk.Channel, "channel"),
    "Channels": (sdk.Channels, "fl.channels"),
    "Playlist": (sdk.Playlist, "fl.playlist"),
    "MixerTrack": (sdk.MixerTrack, "mixer[n]"),
    "Effect": (sdk.Effect, "effect"),
    "theory": (theory, "theory"),
}


def member(entry: str) -> Any:
    """The object an AREAS entry names."""
    if entry == "Note":
        return Note
    owner, _, name = entry.partition(".")
    return inspect.getattr_static(_OWNERS[owner][0], name)


def signature(entry: str, full: bool = True) -> str:
    """How the model calls it, ``fl.render(output, *, bars=None, ...)``, and a property
    bare. Not ``full``: the required arguments only, and "..." when there are more."""
    owner, _, name = entry.partition(".")
    if entry == "Note":
        shown = "Note"
        params = [
            inspect.Parameter(field_name, inspect.Parameter.POSITIONAL_OR_KEYWORD,
                              default=inspect.Parameter.empty if field.is_required() else field.default,
                              annotation=field.annotation.__name__)
            for field_name, field in Note.model_fields.items()
        ]
    else:
        obj = member(entry)
        shown = f"{_OWNERS[owner][1]}.{name}"
        if isinstance(obj, property):
            returned = inspect.signature(obj.fget).return_annotation
            return f"{shown}: {returned}" if full else shown
        params = [p for p in inspect.signature(obj).parameters.values() if p.name != "self"]
    if full:
        return f"{shown}({', '.join(_parameters(params))}){_returns(entry)}"
    required = [p.replace(annotation=p.empty) for p in params if p.default is p.empty]
    more = ["..."] if len(required) < len(params) else []
    return f"{shown}({', '.join(_parameters(required) + more)})"


def _parameters(params: list[inspect.Parameter]) -> list[str]:
    """Each argument as the source writes it: ``bars: int | None = None``, with ``*`` before
    the keyword-only ones."""
    parts: list[str] = []
    for param in params:
        if param.kind is param.KEYWORD_ONLY and "*" not in parts:
            parts.append("*")
        if param.annotation is param.empty:
            parts.append(param.name if param.default is param.empty else f"{param.name}={param.default!r}")
            continue
        text = f"{param.name}: {param.annotation}"
        parts.append(text if param.default is param.empty else f"{text} = {param.default!r}")
    return parts


def _returns(entry: str) -> str:
    if entry == "Note":
        return ""
    returned = inspect.signature(member(entry)).return_annotation
    return "" if returned is inspect.Signature.empty else f" -> {returned}"


def sdk_index(fl_license: FLLicense) -> str:
    """One line per area: the call of every member in it that this FL can use."""
    usable = {
        area: [e for e in entries if fl_license is FLLicense.LICENSED or e not in LICENSED_ONLY]
        for area, entries in AREAS.items()
    }
    width = max(len(area) for area in usable)
    return "\n".join(
        f"  {area.ljust(width)}  " + " ".join(_short(entry) for entry in entries)
        for area, entries in usable.items()
        if entries
    )


# What run is, true with or without an FL session and on every host; the fields are the
# run's own values (create_server fills them from the host), so no number here can drift.
KERNEL = """Run Python. Variables and imports persist. The last expression is shown.
Pre-bound: {prebound}.
{session}
Working directory: session workspace{confined}.
Supports open(), subprocess, `!cmd`, `%pip install` and internet access.
Installed: {installed}.
Returns {{outcome, stdout, result | traceback, actions, images}}.
outcome is ok, error, interrupted (hit its {budget:g} s limit, variables kept) or kernel_lost (variables lost).
Images: display(...), a final figure or PIL image, or open figures (at most {images} per call)."""

CONFINED = ", the only place your code can write"

# The packages KERNEL names: each is a dependency of the engine (tests/test_model_text.py).
INSTALLED = ("numpy", "scipy", "soundfile", "librosa", "matplotlib", "pyloudnorm", "mido", "music21", "Pillow")

# With an FL session: what fl adds to a call, and facts about the session the model cannot
# guess. Nothing about how to work: the brief and the model own the musical choices and the
# workflow (owner, 2026-11-15).
PATTERN_EXAMPLE = """p = fl.pattern(1)
# p.notes() is a dict[int, list[Note]] keyed by occupied channel index.
with p.edit() as rolls:  # same shape, writes changes on normal exit
    print(rolls)  # compact counts, MIDI key and velocity ranges per channel
    for channel, notes in rolls.items():
        for n in notes: n.velocity *= 0.9
print(p.notes())  # read back"""

SESSION = f"""{PATTERN_EXAMPLE}
t = p.track(0)  # t.notes() reads. t.write(notes) adds. t.write(notes, mode="replace") replaces.
Note takes MIDI key, start and length in beats, velocity and pan in 0..1. New notes reset fine pitch.
p.midi("loop.mid") exports occupied channels as tracks, rereads and verifies all events and tempo.
print(fl.scene()) summarizes the song. fl.channels, fl.patterns and fl.tempo are values.
fl.meters() takes seconds. Renders run in real time. One mix returns a path.
actions lists changes even on error. FL calls can be refused near the time limit."""

NO_SESSION = (
    "This kernel has no FL Studio session. You can use fl.guide(), fl.search_sfx() "
    "for online effects, and fl.read_wav(), fl.sample(), fl.preview_samples(), "
    "fl.collect_samples(samples), fl.open_bank(), fl.analyze(), fl.compare(), "
    "fl.level_match(), fl.match_reference() and fl.duck() "
    "on workspace files. Live calls and library access are unavailable. The actions list stays empty."
)

GUIDES = 'Optional examples via fl.guide("{first}").'


def tool_description(*, fl_license: FLLicense | None, confined: bool, run_budget: float) -> str:
    """The run tool's description, all of it generated: the kernel (``confined`` and
    ``run_budget`` are this host's), then with an FL session (``fl_license`` is that FL's;
    None: no session) the session facts and the index of what that FL can use, and in both
    cases the guide index."""
    found = guides.load()
    # Some clients forward just the first paragraph. Keep the SDK and guides in it.
    if fl_license is not None:
        fl_doc = " ".join(inspect.getdoc(sdk.FL).split())
        session = (
            f"{SESSION}\n"
            f"fl: {fl_doc} Use help(fl.render) for arguments, results and limits.\n{sdk_index(fl_license)}"
        )
    else:
        session = NO_SESSION
    kernel = KERNEL.format(
        session=session, confined=CONFINED if confined else "", installed=", ".join(INSTALLED), budget=run_budget,
        images=MAX_IMAGES, prebound=", ".join(name for name in new_namespace(None) if not name.startswith("_")),
    )
    guide_lines = "\n".join(f"  {line}" for line in guides.index(found).splitlines())
    return f"{kernel}\n{GUIDES.format(first=found[0].name)}\n{guide_lines}"


def reference_markdown() -> str:
    """docs/sdk-reference.md: every member's signature and docstring, by area, and the guides."""
    out = [
        "# SDK reference",
        "",
        "<!-- Generated by fl_mcp/manual.py from the SDK's docstrings; do not edit. Regenerate:",
        "     uv run python -m fl_mcp.manual > ../docs/sdk-reference.md (from mcp-server/) -->",
        "",
        "The `fl` object in the `run` tool is the live FL Studio session.",
        "In `run`, `help(fl.render)` shows the same text as each entry below.",
        "",
        inspect.getdoc(sdk.FL) or "",
    ]
    for area, entries in AREAS.items():
        out += ["", f"## {area}"]
        for entry in entries:
            out += ["", f"### `{signature(entry)}`", "", _doc(entry)]
    out += ["", "## What the calls return"]
    for shape in _shapes():
        own = inspect.cleandoc(shape.__dict__.get("__doc__") or "")
        out += ["", f"### `{shape.__name__}`", *(["", own] if own else [])]
        if issubclass(shape, BaseModel):
            fields = ", ".join(f"{name}: {_type_name(f.annotation)}" for name, f in shape.model_fields.items())
            out += ["", f"Fields: {fields}."]
    out += ["", "## Guides", "", "`fl.guide(name)` prints one in `run`.", ""]
    out += [
        f"- [`{g.name}`](../mcp-server/src/fl_mcp/guides/{g.name}.md): {g.description}" for g in guides.load()
    ]
    return "\n".join(out) + "\n"


def _shapes() -> list[type]:
    """The types the SDK's calls return (its own classes and models), and the models
    inside them, in the order met."""
    found: list[type] = []
    pending = [signature(entry) for entries in AREAS.values() for entry in entries]
    while pending:
        for name in re.findall(r"\b[A-Z]\w+", pending.pop(0)):
            shape = next((getattr(m, name) for m in (sdk, schemas, contract, sampling) if hasattr(m, name)), None)
            ours = isinstance(shape, type) and (issubclass(shape, BaseModel) or shape.__module__ in (sdk.__name__, sampling.__name__))
            if ours and shape not in (Note, sdk.FL, *found):
                found.append(shape)
                if issubclass(shape, BaseModel):
                    pending += [_type_name(f.annotation) for f in shape.model_fields.values()]
                # A list of the SDK's own (Channels is a list[Channel]) documents its items too.
                pending += [_type_name(a) for base in getattr(shape, "__orig_bases__", ()) for a in get_args(base)]
    return found


def _type_name(annotation: Any) -> str:
    if isinstance(annotation, type):
        return annotation.__name__
    return re.sub(r"\b(?:typing|pathlib|fl_mcp)(?:\.\w+)*\.", "", str(annotation))


def _short(entry: str) -> str:
    """An index entry: the call without fl's prefix or optional arguments (``render(output, ...)``)."""
    return signature(entry, full=False).removeprefix("fl.")


def _doc(entry: str) -> str:
    obj = member(entry)
    doc = inspect.getdoc(obj.fget if isinstance(obj, property) else obj) or ""
    return doc


def main() -> None:
    print(reference_markdown(), end="")


if __name__ == "__main__":
    main()
