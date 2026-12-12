from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol


@dataclass(slots=True)
class OriginateRequest:
    call_id: str
    number: str
    timeout_seconds: int
    correlation_id: str | None = None
    caller_id_name: str = "Personal Gateway"
    variables: dict[str, str] = field(default_factory=dict)
    extra: dict = field(default_factory=dict)


@dataclass(slots=True)
class BackendCall:
    call_id: str
    channel_id: str
    unique_id: str | None = None


@dataclass(slots=True)
class PlaybackResult:
    playback_id: str


@dataclass(slots=True)
class RecordingHandle:
    recording_id: str
    live: bool = False


@dataclass(slots=True)
class RecordingResult:
    recording_id: str
    path: str | None = None
    format: str = "wav"
    duration_ms: int = 0


@dataclass(slots=True)
class BackendHealth:
    ok: bool
    details: dict = field(default_factory=dict)


@dataclass(slots=True)
class BackendEvent:
    kind: str
    call_id: str | None = None
    channel_id: str | None = None
    payload: dict = field(default_factory=dict)


BackendListener = Callable[[BackendEvent], Awaitable[None]]

EVENT_RINGING = "ringing"
EVENT_ANSWERED = "answered"
EVENT_HANGUP = "hangup"
EVENT_BUSY = "busy"
EVENT_NO_ANSWER = "no_answer"
EVENT_PLAYBACK_FINISHED = "playback_finished"
EVENT_RECORDING_FINISHED = "recording_finished"
EVENT_RECORDING_FAILED = "recording_failed"
EVENT_DTMF = "dtmf_received"
EVENT_FAILED = "failed"


class TelephonyBackend(Protocol):
    kind: str

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def health(self) -> BackendHealth: ...

    def set_listener(self, listener: BackendListener) -> None: ...

    async def originate(self, request: OriginateRequest) -> BackendCall: ...

    async def answer(self, call_id: str) -> None: ...

    async def play_audio(self, call_id: str, media_id: str) -> PlaybackResult: ...

    async def send_dtmf(self, call_id: str, digits: str) -> None: ...

    async def start_recording(
        self,
        call_id: str,
        *,
        max_duration_seconds: int = 30,
        silence_seconds: int = 4,
        beep: bool = True,
        name: str | None = None,
    ) -> RecordingHandle: ...

    async def stop_recording(self, call_id: str, recording_id: str) -> RecordingResult: ...

    async def hangup(self, call_id: str, reason: str | None = None) -> None: ...
