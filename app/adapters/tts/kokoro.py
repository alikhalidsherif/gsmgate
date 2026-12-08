from __future__ import annotations

import asyncio
import logging
from pathlib import Path

log = logging.getLogger(__name__)

# Kokoro ships 54 voices; af_heart is the default American-English female
# voice and the one most commonly used for phone-style announcements.
DEFAULT_VOICE = "af_heart"


class KokoroTTS:
    """Local neural TTS via Kokoro-82M (Apache 2.0), ONNX-free torch pipeline.

    Kokoro is ~82M parameters and runs on plain CPU, which is what this
    gateway box has. Synthesis runs in a thread so call control is never
    blocked. The pipeline is loaded lazily on first use.
    """

    name = "kokoro"

    def __init__(self, voice: str = DEFAULT_VOICE, sample_rate: int = 24000) -> None:
        self.voice = voice
        self.sample_rate = sample_rate
        self._pipeline = None

    def _load(self, voice: str):
        from kokoro import KPipeline

        # Kokoro's pipeline is per-language; the first letter of the voice
        # name selects it ('a' = American English, 'b' = British, ...).
        return KPipeline(lang_code=(voice or self.voice)[0])

    def _synthesize_sync(self, text: str, voice: str, output_path_base: str) -> str:
        import numpy as np
        import soundfile as sf

        voice = voice or self.voice
        if self._pipeline is None:
            self._pipeline = self._load(voice)
        pieces = []
        for _, _, audio in self._pipeline(text, voice=voice):
            if audio is None:
                continue
            pieces.append(audio.detach().cpu().numpy() if hasattr(audio, "detach") else np.asarray(audio))
        if not pieces:
            raise RuntimeError("kokoro produced no audio")
        samples = np.concatenate(pieces).astype("float32")
        out = f"{output_path_base}.wav"
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        sf.write(out, samples, self.sample_rate, subtype="PCM_16")
        return out

    async def preload(self) -> None:
        """Load the Kokoro pipeline into memory ahead of the first request."""
        if self._pipeline is None:
            self._pipeline = await asyncio.to_thread(self._load, self.voice)

    async def synthesize(self, text: str, voice: str, output_path_base: str) -> str:
        return await asyncio.to_thread(self._synthesize_sync, text, voice, output_path_base)
