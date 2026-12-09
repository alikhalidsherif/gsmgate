"""Streaming linear resampler between the 8 kHz phone rate and model rates."""

from __future__ import annotations

import numpy as np


class Resampler:
    def __init__(self, rate_in: int, rate_out: int) -> None:
        self.rate_in = rate_in
        self.rate_out = rate_out
        self._tail = np.zeros(0, dtype=np.float32)
        self._phase = 0.0

    def process(self, pcm: np.ndarray) -> np.ndarray:
        if self.rate_in == self.rate_out:
            return pcm
        data = np.concatenate([self._tail, pcm.astype(np.float32)])
        step = self.rate_in / self.rate_out
        positions = np.arange(self._phase, len(data) - 1, step)
        if len(positions) == 0:
            self._tail = data
            return np.zeros(0, dtype=np.int16)
        out = np.interp(positions, np.arange(len(data)), data)
        self._phase = positions[-1] + step - (len(data) - 1)
        self._tail = data[-1:]
        return np.clip(out, -32768, 32767).astype(np.int16)
