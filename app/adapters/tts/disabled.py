from __future__ import annotations

from app.core.errors import ApiError


class DisabledTTS:
    name = "disabled"

    async def preload(self) -> None:
        return None

    async def synthesize(self, text: str, voice: str, output_path_base: str):
        raise ApiError(
            status_code=422,
            code="tts_disabled",
            message="no TTS provider configured; upload a WAV file or use an existing message_id",
        )
