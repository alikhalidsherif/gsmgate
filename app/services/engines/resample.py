"""Streaming band-limited resampler between the 8 kHz phone rate and model rates.

A polyphase FIR (upsample -> low-pass -> decimate) whose filter state AND
decimation phase carry across calls, so arbitrary chunk sizes join without
edge artifacts. Calling a stateless resampler per chunk (resample_poly) puts
a filter edge at every chunk boundary, which is audible as choppiness.
"""

from __future__ import annotations

from math import gcd

import numpy as np
from scipy.signal import firwin, lfilter


class Resampler:
    def __init__(self, rate_in: int, rate_out: int, taps: int | None = None) -> None:
        self.rate_in = rate_in
        self.rate_out = rate_out
        g = gcd(rate_in, rate_out)
        self._up = rate_out // g
        self._down = rate_in // g
        factor = max(self._up, self._down)
        if taps is None:
            # ~10 lobes per phase: sharp enough for speech, cheap on 2 cores.
            taps = 10 * factor + 1
        # Cutoff at the lower Nyquist, relative to the upsampled rate.
        self._h = firwin(taps, 1.0 / factor, window=("kaiser", 5.0)) * self._up
        self._zi = np.zeros(len(self._h) - 1)
        self._filtered = 0  # filtered samples produced so far (decimation phase)

    def process(self, pcm: np.ndarray) -> np.ndarray:
        if self.rate_in == self.rate_out:
            return pcm
        x = pcm.astype(np.float64)
        if self._up > 1:
            x_up = np.zeros(len(x) * self._up)
            x_up[:: self._up] = x
        else:
            x_up = x
        y, self._zi = lfilter(self._h, [1.0], x_up, zi=self._zi)
        start = self._filtered
        self._filtered += len(y)
        first = (-start) % self._down
        out = y[first :: self._down]
        return np.clip(out, -32768, 32767).astype(np.int16)
