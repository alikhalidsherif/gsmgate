from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, Field

from app.core.auth import require_api_token
from app.core.errors import ApiError
from app.core.time import local_day_start_utc, resolve_timezone
from app.domain.call_state import CallStatus
from app.domain.events import build_event
from app.domain.models import Call
from app.domain.policies import check_allowlist, check_daily_cap, normalize_number
from app.services.call_service import call_to_dict

router = APIRouter(prefix="/v1/calls", tags=["calls"])


class OutboundCreate(BaseModel):
    to: str = Field(min_length=4, max_length=20)
    message_id: str | None = None
    answer_timeout_seconds: int | None = Field(default=None, ge=5, le=60)
    record_response: bool = False
    converse: bool = False
    # Run a registered DTMF menu after the greeting: the menu result routes
    # the rest of the call (converse, record a reply, hang up).
    menu: str | None = Field(default=None, max_length=64)
    max_response_seconds: int | None = Field(default=None, ge=1, le=60)
    max_answered_seconds: int | None = Field(default=None, ge=10, le=600)
    hangup_after_playback: bool = False
    # What this call is about: the model is told the intent so it opens on
    # topic instead of inventing one, and the opener is written from it.
    intent: str | None = Field(default=None, max_length=1000)
    context: str | None = Field(default=None, max_length=4000)
    # Continue an existing thread, or start one for this call. Without either,
    # an open thread for the same number is resumed automatically.
    session_id: str | None = Field(default=None, max_length=40)
    session_subject: str | None = Field(default=None, max_length=200)
    metadata: dict = Field(default_factory=dict)


class HangupRequest(BaseModel):
    reason: str = "api_requested"


class PlaybackCreate(BaseModel):
    message_id: str
    interruptible: bool = False


class RecordingCreate(BaseModel):
    mode: str = "caller_only"
    max_duration_seconds: int = Field(default=30, ge=1, le=120)
    terminate_on_silence_seconds: int = Field(default=4, ge=1, le=30)
    beep: bool = True


@router.post("/outbound", status_code=202)
async def create_outbound(
    request: Request,
    body: OutboundCreate,
    idempotency_key: str = Header(alias="Idempotency-Key"),
    token: str = Depends(require_api_token),
) -> dict:
    app_state = request.app.state
    settings, runtime, factory = app_state.settings, app_state.runtime, app_state.session_factory

    existing = await _find_by_idempotency(factory, idempotency_key)
    if existing:
        return {**await call_to_dict(factory, existing), "idempotent_replay": True}

    if runtime.kill_switch:
        raise ApiError(503, "kill_switch_engaged", "gateway kill switch is engaged")
    allowed, why = runtime.can_accept_outbound()
    if not allowed:
        raise ApiError(409, why, f"gateway cannot accept outbound calls: {why}")

    number = normalize_number(body.to)
    check_allowlist(number, settings.allowlist)
    if body.answer_timeout_seconds and body.answer_timeout_seconds > settings.max_ring_seconds:
        raise ApiError(
            422,
            "timeout_too_long",
            f"answer timeout exceeds max ring of {settings.max_ring_seconds}s",
        )
    await _validate_message(factory, body.message_id)
    if body.menu and body.menu not in app_state.controller.menus:
        raise ApiError(
            422,
            "unknown_menu",
            f"menu {body.menu!r} is not registered",
            {"known_menus": list(app_state.controller.menus.names())},
        )

    projected_minutes_used = await _minutes_used_today(factory, settings.timezone)
    check_daily_cap(projected_minutes_used, settings.max_call_seconds, settings.max_minutes_per_day)

    session_id = body.session_id or ""
    if not session_id and body.session_subject:
        if app_state.profiles is None:
            raise ApiError(
                409, "memory_disabled", "caller memory is disabled (GSMGATE_MEMORY_ENABLED)"
            )
        thread = await app_state.profiles.open_session(
            body.session_subject, intent=body.intent or "", numbers=[number]
        )
        session_id = thread.id

    metadata = {
        **body.metadata,
        "message_id": body.message_id,
        "record_response": body.record_response,
        "hangup_after_playback": body.hangup_after_playback,
        "converse": body.converse,
        "menu": body.menu,
        "max_response_seconds": body.max_response_seconds,
        "max_answered_seconds": body.max_answered_seconds,
        "answer_timeout_seconds": body.answer_timeout_seconds or settings.default_answer_timeout_seconds,
        "intent": body.intent,
        "context": body.context,
        "session_id": session_id or None,
    }
    call_row = Call(
        id=f"call_{uuid.uuid4().hex[:24]}",
        correlation_id=idempotency_key,
        direction="outbound",
        status=CallStatus.QUEUED.value,
        to_number=number,
        phone_device=settings.phone_device,
        requested_by="api:" + token[:8],
        created_at=_now(),
        queued_at=_now(),
        metadata_json={k: v for k, v in metadata.items() if v is not None},
    )
    async with factory() as session:
        session.add(call_row)
        await session.commit()

    envelope = build_event(
        "call.created",
        call_id=call_row.id,
        direction="outbound",
        source="api",
        payload={"to": number, "requested_by": call_row.requested_by},
    )
    await app_state.controller._emit_and_store(call_row.id, envelope)
    await app_state.controller.enqueue(call_row.id, idempotency_key)
    app_state.runtime.incr("outbound_calls_total")

    return {
        "call_id": call_row.id,
        "status": call_row.status,
        "direction": "outbound",
        "to": number,
        "created_at": call_row.created_at.isoformat(),
    }


