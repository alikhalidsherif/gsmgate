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
from app.services.engines import CHUNK, FRAME_MS, SAMPLE_RATE, build_engine

log = logging.getLogger("gsmgate.media")

# Frames are paced by the clock but delivered with jitter (asyncio sleep
# overshoot, WebSocket bursts): a frame that lands 0.5-3 ms late is still part
# of the same run of speech. Gaps shorter than this are jitter, not silence.
_JITTER_GAP = int(SAMPLE_RATE * 0.04) * 2  # bytes, 40 ms


def _request_target(ws: object) -> str:
    """The request target (``/media?call_id=...``) of a server connection.

    websockets 14+ keeps it on ``connection.request.path``; older builds put
    ``request_uri``/``path`` on the connection itself. Reading only the old
    names made every call look queryless, so AX got no call facts at all.
    """
    request = getattr(ws, "request", None)
    path = getattr(request, "path", "") if request is not None else ""
    if not path:
        path = getattr(ws, "request_uri", "") or getattr(ws, "path", "") or ""
    return str(path)


class MediaSession:
    """One call's transport: frames in, frames out, plus playback pacing."""

    def __init__(self, ws, call_info: dict[str, str] | None = None) -> None:
        self.ws = ws
        # This call's facts: intent/context/direction/profile/session/number.
        # Composed by the gateway from the caller profile and call session.
        self.call_info = dict(call_info or {})
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.player: asyncio.Task | None = None
        self.in_bytes = 0  # audio received from Asterisk (the caller's voice)
        self.in_frames = 0
        self.out_bytes = 0  # audio sent to Asterisk (what the caller hears)
        self.reply_audio = bytearray()  # what AX said, for the notify bot
        # The caller and the reply are two independent 8 kHz streams. They are
        # kept apart and mixed on read, because appending both to one buffer
        # interleaves them frame by frame (see _record).
        self._uplink_audio = bytearray()
        self._downlink_audio = bytearray()
        self._recording_since: float | None = None  # wall clock of the first frame
        self._tx_pending = np.zeros(0, dtype=np.int16)  # partial outbound frame
        self.closed = asyncio.Event()  # set when the media WebSocket ends

    @property
    def intent(self) -> str:
        return self.call_info.get("intent", "")

    @property
    def call_context(self) -> str:
        return self.call_info.get("context", "")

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
                self._record(uplink=True, pcm=frame.tobytes())
                yield frame
        # The line closed mid-frame: keep the tail instead of dropping it,
        # so the last words reach the model and the recording.
        if len(pending):
            self.in_frames += 1
            self._record(uplink=True, pcm=pending.tobytes())
            yield pending

    def _record(self, *, uplink: bool, pcm: bytes, at: int | None = None) -> None:
        """Place one 20 ms frame at its position on the call's timeline.

        Uplink (the caller) and downlink (AX) are separate streams that arrive
        concurrently, and either can go quiet while the other keeps talking.
        Appending both to a single buffer interleaved them frame by frame: for
        every 20 ms of AX's speech the caller's silence went in after it, so a
        saved call played AX at half speed with a 25 Hz gate on it. Each
        direction therefore gets its own track, written at its real position
        (padding the gaps its own stream leaves), and ``call_audio`` mixes the
        two sample for sample.

        ``at`` is a byte offset for tests; live calls use the wall clock.
        """
        track = self._uplink_audio if uplink else self._downlink_audio
        if at is None:
            now = time.monotonic()
            if self._recording_since is None:
                self._recording_since = now
            at = int((now - self._recording_since) * SAMPLE_RATE) * 2
        # Padding to the wall clock on every late frame punched a short
        # digital-silence hole into the middle of speech (measured: 178 holes
        # of 4-20 samples in one 152 s call, 64 of them inside loud speech),
        # which is audible as clicks. Close gaps too short to be real silence
        # and keep the stream contiguous; only a genuine pause gets padding.
        gap = at - len(track)
        if gap > _JITTER_GAP:
            track.extend(bytes(gap))
        track.extend(pcm)

    @property
    def call_audio(self) -> bytes:
        """Both sides of the call mixed onto a single 8 kHz timeline."""
        size = max(len(self._uplink_audio), len(self._downlink_audio))
        if not size:
            return b""
        up = np.frombuffer(bytes(self._uplink_audio).ljust(size, b"\0"), dtype=np.int16)
        down = np.frombuffer(bytes(self._downlink_audio).ljust(size, b"\0"), dtype=np.int16)
        mixed = up.astype(np.int32) + down.astype(np.int32)
        return np.clip(mixed, -32768, 32767).astype(np.int16).tobytes()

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
        """Drain the playback queue into the WebSocket, 20 ms per frame."""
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
                self._record(uplink=False, pcm=frame)
                next_at = max(next_at, time.monotonic()) + FRAME_MS / 1000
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
    profiles = None
    if settings.memory_enabled:
        from app.adapters.storage.database import (
            build_engine as build_db_engine,
        )
        from app.adapters.storage.database import (
            init_schema,
            make_session_factory,
        )
        from app.services.profiles import ProfileStore

        # This process is separate from the gateway, so it opens the same
        # SQLite database (WAL, busy_timeout) to let the remember tool write a
        # profile in the middle of a call.
        db_engine = build_db_engine(settings)
        await init_schema(db_engine)
        profiles = ProfileStore(settings, make_session_factory(db_engine))
    engine = build_engine(settings, brain, tts, profiles=profiles)

    async def handler(ws) -> None:
        log.info("media_connected")
        # What this call is about, forwarded by externalMedia as query
        # parameters on the WebSocket URL (intent, context, direction, the
        # caller profile, the open session, the caller's number).
        from urllib.parse import parse_qs, urlparse

        query_text = urlparse(_request_target(ws)).query
        query = parse_qs(query_text)
        info = {key: values[0] for key, values in query.items() if values}
        # Older callers named the background 'call_context'.
        if not info.get("context"):
            info["context"] = info.get("call_context", "")
        # The query string is only a hint now: the call id is what matters,
        # because the database copy of the brief is complete and the URL is
        # not (a long intent/context truncates, and then AX knows nothing).
        call_id = info.get("call_id", "")
        stored: dict[str, str] = {}
        if call_id and profiles is not None:
            try:
                stored = await profiles.brief_for_call(call_id)
            except Exception as exc:  # noqa: BLE001 - keep the call alive
                log.warning("call_brief_failed error_detail=%s", exc)
        info = {**info, **stored}
        log.info(
            "media_call_info call_id=%s query_bytes=%s keys=%s source=%s",
            str(call_id)[-8:] or "-",
            len(query_text),
            ",".join(sorted(info)),
            "db" if stored else ("query" if query_text else "none"),
        )
        session = MediaSession(ws, call_info=info)
        try:
            await session.run(engine)
        except websockets.ConnectionClosed:
            pass
        except Exception:  # noqa: BLE001 - one bad call must not kill the server
            # A failing engine (e.g. Gemini unreachable) used to surface only
            # as the WebSocket quietly closing, and the call died with no
            # explanation. Log it, keep serving.
            log.exception("media_session_failed")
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
