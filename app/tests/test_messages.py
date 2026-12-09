from __future__ import annotations

from .conftest import auth, make_wav


def test_upload_wav_message(client):
    wav = make_wav(1.0)
    response = client.post(
        "/v1/messages",
        headers=auth(),
        files={"file": ("hello.wav", wav, "audio/wav")},
        data={"text": "test greeting"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ready"
    assert body["message_id"].startswith("msg_")
    assert 900 <= body["duration_ms"] <= 1200
    assert body["text"] == "test greeting"


def test_message_too_long_rejected(client):
    wav = make_wav(2.0)

    from app.tests.conftest import TOKEN

    client.app.state.settings.max_message_seconds = 1
    response = client.post(
        "/v1/messages",
        headers={"Authorization": f"Bearer {TOKEN}"},
        files={"file": ("long.wav", wav, "audio/wav")},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "message_too_long"


def test_text_only_fails_while_tts_disabled(client):
    response = client.post(
        "/v1/messages",
        headers=auth(),
        data={"text": "no tts configured"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "tts_disabled"


def test_text_only_synthesizes_with_tts_provider(client):
    """With a TTS provider wired in, text-only messages are synthesized."""
    import struct

    class StubTTS:
        name = "stub"

        async def synthesize(self, text, voice, output_path_base):
            # 0.5s of 24 kHz mono PCM16 silence.
            rate, frames = 24000, 12000
            data = b"\x00\x00" * frames
            header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
            header += struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
            header += b"data" + struct.pack("<I", len(data))
            path = f"{output_path_base}.wav"
            with open(path, "wb") as fh:
                fh.write(header + data)
            return path

    client.app.state.messages.tts = StubTTS()
    response = client.post(
        "/v1/messages",
        headers=auth(),
        data={"text": "spoken by stub"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert 400 <= body["duration_ms"] <= 600
    stored = client.get(f"/v1/messages/{body['message_id']}", headers=auth()).json()
    assert stored["source"] == "tts"


def test_non_wav_rejected(client):
    response = client.post(
        "/v1/messages",
        headers=auth(),
        files={"file": ("noise.mp3", b"ID3notawave", "audio/mpeg")},
    )
    assert response.status_code == 422


def test_get_message(client):
    wav = make_wav(0.5)
    created = client.post(
        "/v1/messages", headers=auth(), files={"file": ("a.wav", wav, "audio/wav")}
    ).json()
    fetched = client.get(f"/v1/messages/{created['message_id']}", headers=auth())
    assert fetched.status_code == 200
    assert fetched.json()["message_id"] == created["message_id"]


def test_delete_message(client):
    wav = make_wav(0.5)
    created = client.post(
        "/v1/messages", headers=auth(), files={"file": ("a.wav", wav, "audio/wav")}
    ).json()
    deleted = client.delete(f"/v1/messages/{created['message_id']}", headers=auth())
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    again = client.get(f"/v1/messages/{created['message_id']}", headers=auth())
    assert again.status_code == 404
    # Deleting twice is a 404, not a crash.
    assert client.delete(f"/v1/messages/{created['message_id']}", headers=auth()).status_code == 404

