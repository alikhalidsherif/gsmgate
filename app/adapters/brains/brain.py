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


class LlmHarnessBrain(ConversationBrain):
    """Lightweight harness: talks to a chat-completions API directly.

    Holds the conversation with a short system prompt (and optional context)
    instead of spawning a full agent process per turn, so each reply is one
    API round trip. When the model decides a request needs the big agent it
    can answer with ESCALATE_MARKER, which ends the call with a handoff note.
    """

    name = "llm"
    ESCALATE_MARKER = "[ESCALATE]"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        system_prompt: str = "",
        context: str = "",
        max_history: int = 20,
        timeout_seconds: float = 20.0,
        temperature: float | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.system_prompt = system_prompt or (
            "You are AX, on a live phone call. Reply in one or two short spoken "
            "sentences: plain words, no markdown, no lists. Say your name as 'Ax'. "
            "If the caller asks for something you cannot do in this short call, "
            f"reply exactly {self.ESCALATE_MARKER} so the request is handed to the "
            "full agent."
        )
        self.context = context
        self.max_history = max_history
        self.timeout_seconds = timeout_seconds
        self.temperature = temperature

    async def _complete(self, messages: list[dict[str, str]]) -> str:
        payload: dict = {"model": self.model, "messages": messages, "max_tokens": 120}
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
            response.raise_for_status()
            data = response.json()
        choices = data.get("choices") or []
        return (choices[0].get("message", {}).get("content") or "").strip() if choices else ""

    async def reply(self, turns: list[dict[str, str]], call_id: str) -> str | None:
        messages = [{"role": "system", "content": self.system_prompt}]
        if self.context:
            messages.append({"role": "system", "content": f"Context:\n{self.context}"})
        for turn in turns[-self.max_history :]:
            role = "user" if turn.get("role") == "caller" else "assistant"
            if turn.get("text"):
                messages.append({"role": role, "content": turn["text"]})
        try:
            text = await self._complete(messages)
            if not text:
                # The model sometimes returns no content (reasoning only);
                # one nudge keeps the caller from getting dead air.
                text = await self._complete(
                    messages + [{"role": "user", "content": "Reply now, briefly, out loud."}]
                )
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("harness_request_failed", extra={"error_detail": str(exc)})
            return None
        if not text:
            return None
        if self.ESCALATE_MARKER in text:
            return None  # end the call; the summary is handed off below
        return text


def build_brain(
    kind: str, url: str = "", secret: str = "", timeout_seconds: float = 30.0
) -> ConversationBrain:
    if kind == "http" and url:
        return HttpBrain(url, secret, timeout_seconds)
    if kind == "llm":
        import os

        return LlmHarnessBrain(
            base_url=os.environ.get("GSMGATE_HARNESS_BASE_URL", ""),
            api_key=os.environ.get("GSMGATE_HARNESS_API_KEY", ""),
            model=os.environ.get("GSMGATE_HARNESS_MODEL", ""),
            system_prompt=os.environ.get("GSMGATE_HARNESS_PROMPT", ""),
            context=os.environ.get("GSMGATE_HARNESS_CONTEXT", ""),
            timeout_seconds=timeout_seconds,
        )
    return CannedBrain()
