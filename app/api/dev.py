from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from app.core.auth import require_internal_token
from app.core.errors import ApiError

router = APIRouter(prefix="/v1/dev", tags=["dev"])


class InboundSimRequest(BaseModel):
    from_number: str = "+251900000001"
    auto_answer: bool = True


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
