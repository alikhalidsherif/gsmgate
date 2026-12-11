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
        async def _converse(
            self, live: LiveCall, *, deadline: float, direction: str
        ) -> tuple[Outcome, str | None]: ...
        async def _converse_realtime(
            self,
            live: LiveCall,
            *,
            deadline: float,
            intent: str | None = None,
            context: str | None = None,
        ) -> tuple[Outcome, str | None]: ...

    async def _start_inbound(self, event_: BackendEvent, live: LiveCall) -> None:
        call_id = live.call_id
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

        # live was registered by the controller's event handler, which also
        # set the gateway state, so an immediate hangup is not lost.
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
            outcome, cause = await self._inbound_recipe(live)
            await self._finalize(call_id, outcome, cause, "inbound")
        except Exception:
            log.exception("inbound_flow_error", extra={"call_id": call_id})
            await self._finalize(call_id, Outcome.FAILED, "flow_error", "inbound")
            await self.backend.hangup(call_id, reason="error")
        finally:
            self.runtime.phone_lock.release()
            self._teardown_inbound(call_id)

    async def _inbound_recipe(self, live: LiveCall) -> tuple[Outcome, str | None]:
        """What an answered inbound call does.

        Default: greet, beep, record a voicemail (mainplan 10.1). With
        ``inbound_converse`` a live conversation runs instead, reusing the
        same converse recipe as outbound.
        """
        if self.settings.inbound_converse:
            deadline = now().timestamp() + self.settings.max_call_seconds
            if self.settings.conversation_mode == "realtime":
                return await self._converse_realtime(
                    live,
                    deadline=deadline,
                    intent=self.settings.inbound_intent or None,
                    context=None,
                )
            return await self._converse(live, deadline=deadline, direction="inbound")
        return await self._answered_flow(
            live,
            message_id=None,
            greeting_message_id=self.settings.inbound_greeting_message_id or None,
            greeting_sound=self.settings.inbound_greeting_sound or None,
            record_response=True,
            record_seconds=int(self.settings.default_record_seconds * 1.5),
            max_answered_seconds=self.settings.max_call_seconds,
            direction="inbound",
        )

    def _teardown_inbound(self, call_id: str) -> None:
        self.live.pop(call_id, None)
        self.runtime.active_call_id = None
        # release_after_call only returns to AVAILABLE when the current
        # state was a call state; a COOLDOWN (or OFFLINE) gateway keeps its
        # state instead of being dropped back to AVAILABLE by the teardown.
        self.runtime.release_after_call()

    async def _acquire_lock(self, attempts: int = 40, delay: float = 0.05) -> bool:
        for _ in range(attempts):
            if not self.runtime.phone_lock.locked():
                await self.runtime.phone_lock.acquire()
                return True
            await asyncio.sleep(delay)
        return False
