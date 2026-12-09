"""Post-call transcription: the saved recording is transcribed and the
result is attached to the recording row without delaying call completion."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from app.adapters.speech.stt.base import TranscriptionResult
from app.tests.conftest import auth, make_settings, make_wav


class StubSTT:
    name = "stub"

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def transcribe(self, audio_path: str, language: str | None = None) -> TranscriptionResult:
        self.seen.append(audio_path)
        return TranscriptionResult(status="done", text="hello from the stub")


def test_recording_is_transcribed_after_call(tmp_path):
    from app.main import create_app

    settings = make_settings(tmp_path).model_copy(update={"stt_provider": "whisper_local"})
    app = create_app(settings)
    with TestClient(app) as client:
        stub = StubSTT()
        app.state.controller.stt = stub

        wav = make_wav(0.5)
        msg = client.post(
            "/v1/messages",
            headers=auth(),
            files={"file": ("m.wav", wav, "audio/wav")},
        ).json()
        resp = client.post(
            "/v1/calls/outbound",
            headers={**auth(), "Idempotency-Key": "stt-1"},
            json={"to": "251911000000", "message_id": msg["message_id"], "record_response": True},
        )
        call_id = resp.json()["call_id"]

        deadline = time.time() + 15
        while time.time() < deadline and not stub.seen:
            time.sleep(0.1)
        assert stub.seen, "STT was never invoked"

        deadline = time.time() + 15
        body = {}
        while time.time() < deadline:
            body = client.get(f"/v1/calls/{call_id}", headers=auth()).json()
            if body.get("transcript", {}).get("status") == "done":
                break
            time.sleep(0.1)
        assert body["transcript"]["status"] == "done"
        assert body["transcript"]["text"] == "hello from the stub"
