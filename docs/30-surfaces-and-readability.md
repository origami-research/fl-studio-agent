# Surfaces and readability

This is the readability contract for the generic pipelines in [docs/29](29-generic-pipelines.md). The navigable map is [docs/READING_GUIDE.md](READING_GUIDE.md).

## Rule

To understand a capability, read exactly two things:

1. The feature file: its module in `fl_mcp/session/` or, for file-backed capabilities, `flpkit/formats/<capability>.py`.
2. The one pipeline it flows through: codec, transport, discovery, reverse, or provenance.

If a feature needs a third explanatory file or a special-case branch, fix the pipeline or the feature shape.

## Surface 1: Format / codec

```python
class Format(Protocol):
    name: str
    event_id: int
    def locate(self, stream: memoryview, target: Target) -> SpliceSite: ...
    def encode(self, data: Sequence[Any], ppq: int) -> bytes: ...
    def decode(self, blob: bytes, ppq: int) -> list[Any]: ...
    def verify(self, sent: Sequence[Any], readback: Sequence[Any]) -> None: ...

def read(path: Path, fmt: Format, target: Target) -> list[Any]: ...
def patch(path: Path, fmt: Format, target: Target, data: Sequence[Any], mode: Mode) -> list[Any]: ...
```

## Surface 2: Carrier / transport

```python
class Carrier(Protocol):
    def send(self, cmd: Command) -> None: ...
    def await_response(self, cmd_id: int, timeout: float) -> Response: ...
    def is_live(self) -> bool: ...

class Transport:
    def send(self, op: str, **args) -> Command: ...  # what edits nothing
    def await_response(self, cmd: Command, timeout: float) -> Response: ...
    def offer(self, cmd: Command) -> str: ...  # an edit, for the controller script's turn
```

## Surface 3: Live note writes

`NoteWriter.write` in `fl_mcp/session/notes.py` is the one path for notes in the open song ([docs/27 §1](27-shared-surfaces.md#1-note-writer)). It writes through the Bridge or refuses.

## Surface 4: Discovery pass

```python
class Pass(Protocol):
    name: str
    def commands(self, profile: CapabilityProfile) -> list[Command]: ...
    def fold(self, responses: list[Response], profile: CapabilityProfile) -> CapabilityProfile: ...

def discover(passes: Sequence[Pass], transport: Transport, profile: CapabilityProfile) -> CapabilityProfile: ...
```

## Surface 5: Profile and provenance

```python
@dataclass(frozen=True)
class CapabilityProfile:
    ...

@dataclass(frozen=True)
class CapabilityTag:
    capability: str
    status: Literal["live", "byte", "oracle", "planned"]
    verified_fl: str | None
    evidence: str
    def stale(self, current_fl: str) -> bool: ...
```

## Example trace

Playlist write is a file-backed capability. `flpkit/formats/playlist.py` describes the playlist bytes and verifier. It only patches files FL does not have open, through `codec.patch`. No capability-specific writer is allowed outside that path.
