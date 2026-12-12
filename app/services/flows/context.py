"""Shared helpers for call flows.

A mixin that assumes the host class (CallController) provides: backend,
session_factory, bus, settings, runtime, and self.live.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.adapters.base import BackendEvent
from app.core.ids import now
from app.domain.call_state import STATUS_EVENT_TYPES, CallStatus, assert_transition
from app.domain.events import EventEnvelope, build_event
from app.domain.models import Call, CallEvent

log = logging.getLogger(__name__)


class FlowContextMixin:
    live: dict
    backend: Any
    settings: Any
    runtime: Any
    bus: Any
    session_factory: Any
    # ProfileStore, or None when caller memory is disabled.
    profiles: Any

    async def _wait_for(self, live, kinds: frozenset[str], deadline: float) -> BackendEvent | None:
        while True:
            for index, candidate in enumerate(live.inbox):
                if candidate.kind in kinds:
                    del live.inbox[index]
                    return candidate
            remaining = deadline - now().timestamp()
            if remaining <= 0:
                return None
            live.progress.clear()
            try:
                await asyncio.wait_for(live.progress.wait(), timeout=min(remaining, 0.5))
            except TimeoutError:
                continue
            except RuntimeError:
                return None

    async def _transition_call(self, call_id: str, target: CallStatus, **timestamps) -> None:
        live = self.live.get(call_id)
        previous = live.status if live else None
        if live:
            assert_transition(previous, target)
            live.status = target
        async with self.session_factory() as session:
            stored = await session.get(Call, call_id)
            if stored:
                stored.status = target.value
                for column, value in timestamps.items():
                    setattr(stored, column, value)
                await session.commit()
        direction = "inbound" if call_id.startswith("inbound-") else "outbound"
        event_type = STATUS_EVENT_TYPES.get(target)
        if event_type:
            await self._emit_and_store(call_id, build_event(
                event_type, call_id=call_id, direction=direction, source="controller",
            ))

    async def _emit_and_store(self, call_id: str, envelope: EventEnvelope) -> None:
        self.bus.publish(envelope)
        exists = await self._call_exists(call_id)
        async with self.session_factory() as session:
            session.add(
                CallEvent(
                    event_id=envelope.event_id,
                    call_id=call_id if exists else None,
                    event_type=envelope.event_type,
                    source=envelope.source,
                    occurred_at=now(),
                    payload_json=envelope.payload,
                )
            )
            await session.commit()

    async def _call_exists(self, call_id: str) -> bool:
        async with self.session_factory() as session:
            return await session.get(Call, call_id) is not None
