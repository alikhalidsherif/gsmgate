from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from app.core.auth import require_api_token

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: str
    version: str


@router.get("/v1/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(status="ok", version="0.1.0")


@router.get("/v1/gateway/status")
async def gateway_status(request: Request, _: str = Depends(require_api_token)) -> dict:
    runtime = request.app.state.runtime
    backend = request.app.state.backend
    payload = runtime.status_payload()
    try:
        health = await backend.health()
        payload["backend_ok"] = health.ok
        phone = payload["phone"]
        details = health.details or {}
        if "bluetooth_connected" in details:
            phone["bluetooth_connected"] = details.get("bluetooth_connected")
        if "cellular_available" in details:
            phone["cellular_available"] = details.get("cellular_available")
        if "ami_connected" in details:
            payload["asterisk"]["ami_connected"] = details.get("ami_connected")
            payload["asterisk"]["ari_connected"] = details.get("ari_connected")
    except Exception:
        payload["backend_ok"] = False
    return payload
