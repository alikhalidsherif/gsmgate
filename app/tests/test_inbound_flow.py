from __future__ import annotations

import asyncio
import threading
import time

from app.adapters.base import BackendEvent
from app.domain.gateway_state import GatewayState

from .conftest import INTERNAL, auth, wait_terminal


def _ring(client, from_number: str = "+251****5123", auto_answer: bool = True) -> str:
    started = client.post(
        "/v1/dev/inbound-call",
        headers={"Authorization": f"Bearer {INTERNAL}"},
        json={"from_number": from_number, "auto_answer": auto_answer},
    )
    assert started.status_code == 202, started.text
    return started.json()["call_id"]


def _status(client) -> dict:
    return client.get("/v1/gateway/status", headers=auth()).json()


def _wait_state(client, wanted: str, timeout_s: float = 10.0) -> dict:
    deadline = time.time() + timeout_s
    seen = None
    while time.time() < deadline:
        seen = _status(client)
        if seen["gateway_state"] == wanted:
            return seen
        time.sleep(0.05)
    raise AssertionError(f"gateway never reached {wanted!r}; last status {seen}")


def _runtime(client):
    return client.app.state.runtime


def _controller(client):
    return client.app.state.controller


def _emit(client, event_: BackendEvent) -> None:
    """Deliver a backend event on the app's own event loop."""
    client.portal.call(client.app.state.backend._emit, event_)


def _wait_call_status(client, call_id: str, wanted: str, timeout_s: float = 5.0) -> dict:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        detail = client.get(f"/v1/calls/{call_id}", headers=auth()).json()
        if detail["status"] == wanted:
            return detail
        time.sleep(0.02)
    raise AssertionError(f"call {call_id} never reached {wanted!r}")


def test_dev_sim_requires_internal_token(client):
    assert client.post("/v1/dev/inbound-call", headers=auth(), json={}).status_code == 401
    response = client.post(
        "/v1/dev/inbound-call",
        headers={"Authorization": f"Bearer {INTERNAL}"},
        json={"from_number": "+251****7777"},
    )
    assert response.status_code == 202, response.text


def test_inbound_voicemail_flow(client):
    call_id = _ring(client)
    final = wait_terminal(client, call_id)
    assert final["status"] == "completed"
    assert final["direction"] == "inbound"
    assert final["from"] == "+251****5123"
    assert final["recording"]["available"] is True

    recording_id = final["recording"]["recording_id"]
    audio = client.get(f"/v1/recordings/{recording_id}", headers=auth())
    assert audio.status_code == 200
    assert audio.headers["content-type"] == "audio/wav"
    assert len(audio.content) > 100


def test_inbound_releases_gateway_and_lock(client):
    # After an inbound call: no stuck active_inbound, no held phone lock,
    # no active call id - a later outbound call must be accepted.
    call_id = _ring(client)
    wait_terminal(client, call_id)
    status = _wait_state(client, "available")
    assert status["active_call_id"] is None
    assert _runtime(client).phone_lock.locked() is False


def test_inbound_greeting_is_played_before_recording(client):
    # The inbound recipe plays the greeting sound (vm-intro by default),
    # then records: both appear as events on the call, in order.
    call_id = _ring(client)
    wait_terminal(client, call_id)
    detail = client.get(f"/v1/calls/{call_id}", headers=auth()).json()
    types = [event_["event_type"] for event_ in detail["events"]]
    assert "call.ringing" in types
    assert "call.answered" in types
    assert "call.playback_started" in types
    assert "call.recording_started" in types
    assert types.index("call.playback_started") < types.index("call.recording_started")


