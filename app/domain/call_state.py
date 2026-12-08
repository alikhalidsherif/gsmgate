from __future__ import annotations

from enum import StrEnum


class CallStatus(StrEnum):
    CREATED = "created"
    QUEUED = "queued"
    DIALING = "dialing"
    RINGING = "ringing"
    ANSWERED = "answered"
    ACTIVE = "active"
    PLAYING = "playing"
    RECORDING = "recording"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Outcome(StrEnum):
    NONE = ""
    HUNG_UP_LOCAL = "hung_up_local"
    HUNG_UP_REMOTE = "hung_up_remote"
    BUSY = "busy"
    NO_ANSWER = "no_answer"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    MEDIA_ERROR = "media_error"
    BLUETOOTH_ERROR = "bluetooth_error"
    MODEM_UNAVAILABLE = "modem_unavailable"
    FAILED = "failed"


TERMINAL_STATUSES = frozenset({CallStatus.COMPLETED, CallStatus.FAILED, CallStatus.CANCELLED})

TRANSITIONS: dict[CallStatus, frozenset[CallStatus]] = {
    CallStatus.CREATED: frozenset({CallStatus.QUEUED, CallStatus.RINGING, CallStatus.FAILED}),
    CallStatus.QUEUED: frozenset({CallStatus.DIALING, CallStatus.CANCELLED, CallStatus.FAILED}),
    CallStatus.DIALING: frozenset({
        CallStatus.RINGING,
        CallStatus.ANSWERED,
        CallStatus.COMPLETED,
        CallStatus.FAILED,
        CallStatus.CANCELLED,
    }),
    CallStatus.RINGING: frozenset({
        CallStatus.ANSWERED,
        CallStatus.COMPLETED,
        CallStatus.FAILED,
        CallStatus.CANCELLED,
    }),
    CallStatus.ANSWERED: frozenset({
        CallStatus.ACTIVE,
        CallStatus.PLAYING,
        CallStatus.RECORDING,
        CallStatus.COMPLETED,
        CallStatus.FAILED,
        CallStatus.CANCELLED,
    }),
    CallStatus.ACTIVE: frozenset({
        CallStatus.PLAYING,
        CallStatus.RECORDING,
        CallStatus.PROCESSING,
        CallStatus.COMPLETED,
        CallStatus.FAILED,
        CallStatus.CANCELLED,
    }),
    CallStatus.PLAYING: frozenset({
        CallStatus.ACTIVE,
        CallStatus.RECORDING,
        CallStatus.PLAYING,
        CallStatus.COMPLETED,
        CallStatus.FAILED,
        CallStatus.CANCELLED,
    }),
    CallStatus.RECORDING: frozenset({
        CallStatus.ACTIVE,
        CallStatus.PLAYING,
        CallStatus.PROCESSING,
        CallStatus.COMPLETED,
        CallStatus.FAILED,
        CallStatus.CANCELLED,
    }),
    CallStatus.PROCESSING: frozenset({CallStatus.COMPLETED, CallStatus.FAILED, CallStatus.CANCELLED}),
}

STATUS_EVENT_TYPES = {
    CallStatus.QUEUED: "call.queued",
    CallStatus.DIALING: "call.dialing",
    CallStatus.RINGING: "call.ringing",
    CallStatus.ANSWERED: "call.answered",
    CallStatus.ACTIVE: "call.answered",
    CallStatus.PLAYING: "call.playback_started",
    CallStatus.RECORDING: "call.recording_started",
    CallStatus.COMPLETED: "call.completed",
    CallStatus.FAILED: "call.failed",
    CallStatus.CANCELLED: "call.failed",
}


class InvalidTransition(Exception):
    def __init__(self, current: CallStatus, target: CallStatus) -> None:
        super().__init__(f"invalid transition {current} -> {target}")
        self.current = current
        self.target = target


def assert_transition(current: CallStatus, target: CallStatus) -> None:
    if current == target:
        return
    if target not in TRANSITIONS.get(current, frozenset()):
        raise InvalidTransition(current, target)


def is_terminal(status: CallStatus) -> bool:
    return status in TERMINAL_STATUSES
