from __future__ import annotations

import asyncio
import json
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from app.core.ids import iso, new_id, now


@dataclass(slots=True)
class EventEnvelope:
    event_id: str
    seq: int
    event_type: str
    occurred_at: str
    call_id: str | None
    correlation_id: str | None
    direction: str | None
    source: str
    payload: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "event_id": self.event_id,
            "seq": self.seq,
            "event_type": self.event_type,
            "occurred_at": self.occurred_at,
            "call_id": self.call_id,
            "correlation_id": self.correlation_id,
            "direction": self.direction,
            "source": self.source,
            "payload": self.payload,
        }

    def to_sse(self) -> str:
        return (
            f"id: {self.seq}\n"
            f"event: {self.event_type}\n"
            f"data: {json.dumps(self.to_dict(), default=str)}\n\n"
        )


def build_event(
    event_type: str,
    *,
    call_id: str | None = None,
    correlation_id: str | None = None,
    direction: str | None = None,
    source: str = "gateway",
    payload: dict | None = None,
    occurred_at: datetime | None = None,
) -> EventEnvelope:
    return EventEnvelope(
        event_id=new_id("evt"),
        seq=0,
        event_type=event_type,
        occurred_at=iso(occurred_at or now()) or "",
        call_id=call_id,
        correlation_id=correlation_id,
        direction=direction,
        source=source,
        payload=payload or {},
    )


class EventBus:
    def __init__(self, history_size: int = 1000) -> None:
        self._subscribers: dict[int, tuple[asyncio.Queue[EventEnvelope], frozenset[str] | None]] = {}
        self._history: deque[EventEnvelope] = deque(maxlen=history_size)
        self._next_subscriber_id = 0

    def publish(self, envelope: EventEnvelope) -> EventEnvelope:
        envelope.seq = len(self._history) + 1
        self._history.append(envelope)
        for queue, types in list(self._subscribers.values()):
            if types is None or envelope.event_type in types:
                try:
                    queue.put_nowait(envelope)
                except asyncio.QueueFull:
                    pass
        return envelope

    def subscribe(self, types: frozenset[str] | None = None) -> tuple[int, asyncio.Queue[EventEnvelope]]:
        queue: asyncio.Queue[EventEnvelope] = asyncio.Queue(maxsize=500)
        self._next_subscriber_id += 1
        sub_id = self._next_subscriber_id
        self._subscribers[sub_id] = (queue, types)
        return sub_id, queue

    def unsubscribe(self, sub_id: int) -> None:
        self._subscribers.pop(sub_id, None)

    def snapshot(
        self,
        *,
        since_seq: int = 0,
        types: frozenset[str] | None = None,
        limit: int = 200,
    ) -> list[EventEnvelope]:
        matched = [
            env
            for env in self._history
            if env.seq > since_seq and (types is None or env.event_type in types)
        ]
        return matched[-limit:]
