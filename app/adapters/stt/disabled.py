from __future__ import annotations

from app.adapters.stt.base import TranscriptionResult


class DisabledSTT:
    name = "disabled"

    async def transcribe(self, audio_path: str, language: str | None = None) -> TranscriptionResult:
        return TranscriptionResult(status="disabled")
