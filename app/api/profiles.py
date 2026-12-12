"""Caller profiles and call sessions over HTTP.

The call flows read this memory automatically; this API is for operators and
other agents (the assistant that arranges an errand, an app that wants to see
what AX knows about a number, or seeding a thread before a call).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.auth import require_api_token
from app.core.errors import ApiError
from app.core.ids import iso
from app.domain.models import CallerProfile, CallSession

router = APIRouter(prefix="/v1", tags=["memory"])


class ProfilePatch(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    relationship: str | None = Field(default=None, max_length=120)
    language: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=4000)
    topics: list[str] | None = None


class SessionCreate(BaseModel):
    subject: str = Field(min_length=1, max_length=200)
    intent: str = Field(default="", max_length=1000)
    numbers: list[str] = Field(default_factory=list)
    summary: str | None = Field(default=None, max_length=4000)
    ttl_hours: float | None = Field(default=None, gt=0, le=24 * 30)


class SessionPatch(BaseModel):
    summary: str | None = Field(default=None, max_length=4000)
    status: str | None = Field(default=None, pattern="^(open|closed)$")
    ttl_hours: float | None = Field(default=None, gt=0, le=24 * 30)


def profile_payload(profile: CallerProfile) -> dict:
    return {
        "profile_id": profile.id,
        "number": profile.number,
        "name": profile.name,
        "relationship": profile.relationship,
        "language": profile.language,
        "notes": profile.notes,
        "topics": list(profile.topics or []),
        "summary": profile.summary,
        "call_count": profile.call_count,
        "first_seen_at": iso(profile.first_seen_at),
        "last_seen_at": iso(profile.last_seen_at),
    }


def session_payload(thread: CallSession) -> dict:
    return {
        "session_id": thread.id,
        "subject": thread.subject,
        "intent": thread.intent,
        "status": thread.status,
        "summary": thread.summary,
        "numbers": list(thread.numbers or []),
        "call_count": thread.call_count,
        "created_at": iso(thread.created_at),
        "last_activity_at": iso(thread.last_activity_at),
        "expires_at": iso(thread.expires_at),
    }


def _store(request: Request):
    store = getattr(request.app.state, "profiles", None)
    if store is None:
        raise ApiError(
            409, "memory_disabled", "caller memory is disabled (GSMGATE_MEMORY_ENABLED)"
        )
    return store


@router.get("/profiles")
async def list_profiles(
    request: Request,
    limit: int = 50,
    _: str = Depends(require_api_token),
) -> dict:
    store = _store(request)
    async with store.session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(CallerProfile)
                    .order_by(CallerProfile.last_seen_at.desc())
                    .limit(min(limit, 200))
                )
            )
            .scalars()
            .all()
        )
    return {"profiles": [profile_payload(row) for row in rows]}


@router.get("/profiles/{number}")
async def get_profile(
    request: Request, number: str, _: str = Depends(require_api_token)
) -> dict:
    profile = await _store(request).find_profile(number)
    if profile is None:
        raise ApiError(404, "profile_not_found", f"no profile for {number}")
    return profile_payload(profile)


@router.patch("/profiles/{number}")
async def patch_profile(
    request: Request,
    number: str,
    body: ProfilePatch,
    _: str = Depends(require_api_token),
) -> dict:
    profile = await _store(request).update_profile(
        number, **body.model_dump(exclude_none=True)
    )
    if profile is None:
        raise ApiError(422, "invalid_number", "a profile needs a phone number")
    return profile_payload(profile)


@router.get("/sessions")
async def list_sessions(
    request: Request,
    status: str = "",
    limit: int = 50,
    _: str = Depends(require_api_token),
) -> dict:
    store = _store(request)
    async with store.session_factory() as session:
        query = (
            select(CallSession)
            .order_by(CallSession.last_activity_at.desc())
            .limit(min(limit, 200))
        )
        if status:
            query = query.where(CallSession.status == status)
        rows = (await session.execute(query)).scalars().all()
    return {"sessions": [session_payload(row) for row in rows]}


@router.post("/sessions")
async def create_session(
    request: Request, body: SessionCreate, _: str = Depends(require_api_token)
) -> dict:
    thread = await _store(request).open_session(
        body.subject,
        intent=body.intent,
        numbers=body.numbers,
        ttl_hours=body.ttl_hours,
        summary=body.summary,
    )
    return session_payload(thread)


@router.get("/sessions/{session_id}")
async def get_session(
    request: Request, session_id: str, _: str = Depends(require_api_token)
) -> dict:
    thread = await _store(request).get_session(session_id)
    if thread is None:
        raise ApiError(404, "session_not_found", f"session {session_id} does not exist")
    return session_payload(thread)


@router.patch("/sessions/{session_id}")
async def patch_session(
    request: Request,
    session_id: str,
    body: SessionPatch,
    _: str = Depends(require_api_token),
) -> dict:
    thread = await _store(request).update_session(
        session_id,
        summary=body.summary,
        status=body.status,
        ttl_hours=body.ttl_hours,
    )
    if thread is None:
        raise ApiError(404, "session_not_found", f"session {session_id} does not exist")
    return session_payload(thread)
