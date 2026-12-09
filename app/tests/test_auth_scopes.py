from __future__ import annotations

from app.core.auth import ALL_SCOPES, _token_scopes
from app.core.config import Settings


class _App:
    def __init__(self, settings: Settings) -> None:
        self.state = type("S", (), {"settings": settings})()


def _settings(tokens: str, scopes: bool) -> Settings:
    return Settings(api_tokens=tokens, api_scopes=scopes)


def test_bare_token_is_admin_by_default():
    settings = _settings("s3cret", scopes=False)
    assert _token_scopes(settings, "s3cret") == ALL_SCOPES


def test_scoped_token_is_limited_when_enabled():
    settings = _settings("alerts: calls, ,admin2: messages", scopes=True)
    assert _token_scopes(settings, "alerts") == frozenset({"calls"})
    assert _token_scopes(settings, "admin2") == frozenset({"messages"})


def test_scoped_token_ignores_suffix_when_scopes_disabled():
    settings = _settings("alerts:calls", scopes=False)
    # Scopes are opt-in: the whole entry is the secret.
    assert _token_scopes(settings, "alerts:calls") == ALL_SCOPES


def test_invalid_token_raises_401():
    import pytest
    from fastapi import HTTPException

    settings = _settings("s3cret", scopes=True)
    with pytest.raises(HTTPException) as exc:
        _token_scopes(settings, "nope")
    assert exc.value.status_code == 401


def test_admin_endpoint_rejects_non_admin_scope(client):
    # conftest token is a bare secret (admin), so swap in a scoped one.
    from app.tests.conftest import TOKEN, auth

    settings = client.app.state.settings
    settings.api_tokens = f"{TOKEN}:messages"
    settings.api_scopes = True
    try:
        response = client.post(
            "/v1/admin/arm", headers=auth(), json={"armed": True}
        )
        assert response.status_code == 403
        # A messages-scoped token can still create messages.
        ok = client.post(
            "/v1/messages",
            headers=auth(),
            files={"file": ("m.wav", b"RIFF" + b"\x00" * 100, "audio/wav")},
            data={"text": "hi"},
        )
        assert ok.status_code != 403
    finally:
        settings.api_tokens = TOKEN
        settings.api_scopes = False
