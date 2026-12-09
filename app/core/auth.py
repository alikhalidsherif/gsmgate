"""Token auth with scopes.

A token is either a bare secret (full access, the single-operator default) or
``secret:scope1,scope2`` when ``GSMGATE_API_SCOPES`` is enabled. Scopes:

- ``calls``   place calls, read calls, read recordings and events
- ``messages`` create and read messages
- ``admin``   arm/disarm, kill switch, diagnostics

Without scopes configured every valid token is admin (backward compatible).
"""

from __future__ import annotations

from fastapi import HTTPException, Request, status

SCOPE_CALLS = "calls"
SCOPE_MESSAGES = "messages"
SCOPE_ADMIN = "admin"
ALL_SCOPES = frozenset({SCOPE_CALLS, SCOPE_MESSAGES, SCOPE_ADMIN})


def _extract_bearer(request: Request) -> str | None:
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        return header.removeprefix("Bearer ").strip()
    return request.query_params.get("token")


def _token_scopes(settings, token: str) -> frozenset[str]:
    """Resolve a presented token to its scopes, or raise if it is invalid."""
    entries = settings.api_token_set
    if not entries:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "no API tokens configured")
    if not settings.api_scopes:
        # Opt-in feature off: any configured entry is a full-access token.
        if token in entries:
            return ALL_SCOPES
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or missing API token")
    for entry in entries:
        secret, _, scope_part = entry.partition(":")
        if secret != token:
            continue
        if not scope_part:
            return ALL_SCOPES
        granted = frozenset(s.strip() for s in scope_part.split(",") if s.strip())
        unknown = granted - ALL_SCOPES
        if unknown:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, f"token has unknown scopes: {sorted(unknown)}"
            )
        return granted
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or missing API token")


def _require(scope: str):
    def dependency(request: Request) -> str:
        token = _extract_bearer(request)
        if token is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or missing API token")
        scopes = _token_scopes(request.app.state.settings, token)
        if scope not in scopes:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"token lacks the {scope} scope")
        return token

    return dependency


require_api_token = _require(SCOPE_CALLS)
require_messages = _require(SCOPE_MESSAGES)
require_admin = _require(SCOPE_ADMIN)


def require_internal_token(request: Request) -> str:
    token = _extract_bearer(request)
    expected = request.app.state.settings.internal_token
    if not expected or token != expected:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid internal token")
    return token
