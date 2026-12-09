from __future__ import annotations

from app.adapters.speech.stt.base import TranscriptionResult


class DisabledSTT:
    name = "disabled"

    async def preload(self) -> None:
        return None

    async def transcribe(self, audio_path: str, language: str | None = None) -> TranscriptionResult:
        return TranscriptionResult(status="disabled")
