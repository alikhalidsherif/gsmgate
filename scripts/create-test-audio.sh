#!/usr/bin/env bash
# Generate a test WAV without needing ffmpeg/sox (pure Python).
# Usage: ./create-test-audio.sh [output.wav] [seconds] [freq]
set -euo pipefail
OUT="${1:-test-message.wav}"
SECS="${2:-2.0}"
FREQ="${3:-440}"

python3 - "$OUT" "$SECS" "$FREQ" <<'PY'
import math, struct, sys, wave

out, secs, freq = sys.argv[1], float(sys.argv[2]), int(sys.argv[3])
rate = 8000
with wave.open(out, "wb") as w:
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(rate)
    frames = bytearray()
    for i in range(int(rate * secs)):
        env = min(1.0, i / rate * 8, (int(rate * secs) - i) / (rate * 0.1))
        sample = int(12000 * env * math.sin(2 * math.pi * freq * i / rate))
        frames += struct.pack("<h", sample)
    w.writeframes(bytes(frames))
print(f"wrote {out} ({secs}s @ {freq}Hz)")
PY
