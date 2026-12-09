"""Streaming band-limited resampler between the 8 kHz phone rate and model rates.

Uses a polyphase FIR (scipy.signal.resample_poly) so audio is properly
band-limited: linear interpolation aliases everything above the lower
Nyquist frequency back into the speech band (harsh, muddy voice), which
matters a lot on a phone line.
"""

from __future__ import annotations

from math import gcd

import numpy as np
from scipy.signal import resample_poly


class Resampler:
    def __init__(self, rate_in: int, rate_out: int) -> None:
        self.rate_in = rate_in
        self.rate_out = rate_out
        g = gcd(rate_in, rate_out)
        self._up = rate_out // g
        self._down = rate_in // g
        self._tail = np.zeros(0, dtype=np.int16)

    def process(self, pcm: np.ndarray) -> np.ndarray:
        if self.rate_in == self.rate_out:
            return pcm
        data = np.concatenate([self._tail, pcm.astype(np.int16)])
        # resample_poly is phase-consistent when the input length is a
        # multiple of the down factor; carry the remainder (a few samples)
        # instead of dropping it or adding latency.
        usable = len(data) - (len(data) % self._down)
        if usable <= 0:
            self._tail = data
            return np.zeros(0, dtype=np.int16)
        self._tail = data[usable:]
        out = resample_poly(data[:usable].astype(np.float64), self._up, self._down)
        return np.clip(out, -32768, 32767).astype(np.int16)
