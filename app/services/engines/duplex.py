"""Duplex engine: speech-to-speech over Gemini Live."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re

import numpy as np

from ...core.config import Settings
from .base import SAMPLE_RATE, MediaIO
from .resample import Resampler

log = logging.getLogger("gsmgate.media")

# The caller's own words that make ending the call legitimate.
_SAID_BYE = re.compile(r"\b(bye|goodbye|good bye|hang up|end the call|that's all|thats all)\b")


class DuplexEngine:
    name = "gemini_live"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def run(self, io: MediaIO) -> None:
        """Stream frames to Gemini Live and its audio back."""
        from ...adapters.gemini_live import GeminiLiveSession

        session = GeminiLiveSession(
            system_prompt=self.settings.conversation_prompt,
            voice=self.settings.gemini_voice,
            thinking_level=self.settings.gemini_thinking_level,
            search=self.settings.gemini_search,
        )
        try:
            await session.connect()
        except Exception as exc:  # noqa: BLE001 - surface it as a call error
            log.error("gemini_connect_failed error_detail=%s", exc)
            raise RuntimeError(f"gemini_connect_failed: {exc}") from exc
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

        sender_task = asyncio.create_task(sender())
        idle_timeout = self.settings.conversation_idle_timeout_seconds
        last_sound = asyncio.get_running_loop().time()
        speaking = False
        trimmed = False  # barge-in already fired for the current reply
        caller_said_bye = False

        async def watchdog() -> None:
            # End the call ourselves when Gemini asks to (end_call tool) or
            # when nobody has spoken for a while.
            nonlocal last_sound, caller_said_bye
            while True:
                await asyncio.sleep(1)
                silent_for = asyncio.get_running_loop().time() - last_sound
                if session.end_requested.is_set():
                    # The model asked to hang up. Honor it only when the
                    # caller's own last words said goodbye: the model saying
                    # "okay, I'll end it" mid-conversation must not drop the
                    # line.
                    if caller_said_bye or silent_for >= max(idle_timeout, 60):
                        log.info("duplex_end_requested_by_model")
                        return
                    log.info(
                        "duplex_end_ignored silence_seconds=%s", round(silent_for, 1)
                    )
                    session.end_requested.clear()
                if speaking:
                    # A reply is still playing: that is activity, not silence.
                    last_sound = asyncio.get_running_loop().time()
                    continue
                if idle_timeout > 0 and silent_for > idle_timeout:
                    log.info("duplex_idle_timeout seconds=%s", idle_timeout)
                    return
        watchdog_task = asyncio.create_task(watchdog())

        async def receiver() -> None:
            # Independent of the caller's frames: a reply must not stall
            # because the caller paused between chunks.
            nonlocal speaking, trimmed
            while True:
                chunk = await session.audio_out.get()
                if not chunk:  # turn boundary
                    speaking = False
                    trimmed = False
                    continue
                speaking = True
                await io.send(
                    down.process(np.frombuffer(chunk, dtype=np.int16)).tobytes()
                )

        receiver_task = asyncio.create_task(receiver())
        loud_frames = 0  # consecutive caller frames above the speech level
        try:
            async for pcm in io.frames():
                level = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2)))
                if level > 500:
                    # Only real sound counts as activity: a muted line is
                    # silence, which must hit the idle timeout.
                    last_sound = asyncio.get_running_loop().time()
                loud_frames = loud_frames + 1 if level > 800 else 0
                if speaking and not trimmed and loud_frames >= 3:
                    # The caller talks over the reply: stop the queued audio
                    # once per reply (not on every chunk) instead of waiting
                    # for Gemini's 'interrupted'.
                    log.info("duplex_barge_in")
                    io.barge_in()
                    with contextlib.suppress(Exception):
                        await session.barge_in()  # stop Gemini generating too
                    trimmed = True
                await uplink.put(up.process(pcm).tobytes())
                # The model may only end the call when the CALLER's most
                # recent words were a goodbye (not a stray "bye" earlier).
                caller_text = [t for r, t in session.transcript if r == "caller"]
                if caller_text and _SAID_BYE.search(caller_text[-1].lower()):
                    caller_said_bye = True
                elif caller_text:
                    caller_said_bye = False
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
            log.info("duplex_closing")
            with contextlib.suppress(Exception):
                await asyncio.wait_for(session.close(), timeout=10)
            log.info("duplex_closed")
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._forward_transcript(session.transcript, io), timeout=45)
            log.info("duplex_notified")

    async def _forward_transcript(
        self, fragments: list[tuple[str, str]], io: MediaIO | None = None
    ) -> None:
        """Send the call transcript (and AX's reply audio) to the notify endpoint."""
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
        audio_path = None
        # Prefer the full call (both sides); reply_audio is Gemini only.
        mixed = getattr(io, "call_audio", None) or getattr(io, "reply_audio", None)
        if mixed:
            raw = bytes(mixed)
            if raw.strip(b"\x00"):
                import tempfile
                import wave

                with tempfile.NamedTemporaryFile(
                    prefix="gsmgate-call-", suffix=".wav", delete=False
                ) as tmp:
                    audio_path = tmp.name
                with wave.open(audio_path, "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(SAMPLE_RATE)
                    w.writeframes(raw)
        await notifier.notify(
            f"Call transcript\n\n{body}",
            call_id="conversation",
            recording_id=None,
            audio_path=audio_path,
        )
