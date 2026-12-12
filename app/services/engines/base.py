"""Conversation engines: the pluggable brain of a realtime call.

The media server only moves bytes; an engine decides what to do with them.
Two engines exist:
- TurnEngine: VAD -> STT -> brain -> TTS (config-selected shims).
- DuplexEngine: speech-to-speech over a duplex API (Gemini Live).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

import numpy as np

SAMPLE_RATE = 8000
CHUNK = 160  # 20 ms of 8 kHz
FRAME_MS = 20


class MediaIO(Protocol):
    """The audio surface an engine talks to (implemented by MediaSession)."""

    def frames(self) -> AsyncIterator[np.ndarray]:
        """Yield 8 kHz slin chunks from the caller until the line closes."""
        ...

    async def send(self, pcm: bytes) -> None:
        """Queue audio for playback to the caller."""
        ...

    def barge_in(self) -> None:
        """Drop queued playback (the caller started talking)."""
        ...


class ConversationEngine(Protocol):
    name: str

    async def run(self, io: MediaIO) -> None:
        """Handle the call until the line closes."""
        ...


def build_engine(settings, brain, tts, profiles=None) -> ConversationEngine:
    if settings.conversation_brain == "gemini_live":
        from .duplex import DuplexEngine

        # ``profiles`` backs the remember tool: without it the model simply
        # has no memory tool declared on the session.
        return DuplexEngine(settings, profiles=profiles)
    from .turn import TurnEngine

    return TurnEngine(settings, brain, tts)
