"""Duplex engine: speech-to-speech over Gemini Live."""

from __future__ import annotations

import asyncio
import contextlib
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

        settings = self.settings
        intent = getattr(io, "intent", "") or ""
        call_context = getattr(io, "call_context", "") or ""
        # The call's intent is part of the prompt: without it the model has
        # no idea why it is on the line and invents a topic.
        prompt = settings.conversation_prompt
        if intent:
            prompt = (prompt + "\n" if prompt else "") + f"What this call is about: {intent}"
        if call_context:
            prompt += f"\nBackground you know: {call_context}"
        session = GeminiLiveSession(
            system_prompt=prompt,
            voice=settings.gemini_voice,
            thinking_level=settings.gemini_thinking_level,
            search=settings.gemini_search,
        )
        try:
            await session.connect()
        except Exception as exc:  # noqa: BLE001 - surface it as a call error
            log.error("gemini_connect_failed error_detail=%s", exc)
            raise RuntimeError(f"gemini_connect_failed: {exc}") from exc
        # Gemini only speaks when it has something to respond to: nudge it
        # with the opener so it greets first instead of staying silent.
        # When the call carries an intent, the opener is that intent rather
        # than a canned line the model can only respond to at random.
        opener = settings.conversation_opener
        if intent:
            opener = (
                f"Start this call now. This is what it is about: {intent}. "
                "Open with one short, natural sentence that starts exactly that, "
                "in your own voice."
            )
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

        async def watchdog() -> None:
            # End the call when nobody has spoken for a while; the caller
            # hanging up is handled by the hangup event.
            nonlocal last_sound
            while True:
                await asyncio.sleep(1)
                silent_for = asyncio.get_running_loop().time() - last_sound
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
                audio = down.process(np.frombuffer(chunk, dtype=np.int16))
                if echo_guard > 0:
                    # The caller is talking: keep the downlink quiet.
                    # On a speakerphone the phone's own playback loops
                    # back into its mic and howls; attenuating while the
                    # caller is loud breaks the loop without muting the
                    # reply for good.
                    audio = (audio * echo_guard // 100).astype(np.int16)
                await io.send(audio.tobytes())

        receiver_task = asyncio.create_task(receiver())
        loud_frames = 0  # consecutive caller frames above the speech level
        echo_guard = 100  # downlink gain while the caller is speaking (%)
        try:
            async for pcm in io.frames():
                level = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2)))
                if level > 500:
                    # Only real sound counts as activity: a muted line is
                    # silence, which must hit the idle timeout.
                    last_sound = asyncio.get_running_loop().time()
                loud_frames = loud_frames + 1 if level > 800 else 0
                # Duck the downlink while the caller is loud (speakerphone
                # echo howls otherwise), restore it shortly after.
                echo_guard = 25 if loud_frames >= 2 else 100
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
            # The caller hung up mid-sentence: Gemini's final input
            # transcription of those words arrives shortly after the audio.
            # Give it a moment before closing the socket, or the transcript
            # loses whatever the caller said last.
            await asyncio.sleep(2)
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
