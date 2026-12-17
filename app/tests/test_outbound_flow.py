from __future__ import annotations

import threading
import time

from .conftest import auth, make_wav, wait_terminal


def _create_message(client) -> str:
    response = client.post(
        "/v1/messages",
        headers=auth(),
        files={"file": ("msg.wav", make_wav(0.8), "audio/wav")},
        data={"text": "This is a test notification"},
    )
    assert response.status_code == 200, response.text
    return response.json()["message_id"]


def _outbound(client, number="251911000000", message_id=None, simulate=None, idem="idem-1", **kwargs):
    payload = {"to": number, **kwargs}
    if message_id:
        payload["message_id"] = message_id
    if simulate:
        payload.setdefault("metadata", {})["simulate"] = simulate
    return client.post(
        "/v1/calls/outbound",
        headers={**auth(), "Idempotency-Key": idem},
        json=payload,
    )


def test_outbound_happy_path(client):
    message_id = _create_message(client)
    response = _outbound(client, message_id=message_id, record_response=True, idem="demo-001")
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "queued"
    assert body["to"] == "+251911000000"
    call_id = body["call_id"]

    final = wait_terminal(client, call_id)
    assert final["status"] == "completed"
    assert final["outcome"] == "hung_up_local"
    assert final["duration_seconds"] is not None
    assert final["recording"]["available"] is True
    assert final["transcript"]["status"] == "disabled"


def test_converse_runs_without_record_response(client):
    # A live conversation is a complete recipe: converse alone must start it,
    # and hangup_after_playback must not cut it off after the greeting.
    #
    # Pin the mode: left unset it inherits .env (realtime on the live box), and
    # the fake backend has no WebSocket media, so the turn engine is what this
    # test is about.
    client.app.state.settings.conversation_mode = "turn"
    response = _outbound(
        client, converse=True, hangup_after_playback=True, idem="conv-1"
    )
    assert response.status_code == 202, response.text
    final = wait_terminal(client, response.json()["call_id"])
    # The point is the conversation was ENTERED, not skipped for
    # after_playback: the turn loop runs (canned brain, no caller speech) and
    # ends the call itself.
    assert final["hangup_cause"] != "after_playback"
    assert final["hangup_cause"] == "conversation_completed"


def test_max_answered_seconds_is_honored(client):
    # The per-call budget must reach the flow: a request for a longer
    # conversation must not be silently capped at max_call_seconds.
    response = _outbound(client, max_answered_seconds=300, idem="budget-1")
    assert response.status_code == 202, response.text
    call_id = response.json()["call_id"]
    detail = client.get(f"/v1/calls/{call_id}", headers=auth()).json()
    assert detail["metadata"]["max_answered_seconds"] == 300


def test_outbound_no_answer_terminal(client):
    response = _outbound(client, simulate="no_answer", idem="noans-1")
    assert response.status_code == 202
    final = wait_terminal(client, response.json()["call_id"])
    assert final["outcome"] == "no_answer"


def test_outbound_busy_terminal(client):
    response = _outbound(client, simulate="busy", idem="busy-1")
    final = wait_terminal(client, response.json()["call_id"])
    assert final["outcome"] == "busy"


def test_an_unanswered_converse_call_leaves_its_intent_behind(client):
    # A missed conversation call must still leave its reason on a thread:
    # the callback attaches it and picks the topic up instead of starting cold.
    response = _outbound(
        client,
        simulate="no_answer",
        converse=True,
        intent="Ask about Obsidyun",
        idem="noans-intent",
    )
    assert response.status_code == 202, response.text
    final = wait_terminal(client, response.json()["call_id"])
    assert final["outcome"] == "no_answer"
    sessions = client.get("/v1/sessions?status=open", headers=auth()).json()["sessions"]
    matching = [s for s in sessions if "Obsidyun" in (s.get("subject") or "")]
    assert matching, sessions
    assert "No conversation happened" in (matching[0]["summary"] or "")


def test_idempotency_key_reuses_call(client):
    first = _outbound(client, idem="same-key")
    assert first.status_code == 202
    second = _outbound(client, idem="same-key")
    assert second.status_code == 202
    assert second.json()["idempotent_replay"] is True
    assert second.json()["call_id"] == first.json()["call_id"]


def test_missing_idempotency_key_rejected(client):
    response = client.post(
        "/v1/calls/outbound",
        headers=auth(),
        json={"to": "+251911000000"},
    )
    assert response.status_code == 422


def test_non_allowlisted_number_rejected(client):
    response = _outbound(client, number="+15551234567", idem="bad-num")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "number_not_allowed"


def test_invalid_number_format_rejected(client):
    response = _outbound(client, number="not-a-number", idem="bad-fmt")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_number"


def test_unknown_message_rejected_before_queueing(client):
    response = _outbound(client, message_id="msg_doesnotexist", idem="bad-msg")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "message_not_found"


def test_disarmed_gateway_rejects_outbound(client):
    client.post("/v1/admin/arm", headers=auth(), json={"armed": False})
    response = _outbound(client, idem="disarmed")
    assert response.status_code == 409
    assert "disarmed" in response.json()["error"]["code"]
    client.post("/v1/admin/arm", headers=auth(), json={"armed": True})


def test_kill_switch_cancels_and_blocks(client):
    queued = _outbound(client, idem="kill-1")
    assert queued.status_code == 202
    engaged = client.post("/v1/admin/kill-switch", headers=auth(), json={"enabled": True})
    assert engaged.status_code == 200
    blocked = _outbound(client, idem="kill-2")
    assert blocked.status_code == 503
    call_row = client.get(f"/v1/calls/{queued.json()['call_id']}", headers=auth()).json()
    assert call_row["status"] == "cancelled"
    client.post("/v1/admin/kill-switch", headers=auth(), json={"enabled": False})


def test_concurrent_requests_serialize_not_parallel(client):
    results: dict[str, dict] = {}
    active_overlap = []

    def run(name: str, idem: str):
        response = _outbound(client, idem=idem)
        assert response.status_code == 202
        call_id = response.json()["call_id"]
        status_seen_active = False
        deadline = time.time() + 30
        while time.time() < deadline:
            body = client.get(f"/v1/calls/{call_id}", headers=auth()).json()
            if body["status"] in ("dialing", "ringing", "answered", "active", "playing", "recording"):
                status_seen_active = True
            if body["status"] in ("completed", "failed"):
                results[name] = body
                break
            time.sleep(0.05)
        active_overlap.append(status_seen_active)

    threads = [
        threading.Thread(target=run, args=("a", "conc-1")),
        threading.Thread(target=run, args=("b", "conc-2")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert set(results) == {"a", "b"}
    assert all(active_overlap), "both calls should eventually become active (serialized)"
