from __future__ import annotations

from fastapi import HTTPException, Request, status


def _extract_bearer(request: Request) -> str | None:
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        return header.removeprefix("Bearer ").strip()
    return request.query_params.get("token")


def require_api_token(request: Request) -> str:
    token = _extract_bearer(request)
    settings = request.app.state.settings
    allowed = settings.api_token_set
    if not allowed:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "no API tokens configured")
    if token not in allowed:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or missing API token")
    return token


def require_internal_token(request: Request) -> str:
    token = _extract_bearer(request)
    expected = request.app.state.settings.internal_token
    if not expected or token != expected:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid internal token")
    return token
