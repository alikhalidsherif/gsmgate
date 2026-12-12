#!/usr/bin/env python3
"""Detect DTMF tones in a recording (the DTMF probe for gsmgate calls).

Usage: dtmf-probe.py <audio-file> [--json]

Decodes the file with ffmpeg to 8 kHz mono s16le, then runs a Goertzel
filter over a sliding 20 ms window for each of the 16 DTMF frequencies.
A digit counts when both its row and column tones are present well above
the rest of the band (twist-tolerant, ~-30 dBFS floor).

Why this exists: on the GSM leg, carriers may send keypad digits
out-of-band, so no tones appear in the call audio and a menu times out.
If this finds tones, inband detection can work; if it finds silence
where keys were pressed, the digits never reached the audio path and the
menu route is a dead end on this carrier.
"""

import json
import subprocess
import sys

import numpy as np

SAMPLE_RATE = 8000
WINDOW = int(SAMPLE_RATE * 0.02)  # 20 ms
HOP = int(SAMPLE_RATE * 0.01)     # 10 ms

ROWS = {"1": 697, "2": 697, "3": 697, "4": 770, "5": 770, "6": 770,
        "7": 852, "8": 852, "9": 852, "*": 941, "0": 941, "#": 941}
COLS = {"1": 1209, "2": 1336, "3": 1477, "4": 1209, "5": 1336, "6": 1477,
        "7": 1209, "8": 1336, "9": 1477, "*": 1209, "0": 1336, "#": 1477}
A, B, C, D = {"A": 697}, {"B": 770}, {"C": 852}, {"D": 941}
FREQS = sorted({697, 770, 852, 941, 1209, 1336, 1477, 1633})

# Minimum energy for a tone to count: ~-40 dBFS relative to full scale.
_MIN_POWER = (10 ** (-40 / 20.0)) ** 2


def decode(path: str) -> np.ndarray:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-f", "s16le", "-ac", "1",
         "-ar", str(SAMPLE_RATE), "-"],
        check=True, capture_output=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float64) / 32768.0


def goertzel(x: np.ndarray, freq: float) -> np.ndarray:
    """Per-window Goertzel power for a sliding window over x."""
    k = int(0.5 + WINDOW * freq / SAMPLE_RATE)
    w = 2.0 * np.pi * k / WINDOW
    coeff = 2.0 * np.cos(w)
    windows = np.lib.stride_tricks.sliding_window_view(x, WINDOW)[::HOP]
    power = np.empty(len(windows))
    for i, win in enumerate(windows):
        s1 = s2 = 0.0
        for sample in win:
            s0 = sample + coeff * s1 - s2
            s2, s1 = s1, s0
        power[i] = s1 * s1 + s2 * s2 - coeff * s1 * s2
    return power / WINDOW


def detect(path: str) -> list[dict]:
    x = decode(path)
    if len(x) < WINDOW:
        return []
    powers = {f: goertzel(x, f) for f in FREQS}
    n = min(len(p) for p in powers.values())
    hits = []
    for digit, row in ROWS.items():
        col = COLS[digit]
        for i in range(n):
            pr, pc = powers[row][i], powers[col][i]
            if pr < _MIN_POWER or pc < _MIN_POWER:
                continue
            ratio = min(pr, pc) / (max(pr, pc) + 1e-12)
            others = [powers[f][i] for f in FREQS if f not in (row, col)]
            if ratio > 0.4 and min(pr, pc) > 8 * max(others):
                hits.append({"digit": digit, "t": round(i * HOP / SAMPLE_RATE, 3)})
    # Group consecutive windows into a tone: a press lasts >= 40 ms, and two
    # presses of the same digit are always separated by a real silence gap.
    merged: list[dict] = []
    run_start = 0.0
    run_digit: str | None = None
    run_last = 0.0
    for hit in hits:
        t = float(hit["t"])
        if run_digit == hit["digit"] and t - run_last <= 0.03:
            run_last = t
            continue
        if run_digit is not None and run_last - run_start >= 0.04:
            merged.append({"digit": run_digit, "t": round(run_start, 3)})
        run_digit, run_start, run_last = hit["digit"], t, t
    if run_digit is not None and run_last - run_start >= 0.04:
        merged.append({"digit": run_digit, "t": round(run_start, 3)})
    return merged


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    path = sys.argv[1]
    hits = detect(path)
    if "--json" in sys.argv:
        print(json.dumps(hits, indent=2))
    else:
        print(f"{path}: {len(hits)} DTMF tone(s)")
        for hit in hits:
            print(f"  {hit['t']:7.3f}s  {hit['digit']}")
        if not hits:
            print("  no tones found (silence or out-of-band digits)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
