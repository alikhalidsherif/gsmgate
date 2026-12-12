"""Gemini Live session wiring: prompt split, context prefill, barge-in."""

from __future__ import annotations

import asyncio
import json

from app.adapters.gemini_live import GeminiLiveSession
from app.adapters.speech.prompts.ax_call import CORE_PROMPT, build_call_prompt


class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


def test_persona_is_the_system_instruction_and_call_facts_are_not_in_it():
    session = GeminiLiveSession(call_info=build_call_prompt(intent="Ask about the weekend"))

    text = session._setup_message()["setup"]["systemInstruction"]["parts"][0]["text"]

    assert text == CORE_PROMPT
    # The call's facts belong to the first turn, not to the persona.
    assert "CALL INFORMATION" not in text
    assert "weekend" not in text


def test_call_facts_prefill_without_asking_for_a_reply_then_the_opener_does():
    session = GeminiLiveSession()
    session.ws = _FakeWS()
    info = build_call_prompt(intent="Ask about the weekend", name="Daniel")

    async def prefill_then_open() -> None:
        await session.send_context(info)
        await session.send_text("Start the call now.")

    asyncio.run(prefill_then_open())

    prefill, opener = session.ws.sent
    # turnComplete=false: in context, no response generated from it.
    assert prefill["clientContent"]["turnComplete"] is False
    assert prefill["clientContent"]["turns"][0]["parts"][0]["text"] == info
    # turnComplete=true: this is what makes AX speak first.
    assert opener["clientContent"]["turnComplete"] is True
    assert opener["clientContent"]["turns"][0]["role"] == "user"


def test_empty_text_is_never_sent():
    session = GeminiLiveSession()
    session.ws = _FakeWS()

    asyncio.run(session.send_context("  "))

    assert session.ws.sent == []


def test_remember_tool_is_declared_only_with_a_memory_store_and_dispatched():
    saved: list[dict] = []

    async def remember(args: dict) -> dict:
        saved.append(args)
        return {"status": "saved"}

    session = GeminiLiveSession(on_remember=remember)
    declared = [
        declaration["name"]
        for tool in session._tools()
        for declaration in tool.get("functionDeclarations", [])
    ]
    assert declared == ["remember"]

    result = asyncio.run(
        session._handle_tool_call({"name": "remember", "args": {"name": "Daniel"}})
    )
    assert result == {"status": "saved"}
    assert saved == [{"name": "Daniel"}]

    # No store on this call: no tool declared, and anything else is still
    # answered so the model's turn never stalls.
    offline = GeminiLiveSession()
    assert all("functionDeclarations" not in tool for tool in offline._tools())
    assert asyncio.run(offline._handle_tool_call({"name": "remember", "args": {}})) == {
        "status": "ok"
    }


def test_barge_in_drops_the_reply_and_leaves_a_turn_boundary():
    session = GeminiLiveSession()
    session.audio_out.put_nowait(b"one")
    session.audio_out.put_nowait(b"two")

    asyncio.run(session.barge_in())

    assert session._drop_audio is True
    # The duplex engine resets speaking/trimmed only on the empty marker.
    # Draining without it left the engine believing the reply was still
    # playing, so no later barge-in fired and the idle watchdog never ran.
    assert session.audio_out.get_nowait() == b""
    assert session.audio_out.empty()


def test_interrupted_ends_the_turn_and_plays_the_next_reply():
    session = GeminiLiveSession()
    session._drop_audio = True  # a previous barge-in is still in force
    session.audio_out.put_nowait(b"stale")

    session._on_interrupted()

    # Gemini stopped on its own: the next reply must not be dropped too.
    assert session._drop_audio is False
    assert session.audio_out.get_nowait() == b""
    assert session.audio_out.empty()
