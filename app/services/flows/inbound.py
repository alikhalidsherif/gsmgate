"""Inbound call flow: a ringing phone becomes an answered, recorded call."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

from app.adapters.base import BackendEvent
from app.core.ids import new_id, now
from app.domain.call_state import CallStatus, Outcome
from app.domain.events import build_event
from app.domain.gateway_state import GatewayState
from app.domain.models import Call
from app.services.profiles import build_call_info

from .context import FlowContextMixin, log
from .converse import LiveCall


class InboundMixin(FlowContextMixin):
    if TYPE_CHECKING:
        async def _finalize(
            self, call_id: str, outcome: Outcome, cause: str | None, direction: str
        ) -> None: ...
        async def _answered_flow(self, live: LiveCall, **kwargs: Any) -> tuple[Outcome, str | None]: ...
        async def _load_call(self, call_id: str) -> Any: ...
        async def _converse(
            self, live: LiveCall, *, deadline: float, direction: str
        ) -> tuple[Outcome, str | None]: ...
        async def _converse_realtime(
            self,
            live: LiveCall,
            *,
            deadline: float,
            call_info: dict[str, str] | None = None,
        ) -> tuple[Outcome, str | None]: ...
        async def _run_named_menu(
            self,
            live: LiveCall,
            name: str,
            *,
            deadline: float | None = None,
            caller_number: str | None = None,
        ) -> Any: ...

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

        locked = await self._acquire_lock()
        if not locked:
            # The phone belongs to another call: refuse this one as busy.
            # The lock is not ours, so the finally below must not release it.
            await self.backend.hangup(call_id, reason="busy")
            await self._finalize(call_id, Outcome.BUSY, "phone_busy", "inbound")
            self._teardown_inbound(call_id)
            return
        finalized = False
        try:
            self.runtime.transition(GatewayState.ACTIVE_INBOUND)
            await self._transition_call(call_id, CallStatus.ANSWERED, answered_at=now())
            outcome, cause = await self._inbound_recipe(live)
            await self._finalize(call_id, outcome, cause, "inbound")
            finalized = True
        except Exception:
            log.exception("inbound_flow_error", extra={"call_id": call_id})
            await self._finalize(call_id, Outcome.FAILED, "flow_error", "inbound")
            finalized = True
            await self.backend.hangup(call_id, reason="error")
        finally:
            if not finalized:
                # A hangup that raised (channel already gone) must not leave
                # the call row non-terminal forever.
                with contextlib.suppress(Exception):
                    await self._finalize(call_id, Outcome.FAILED, "flow_error", "inbound")
            self.runtime.phone_lock.release()
            self._teardown_inbound(call_id)

    def _wants_conversation(self, caller_number: str | None) -> bool:
        """Route a caller to the conversation instead of voicemail.

        ``inbound_converse`` turns the conversation on for everyone;
        ``inbound_converse_allowlist`` narrows it to matching numbers
        (exact E.164 or a prefix ending in '*'). An unknown caller id never
        matches a non-empty allowlist.
        """
        if self.settings.inbound_converse:
            return True
        entries = self.settings.inbound_converse_numbers
        if not entries:
            return False
        if not caller_number:
            return False
        for entry in entries:
            if entry.endswith("*") and caller_number.startswith(entry[:-1]):
                return True
            if caller_number == entry:
                return True
        return False

    async def _inbound_recipe(self, live: LiveCall) -> tuple[Outcome, str | None]:
        """What an answered inbound call does.

        With ``inbound_menu`` set, the named menu runs first and its result
        routes the call: ``voicemail``, ``converse``, ``hangup``, or any custom
        name (which falls back to voicemail). Without a menu, callers routed
        by :meth:`_wants_conversation` get a live conversation and everyone
        else gets the voicemail recipe, capped at ``inbound_max_record_seconds``
        (mainplan 10.1).
        """
        call_row = await self._load_call(live.call_id)
        caller_number = call_row.from_number if call_row is not None else None
        deadline = now().timestamp() + self.settings.max_call_seconds
        route = ""
        if self.settings.inbound_menu:
            result = await self._run_named_menu(
                live,
                self.settings.inbound_menu,
                deadline=deadline,
                caller_number=caller_number,
            )
            if result is not None:
                if result.result == "media_error":
                    return Outcome.MEDIA_ERROR, result.reason or "menu_media_error"
                if result.result == "hangup":
                    if result.remote_hangup:
                        return Outcome.HUNG_UP_REMOTE, result.reason or "menu_hangup"
                    return Outcome.HUNG_UP_LOCAL, result.reason or "menu_hangup"
                route = result.result
        if route == "converse" or (not route and self._wants_conversation(caller_number)):
            return await self._inbound_converse(live, caller_number)
        if route and route not in ("voicemail", "converse"):
            # Timeout/invalid/error are normal menu outcomes and fall back
            # quietly. Anything else is a custom action result this flow does
            # not know: warn, keep the caller safe with voicemail.
            if route not in ("timeout", "invalid", "error"):
                log.warning(
                    "inbound_menu_unknown_route",
                    extra={"route": route, "call_id": live.call_id},
                )
        return await self._answered_flow(
            live,
            message_id=None,
            greeting_message_id=self.settings.inbound_greeting_message_id or None,
            greeting_sound=self.settings.inbound_greeting_sound or None,
            record_response=True,
            # A voicemail records until the caller stops talking (silence
            # termination) or hits the cap - not for a fixed short window.
            record_seconds=self.settings.inbound_max_record_seconds,
            record_silence_seconds=self.settings.inbound_silence_seconds,
            max_answered_seconds=self.settings.max_call_seconds,
            direction="inbound",
        )

    async def _inbound_converse(
        self, live: LiveCall, caller_number: str | None
    ) -> tuple[Outcome, str | None]:
        """Run the live conversation recipe for an inbound caller."""
        deadline = now().timestamp() + self.settings.max_call_seconds
        if self.settings.conversation_mode == "realtime":
            # No declared purpose on an inbound call: the caller is the one
            # who knows why they dialed. AX gets who they are (their profile),
            # any thread they are in the middle of, and nothing invented about
            # the reason for this call.
            brief = await build_call_info(
                self.profiles,
                caller_number or "",
                direction="inbound",
                intent=self.settings.inbound_intent,
            )
            if self.profiles is not None and caller_number:
                await self.profiles.link_call(
                    live.call_id,
                    profile_id=brief.profile_id,
                    session_id=brief.session_id,
                )
            return await self._converse_realtime(
                live, deadline=deadline, call_info=brief.info
            )
        return await self._converse(live, deadline=deadline, direction="inbound")

    def _teardown_inbound(self, call_id: str) -> None:
        self.live.pop(call_id, None)
        if self.runtime.active_call_id == call_id:
            # Only clear our OWN call: a busy second inbound must not wipe
            # the active_call_id of the call that owns the phone.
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
