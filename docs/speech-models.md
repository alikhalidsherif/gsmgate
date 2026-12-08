# Speech models on the gateway box

Benchmarked on the actual host (Lenovo V145-15AST: AMD A6-9225, 2 cores, 7.2 GB
RAM, no GPU) against a real 12.5 s phone recording.

## STT

| Model (faster-whisper, int8) | Load | Transcribe 12.5 s | Verdict |
|---|---|---|---|
| base | ~2 s | 2.2 s (~5.7x realtime) | Default. Fast enough for post-call. |
| small | 777 s (cold download) | 31.5 s (0.4x realtime) | Too slow here, and not more accurate on 8 kHz phone audio. Do not use. |
| moonshine/base (ONNX) | 7.5 s | 1.4 s (~8.9x realtime) | Fastest, but returns empty text on some phone audio. |
| moonshine/tiny (ONNX) | ~1 s | ~1 s | Handles noisy phone audio, less accurate than whisper base. |

Moonshine is wired in as `GSMGATE_STT_PROVIDER=moonshine`; the adapter falls back
from base to tiny when base returns nothing. Whisper stays the default because
it is more accurate on real phone recordings, which is what the gateway gets.

Rule: on this hardware stay at `base`. Anything larger is slower than
realtime across 2 cores.

## TTS

| Model | Params | License | CPU fit |
|---|---|---|---|
| Piper (current) | ~15M | MIT | Excellent, least natural |
| Kokoro-82M | 82M | Apache 2.0 | Good - runs on plain CPU (even a Pi), MOS 4.2/5 |

Kokoro is the upgrade: clearly better voice quality while still CPU-only.
Anything better (Chatterbox, Qwen3-TTS, Fish S2 Pro, Voxtral, Dia 2) needs a
GPU or 4 GB+ and is out of scope for this box.