def _hold_recording(client):
    """Hold a call inside start_recording so the test can act mid-call.

    The fake backend runs the whole flow inside the ring request; holding
    start_recording creates the window a real caller has while leaving a
    message. Returns (in_recording, release, released, seen, restore).
    """
    backend = client.app.state.backend
    original = backend.start_recording
    in_recording = threading.Event()
    release = threading.Event()
    released = threading.Event()
    seen: dict = {}

    async def held(*args, **kwargs):
        handle = await original(*args, **kwargs)
        seen["call_id"] = args[0] if args else kwargs.get("call_id")
        in_recording.set()
        while not release.is_set():
            await asyncio.sleep(0.02)
        released.set()
        return handle

    backend.start_recording = held

    def restore() -> None:
        backend.start_recording = original

    return in_recording, release, released, seen, restore


def test_inbound_hangup_mid_flow_finalizes(client):
    # The caller hangs up while the voicemail recording runs: the call must
    # finalize (not linger) and the gateway must be released.
    in_recording, release, released, seen, restore = _hold_recording(client)
    loop = client.portal.call(asyncio.get_running_loop)
    try:
        # Ring from a worker thread: the ring request itself blocks inside
        # start_recording, so it cannot be driven from the main thread.
        worker = threading.Thread(target=_ring, args=(client,))
        worker.start()
        assert in_recording.wait(5), "call never started recording"
        call_id = seen["call_id"]
        # The hangup event is queued in live.inbox; the recording wait will
        # pick it up once start_recording returns.
        asyncio.run_coroutine_threadsafe(
            client.app.state.backend._emit(
                BackendEvent("hangup", call_id=call_id, payload={"reason": "remote"})
            ),
            loop,
        ).result(5)
        release.set()
        assert released.wait(5)
        worker.join(5)
    finally:
        restore()

    final = wait_terminal(client, call_id)
    assert final["outcome"] == "hung_up_remote"
    _wait_state(client, "available")
    assert _runtime(client).phone_lock.locked() is False


def test_inbound_hangup_while_ringing_does_not_leak_state(client):
    # Ringing, not answered yet: a hangup before answer must still finalize
    # the call and release the gateway (no stuck ringing_inbound forever).
    call_id = _ring(client, auto_answer=False)
    _emit(client, BackendEvent("hangup", call_id=call_id, payload={"reason": "remote"}))
    final = wait_terminal(client, call_id)
    assert final["status"] in ("completed", "failed")
    _wait_state(client, "available")
    assert _runtime(client).phone_lock.locked() is False


def test_inbound_when_phone_busy_gets_busy_outcome(client):
    # While the phone is owned by another call, an inbound call must be
    # refused as busy - not crash, not steal the lock - and must leave the
    # held lock alone for its owner.
    runtime = _runtime(client)

    async def hold() -> None:
        await runtime.phone_lock.acquire()

    async def release() -> None:
        runtime.phone_lock.release()

    client.portal.call(hold)
    try:
        call_id = _ring(client, from_number="+251****2222")
        final = wait_terminal(client, call_id)
        assert final["outcome"] == "busy"
        assert final["hangup_cause"] == "phone_busy"
        assert runtime.phone_lock.locked() is True, "busy path must not release someone else's lock"
    finally:
        client.portal.call(release)
    _wait_state(client, "available")


def test_inbound_teardown_keeps_cooldown(client):
    # A call that ends while the gateway is in COOLDOWN must not drop the
    # cooldown back to available (outbound relies on it to pace calls).
    runtime = _runtime(client)
    in_recording, release, released, seen, restore = _hold_recording(client)
    try:
        worker = threading.Thread(target=_ring, args=(client,))
        worker.start()
        assert in_recording.wait(5), "call never started recording"
        # The call is active (ACTIVE_INBOUND) and holds the phone now: put the
        # gateway in cooldown and let the call end.
        runtime.enter_cooldown(60)
        release.set()
        assert released.wait(5)
        worker.join(5)
        wait_terminal(client, seen["call_id"])
    finally:
        restore()
    time.sleep(0.2)
    assert runtime.state == GatewayState.COOLDOWN
    assert runtime.active_call_id is None


