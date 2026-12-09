from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class TranscriptionResult:
    status: str
    text: str | None = None
    error: str | None = None


class STTProvider:
    name: str = "base"

    async def transcribe(self, audio_path: str, language: str | None = None) -> TranscriptionResult:
        raise NotImplementedError
