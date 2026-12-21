"""The kernel wire: newline-delimited JSON between the MCP server and its kernel.

The kernel runs model code, so the server treats everything it sends as
untrusted data: messages are JSON validated against these models (never
pickle), and a session call may only name a method in ``SESSION_METHODS``,
with arguments validated against ``FLSession``'s own signature. The same
signature types both directions, so there is one schema for the RPC and it
cannot drift from the session it fronts.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from pathlib import Path
from typing import IO, Annotated, Any, Literal, get_args, get_type_hints

from pydantic import BaseModel, Field, TypeAdapter, ValidationError, create_model

from fl_mcp import errors
from fl_mcp.contract import RunResult
from fl_mcp.errors import ErrorCategory, ToolError
from fl_mcp.kernel.display import MAX_CLIPS, MAX_IMAGES, AudioClip, ShownImage
from fl_mcp.schemas import LocalAudioPath
from fl_mcp.session import FLSession

# The FLSession surface that sdk.FL and sdk.Track call; a test pins it to sdk.py.
SessionMethod = Literal[
    "add_channel",
    "audition",
    "automate",
    "channel_names",
    "check",
    "check_placement",
    "clear_pattern",
    "effect",
    "effect_params",
    "live_channels",
    "load_audio",
    "load_sound",
    "mixer_track_count",
    "mixer_tracks",
    "new_pattern",
    "pattern",
    "patterns",
    "place",
    "place_audio",
    "place_sound",
    "playlist",
    "plugin_params",
    "presets",
    "read_notes",
    "rename_pattern",
    "render_stems",
    "render_wav",
    "route_channel",
    "sample_references",
    "save_project",
    "scene_rolls",
    "scene_summary",
    "separate",
    "set_channel_levels",
    "set_effect_param",
    "set_mixer_levels",
    "set_plugin_param",
    "set_preset",
    "set_send",
    "set_tempo",
    "sound_file",
    "sounds",
    "tempo",
    "undo",
    "undo_mark",
    "write_notes",
]
SESSION_METHODS = frozenset(get_args(SessionMethod))
# The longest message the server reads from a kernel, into memory: a longer line is an
# attack or a runaway print, never a legitimate SDK call or cell result, and kills the kernel.
MAX_MESSAGE_BYTES = 64 << 20
# The largest audio file one call carries: base64 makes it a third larger, and the rest of
# the message is a few hundred bytes.
MAX_AUDIO_BYTES = (MAX_MESSAGE_BYTES - (1 << 20)) * 3 // 4


class WireError(BaseModel):
    category: ErrorCategory
    message: str
    fix: str
    retryable: bool = False
    candidates: list[str] | None = None

    @classmethod
    def from_tool_error(cls, exc: ToolError) -> WireError:
        return cls(
            category=exc.category,
            message=exc.message,
            fix=exc.fix,
            retryable=exc.retryable,
            candidates=exc.candidates,
        )

    def to_tool_error(self) -> ToolError:
        return ToolError(
            self.category, self.message, self.fix, retryable=self.retryable, candidates=self.candidates
        )


# -- server -> kernel ---------------------------------------------------------


class Exec(BaseModel):
    op: Literal["exec"] = "exec"
    code: str


class Interrupt(BaseModel):
    op: Literal["interrupt"] = "interrupt"


class Reply(BaseModel):
    op: Literal["reply"] = "reply"
    id: int
    value: Any = None
    error: WireError | None = None


# -- kernel -> server ---------------------------------------------------------


class BoundaryProbe(BaseModel):
    """What the kernel could reach that its OS boundary must deny (kernel.probe)."""

    canary_readable: bool
    outside_writable: bool
    home_readable: bool
    imds_reachable: bool
    loopback_reachable: bool

    @property
    def breached(self) -> bool:
        return any(self.model_dump().values())


class Ready(BaseModel):
    op: Literal["ready"] = "ready"
    pid: int
    probe: BoundaryProbe | None = None


class Call(BaseModel):
    op: Literal["call"] = "call"
    # Pairs the reply with its call: an interrupt can abandon a call mid-wait,
    # and its late reply must not answer the next one.
    id: int = 0
    method: SessionMethod
    args: dict[str, Any] = Field(default_factory=dict)


class Done(BaseModel):
    op: Literal["done"] = "done"
    result: RunResult
    # Media are validated on arrival against the display caps:
    # a kernel that sends more, larger or malformed blocks is not trusted further.
    clips: list[AudioClip] = Field(default_factory=list, max_length=MAX_CLIPS)
    images: list[ShownImage] = Field(default_factory=list, max_length=MAX_IMAGES)
    dropped: int = Field(default=0, ge=0)

    @classmethod
    def of(cls, result: RunResult) -> Done:
        return cls(result=result, clips=result.clips, images=result.shown, dropped=result.dropped)

    def run_result(self) -> RunResult:
        """Derive all media labels on the server from validated blocks."""
        return self.result.with_media(self.images, self.dropped, self.clips)


ToKernel = Annotated[Exec | Interrupt | Reply, Field(discriminator="op")]
FromKernel = Annotated[Ready | Call | Done, Field(discriminator="op")]
_TO_KERNEL: TypeAdapter[Exec | Interrupt | Reply] = TypeAdapter(ToKernel)
_FROM_KERNEL: TypeAdapter[Ready | Call | Done] = TypeAdapter(FromKernel)


def encode(message: BaseModel) -> bytes:
    return message.model_dump_json().encode() + b"\n"


def send(stream: IO[bytes], message: BaseModel) -> None:
    stream.write(encode(message))
    stream.flush()


def parse_to_kernel(line: bytes) -> Exec | Interrupt | Reply:
    return _TO_KERNEL.validate_json(line)


def parse_from_kernel(line: bytes) -> Ready | Call | Done:
    return _FROM_KERNEL.validate_json(line)


# -- the FLSession call codec ---------------------------------------------------


@functools.cache
def _schema(method: str) -> tuple[inspect.Signature, type[BaseModel], type[BaseModel]]:
    """Argument and return models built from FLSession's own annotations."""
    function = getattr(FLSession, method)
    hints = get_type_hints(function, include_extras=True)  # keeps a type's own codec (AudioBytes)
    signature = inspect.signature(function)
    fields: dict[str, Any] = {
        name: (hints[name], ... if param.default is inspect.Parameter.empty else param.default)
        for name, param in signature.parameters.items()
        if name != "self"
    }
    args_model = create_model(f"{method}_args", **fields)
    result_model = create_model(f"{method}_result", value=(hints["return"], ...))
    return signature, args_model, result_model


