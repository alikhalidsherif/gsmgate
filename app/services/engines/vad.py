"""Speech gate over a stream of 8 kHz slin chunks using Silero VAD."""

from __future__ import annotations

import numpy as np

from .base import FRAME_MS, SAMPLE_RATE


class VadGate:
    """Speech gate over a stream of 8 kHz slin chunks using Silero VAD.

    Silero v5 wants fixed windows per rate (256 samples at 8 kHz); incoming
    frames are 160 samples (20 ms), so they are buffered to window size.
    """

    WINDOW = 256

    def __init__(self, min_speech_ms: int = 200, end_silence_ms: int = 800) -> None:
        from silero_vad import load_silero_vad

        self.model = load_silero_vad(onnx=True)
        self.model.reset_states()
        self.min_speech = min_speech_ms // FRAME_MS
        self.end_silence = end_silence_ms // FRAME_MS
        self.speech_frames = 0
        self.silence_frames = 0
        self.in_speech = False
        self._pending = np.zeros(0, dtype=np.int16)

    def _prob(self, pcm: np.ndarray) -> float | None:
        import torch

        self._pending = np.concatenate([self._pending, pcm]).astype(np.int16)
        probs = []
        while len(self._pending) >= self.WINDOW:
            window = self._pending[: self.WINDOW]
            self._pending = self._pending[self.WINDOW :]
            tensor = window.astype(np.float32) / 32768.0
            probs.append(float(self.model(torch.from_numpy(tensor), SAMPLE_RATE).item()))
        return max(probs) if probs else None

    def push(self, pcm: np.ndarray) -> str | None:
        """Feed one 20 ms chunk. Returns 'start' | 'end' | None."""
        prob = self._prob(pcm)
        if prob is None:  # not enough samples for a VAD window yet
            return None
        if prob >= 0.5:
            self.speech_frames += 1
            self.silence_frames = 0
            if not self.in_speech and self.speech_frames >= self.min_speech:
                self.in_speech = True
                return "start"
        else:
            self.silence_frames += 1
            self.speech_frames = 0
            if self.in_speech and self.silence_frames >= self.end_silence:
                self.in_speech = False
                return "end"
        return None
