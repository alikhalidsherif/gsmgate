from __future__ import annotations

import wave

import numpy as np

from app.services.engines import CHUNK, Resampler, VadGate

RECORDING = "data/recordings/call_8c252c2d94494491beaf07bb/rec-call_8c252c2d94494491beaf07bb.wav"


def _chunks(path: str):
    with wave.open(path) as w:
        raw = w.readframes(w.getnframes())
    pcm = np.frombuffer(raw, dtype=np.int16)
    for i in range(0, len(pcm) - CHUNK, CHUNK):
        yield pcm[i : i + CHUNK]


def test_vad_detects_speech_start_and_end():
    gate = VadGate(min_speech_ms=100, end_silence_ms=1000)
    events = [e for e in (gate.push(c) for c in _chunks(RECORDING)) if e]
    assert "start" in events
    # the recording has no full second of silence, so the end comes from silence after it
    silence = np.zeros(CHUNK, dtype=np.int16)
    events += [e for e in (gate.push(silence) for _ in range(100)) if e]
    assert "end" in events
    assert events.index("start") < events.index("end")


def test_vad_ignores_silence():
    gate = VadGate(min_speech_ms=100, end_silence_ms=500)
    silence = np.zeros(CHUNK, dtype=np.int16)
    events = [e for e in (gate.push(silence) for _ in range(100)) if e]
    assert events == []


def test_resampler_upsamples_and_downsamples():
    tone = (np.sin(np.arange(800) / 8) * 8000).astype(np.int16)  # 100 ms at 8 kHz
    up = Resampler(8000, 16000)
    out = up.process(tone)
    assert len(out) > len(tone) * 1.8
    down = Resampler(24000, 8000)
    big = np.zeros(24000, dtype=np.int16)
    assert len(down.process(big)) == 8000


def test_resampler_chunk_boundaries_are_seamless():
    # Feeding the same signal in odd chunks must give (almost) exactly the
    # same output as one big call: a stateless per-chunk filter would put an
    # edge artifact at every boundary.
    tone = (np.sin(np.arange(3000) / 5) * 8000).astype(np.int16)
    whole = Resampler(24000, 8000).process(tone)
    chunked = Resampler(24000, 8000)
    parts = [chunked.process(tone[i : i + 160]) for i in range(0, len(tone), 160)]
    joined = np.concatenate(parts)
    assert abs(len(joined) - len(whole)) <= 2
    n = min(len(joined), len(whole))
    assert np.abs(joined[:n].astype(int) - whole[:n].astype(int)).max() <= 2


def test_frames_buffers_short_websocket_chunks():
    # Asterisk can deliver 10 ms (160 sample) chunks; the transport must
    # reassemble them into full 20 ms frames instead of dropping them.
    import asyncio

    from app.services.media_server import MediaSession

    class FakeWS:
        def __init__(self) -> None:
            self.messages = [
                np.ones(80, dtype=np.int16).tobytes(),  # 10 ms (160 bytes)
                np.ones(80, dtype=np.int16).tobytes(),  # 10 ms -> one frame
                np.ones(480, dtype=np.int16).tobytes(),  # 60 ms -> three frames
            ]

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.messages:
                raise StopAsyncIteration
            return self.messages.pop(0)

    async def collect():
        session = MediaSession(FakeWS())
        return [f async for f in session.frames()]

    frames = asyncio.run(collect())
    # 80 ms of audio in ragged 10 ms chunks => four whole 20 ms frames.
    assert [len(f) for f in frames] == [CHUNK] * 4


def test_send_reframes_ragged_chunks_into_20ms():
    # Gemini sends arbitrary chunk sizes; the transport must re-frame them
    # into exact 20 ms frames or the audio stutters at a fixed cadence.
    import asyncio

    from app.services.media_server import MediaSession

    class FakeWS:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    async def collect():
        session = MediaSession(FakeWS())
        # 30 ms then 50 ms: nothing goes out until 20 ms is available.
        await session.send(np.ones(240, dtype=np.int16).tobytes())
        await session.send(np.ones(400, dtype=np.int16).tobytes())
        queued = []
        while not session.queue.empty():
            queued.append(len(session.queue.get_nowait()))
        return queued, len(session._tx_pending)
    queued, pending = asyncio.run(collect())
    # 80 ms total => four frames of 20 ms, nothing left over.
    assert queued == [CHUNK * 2] * 4
    assert pending == 0
