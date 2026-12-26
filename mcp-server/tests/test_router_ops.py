"""core/router.route over EVERY op kind through ONE table (docs/30 Surface 3),
plus the ops layer building correct Operations. No per-op branch anywhere: a
row is (spec, evidence, breaker verdict, expected lane); the rule under test
is the same for all of them."""

from types import SimpleNamespace

import pytest

from fl_mcp.core.router import (
    FILE_PROVIDES,
    Capability,
    CapabilityUnavailable,
    Operation,
    bridge_provides,
    route,
    satisfied,
)
from fl_mcp.ops import notes
from fl_mcp.schemas import Note, Target

# -- fakes: lanes are (name, served kinds, provides) - exactly the data a real
# lane binds.

BRIDGE_KINDS = frozenset({"write_notes", "clear_notes"})
FILE_KINDS = frozenset({"write_notes", "clear_notes"})


class FakeLane:
    def __init__(self, name, kinds, provides):
        self.name = name
        self._kinds = kinds
        self._provides = provides
        self.applied = []

    def can_serve(self, op, caps):
        return op.kind in self._kinds and satisfied(op.requires, self._provides(op, caps))

    def apply(self, op, data):
        self.applied.append((op, list(data)))
        return SimpleNamespace(backend=self.name)


def bridge_lane():
    return FakeLane("bridge", BRIDGE_KINDS, bridge_provides)


def file_lane():
    return FakeLane("project-write", FILE_KINDS, lambda op, caps: FILE_PROVIDES)


class FakeBreaker:
    """verdict None = the breaker must NOT be consulted for this row."""

    def __init__(self, verdict):
        self.verdict = verdict
        self.calls = 0

    def admit(self, heartbeat_at):
        assert self.verdict is not None, "breaker consulted for a lane not resting on live evidence"
        self.calls += 1
        return self.verdict


NO_TARGETING = SimpleNamespace(capabilities=SimpleNamespace(channel_targeting_live=False))
LIVE_TARGETING = SimpleNamespace(capabilities=SimpleNamespace(channel_targeting_live=True))


def caps(**overrides):
    base = {
        "bridge_live": True,
        "bridge_channel": 0,
        "bridge_heartbeat_at": 12345.0,
        "profile": NO_TARGETING,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


TARGET = Target(pattern=1, channel=0)


@pytest.mark.parametrize("kind", ["write_notes", "clear_notes", "set_levels", "set_mixer", "write_playlist"])
@pytest.mark.parametrize("available,expected", [((0, 1), 0), ((1,), 1), ((), None)])
def test_route_uses_the_first_serving_lane_for_any_kind(kind, available, expected):
    op = Operation(kind=kind, target=TARGET, requires=Capability(0))
    evidence, breaker = caps(), FakeBreaker(None)
    lanes = [
        FakeLane(name, {kind} if i in available else set(), lambda *_: FILE_PROVIDES)
        for i, name in enumerate(("bridge", "project-write"))
    ]
    if expected is None:
        with pytest.raises(CapabilityUnavailable):
            route(op, evidence, lanes, breaker)
    else:
        assert route(op, evidence, lanes, breaker) is lanes[expected]


# -- THE table: every op kind x evidence -> lane. expected None = no lane can
# serve (route raises). verdict None = the ping gate must never fire.

TABLE = [
    pytest.param(notes.WRITE, {}, True, "bridge", id="notes.write/full-evidence"),
    pytest.param(notes.WRITE, {}, False, "project-write", id="notes.write/breaker-refuses"),
    pytest.param(notes.WRITE, {"bridge_channel": 3}, None, "project-write", id="notes.write/chan-mismatch"),
    pytest.param(notes.WRITE, {"bridge_live": False}, None, "project-write", id="notes.write/bridge-down"),
    pytest.param(
        notes.WRITE,
        {"bridge_channel": None, "profile": LIVE_TARGETING},
        None,
        "project-write",
        id="notes.write/profile-needs-wire-readback",
    ),
    pytest.param(notes.CLEAR, {}, True, "bridge", id="notes.clear/full-evidence"),
    pytest.param(notes.CLEAR, {"bridge_live": False}, None, "project-write", id="notes.clear/bridge-down"),
]


@pytest.mark.parametrize("spec,overrides,verdict,expected", TABLE)
def test_route_picks_per_capability_and_evidence(spec, overrides, verdict, expected):
    lanes = [bridge_lane(), file_lane()]
    breaker = FakeBreaker(verdict)
    op = spec.at(TARGET)
    if expected is None:
        with pytest.raises(CapabilityUnavailable):
            route(op, caps(**overrides), lanes, breaker)
    else:
        assert route(op, caps(**overrides), lanes, breaker).name == expected


def test_route_pings_at_most_once_for_the_admitted_lane():
    breaker = FakeBreaker(True)
    route(notes.WRITE.at(TARGET), caps(), [bridge_lane(), file_lane()], breaker)
    assert breaker.calls == 1


# -- the ops layer builds correct Operations: one table, a recording lane, no
# branches. The recording lane serves unconditionally (so it is not
# live-contingent and the breaker must stay silent - FakeBreaker(None)).

NOTE = Note(key=60, start=0.0, length=1.0)

GLUE = [
    pytest.param(
        notes.write_notes,
        (Target(pattern=2, channel=1), [NOTE], "merge"),
        ("write_notes", Capability.TARGETED, Target(pattern=2, channel=1), "merge", [NOTE]),
        id="notes.write_notes",
    ),
    pytest.param(
        notes.clear_notes,
        (Target(pattern=2, channel=1),),
        ("clear_notes", Capability.TARGETED, Target(pattern=2, channel=1), "replace", []),
        id="notes.clear_notes",
    ),
]


@pytest.mark.parametrize("glue,args,expected", GLUE)
def test_ops_build_correct_operations(glue, args, expected):
    lane = FakeLane("recorder", {expected[0]}, lambda op, caps: op.requires)
    session = SimpleNamespace(caps=caps(), lanes=[lane], breaker=FakeBreaker(None))
    receipt = glue(session, *args)
    kind, requires, target, mode, data = expected
    (op, applied), = lane.applied
    assert (op.kind, op.requires, op.target, op.mode) == (kind, requires, target, mode)
    assert applied == data
    assert receipt.backend == "recorder"


ALL_SPECS = [notes.WRITE, notes.CLEAR]


def test_every_spec_carries_provenance():
    for spec in ALL_SPECS:
        assert spec.tag.capability, spec.kind
        assert spec.tag.status in {"live", "byte", "oracle", "planned"}, spec.kind
        assert spec.tag.evidence, spec.kind
        # G5 stale() semantics: verified-once means stale against another FL;
        # never-verified (planned) is not stale - it is simply unverified.
        assert spec.tag.stale("99.9.9") is (spec.tag.verified_fl is not None)
        if spec.tag.verified_fl is not None:
            assert spec.tag.stale(spec.tag.verified_fl) is False


def test_route_fits_the_real_session_evidence_and_breaker():
    """The Protocols are structural claims about session/detect's concrete
    types; this proves the manager's rewiring is purely mechanical."""
    from fl_mcp.session.detect import BridgeBreaker, Capabilities

    evidence = Capabilities(
        bridge_live=True,
        bridge_channel=0,
        profile=NO_TARGETING,
        bridge_heartbeat_at=12345.0,
    )
    breaker = BridgeBreaker(lambda: True)
    op = notes.WRITE.at(Target(pattern=1, channel=0), mode="merge")
    assert route(op, evidence, [bridge_lane(), file_lane()], breaker).name == "bridge"
