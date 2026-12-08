from __future__ import annotations

import wave

import numpy as np

from app.services.media_server import CHUNK, Resampler, VadGate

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
