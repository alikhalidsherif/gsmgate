"""Realtime conversation media server for gsmgate.

Asterisk's chan_websocket connects to this process (ARI externalMedia with
transport=websocket). Binary frames carry 8 kHz slin audio in both directions;
text frames are control messages.

Pipeline per call:
  caller audio -> Silero VAD -> utterance buffer -> STT -> brain -> TTS
  -> audio back to the caller, with barge-in (caller speech cancels playback).

Run:  python -m app.services.media_server --port 8765
Asterisk: /etc/asterisk/websocket_client.conf
    [gsmgate]
    type = websocket_client
    connection_type = per_call_config
    uri = ws://127.0.0.1:8765
    protocol = media

Modularity: VAD, STT, brain and TTS are all adapters; this file only wires
them together and moves bytes.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import subprocess
import time
import wave
from collections import deque
from pathlib import Path

import numpy as np
import websockets

from app.adapters.brains.brain import build_brain
from app.core.config import Settings

log = logging.getLogger("gsmgate.media")

SAMPLE_RATE = 8000
CHUNK = 160  # 20 ms of 8 kHz
FRAME_MS = 20


class Resampler:
    """Streaming linear resampler between the 8 kHz phone rate and model rates."""

    def __init__(self, rate_in: int, rate_out: int) -> None:
        self.rate_in = rate_in
        self.rate_out = rate_out
        self._tail = np.zeros(0, dtype=np.float32)
        self._phase = 0.0

    def process(self, pcm: np.ndarray) -> np.ndarray:
        if self.rate_in == self.rate_out:
            return pcm
        data = np.concatenate([self._tail, pcm.astype(np.float32)])
        step = self.rate_in / self.rate_out
        positions = np.arange(self._phase, len(data) - 1, step)
        if len(positions) == 0:
            self._tail = data
            return np.zeros(0, dtype=np.int16)
        out = np.interp(positions, np.arange(len(data)), data)
        self._phase = positions[-1] + step - (len(data) - 1)
        self._tail = data[-1:]
        return np.clip(out, -32768, 32767).astype(np.int16)


class VadGate:
    """Speech gate over a stream of 8 kHz slin chunks using Silero VAD.

    Silero v5 wants fixed windows per rate (256 samples at 8 kHz); incoming
    frames are 160 samples (20 ms), so they are buffered to window size.
    """

    WINDOW = 256

    def __init__(self, min_speech_ms: int = 200, end_silence_ms: int = 800) -> None:
        from silero_vad import load_silero_vad

        self.model = load_silero_vad(onnx=True)
        self.model.reset_states()
        self.min_speech = min_speech_ms // FRAME_MS
        self.end_silence = end_silence_ms // FRAME_MS
        self.speech_frames = 0
        self.silence_frames = 0
        self.in_speech = False
        self._pending = np.zeros(0, dtype=np.int16)

    def _prob(self, pcm: np.ndarray) -> float | None:
        import torch

        self._pending = np.concatenate([self._pending, pcm]).astype(np.int16)
        probs = []
        while len(self._pending) >= self.WINDOW:
            window = self._pending[: self.WINDOW]
            self._pending = self._pending[self.WINDOW :]
            tensor = window.astype(np.float32) / 32768.0
            probs.append(float(self.model(torch.from_numpy(tensor), SAMPLE_RATE).item()))
        return max(probs) if probs else None

    def push(self, pcm: np.ndarray) -> str | None:
        """Feed one 20 ms chunk. Returns 'start' | 'end' | None."""
        prob = self._prob(pcm)
        if prob is None:  # not enough samples for a VAD window yet
            return None
        if prob >= 0.5:
            self.speech_frames += 1
            self.silence_frames = 0
            if not self.in_speech and self.speech_frames >= self.min_speech:
                self.in_speech = True
                return "start"
        else:
            self.silence_frames += 1
            self.speech_frames = 0
            if self.in_speech and self.silence_frames >= self.end_silence:
                self.in_speech = False
                return "end"
        return None


class MediaSession:
    """One call's media pipeline."""

    def __init__(self, ws, settings: Settings, brain, tts) -> None:
        self.ws = ws
        self.settings = settings
        self.brain = brain
        self.tts = tts
        self.turns: list[dict[str, str]] = []
        self.vad = VadGate(end_silence_ms=int(settings.record_silence_seconds * 1000))
        self.utterance = deque[np.ndarray]()
        self.pre_roll = deque(maxlen=10)  # keep 200 ms before speech starts
        self.play_task: asyncio.Task | None = None
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.stt = None

    async def _stt_text(self, pcm: bytes) -> str:
        if self.stt is None:
            from app.services.call_controller import _build_stt

            self.stt = _build_stt(self.settings)
        path = Path("/tmp") / f"utt-{time.time_ns()}.wav"
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes(pcm)
        try:
            result = await self.stt.transcribe(str(path))
            return (result.text or "").strip() if result else ""
        except Exception:  # noqa: BLE001 - a failed transcript must not kill the call
            log.exception("stt_failed")
            return ""
        finally:
            path.unlink(missing_ok=True)

    async def _speak(self, text: str, sound_name: str) -> None:
        """Synthesize a line and queue its 8 kHz audio for playback."""
        if self.tts is None:
            return
        out = Path("/tmp") / sound_name
        wav = await self.tts.synthesize(text, self.settings.tts_voice, str(out))
        os_path = Path(str(wav) + ".wav") if not str(wav).endswith(".wav") else Path(str(wav))
        if not os_path.exists():
            return
        with wave.open(str(os_path)) as w:
            raw = w.readframes(w.getnframes())
            rate = w.getframerate()
        pcm = np.frombuffer(raw, dtype=np.int16)
        if rate != SAMPLE_RATE:
            proc = subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", str(os_path),
                 "-ar", str(SAMPLE_RATE), "-ac", "1", "-f", "s16le", "-"],
                capture_output=True,
            )
            pcm = np.frombuffer(proc.stdout, dtype=np.int16)
        for i in range(0, len(pcm) - CHUNK, CHUNK):
            await self.queue.put(pcm[i : i + CHUNK].tobytes())

    async def _playback(self) -> None:
        """Drain the playback queue into the WebSocket, 20 ms per frame."""
        next_at = time.monotonic()
        while True:
            frame = await self.queue.get()
            if frame is None:
                return
            now = time.monotonic()
            if next_at > now:
                await asyncio.sleep(next_at - now)
            await self.ws.send(frame)
            next_at = max(next_at, time.monotonic()) + FRAME_MS / 1000

    def _barge_in(self) -> None:
        while not self.queue.empty():
            self.queue.get_nowait()

    async def _run_gemini(self, player: asyncio.Task) -> None:
        """Speech-to-speech: stream frames to Gemini Live and its audio back."""
        from app.adapters.gemini_live import GeminiLiveSession

        session = GeminiLiveSession(system_prompt=self.settings.conversation_prompt)
        await session.connect()
        up = Resampler(SAMPLE_RATE, 16000)
        down = Resampler(24000, SAMPLE_RATE)
        sender: asyncio.Task | None = None
        try:
            async for message in self.ws:
                if isinstance(message, str):
                    log.info("control: %s", message[:200])
                    continue
                pcm = np.frombuffer(message, dtype=np.int16)
                if len(pcm) < CHUNK:
                    continue
                sender = asyncio.create_task(session.send_audio(up.process(pcm).tobytes()))
                while not session.audio_out.empty():
                    chunk = session.audio_out.get_nowait()
                    if not chunk:  # turn boundary
                        continue
                    await self.queue.put(down.process(np.frombuffer(chunk, dtype=np.int16)).tobytes())
        finally:
            if sender:
                sender.cancel()
            await session.close()
            await self.queue.put(None)  # type: ignore[arg-type]
            player.cancel()

    async def _reply_turn(self) -> None:
        pcm = b"".join(self.utterance)
        self.utterance.clear()
        text = await self._stt_text(pcm)
        log.info("stt_text=%r", text)
        if not text:
            return
        self.turns.append({"role": "caller", "text": text})
        reply = await self.brain.reply(self.turns, self.call_id)
        if not reply:
            return
        self.turns.append({"role": "agent", "text": reply})
        await self._speak(reply, f"rt-{self.call_id}-{len(self.turns)}.wav")

    async def run(self) -> None:
        self.call_id = f"rt-{time.time_ns()}"
        player = asyncio.create_task(self._playback())
        if self.settings.conversation_brain == "gemini_live":
            await self._run_gemini(player)
            return
        opener = self.settings.conversation_opener or "Hey, this is Ax. What's up?"
        turn_task: asyncio.Task | None = asyncio.create_task(self._speak(opener, f"rt-{self.call_id}-0.wav"))
        try:
            async for message in self.ws:
                if isinstance(message, str):
                    log.info("control: %s", message[:200])
                    continue
                pcm = np.frombuffer(message, dtype=np.int16)
                if len(pcm) < CHUNK:
                    continue
                event = self.vad.push(pcm)
                if event:
                    log.info("vad_%s buffered_ms=%s", event, len(self.utterance) * FRAME_MS)
                if event == "start":
                    self._barge_in()
                    self.utterance.extend(self.pre_roll)
                    self.pre_roll.clear()
                if self.vad.in_speech:
                    self.utterance.append(pcm.copy())
                else:
                    self.pre_roll.append(pcm.copy())
                if event == "end":
                    if turn_task and not turn_task.done():
                        turn_task.cancel()
                    turn_task = asyncio.create_task(self._reply_turn())
                if turn_task and turn_task.done():
                    turn_task = None
        finally:
            await self.queue.put(None)  # type: ignore[arg-type]
            player.cancel()


async def serve(port: int, settings: Settings) -> None:
    brain = build_brain(
        settings.brain_provider,
        settings.brain_url,
        settings.brain_secret,
        settings.brain_timeout_seconds,
    )
    tts = None
    if settings.tts_provider == "kokoro":
        from app.adapters.speech.tts.kokoro import KokoroTTS

        tts = KokoroTTS(voice=settings.tts_voice or "")
        await tts.preload()
        log.info("tts_preloaded")

    async def handler(ws) -> None:
        log.info("media_connected")
        session = MediaSession(ws, settings, brain, tts)
        try:
            await session.run()
        except websockets.ConnectionClosed:
            pass
        finally:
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