@router.get("")
async def list_calls(
    request: Request,
    direction: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    _: str = Depends(require_api_token),
) -> dict:
    from sqlalchemy import select

    factory = request.app.state.session_factory
    query = select(Call).order_by(Call.created_at.desc()).limit(min(limit, 200)).offset(offset)
    if direction:
        query = query.where(Call.direction == direction)
    if status:
        query = query.where(Call.status == status)
    async with factory() as session:
        rows = (await session.execute(query)).scalars().all()
        return {"calls": [await call_to_dict(factory, row) for row in rows]}


@router.get("/{call_id}")
async def get_call(request: Request, call_id: str, _: str = Depends(require_api_token)) -> dict:
    call_row = await _load(request, call_id)
    return await call_to_dict(request.app.state.session_factory, call_row, include_events=True)


@router.post("/{call_id}/hangup", status_code=202)
async def hangup_call(
    request: Request,
    call_id: str,
    body: HangupRequest,
    _: str = Depends(require_api_token),
) -> dict:
    call_row = await _load(request, call_id)
    controller = request.app.state.controller
    if call_row.status in (CallStatus.QUEUED.value, CallStatus.DIALING.value, CallStatus.RINGING.value) or \
       request.app.state.runtime.active_call_id == call_id:
        accepted = await controller.hangup_active(body.reason)
        if not accepted and call_row.status == CallStatus.QUEUED.value:
            await controller._cancel_call_row(call_id)
    else:
        raise ApiError(409, "call_not_active", f"call {call_id} is in state '{call_row.status}'")
    return {"call_id": call_id, "hangup_requested": True, "reason": body.reason}


@router.post("/{call_id}/playbacks", status_code=202)
async def play_on_call(
    request: Request,
    call_id: str,
    body: PlaybackCreate,
    _: str = Depends(require_api_token),
) -> dict:
    call_row = await _load(request, call_id)
    if request.app.state.runtime.active_call_id != call_id or call_row.status not in (
        CallStatus.ACTIVE.value,
        CallStatus.PLAYING.value,
        CallStatus.RECORDING.value,
    ):
        raise ApiError(409, "call_not_active", "can only play messages on an active call")
    await _validate_message(request.app.state.session_factory, body.message_id)
    await request.app.state.backend.play_audio(call_id, f"msg_{body.message_id.removeprefix('msg_')}")
    request.app.state.bus.publish(
        build_event("message.played", call_id=call_id, source="api", payload={"message_id": body.message_id})
    )
    return {"call_id": call_id, "playback_started": True, "message_id": body.message_id}


@router.post("/{call_id}/recordings", status_code=202)
async def record_on_call(
    request: Request,
    call_id: str,
    body: RecordingCreate,
    _: str = Depends(require_api_token),
) -> dict:
    call_row = await _load(request, call_id)
    if request.app.state.runtime.active_call_id != call_id or call_row.status != CallStatus.ACTIVE.value:
        raise ApiError(409, "call_not_active", "can only start recordings on an active call")
    handle = await request.app.state.backend.start_recording(
        call_id,
        max_duration_seconds=body.max_duration_seconds,
        silence_seconds=body.terminate_on_silence_seconds,
        beep=body.beep,
    )
    return {"call_id": call_id, "recording_started": True, "backend_recording_id": handle.recording_id}


async def _load(request: Request, call_id: str) -> Call:

    normalized = call_id if call_id.startswith("call_") else f"call_{call_id}"
    async with request.app.state.session_factory() as session:
        call_row = await session.get(Call, normalized)
    if call_row is None:
        raise ApiError(404, "call_not_found", f"call {call_id} does not exist")
    return call_row


async def _find_by_idempotency(factory, key: str) -> Call | None:
    from sqlalchemy import select

    async with factory() as session:
        result = await session.execute(select(Call).where(Call.correlation_id == key))
        return result.scalar_one_or_none()


async def _validate_message(factory, message_id: str | None) -> None:
    if not message_id:
        return
    from app.domain.models import Message

    normalized = message_id if message_id.startswith("msg_") else f"msg_{message_id}"
    async with factory() as session:
        message = await session.get(Message, normalized)
    if message is None:
        raise ApiError(404, "message_not_found", f"message {message_id} does not exist")


async def _minutes_used_today(factory, timezone_name: str) -> int:
    from sqlalchemy import func, select

    midnight = local_day_start_utc(resolve_timezone(timezone_name))
    async with factory() as session:
        result = await session.execute(
            select(func.coalesce(func.sum(Call.duration_seconds), 0)).where(
                Call.created_at >= midnight, Call.direction == "outbound"
            )
        )
        seconds = result.scalar_one()
    return int(seconds) // 60


def _now():
    from app.core.ids import now

    return now()


