from __future__ import annotations

from .conftest import INTERNAL, auth, wait_terminal


def test_dev_sim_requires_internal_token(client):
    assert client.post("/v1/dev/inbound-call", headers=auth(), json={}).status_code == 401
    response = client.post(
        "/v1/dev/inbound-call",
        headers={"Authorization": f"Bearer {INTERNAL}"},
        json={"from_number": "+251911777777"},
    )
    assert response.status_code == 202, response.text


def test_inbound_voicemail_flow(client):
    started = client.post(
        "/v1/dev/inbound-call",
        headers={"Authorization": f"Bearer {INTERNAL}"},
        json={"from_number": "+251911555123"},
    )
    assert started.status_code == 202, started.text
    call_id = started.json()["call_id"]

    final = wait_terminal(client, call_id)
    assert final["status"] == "completed"
    assert final["direction"] == "inbound"
    assert final["from"] == "+251911555123"
    assert final["recording"]["available"] is True

    recording_id = final["recording"]["recording_id"]
    audio = client.get(f"/v1/recordings/{recording_id}", headers=auth())
    assert audio.status_code == 200
    assert audio.headers["content-type"] == "audio/wav"
    assert len(audio.content) > 100
