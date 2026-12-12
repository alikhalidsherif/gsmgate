from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.core.auth import require_internal_token
from app.core.errors import ApiError

router = APIRouter(prefix="/v1/dev", tags=["dev"])


class InboundSimRequest(BaseModel):
    from_number: str = "+251900000001"
    auto_answer: bool = True


class DtmfSimRequest(BaseModel):
    call_id: str = Field(min_length=1)
    digits: str = Field(min_length=1, max_length=32)
    # Deliver the first digit after this long; the rest follow 50 ms apart.
    delay_seconds: float = Field(default=0.0, ge=0.0, le=30.0)


@router.post("/inbound-call", status_code=202)
async def simulate_inbound(
    request: Request,
    body: InboundSimRequest,
    _: str = Depends(require_internal_token),
) -> dict:
    backend = request.app.state.backend
    if getattr(backend, "kind", "") != "fake":
        raise ApiError(409, "not_available", "simulation only works with the fake backend")
    call_id = await backend.simulate_inbound(body.from_number, auto_answer=body.auto_answer)
    return {"simulated": True, "call_id": call_id}


@router.post("/dtmf", status_code=202)
async def simulate_dtmf(
    request: Request,
    body: DtmfSimRequest,
    _: str = Depends(require_internal_token),
) -> dict:
    backend = request.app.state.backend
    if getattr(backend, "kind", "") != "fake":
        raise ApiError(409, "not_available", "simulation only works with the fake backend")
    await backend.simulate_dtmf(body.call_id, body.digits, delay=body.delay_seconds)
    return {"simulated": True, "call_id": body.call_id, "digits": body.digits}
