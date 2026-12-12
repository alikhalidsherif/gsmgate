from __future__ import annotations

import io
import math
import struct
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app

TOKEN = "test-token-123"
INTERNAL = "internal-token-456"


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path}/gsmgate.db",
        recordings_dir=str(tmp_path / "recordings"),
        messages_dir=str(tmp_path / "messages"),
        api_tokens=TOKEN,
        internal_token=INTERNAL,
        backend="fake",
        armed=True,
        allow_dev_sim=True,
        # Tests must not inherit menus from the developer's live .env: the
        # "unconfigured" recipe is part of what is being tested.
        inbound_menu="",
        inbound_converse=False,
        outbound_allowlist="+251911000000,+2519*",
        max_calls_per_hour=5,
        max_minutes_per_day=15,
        max_ring_seconds=30,
        max_call_seconds=120,
        max_message_seconds=60,
        default_answer_timeout_seconds=10,
        default_record_seconds=5,
        stt_provider="disabled",
        tts_provider="disabled",
        # Never let a test run fire real notifications at the operator.
        notify_url="",
    )


def auth(value: str = TOKEN) -> dict:
    return {"Authorization": f"Bearer {value}"}


@pytest.fixture
def client(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as test_client:
        yield test_client


def make_wav(seconds: float = 1.0, freq: int = 440, rate: int = 8000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        frames = bytearray()
        for i in range(int(rate * seconds)):
            sample = int(12000 * math.sin(2 * math.pi * freq * i / rate))
            frames += struct.pack("<h", sample)
        wav.writeframes(bytes(frames))
    return buffer.getvalue()


def wait_terminal(client, call_id: str, timeout_s: float = 15.0) -> dict:
    import time

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        response = client.get(f"/v1/calls/{call_id}", headers=auth())
        body = response.json()
        if body.get("status") in ("completed", "failed", "cancelled"):
            return body
        time.sleep(0.1)
    raise AssertionError(f"call {call_id} did not reach terminal state in time")