def encode_call(method: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Call:
    """Kernel side: bind an SDK call's arguments by name and serialize them."""
    signature, args_model, _ = _schema(method)
    bound = signature.bind(None, *args, **kwargs).arguments
    del bound["self"]
    return Call.model_validate({"method": method, "args": args_model(**bound).model_dump(mode="json")})


def decode_call(
    call: Call,
    *,
    read_audio: Callable[[Path, str], bytes] | None = None,
) -> dict[str, Any]:
    """Server side: validate a call's arguments into the session's own types."""
    _, args_model, _ = _schema(call.method)
    try:
        decoded = dict(args_model.model_validate(call.args))
    except ValidationError as exc:
        raise errors.invalid_argument(f"fl ({call.method})", str(exc)) from exc
    for key, val in list(decoded.items()):
        if isinstance(val, LocalAudioPath):
            if read_audio is None:
                raise errors.invalid_argument(f"fl ({call.method})", "local audio paths require a kernel workspace")
            decoded[key] = read_audio(Path(val), f"fl ({call.method})")
    return decoded


def encode_result(method: str, value: Any) -> Any:
    return _schema(method)[2](value=value).model_dump(mode="json")["value"]


def decode_result(method: str, value: Any) -> Any:
    return _schema(method)[2].model_validate({"value": value}).value
