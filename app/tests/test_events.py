from __future__ import annotations

from .conftest import auth, make_wav, wait_terminal


def test_events_snapshot_contains_call_lifecycle(client):
    wav = make_wav(0.5)
    message = client.post(
        "/v1/messages", headers=auth(), files={"file": ("e.wav", wav, "audio/wav")}
    ).json()
    call = client.post(
        "/v1/calls/outbound",
        headers={**auth(), "Idempotency-Key": "evt-1"},
        json={"to": "+251911000000", "message_id": message["message_id"]},
    ).json()
    wait_terminal(client, call["call_id"])

    events = client.get(
        "/v1/events",
        headers=auth(),
        params={"stream": "false", "limit": 500},
    ).json()["events"]

    types = [event["event_type"] for event in events]
    assert "call.created" in types
    assert "call.dialing" in types
    assert "call.answered" in types
    assert "call.playback_started" in types
    assert "call.completed" in types

    seqs = [event["seq"] for event in events]
    assert seqs == sorted(seqs)
    for event in events:
        assert event["event_id"].startswith("evt_")
        assert event["occurred_at"].endswith("Z")


def test_event_type_filtering(client):
    from .conftest import make_wav as _wav

    message = client.post(
        "/v1/messages", headers=auth(), files={"file": ("f.wav", _wav(0.4), "audio/wav")}
    ).json()
    call = client.post(
        "/v1/calls/outbound",
        headers={**auth(), "Idempotency-Key": "evt-filter"},
        json={"to": "+251911000000", "message_id": message["message_id"]},
    ).json()
    wait_terminal(client, call["call_id"])

    filtered = client.get(
        "/v1/events",
        headers=auth(),
        params={"stream": "false", "types": "call.completed", "limit": 500},
    ).json()["events"]
    assert filtered
    assert all(event["event_type"] == "call.completed" for event in filtered)


def test_queue_depth_endpoint(client):
    body = client.get("/v1/queue", headers=auth()).json()
    assert set(body) >= {"queued_jobs", "processing_jobs", "total_calls"}
