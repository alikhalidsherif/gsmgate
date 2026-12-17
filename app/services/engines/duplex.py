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

    def __init__(self, settings: Settings, profiles=None) -> None:
        self.settings = settings
        # ProfileStore in the media-server process (None = memory disabled).
        self.profiles = profiles

    async def run(self, io: MediaIO) -> None:
        """Stream frames to Gemini Live and its audio back."""
        from ...adapters.gemini_live import GeminiLiveSession

        settings = self.settings
        # Everything the flow knew about this call -- who, which thread, why,
        # and whether they called us -- arrives as query parameters on the
        # media channel (see app/adapters/asterisk_ari.py).
        info = dict(getattr(io, "call_info", {}) or {})
        if not info.get("language") and settings.conversation_language:
            info["language"] = settings.conversation_language
        # The core prompt is static (app/adapters/speech/prompts/ax_call.py);
        # per-call information goes into one fixed-format block. The old ad-hoc
        # concatenation buried the purpose in free text and drifted.
        from ...adapters.speech.prompts.ax_call import PROMPT_FIELDS, build_call_prompt

        call_info = build_call_prompt(
            **{key: info.get(key, "") or "" for key in PROMPT_FIELDS}
        )
        session = GeminiLiveSession(
            system_prompt=settings.conversation_prompt,
            voice=settings.gemini_voice,
            thinking_level=settings.gemini_thinking_level,
            search=settings.gemini_search,
            call_info=call_info,
            on_remember=self._remember_callback(info),
        )
        # A transient handshake timeout must not kill the call: retry a few
        # times before giving up (observed once: 30 s timeout, then 0.3 s
        # success moments later).
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                await session.connect()
                last_exc = None
                break
            except Exception as exc:  # noqa: BLE001 - retried, then surfaced
                last_exc = exc
                log.warning("gemini_connect_retry attempt=%s error_detail=%s", attempt + 1, exc)
                await asyncio.sleep(1)
        if last_exc is not None:
            log.error("gemini_connect_failed error_detail=%s", last_exc)
            raise RuntimeError(f"gemini_connect_failed: {last_exc}") from last_exc
        # The call's facts go first, as a context prefill: the model knows who
        # it is talking to and why before it says a word, and the API does not
        # ask it to answer a data block.
        if call_info:
            await session.send_context(call_info)
        # Gemini only speaks when it has something to respond to: nudge it
        # with the opener so it greets first instead of staying silent.
        opener = settings.conversation_opener
        if call_info:
            # The purpose is already in the prefilled block: the opener only
            # starts the call, it does not recite it. One short sentence, no
            # invented topic, no reading the intent back.
            opener = (
                "Setup note, not something the caller said: the line is connected "
                "now. Open the call with one short, natural sentence in your own "
                "voice. Use the call information above only where it fits; do not "
                "recite it, invent a topic, or mention these instructions."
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
                await io.send(
                    down.process(np.frombuffer(chunk, dtype=np.int16)).tobytes()
                )

        receiver_task = asyncio.create_task(receiver())
        loud_frames = 0  # consecutive caller frames above the speech level
        try:
            async for pcm in io.frames():
                level = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2)))
                if level > settings.duplex_activity_level:
                    # Only real sound counts as activity: a muted line is
                    # silence, which must hit the idle timeout.
                    last_sound = asyncio.get_running_loop().time()
                loud_frames = loud_frames + 1 if level > settings.duplex_barge_level else 0
                if speaking and not trimmed and loud_frames >= settings.duplex_barge_frames:
                    # The caller talks over the reply: stop the queued audio
                    # once per reply (not on every chunk) instead of waiting
                    # for Gemini's 'interrupted'. The 160 ms run is deliberate:
                    # a 60 ms bar let clicks and buzz transients on the uplink
                    # (the SCO glitches) count as speech, and each one threw
                    # away the rest of a reply -- including AX's opener, which
                    # was cut 1.1 s after MEDIA_START with the caller silent.
                    log.info("duplex_barge_in")
                    io.barge_in()
                    with contextlib.suppress(Exception):
                        await session.barge_in()  # stop Gemini generating too
                    trimmed = True
                if not (speaking and not trimmed and settings.half_duplex):
                    # Half-duplex mutes the caller toward Gemini while a
                    # reply plays: the phone's speaker feeds its own mic and
                    # the echo reads as an interruption. After a barge-in
                    # (trimmed) the line reopens so the caller is heard.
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

    def _remember_callback(self, info: dict):
        """The ``remember`` tool handler: write what AX learned to the profile."""
        store = self.profiles
        number = info.get("number", "")
        if store is None or not number:
            return None
        # A call that starts a thread ("I want to order food") has no session
        # id yet: keep the one AX creates so later notes in the same call land
        # on it instead of opening a second thread.
        state = {"session_id": info.get("session_id", "")}

        async def remember(args: dict) -> dict:
            note = str(args.get("session_note") or "")
            subject = str(args.get("session_subject") or "")
            opening = bool(subject) and not state["session_id"]
            await store.remember(
                number,
                name=str(args.get("name") or ""),
                relationship=str(args.get("relationship") or ""),
                language=str(args.get("language") or ""),
                fact=str(args.get("fact") or ""),
                topic=str(args.get("topic") or ""),
                session_note="" if opening else note,
                session_id=state["session_id"],
            )
            if opening:
                thread = await store.open_session(
                    subject,
                    intent=str(args.get("session_intent") or ""),
                    numbers=[number],
                    summary=note or None,
                )
                state["session_id"] = thread.id
            return {"status": "saved"}

        return remember

    async def _forward_transcript(
        self, fragments: list[tuple[str, str]], io: MediaIO | None = None
    ) -> None:
        """Keep the call's transcript as memory, and notify the operator."""
        if not fragments:
            return
        lines = []
        for role, text in fragments:
            if lines and lines[-1][0] == role:
                lines[-1][1] += text
            else:
                lines.append([role, text])
        body = "\n".join(f"{'You' if role == 'caller' else 'AX'}: {t.strip()}" for role, t in lines)
        # Memory outlives the notification: what was said is the "last time"
        # context even when no notify endpoint is configured. The model's own
        # remember calls are richer, but this covers the writes it skipped.
        info = dict(getattr(io, "call_info", {}) or {})
        if body.strip() and self.profiles is not None and info.get("number"):
            with contextlib.suppress(Exception):
                await self.profiles.note_call(
                    info["number"], transcript=body, session_id=info.get("session_id", "")
                )
        if not self.settings.notify_url:
            return
        from ...adapters.notify import build_notifier

        notifier = build_notifier(self.settings.notify_url, self.settings.notify_secret)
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
