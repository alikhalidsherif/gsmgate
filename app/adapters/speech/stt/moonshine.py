from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from app.adapters.speech.stt.base import TranscriptionResult

log = logging.getLogger(__name__)

# On real 8 kHz phone audio 'base' sometimes emits only start/end tokens
# (empty transcript), while 'tiny' still decodes. Fall back rather than
# returning nothing.
FALLBACK_MODEL = "moonshine/tiny"


class MoonshineSTT:
    """Local speech-to-text via Moonshine (MIT), ONNX runtime on CPU.

    Moonshine is built for edge/CPU inference, which fits this gateway box
    (2 cores, no GPU). The ONNX session is loaded lazily on first use and
    transcription runs in a thread so call control is never blocked.
    """

    name = "moonshine"

    def __init__(self, model: str = "moonshine/base") -> None:
        self.model_name = model
        self._model = None
        self._fallback = None
        self._tokenizer = None

    def _load(self, model_name: str):
        from moonshine_onnx import MoonshineOnnxModel

        return MoonshineOnnxModel(model_name=model_name)

    def _transcribe_sync(self, audio_path: str) -> TranscriptionResult:
        import moonshine_onnx

        if self._tokenizer is None:
            self._tokenizer = moonshine_onnx.load_tokenizer()
        if self._model is None:
            self._model = self._load(self.model_name)
        audio = moonshine_onnx.load_audio(audio_path)
        # load_audio already returns shape [batch, samples].
        text = self._tokenizer.decode_batch(self._model.generate(audio))[0].strip()
        if not text:
            if self._fallback is None:
                self._fallback = self._load(FALLBACK_MODEL)
            text = self._tokenizer.decode_batch(self._fallback.generate(audio))[0].strip()
        if not text:
            return TranscriptionResult(status="empty")
        return TranscriptionResult(status="done", text=text)

    async def transcribe(self, audio_path: str, language: str | None = None) -> TranscriptionResult:
        if not Path(audio_path).is_file():
            return TranscriptionResult(status="failed", error=f"audio file not found: {audio_path}")
        try:
            return await asyncio.to_thread(self._transcribe_sync, audio_path)
        except Exception as exc:  # noqa: BLE001 - never let STT break a call
            log.warning("stt_failed", extra={"error_detail": str(exc)})
            return TranscriptionResult(status="failed", error=str(exc))
