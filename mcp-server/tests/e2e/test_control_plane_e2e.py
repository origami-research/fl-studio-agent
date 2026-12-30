"""Closed-loop control-plane e2e against real FL (see conftest.live_fl).

Check the control plane against FL's own read-back.
Run: FL_E2E=1 uv run pytest tests/e2e -m e2e
"""

import pytest

from fl_mcp import errors, sdk
from fl_mcp.session.live import HISTORY

pytestmark = pytest.mark.e2e


def _ok(resp):
    assert resp.ok, f"control op failed: {resp.err}"
    return resp.ret


def test_hello_reports_fl_version(live_fl):
    hello = live_fl.hello
    assert hello["ppq"] > 0
    assert "v" in hello["fl_ver"].lower() or hello["fl_ver"]


def test_tempo_round_trips(live_fl):
    # setCurrentTempo is subject to FL's "unsafe at current time" guard right
    # after load; the 6s timeout lets the controller's OnIdle deferral land it.
    _ok(live_fl.session.control.send_request("mixer.setCurrentTempo", args=[141, 1], timeout=6.0))
    got = _ok(live_fl.session.control.send_request("mixer.getCurrentTempo", timeout=3.0))
    assert got == 141000, f"tempo did not round-trip: {got}"


def test_channel_count_is_positive(live_fl):
    count = _ok(live_fl.session.control.send_request("channels.channelCount", timeout=3.0))
    assert isinstance(count, int) and count >= 1


def test_first_channel_has_a_name(live_fl):
    name = _ok(live_fl.session.control.send_request("channels.getChannelName", args=[0], timeout=3.0))
    assert isinstance(name, str) and name


def test_plugin_parameter_index_round_trips(live_fl):
    """The generic index path is closed-loop against FL, never a state-blob edit."""
    channel_count = _ok(live_fl.session.control.send_request("channels.channelCount", timeout=3.0))
    channel = None
    for candidate in range(channel_count):
        response = live_fl.session.control.send_request(
            "plugins.getParamCount", args=[candidate, -1], timeout=3.0
        )
        if response.ok and (response.ret or 0) > 0:
            channel = candidate
            break
    if channel is None:
        pytest.skip("the live project has no generator with exposed plugin parameters")

    params = live_fl.session.plugin_params(channel, limit=1)

    param = params[0]
    confirmed = live_fl.session.set_plugin_param(channel, param.index, param.value)
    assert (confirmed.index, confirmed.name, confirmed.value) == (
        param.index,
        param.name,
        pytest.approx(param.value),
    )


def test_undo_and_draft_leave_fl_history_alone(live_fl, monkeypatch):
    control = live_fl.session.control

    def history():
        probe = _ok(control.send_request("state.undo_probe", timeout=3.0))
        return tuple(probe[key] for key in HISTORY)

    fl = sdk.FL(live_fl.session)
    before = history()
    with monkeypatch.context() as guard:
        guard.setattr(control, "send_request", lambda *_a, **_kw: pytest.fail("refusal sent a command to FL"))
        for call in (fl.undo, fl.draft):
            with pytest.raises(errors.ToolError, match="Nothing was changed") as refused:
                call()
            assert refused.value.category == "unsupported_in_live_session"
            assert not refused.value.retryable
    assert history() == before


def test_session_snapshot_shape(live_fl):
    snap = _ok(live_fl.session.control.send_request("state.snapshot", timeout=8.0))
    assert "tempo" in snap and "channels" in snap and "mixer" in snap