def test_inbound_missing_greeting_fails_with_media_error(client):
    # A greeting that is not installed must fail the call loudly instead of
    # "playing" nothing and looking delivered.
    client.app.state.settings.inbound_greeting_sound = "no-such-prompt"
    call_id = _ring(client)
    final = wait_terminal(client, call_id)
    assert final["outcome"] == "media_error"
    assert final["hangup_cause"] == "message_sound_missing"
    _wait_state(client, "available")


def test_wants_conversation_routing():
    # Allowlist routing is pure policy: exact E.164, a prefix ending in '*',
    # and never a match for an unknown caller id against a non-empty list.
    from app.core.config import Settings
    from app.services.call_controller import CallController

    def wants(allowlist: str, number: str | None, converse: bool = False) -> bool:
        settings = Settings(
            inbound_converse=converse,
            inbound_converse_allowlist=allowlist,
            outbound_allowlist="",
            api_tokens="t",
        )
        controller = object.__new__(CallController)
        controller.settings = settings
        return controller._wants_conversation(number)

    assert wants("+251911300919,+2519*", "+251911300919") is True
    assert wants("+251911300919,+2519*", "+251900000000") is True
    assert wants("+251911300919,+2519*", "+15550000000") is False
    assert wants("+251911300919", None) is False
    assert wants("+251911300919", "") is False
    assert wants("+251911300919", "+15550000000", converse=True) is True
    assert wants("", "+251911300919") is False


def test_inbound_allowlisted_caller_gets_conversation(client):
    # A caller on the converse allowlist runs the conversation recipe, not
    # voicemail: the turn engine (pinned) ends it with conversation_completed.
    client.app.state.settings.conversation_mode = "turn"
    client.app.state.settings.inbound_converse_allowlist = "+251****5123"
    call_id = _ring(client, from_number="+251****5123")
    final = wait_terminal(client, call_id)
    assert final["hangup_cause"] == "conversation_completed"


def test_inbound_other_caller_gets_voicemail(client):
    # The same allowlist but a different caller: voicemail, not conversation.
    client.app.state.settings.conversation_mode = "turn"
    client.app.state.settings.inbound_converse_allowlist = "+251****5123"
    call_id = _ring(client, from_number="+251****9999")
    final = wait_terminal(client, call_id)
    assert final["hangup_cause"] != "conversation_completed"
    assert final["recording"]["available"] is True


def test_inbound_recording_is_capped_at_120s(client):
    # The voicemail records until silence or the 2 minute cap - the cap is
    # the record length, independent of default_record_seconds.
    backend = client.app.state.backend
    original = backend.start_recording
    seen: dict = {}

    async def watch(*args, **kwargs):
        seen.update(kwargs)
        return await original(*args, **kwargs)

    backend.start_recording = watch
    try:
        call_id = _ring(client)
        wait_terminal(client, call_id)
    finally:
        backend.start_recording = original
    assert seen["max_duration_seconds"] == 120
    assert seen["silence_seconds"] == client.app.state.settings.inbound_silence_seconds
    assert seen["beep"] is True


def test_busy_second_inbound_does_not_clobber_active_call(client):
    # While one inbound call owns the phone, a second one is refused busy -
    # and the teardown of the refused call must not clear the owner's
    # active_call_id.
    runtime = _runtime(client)
    in_recording, release, released, seen, restore = _hold_recording(client)
    try:
        worker = threading.Thread(target=_ring, args=(client, "+251****1111"))
        worker.start()
        assert in_recording.wait(5), "first call never started recording"
        owner_id = seen["call_id"]
        assert runtime.active_call_id == owner_id

        second = _ring(client, from_number="+251****2222")
        second_final = wait_terminal(client, second)
        assert second_final["outcome"] == "busy"
        assert runtime.active_call_id == owner_id, "busy teardown stole the owner's call id"

        release.set()
        assert released.wait(5)
        worker.join(5)
        wait_terminal(client, owner_id)
    finally:
        restore()
    _wait_state(client, "available")
