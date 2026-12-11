from __future__ import annotations

import pytest

from app.adapters.mobile_cli import parse_mobile_devices
from app.domain.call_state import CallStatus, InvalidTransition, Outcome, assert_transition
from app.domain.policies import (
    PolicyError,
    check_allowlist,
    check_daily_cap,
    normalize_number,
)


def test_normalize_number():
    assert normalize_number("+251911 000-000") == "+251911000000"
    assert normalize_number("251911000000") == "+251911000000"
    with pytest.raises(PolicyError):
        normalize_number("")
    with pytest.raises(PolicyError):
        normalize_number("abc")
    with pytest.raises(PolicyError):
        normalize_number("+12")


def test_allowlist_exact_and_wildcard():
    allowlist = ("+251911000000", "+2519*")
    check_allowlist("+251911000000", allowlist)
    check_allowlist("+251999999999", allowlist)
    with pytest.raises(PolicyError) as exc_info:
        check_allowlist("+15551234567", allowlist)
    assert exc_info.value.code == "number_not_allowed"


def test_daily_cap():
    check_daily_cap(5, 60, 15)
    with pytest.raises(PolicyError) as cap_exc:
        check_daily_cap(14, 120, 15)
    assert cap_exc.value.code == "daily_cap_reached"


def test_transitions():
    assert_transition(CallStatus.QUEUED, CallStatus.DIALING)
    assert_transition(CallStatus.DIALING, CallStatus.ANSWERED)
    assert_transition(CallStatus.PLAYING, CallStatus.RECORDING)
    try:
        assert_transition(CallStatus.COMPLETED, CallStatus.DIALING)
        raise AssertionError("should have raised")
    except InvalidTransition:
        pass


def test_runtime_releases_a_finished_call():
    # A failed call used to leave ACTIVE_OUTBOUND set with no call id, so
    # every later call was refused as busy until the gateway restarted.
    from app.domain.gateway_state import GatewayRuntime, GatewayState

    rt = GatewayRuntime("zte_a31", armed=True)
    rt.active_call_id = "call_1"
    rt.transition(GatewayState.ACTIVE_OUTBOUND)
    rt.active_call_id = None
    assert rt.release_after_call()
    assert rt.state == GatewayState.AVAILABLE
    # While a call really is active, nothing is released.
    rt.active_call_id = "call_2"
    rt.transition(GatewayState.ACTIVE_INBOUND)
    assert not rt.release_after_call()
    assert rt.state == GatewayState.ACTIVE_INBOUND


def test_outcomes_exist():
    assert Outcome.NO_ANSWER.value == "no_answer"
    assert Outcome.BLUETOOTH_ERROR.value == "bluetooth_error"


def test_parse_mobile_devices_connected():
    sample = """
  ID   Name      Group  Adapter    Connected State
   0    zte_a31   1      adapter-0  yes       free
"""
    parsed = parse_mobile_devices(sample)
    assert parsed == {"found": True, "connected": True, "state": "free"}


def test_parse_mobile_devices_disconnected():
    sample = """
  ID   Name      Group  Adapter    Connected State
   0    zte_a31   1      adapter-0  no        offline
"""
    parsed = parse_mobile_devices(sample)
    assert parsed["found"] is True
    assert parsed["connected"] is False
    assert parsed["state"] == "offline"


def test_parse_mobile_devices_empty():
    assert parse_mobile_devices("")["found"] is False
