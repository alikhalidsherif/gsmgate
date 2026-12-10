"""Echo guard: the downlink is ducked while the caller is loud.

On a speakerphone the phone's playback loops into its own mic and howls
(the "AAAAAAAA" scream on barge-in). The duplex engine attenuates the
downlink while the caller's level is high and restores it right after.
"""

from __future__ import annotations

import asyncio

import numpy as np

from app.services.engines import CHUNK


class _Settings:
    conversation_prompt = ""
    gemini_voice = ""
    gemini_thinking_level = "MINIMAL"
    gemini_search = False
    conversation_opener = ""
    conversation_idle_timeout_seconds = 0


class _FakeGemini:
    """Stands in for GeminiLiveSession: plays fixed audio, records nothing."""

    def __init__(self) -> None:
        self.audio_out: asyncio.Queue = asyncio.Queue()

    async def connect(self) -> None:
        return

    async def send_text(self, text: str) -> None:
        return

    async def send_audio(self, frame: bytes) -> None:
        return

    async def barge_in(self) -> None:
        while not self.audio_out.empty():
            self.audio_out.get_nowait()


class _FakeIO:
    def __init__(self, chunks: list[np.ndarray]) -> None:
        self._chunks = chunks
        self.sent: list[np.ndarray] = []

    async def frames(self):
        for chunk in self._chunks:
            yield chunk
            await asyncio.sleep(0)

    async def send(self, pcm: bytes) -> None:
        self.sent.append(np.frombuffer(pcm, dtype=np.int16))

    def barge_in(self) -> None:
        return


def _loud() -> np.ndarray:
    t = np.arange(CHUNK)
    return (8000 * np.sin(2 * np.pi * 300 * t / 8000)).astype(np.int16)


def test_downlink_is_ducked_while_caller_speaks(monkeypatch) -> None:
    from app.adapters import gemini_live as gemini_module
    from app.services.engines import duplex as duplex_module

    reply = (4000 * np.ones(480, dtype=np.int16)).astype(np.int16).tobytes()

    def fake_session(*args, **kwargs):
        gemini = _FakeGemini()
        gemini.audio_out.put_nowait(reply)
        gemini.audio_out.put_nowait(reply)
        gemini.audio_out.put_nowait(b"")
        return gemini

    monkeypatch.setattr(gemini_module, "GeminiLiveSession", fake_session)

    async def run() -> _FakeIO:
        engine = duplex_module.DuplexEngine(_Settings())
        # Two silent frames first (no ducking), then loud ones (ducked), then
        # enough quiet time for the receiver to drain the queued replies.
        chunks = [np.zeros(CHUNK, dtype=np.int16), np.zeros(CHUNK, dtype=np.int16), _loud(), _loud()]
        chunks += [np.zeros(CHUNK, dtype=np.int16)] * 200
        io = _FakeIO(chunks)
        with __import__("contextlib").suppress(Exception):
            await asyncio.wait_for(engine.run(io), timeout=5)
        return io

    io = asyncio.run(run())
    # The first reply was played at full level; the later one was attenuated
    # while the caller was loud. Compare against the first, since the
    # resampler's warm-up already lowers the absolute level.
    peaks = [int(np.abs(s).max()) for s in io.sent if len(s)]
    assert len(peaks) >= 2, f"expected several downlink chunks, got {peaks}"
    assert peaks[1] < peaks[0] / 2, f"expected ducking after loud input, got {peaks}"
