"""Transcription is on demand: nothing runs after a call, but asking works.

Automatic post-call STT was removed (slow on this box, and the
English-centric model mangles Arabic/Amharic), so the recording arrives as
audio and ``POST /v1/recordings/{id}/transcribe`` runs the model only when
asked, with an optional language.
"""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from app.adapters.speech.stt.base import TranscriptionResult
from app.tests.conftest import auth, make_settings, make_wav


class StubSTT:
    name = "stub"

    def __init__(self) -> None:
        self.seen: list[tuple[str, str | None]] = []

    async def transcribe(self, audio_path: str, language: str | None = None) -> TranscriptionResult:
        self.seen.append((audio_path, language))
        return TranscriptionResult(status="done", text="hello from the stub")


def _make_call_with_recording(client) -> str:
    wav = make_wav(0.5)
    msg = client.post(
        "/v1/messages",
        headers=auth(),
        files={"file": ("m.wav", wav, "audio/wav")},
    ).json()
    resp = client.post(
        "/v1/calls/outbound",
        headers={**auth(), "Idempotency-Key": f"stt-{time.time_ns()}"},
        json={"to": "251911000000", "message_id": msg["message_id"], "record_response": True},
    )
    return resp.json()["call_id"]


def test_no_automatic_transcription_after_a_call(tmp_path):
    from app.main import create_app

    settings = make_settings(tmp_path).model_copy(update={"stt_provider": "whisper_local"})
    app = create_app(settings)
    with TestClient(app) as client:
        stub = StubSTT()
        app.state.controller.stt = stub
        call_id = _make_call_with_recording(client)
        body = {}
        deadline = time.time() + 10
        while time.time() < deadline:
            body = client.get(f"/v1/calls/{call_id}", headers=auth()).json()
            if body["status"] in ("completed", "failed", "cancelled"):
                break
            time.sleep(0.1)
        time.sleep(1.0)  # give a stray background task time to fire
        assert stub.seen == [], "STT must not run automatically any more"
        assert body["transcript"]["status"] != "done"


def test_transcribe_a_recording_on_demand(tmp_path):
    from app.main import create_app

    settings = make_settings(tmp_path).model_copy(update={"stt_provider": "whisper_local"})
    app = create_app(settings)
    with TestClient(app) as client:
        stub = StubSTT()
        app.state.controller.stt = stub
        call_id = _make_call_with_recording(client)
        deadline = time.time() + 10
        recording_id = None
        while time.time() < deadline:
            body = client.get(f"/v1/calls/{call_id}", headers=auth()).json()
            recording_id = (body.get("recording") or {}).get("recording_id")
            if recording_id:
                break
            time.sleep(0.1)
        assert recording_id, "the call produced no recording"

        response = client.post(
            f"/v1/recordings/{recording_id}/transcribe?language=am", headers=auth()
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "done"
        assert body["text"] == "hello from the stub"
        # The language was passed through: an English-centric model needs to
        # be told when the audio is Amharic/Arabic.
        assert stub.seen and stub.seen[0][1] == "am"
