# Speech models on the gateway box

Benchmarked on the actual host (Lenovo V145-15AST: AMD A6-9225, 2 cores, 7.2 GB
RAM, no GPU) against a real 12.5 s phone recording.

## Silence detection (recording stop)

ARI recording passes `silencethreshold = -1`, so Asterisk falls back to the
global `silencethreshold` in `/etc/asterisk/asterisk.conf`. It was unset
(default 128, effectively never firing on GSM noise) and is now `500`.

Measured on real recordings, in Asterisk's metric (mean absolute sample per
20 ms frame): ambient noise ~50-120, speech ~3000, quiet speech ~1300. So 500
sits above the noise floor and below speech: it stops a few seconds after the
caller really stops talking, without cutting them off mid-pause. Too high
(2500) drops quiet speech; too low (128) never stops.

`GSMGATE_RECORD_SILENCE_SECONDS` (default 5) is how long silence must last.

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

## Sound files on Asterisk 20.22

The sounds directory is **owned by gsmgate**: `GSMGATE_ASTERISK_SOUNDS_DIR`
(by default `data/sounds/`) holds every message and reply, and Asterisk is
pointed at it with a symlink so there is exactly one place files live:

```bash
sudo mv /var/lib/asterisk/sounds/en /var/lib/asterisk/sounds/en.dist
sudo ln -s "$PWD/data/sounds" /var/lib/asterisk/sounds/en
```

Asterisk's stock prompt set is copied in once from `en.dist`. Never install
message sounds by hand: `MessageService` writes each TTS line there (as a
plain 8 kHz mono pcm_s16le WAV, because `format_wav` rejects some TTS headers
such as a `LIST` chunk with `Unable to open ... (format (slin192))`).
A sound that is missing makes playback "finish" instantly, so the gateway
checks for the file before dialing the playback step and fails the call with
`message_sound_missing` instead of pretending it was delivered.
