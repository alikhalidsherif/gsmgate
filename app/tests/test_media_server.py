from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

from app.services.engines import CHUNK, Resampler, VadGate

# A 6 s slice of a real 8 kHz phone recording containing speech onset, kept
# in the repo so the test does not depend on a recording in data/ (which is
# runtime state, not source).
RECORDING = str(Path(__file__).parent / "fixtures" / "vad-speech.wav")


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


def test_resampler_rejects_frequencies_above_the_8k_nyquist():
    # Downsampling 24k -> 8k must band-limit: a 7 kHz tone (above the 4 kHz
    # target Nyquist) has to be crushed, not folded back into the audible
    # band as aliasing.
    t = np.arange(24000) / 24000
    tone = (np.sin(2 * np.pi * 7000 * t) * 8000).astype(np.int16)
    out = Resampler(24000, 8000).process(tone)[200:]
    assert np.sqrt(np.mean(out.astype(np.float64) ** 2)) < 8000 / 20


def test_request_target_is_read_from_the_current_websockets_api():
    from types import SimpleNamespace

    from app.services.media_server import _request_target

    # websockets >= 14: the request lives on the connection.
    ws = SimpleNamespace(
        request=SimpleNamespace(path="/media?call_id=call_1&intent=hi%20there")
    )
    assert _request_target(ws) == "/media?call_id=call_1&intent=hi%20there"
    # older builds put it on the connection itself
    assert _request_target(SimpleNamespace(request_uri="/?call_id=x")) == "/?call_id=x"
    assert _request_target(SimpleNamespace(path="/?call_id=y")) == "/?call_id=y"
    assert _request_target(SimpleNamespace()) == ""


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


def test_call_audio_mixes_the_two_directions_on_one_timeline():
    # The caller and AX are two independent 8 kHz streams. Appending both to
    # one buffer interleaved them frame by frame, so AX's speech got a 20 ms
    # hole every 20 ms whenever the caller was silent (half speed, 25 Hz gate
    # on the Telegram voice note). A silent side must cost no duration.
    from app.services.media_server import MediaSession

    class FakeWS:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    session = MediaSession(FakeWS())
    speech = (np.ones(CHUNK, dtype=np.int16) * 1200).tobytes()
    silence = np.zeros(CHUNK, dtype=np.int16).tobytes()

    for i in range(10):
        at = i * CHUNK * 2  # 20 ms apart on the call timeline
        session._record(uplink=False, pcm=speech, at=at)  # AX speaks
        session._record(uplink=True, pcm=silence, at=at)  # caller is quiet

    pcm = np.frombuffer(session.call_audio, dtype=np.int16)
    assert len(pcm) == 10 * CHUNK  # 200 ms, not 400 ms
    assert np.abs(pcm).min() > 0  # speech is continuous, no 20 ms holes

    # A direction that was idle must not shift its later audio back in time.
    idle = MediaSession(FakeWS())
    at = 0
    for _ in range(5):
        idle._record(uplink=True, pcm=speech, at=at)
        at += CHUNK * 2
    idle._record(
        uplink=False, pcm=(np.ones(CHUNK, dtype=np.int16) * 2400).tobytes(), at=5 * CHUNK * 2
    )
    mixed = np.frombuffer(idle.call_audio, dtype=np.int16)
    assert len(mixed) == 6 * CHUNK
    assert int(mixed[4 * CHUNK : 5 * CHUNK].max()) == 1200  # caller only
    assert int(mixed[5 * CHUNK :].max()) == 2400  # AX lands at 100 ms, not 0

    # Both talking at once is summed in place, not lengthened.
    at = 10 * CHUNK * 2
    session._record(uplink=False, pcm=speech, at=at)
    session._record(uplink=True, pcm=speech, at=at)
    overlapped = np.frombuffer(session.call_audio, dtype=np.int16)
    assert len(overlapped) == 11 * CHUNK
    assert int(overlapped[-CHUNK:].max()) == 2400


def test_resampler_suppresses_aliasing_above_4khz():
    # 24 kHz -> 8 kHz must low-pass first: 7 kHz energy would otherwise fold
    # back into the speech band as harsh distortion.
    t = np.arange(24000)
    tone = (np.sin(2 * np.pi * 7000 * t / 24000) * 12000).astype(np.int16)
    down = Resampler(24000, 8000)
    parts = [down.process(tone[i : i + 700]) for i in range(0, len(tone), 700)]
    out = np.concatenate(parts)[400:]
    # Input RMS is ~8500; the stopband must leave almost nothing.
    assert float(np.sqrt((out.astype(float) ** 2).mean())) < 50


def test_recording_closes_frame_jitter_instead_of_punching_holes():
    # Frames are paced 20 ms apart but land a millisecond or two late (asyncio
    # sleep overshoot, WebSocket bursts). Padding to the wall clock put a 4-20
    # sample digital-silence hole in the middle of speech, audible as a click.
    from app.services.media_server import MediaSession

    class FakeWS:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    session = MediaSession(FakeWS())
    speech = (np.ones(CHUNK, dtype=np.int16) * 1200).tobytes()
    for i in range(20):
        session._record(uplink=False, pcm=speech, at=i * CHUNK * 2 + 16 * (i % 3))
    pcm = np.frombuffer(session.call_audio, dtype=np.int16)
    assert len(pcm) == 20 * CHUNK
    assert np.abs(pcm).min() > 0  # contiguous speech, no holes

    # A genuine pause is still preserved on the timeline.
    session._record(uplink=False, pcm=speech, at=20 * CHUNK * 2 + 8000)
    pcm = np.frombuffer(session.call_audio, dtype=np.int16)
    assert len(pcm) == 20 * CHUNK + 4000 + CHUNK
    assert int(np.abs(pcm[20 * CHUNK : 20 * CHUNK + 4000]).max()) == 0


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
