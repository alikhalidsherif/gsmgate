"""Duplex engine: speech-to-speech over Gemini Live."""

from __future__ import annotations

import asyncio
import logging

import numpy as np

from ...core.config import Settings
from .base import SAMPLE_RATE, MediaIO
from .resample import Resampler

log = logging.getLogger("gsmgate.media")


class DuplexEngine:
    name = "gemini_live"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def run(self, io: MediaIO) -> None:
        """Stream frames to Gemini Live and its audio back."""
        from ...adapters.gemini_live import GeminiLiveSession

        session = GeminiLiveSession(system_prompt=self.settings.conversation_prompt)
        await session.connect()
        # Gemini only speaks when it has something to respond to: nudge it
        # with the opener so it greets first instead of staying silent.
        opener = self.settings.conversation_opener
        if opener:
            await session.send_text(opener)
        up = Resampler(SAMPLE_RATE, 16000)
        down = Resampler(24000, SAMPLE_RATE)
        uplink: asyncio.Queue[bytes | None] = asyncio.Queue()

        async def sender() -> None:
            # One sender keeps frames in order: send_audio awaits the socket.
            while True:
                frame = await uplink.get()
                if frame is None:
                    return
                await session.send_audio(frame)

        async def receiver() -> None:
            # Independent of the caller's frames: a reply must not stall
            # because the caller paused between chunks.
            while True:
                chunk = await session.audio_out.get()
                if not chunk:  # turn boundary
                    continue
                await io.send(
                    down.process(np.frombuffer(chunk, dtype=np.int16)).tobytes()
                )

        sender_task = asyncio.create_task(sender())
        receiver_task = asyncio.create_task(receiver())
        idle_timeout = self.settings.conversation_idle_timeout_seconds
        last_sound = asyncio.get_running_loop().time()

        async def watchdog() -> None:
            # End the call ourselves when Gemini asks to (end_call tool) or
            # when nobody has spoken for a while.
            nonlocal last_sound
            while True:
                await asyncio.sleep(1)
                if session.end_requested.is_set():
                    log.info("duplex_end_requested_by_model")
                    return
                if (
                    idle_timeout > 0
                    and asyncio.get_running_loop().time() - last_sound > idle_timeout
                ):
                    log.info("duplex_idle_timeout seconds=%s", idle_timeout)
                    return

        watchdog_task = asyncio.create_task(watchdog())
        try:
            async for pcm in io.frames():
                last_sound = asyncio.get_running_loop().time()
                await uplink.put(up.process(pcm).tobytes())
                if watchdog_task.done():
                    break
        finally:
            log.info(
                "duplex_summary uplink_bytes=%s downlink_chunks=%s transcript_fragments=%s",
                session.sent_bytes,
                session.received_chunks,
                len(session.transcript),
            )
            await uplink.put(None)
            sender_task.cancel()
            receiver_task.cancel()
            watchdog_task.cancel()
            await session.close()
            await self._forward_transcript(session.transcript)

    async def _forward_transcript(self, fragments: list[tuple[str, str]]) -> None:
        """Send the call transcript to the notify endpoint, merged per speaker."""
        if not fragments or not self.settings.notify_url:
            return
        from ...adapters.notify import build_notifier

        notifier = build_notifier(self.settings.notify_url, self.settings.notify_secret)
        lines = []
        for role, text in fragments:
            if lines and lines[-1][0] == role:
                lines[-1][1] += text
            else:
                lines.append([role, text])
        body = "\n".join(f"{'You' if role == 'caller' else 'AX'}: {t.strip()}" for role, t in lines)
        await notifier.notify(
            f"Call transcript\n\n{body}", call_id="conversation", recording_id=None
        )
