from __future__ import annotations

import asyncio

import httpx

from app.adapters.notify import HttpNotifier, NullNotifier, build_notifier


def test_build_notifier_disabled_without_url():
    assert isinstance(build_notifier(""), NullNotifier)


def test_build_notifier_http():
    notifier = build_notifier("http://127.0.0.1:8787/notify", "s3cret")
    assert isinstance(notifier, HttpNotifier)
    assert notifier.secret == "s3cret"


def test_notify_reports_failure_instead_of_raising():
    # Nothing listens on this port: the notifier must swallow the error.
    notifier = HttpNotifier("http://127.0.0.1:1/notify", timeout_seconds=1)
    ok = asyncio.run(notifier.notify("hello", call_id="call_x"))
    assert ok is False


def test_notify_attaches_audio(tmp_path):
    audio = tmp_path / "reply.wav"
    # A real WAV header + a frame of silence: tiny files are dropped on purpose.
    audio.write_bytes(b"RIFF" + (36 + 320).to_bytes(4, "little") + b"WAVEfmt " + b"\x00" * 320)
    notifier = HttpNotifier("http://127.0.0.1:1/notify", timeout_seconds=1)
    captured = {}

    async def fake_post(self, url, json=None, headers=None):
        captured.update(json or {})
        raise RuntimeError("stop before sending")

    original = httpx.AsyncClient.post
    httpx.AsyncClient.post = fake_post
    try:
        ok = asyncio.run(notifier.notify("hi", call_id="call_x", audio_path=str(audio)))
    finally:
        httpx.AsyncClient.post = original
    assert ok is False  # failure swallowed
    assert captured["audio_filename"] == "reply.wav"
    assert captured["audio"]  # base64 payload present


def test_null_notifier_is_a_noop():
    ok = asyncio.run(NullNotifier().notify("hello", call_id="call_x"))
    assert ok is False
