"""Realtime conversation media server for gsmgate.

Asterisk's chan_websocket connects to this process (ARI externalMedia with
transport=websocket). Binary frames carry 8 kHz slin audio in both directions;
text frames are control messages.

This process is transport only: it moves audio between the phone and a
ConversationEngine (app/services/engines/), which decides what to do with it.
  - turn engine: VAD -> STT -> brain -> TTS, with barge-in.
  - duplex engine: speech-to-speech (Gemini Live).

Run:  python -m app.services.media_server --port 8765
Asterisk: /etc/asterisk/websocket_client.conf
    [gsmgate]
    type = websocket_client
    connection_type = per_call_config
    uri = ws://127.0.0.1:8765
    protocols = media
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import time
from collections.abc import AsyncIterator

import numpy as np
import websockets

from app.adapters.brains.brain import build_brain
from app.core.config import Settings
from app.services.engines import CHUNK, SAMPLE_RATE, build_engine

log = logging.getLogger("gsmgate.media")


class MediaSession:
    """One call's transport: frames in, frames out, plus playback pacing."""

    def __init__(self, ws, intent: str = "", call_context: str = "") -> None:
        self.ws = ws
        self.intent = intent
        self.call_context = call_context
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.player: asyncio.Task | None = None
        self.in_bytes = 0  # audio received from Asterisk (the caller's voice)
        self.in_frames = 0
        self.out_bytes = 0  # audio sent to Asterisk (what the caller hears)
        self.reply_audio = bytearray()  # what AX said, for the notify bot
        self.call_audio = bytearray()  # both sides, for the call recording
        self._tx_pending = np.zeros(0, dtype=np.int16)  # partial outbound frame
        self.closed = asyncio.Event()  # set when the media WebSocket ends

    async def frames(self) -> AsyncIterator[np.ndarray]:
        """Yield 8 kHz slin chunks from the caller until the line closes."""
        pending = np.zeros(0, dtype=np.int16)
        async for message in self.ws:
            if isinstance(message, str):
                log.info("control: %s", message[:200])
                continue
            self.in_bytes += len(message)
            pending = np.concatenate([pending, np.frombuffer(message, dtype=np.int16)])
            # Asterisk may deliver 10 ms chunks (160 samples), not whole
            # 20 ms frames: buffer until a full frame is available.
            while len(pending) >= CHUNK:
                frame, pending = pending[:CHUNK], pending[CHUNK:]
                self.in_frames += 1
                self.call_audio.extend(frame.tobytes())
                yield frame
        # The line closed mid-frame: keep the tail instead of dropping it,
        # so the last words reach the model and the recording.
        if len(pending):
            self.in_frames += 1
            self.call_audio.extend(pending.tobytes())
            yield pending

    async def send(self, pcm: bytes) -> None:
        # Re-frame into exact 20 ms chunks: Gemini's chunks are arbitrary
        # sizes, and playing a 50 ms chunk in one 20 ms slot makes the audio
        # stutter with gaps.
        pending = np.concatenate(
            [self._tx_pending, np.frombuffer(pcm, dtype=np.int16)]
        )
        frame_bytes = CHUNK * 2
        whole = len(pending) * 2 // frame_bytes * frame_bytes
        for start in range(0, whole, frame_bytes):
            await self.queue.put(pending[start // 2 : (start + frame_bytes) // 2].tobytes())
        self._tx_pending = pending[whole // 2 :]

    def barge_in(self) -> None:
        self._tx_pending = np.zeros(0, dtype=np.int16)
        while not self.queue.empty():
            self.queue.get_nowait()

    async def _playback(self) -> None:
        """Drain the playback queue into the WebSocket, paced by sample count.

        Slots are 20 ms of audio, but the resampler emits whatever it
        produced, not exact frames. Pacing one slot per 20 ms regardless of
        its size would either underrun or build delay, so pace by the audio
        each slot actually carries. (Filling idle time with explicit silence
        made things worse on a real call: it delayed speech behind the pacer
        without helping the phone's decoder.)
        """
        next_at = time.monotonic()
        while True:
            frame = await self.queue.get()
            try:
                if frame is None:
                    return
                now = time.monotonic()
                if next_at > now:
                    await asyncio.sleep(next_at - now)
                await self.ws.send(frame)
                self.out_bytes += len(frame)
                self.reply_audio.extend(frame)
                self.call_audio.extend(frame)
                played = len(frame) / (SAMPLE_RATE * 2)
                next_at = max(next_at, time.monotonic()) + played
            except Exception as exc:  # noqa: BLE001 - a dead socket must not wedge the session
                log.warning("playback_failed error_detail=%s", exc)
                return
            finally:
                self.queue.task_done()

    async def run(self, engine) -> None:
        self.player = asyncio.create_task(self._playback())
        try:
            await engine.run(self)
            # Let queued reply audio finish playing before the line closes:
            # an engine that ends the call right after a sentence must not
            # truncate it. Bounded, and give up early if the player died:
            # a dead peer must not hang the session.
            deadline = time.monotonic() + 30
            while (
                not self.queue.empty() and not self.player.done() and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.05)
        finally:
            self.closed.set()
            await self.queue.put(None)
            self.player.cancel()


async def serve(port: int, settings: Settings) -> None:
    brain = build_brain(
        settings.brain_provider,
        settings.brain_url,
        settings.brain_secret,
        settings.brain_timeout_seconds,
    )
    tts = None
    if settings.conversation_brain != "gemini_live" and settings.tts_provider == "kokoro":
        # Only the turn engine speaks through TTS; in Gemini Live mode the
        # model returns audio itself, so preloading ~1.4 GB of Kokoro on
        # this box would be wasted memory.
        from app.adapters.speech.tts.kokoro import KokoroTTS

        tts = KokoroTTS(voice=settings.tts_voice or "")
        await tts.preload()
        log.info("tts_preloaded")
    engine = build_engine(settings, brain, tts)

    async def handler(ws) -> None:
        log.info("media_connected")
        # What this call is about, forwarded by externalMedia as query
        # parameters on the WebSocket URL (intent / call_context).
        from urllib.parse import parse_qs, urlparse

        query = parse_qs(urlparse(getattr(ws, "request_uri", None) or getattr(ws, "path", "") or "").query)
        intent = (query.get("intent") or [""])[0]
        call_context = (query.get("call_context") or [""])[0]
        session = MediaSession(ws, intent=intent, call_context=call_context)
        try:
            await session.run(engine)
        except websockets.ConnectionClosed:
            pass
        finally:
            log.info(
                "media_summary in_bytes=%s in_frames=%s out_bytes=%s",
                session.in_bytes,
                session.in_frames,
                session.out_bytes,
            )
            log.info("media_disconnected")

    async with websockets.serve(handler, "127.0.0.1", port, max_size=None):
        log.info("media_server_listening port=%s", port)
        await asyncio.Future()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(serve(args.port, Settings()))


if __name__ == "__main__":
    main()
