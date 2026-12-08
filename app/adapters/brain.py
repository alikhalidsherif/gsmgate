from __future__ import annotations

import logging

import httpx

log = logging.getLogger(__name__)


class ConversationBrain:
    """Decides what the gateway says next during a live conversation.

    ``reply`` gets the conversation so far and returns the next line to
    speak, or None to end the call.
    """

    name = "base"

    async def reply(self, turns: list[dict[str, str]], call_id: str) -> str | None:
        raise NotImplementedError


class CannedBrain(ConversationBrain):
    """Local fallback: short acknowledgments, then a polite close."""

    name = "canned"

    def __init__(self, max_turns: int = 3) -> None:
        self.max_turns = max_turns

    async def reply(self, turns: list[dict[str, str]], call_id: str) -> str | None:
        heard = [t for t in turns if t["role"] == "caller"]
        if len(heard) >= self.max_turns:
            return None
        if not heard:
            return "Go ahead, I'm listening."
        last = heard[-1]["text"].lower()
        if any(word in last for word in ("bye", "goodbye", "that's all", "nothing else")):
            return None
        return "Got it. Anything else?"


class HttpBrain(ConversationBrain):
    """Asks an external agent (AX) for the next line over HTTP.

    The endpoint receives {"call_id": ..., "turns": [...]} and answers
    {"reply": "..."} (or {"reply": null} to end the call). A timeout or
    error ends the conversation gracefully instead of stalling the call.
    """

    name = "http"

    def __init__(self, url: str, secret: str = "", timeout_seconds: float = 30.0) -> None:
        self.url = url
        self.secret = secret
        self.timeout_seconds = timeout_seconds

    async def reply(self, turns: list[dict[str, str]], call_id: str) -> str | None:
        headers = {"X-Ax-Secret": self.secret} if self.secret else {}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(
                    self.url,
                    json={"call_id": call_id, "turns": turns},
                    headers=headers,
                )
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("brain_request_failed", extra={"error_detail": str(exc)})
            return None
        text = data.get("reply")
        return str(text).strip() if text else None


def build_brain(
    kind: str, url: str = "", secret: str = "", timeout_seconds: float = 30.0
) -> ConversationBrain:
    if kind == "http" and url:
        return HttpBrain(url, secret, timeout_seconds)
    return CannedBrain()
