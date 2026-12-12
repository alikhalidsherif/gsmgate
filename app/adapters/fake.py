from __future__ import annotations

import asyncio
import contextlib
import wave
from pathlib import Path

from app.adapters.base import (
    EVENT_ANSWERED,
    EVENT_BUSY,
    EVENT_DTMF,
    EVENT_HANGUP,
    EVENT_NO_ANSWER,
    EVENT_PLAYBACK_FINISHED,
    EVENT_RECORDING_FAILED,
    EVENT_RECORDING_FINISHED,
    EVENT_RINGING,
    BackendCall,
    BackendEvent,
    BackendHealth,
    BackendListener,
    OriginateRequest,
    PlaybackResult,
    RecordingHandle,
    RecordingResult,
)
from app.core.ids import new_id


def wav_duration_ms(path: str | Path) -> int:
    try:
        with wave.open(str(path), "rb") as wav:
            return int(wav.getnframes() / wav.getframerate() * 1000)
    except (OSError, EOFError, wave.Error):
        return 0


class FakeBackend:
    kind = "fake"

    def __init__(self, recordings_dir: str = "./data/recordings") -> None:
        self._listener: BackendListener | None = None
        self._tasks: set[asyncio.Task] = set()
        self._recordings: dict[tuple[str, str], str] = {}
        self._terminated: set[str] = set()
        self.sent_dtmf: list[tuple[str, str]] = []
        self.recordings_dir = Path(recordings_dir)
        self.fail_health = False
        self.connected = False

    def set_listener(self, listener: BackendListener) -> None:
        self._listener = listener

    async def start(self) -> None:
        self.connected = True

    async def stop(self) -> None:
        self.connected = False

    async def health(self) -> BackendHealth:
        ok = self.connected and not self.fail_health
        return BackendHealth(
            ok=ok,
            details={
                "bluetooth_connected": ok,
                "cellular_available": True,
                "channel": "Mobile/zte_a31",
            },
        )

    def _emit_later(self, delay: float, event_: BackendEvent) -> None:
        async def run() -> None:
            await asyncio.sleep(delay)
            if self._listener and event_.call_id not in self._terminated:
                await self._listener(event_)

        task = asyncio.get_running_loop().create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _emit(self, event_: BackendEvent) -> None:
        if self._listener:
            await self._listener(event_)

    async def originate(self, request: OriginateRequest) -> BackendCall:
        simulate = request.extra.get("simulate", "answer")
        call_id = request.call_id
        channel_id = new_id("fake-chan")
        if simulate == "busy":
            self._emit_later(0.05, BackendEvent(EVENT_BUSY, call_id=call_id, channel_id=channel_id))
        elif simulate == "no_answer":
            self._emit_later(0.1, BackendEvent(EVENT_NO_ANSWER, call_id=call_id, channel_id=channel_id))
        else:
            self._emit_later(0.02, BackendEvent(EVENT_RINGING, call_id=call_id, channel_id=channel_id))
            self._emit_later(0.08, BackendEvent(EVENT_ANSWERED, call_id=call_id, channel_id=channel_id))
        return BackendCall(call_id=call_id, channel_id=channel_id, unique_id=new_id("uniq"))

    async def answer(self, call_id: str) -> None:
        self._emit_later(0.01, BackendEvent(EVENT_ANSWERED, call_id=call_id))

    async def play_audio(self, call_id: str, media_id: str) -> PlaybackResult:
        playback_id = new_id("play")
        self._emit_later(
            0.03,
            BackendEvent(
                EVENT_PLAYBACK_FINISHED,
                call_id=call_id,
                payload={"playback_id": playback_id, "media_id": media_id},
            ),
        )
        return PlaybackResult(playback_id=playback_id)

    async def send_dtmf(self, call_id: str, digits: str) -> None:
        self.sent_dtmf.append((call_id, digits))

    async def simulate_dtmf(self, call_id: str, digits: str, delay: float = 0.0) -> None:
        """Deliver received digits like a caller pressing them on the keypad."""
        for index, digit in enumerate(digits):
            self._emit_later(
                delay + index * 0.05,
                BackendEvent(EVENT_DTMF, call_id=call_id, payload={"digit": digit}),
            )

    async def start_recording(
        self,
        call_id: str,
        *,
        max_duration_seconds: int = 30,
        silence_seconds: int = 4,
        beep: bool = True,
        name: str | None = None,
    ) -> RecordingHandle:
        recording_id = name or new_id("rec")
        path = Path(self.recordings_dir) / call_id / f"{recording_id}.wav"
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            with wave.open(str(path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(8000)
                wav.writeframes(b"\x00\x00" * 16000)
        self._recordings[(call_id, recording_id)] = str(path)
        self._emit_later(
            0.05,
            BackendEvent(EVENT_RECORDING_FINISHED, call_id=call_id, payload={"recording_id": recording_id}),
        )
        return RecordingHandle(recording_id=recording_id)

    async def stop_recording(self, call_id: str, recording_id: str) -> RecordingResult:
        path = self._recordings.get((call_id, recording_id))
        if path is None:
            return RecordingResult(recording_id=recording_id, duration_ms=0)
        return RecordingResult(
            recording_id=recording_id,
            path=path,
            format="wav",
            duration_ms=wav_duration_ms(path),
        )

    async def hangup(self, call_id: str, reason: str | None = None) -> None:
        self._terminated.add(call_id)
        self._emit_later(
            0.01,
            BackendEvent(EVENT_HANGUP, call_id=call_id, payload={"reason": reason or "local"}),
        )

    async def emit_recording_failed(self, call_id: str) -> None:
        await self._emit(
            BackendEvent(EVENT_RECORDING_FAILED, call_id=call_id, payload={"error": "device_error"})
        )

    async def simulate_inbound(self, from_number: str, *, auto_answer: bool = True) -> str:
        call_id = new_id("call")
        await self._emit(
            BackendEvent(
                EVENT_RINGING,
                call_id=call_id,
                payload={"caller_number": from_number, "direction": "inbound"},
            )
        )
        if auto_answer:
            # answer() only SCHEDULES the answered event; the caller wants it
            # delivered now so tests can drive the call deterministically.
            await self._emit(BackendEvent(EVENT_ANSWERED, call_id=call_id))
        return call_id
