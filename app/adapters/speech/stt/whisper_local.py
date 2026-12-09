from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from app.adapters.speech.stt.base import TranscriptionResult

log = logging.getLogger(__name__)


class WhisperLocalSTT:
    """Local speech-to-text via faster-whisper (CTranslate2, CPU int8).

    The model is loaded lazily on first use and transcription runs in a
    thread so the event loop (call control) is never blocked.
    """

    name = "whisper_local"

    def __init__(self, model_size: str = "base", device: str = "cpu", compute_type: str = "int8") -> None:
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self._model = None

    def _load(self):
        from faster_whisper import WhisperModel

        return WhisperModel(self.model_size, device=self.device, compute_type=self.compute_type)

    async def preload(self) -> None:
        """Load the model ahead of the first transcript (lazy load costs ~2s)."""
        if self._model is None:
            self._model = await asyncio.to_thread(self._load)

    def _transcribe_sync(self, audio_path: str, language: str | None) -> TranscriptionResult:
        if self._model is None:
            self._model = self._load()
        segments, info = self._model.transcribe(audio_path, language=language, vad_filter=True)
        text = " ".join(seg.text.strip() for seg in segments).strip()
        if not text:
            return TranscriptionResult(status="empty")
        return TranscriptionResult(status="done", text=text)

    async def transcribe(self, audio_path: str, language: str | None = None) -> TranscriptionResult:
        if not Path(audio_path).is_file():
            return TranscriptionResult(status="failed", error=f"audio file not found: {audio_path}")
        try:
            return await asyncio.to_thread(self._transcribe_sync, audio_path, language)
        except Exception as exc:  # noqa: BLE001 - never let STT break a call
            log.warning("stt_failed", extra={"error_detail": str(exc)})
            return TranscriptionResult(status="failed", error=str(exc))
