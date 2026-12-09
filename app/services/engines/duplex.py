"""Duplex engine: speech-to-speech over Gemini Live."""

from __future__ import annotations

import asyncio

import numpy as np

from ...core.config import Settings
from .base import SAMPLE_RATE, MediaIO
from .resample import Resampler


class DuplexEngine:
    name = "gemini_live"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def run(self, io: MediaIO) -> None:
        """Stream frames to Gemini Live and its audio back."""
        from ...adapters.gemini_live import GeminiLiveSession

        session = GeminiLiveSession(system_prompt=self.settings.conversation_prompt)
        await session.connect()
        up = Resampler(SAMPLE_RATE, 16000)
        down = Resampler(24000, SAMPLE_RATE)
        sender: asyncio.Task | None = None
        try:
            async for pcm in io.frames():
                sender = asyncio.create_task(session.send_audio(up.process(pcm).tobytes()))
                while not session.audio_out.empty():
                    chunk = session.audio_out.get_nowait()
                    if not chunk:  # turn boundary
                        continue
                    await io.send(
                        down.process(np.frombuffer(chunk, dtype=np.int16)).tobytes()
                    )
        finally:
            if sender:
                sender.cancel()
            await session.close()
