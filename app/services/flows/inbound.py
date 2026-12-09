"""Inbound call flow: a ringing phone becomes an answered, recorded call."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.adapters.base import BackendEvent
from app.core.ids import new_id, now
from app.domain.call_state import CallStatus, Outcome
from app.domain.events import build_event
from app.domain.gateway_state import GatewayState
from app.domain.models import Call

from .context import FlowContextMixin, log
from .converse import LiveCall


class InboundMixin(FlowContextMixin):
    if TYPE_CHECKING:
        async def _finalize(
            self, call_id: str, outcome: Outcome, cause: str | None, direction: str
        ) -> None: ...
        async def _answered_flow(self, live: LiveCall, **kwargs: Any) -> tuple[Outcome, str | None]: ...

    async def _start_inbound(self, event_: BackendEvent) -> None:
        call_id = event_.call_id or new_id("call")
        caller_number = event_.payload.get("caller_number")
        call_row = Call(
            id=call_id,
            correlation_id=new_id("req"),
            direction="inbound",
            status=CallStatus.RINGING.value,
            from_number=caller_number,
            phone_device=self.settings.phone_device,
            created_at=now(),
            ringing_at=now(),
            metadata_json={},
        )
        async with self.session_factory() as session:
            session.add(call_row)
            await session.commit()

        live = LiveCall(call_id=call_id, status=CallStatus.RINGING, channel_id=event_.channel_id)
        self.live[call_id] = live
        self.runtime.active_call_id = call_id
        self.runtime.transition(GatewayState.RINGING_INBOUND)
        await self._emit_and_store(call_id, build_event(
            "call.ringing", call_id=call_id, direction="inbound", source="backend",
            payload={"caller_number": caller_number},
        ))
        await self.backend.answer(call_id)

        if not await self._acquire_lock():
            await self.backend.hangup(call_id, reason="busy")
            await self._finalize(call_id, Outcome.BUSY, "phone_busy", "inbound")
            self._teardown_inbound(call_id)
            return
        try:
            self.runtime.transition(GatewayState.ACTIVE_INBOUND)
            await self._transition_call(call_id, CallStatus.ANSWERED, answered_at=now())
            outcome, cause = await self._answered_flow(
                live,
                message_id=None,
                record_response=True,
                record_seconds=int(self.settings.default_record_seconds * 1.5),
                max_answered_seconds=self.settings.max_call_seconds,
                direction="inbound",
            )
            await self._finalize(call_id, outcome, cause, "inbound")
        except Exception:
            log.exception("inbound_flow_error", extra={"call_id": call_id})
            await self._finalize(call_id, Outcome.FAILED, "flow_error", "inbound")
            await self.backend.hangup(call_id, reason="error")
        finally:
            self.runtime.phone_lock.release()
            self._teardown_inbound(call_id)

    def _teardown_inbound(self, call_id: str) -> None:
        self.live.pop(call_id, None)
        self.runtime.active_call_id = None
        self.runtime.transition(GatewayState.AVAILABLE)

    async def _acquire_lock(self, attempts: int = 40, delay: float = 0.05) -> bool:
        for _ in range(attempts):
            if not self.runtime.phone_lock.locked():
                await self.runtime.phone_lock.acquire()
                return True
            await asyncio.sleep(delay)
        return False
