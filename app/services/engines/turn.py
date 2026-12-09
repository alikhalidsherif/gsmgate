"""Turn engine: VAD -> STT -> brain -> TTS, with barge-in.

The classic half-duplex pipeline. Each caller utterance is recorded by the
VAD gate, transcribed, answered by the brain and spoken back. Caller speech
during playback cancels it (barge-in).
"""

from __future__ import annotations

import asyncio
import subprocess
import time
import wave
from collections import deque
from pathlib import Path

import numpy as np

from ...core.config import Settings
from .base import CHUNK, FRAME_MS, SAMPLE_RATE, MediaIO
from .vad import VadGate


class TurnEngine:
    name = "turn"

    def __init__(self, settings: Settings, brain, tts) -> None:
        self.settings = settings
        self.brain = brain
        self.tts = tts
        self.turns: list[dict[str, str]] = []
        self.call_id = f"rt-{time.time_ns()}"
        self.stt = None

    async def _stt_text(self, pcm: bytes) -> str:
        if self.stt is None:
            from ...services.call_controller import _build_stt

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
            import logging

            logging.getLogger("gsmgate.media").exception("stt_failed")
            return ""
        finally:
            path.unlink(missing_ok=True)

    async def _speak(self, io: MediaIO, text: str, sound_name: str) -> None:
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
            await io.send(pcm[i : i + CHUNK].tobytes())

    async def _reply_turn(self, io: MediaIO) -> None:
        pcm = b"".join(self.utterance)
        self.utterance.clear()
        text = await self._stt_text(pcm)
        import logging

        logging.getLogger("gsmgate.media").info("stt_text=%r", text)
        if not text:
            return
        self.turns.append({"role": "caller", "text": text})
        reply = await self.brain.reply(self.turns, self.call_id)
        if not reply:
            return
        self.turns.append({"role": "agent", "text": reply})
        await self._speak(io, reply, f"rt-{self.call_id}-{len(self.turns)}.wav")

    async def run(self, io: MediaIO) -> None:
        self.vad = VadGate(end_silence_ms=int(self.settings.record_silence_seconds * 1000))
        self.utterance: deque[np.ndarray] = deque()
        pre_roll: deque[np.ndarray] = deque(maxlen=10)  # keep 200 ms before speech
        opener = self.settings.conversation_opener or "Hey, this is Ax. What's up?"
        turn_task: asyncio.Task | None = asyncio.create_task(
            self._speak(io, opener, f"rt-{self.call_id}-0.wav")
        )
        async for pcm in io.frames():
            event = self.vad.push(pcm)
            if event:
                import logging

                logging.getLogger("gsmgate.media").info(
                    "vad_%s buffered_ms=%s", event, len(self.utterance) * FRAME_MS
                )
            if event == "start":
                io.barge_in()
                self.utterance.extend(pre_roll)
                pre_roll.clear()
            if self.vad.in_speech:
                self.utterance.append(pcm.copy())
            else:
                pre_roll.append(pcm.copy())
            if event == "end":
                if turn_task and not turn_task.done():
                    turn_task.cancel()
                turn_task = asyncio.create_task(self._reply_turn(io))
            if turn_task and turn_task.done():
                turn_task = None
