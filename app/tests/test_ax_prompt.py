"""AX's call prompt: a static core plus one fixed-format context block."""

from __future__ import annotations

from app.adapters.speech.prompts.ax_call import CORE_PROMPT, build_call_prompt


def test_core_is_static_and_has_no_call_specific_text():
    assert "AX" in CORE_PROMPT
    assert "Amharic" in CORE_PROMPT
    # No placeholder that would need filling per call: context is separate.
    assert "{" not in CORE_PROMPT
    assert "CALL INFORMATION" not in CORE_PROMPT


def test_call_prompt_uses_the_fixed_format():
    block = build_call_prompt(
        intent="Call a friend to ask about the weekend trip",
        context="He lives in Dubai and we joke around a lot.",
        name="Daniel",
        relationship="Close friend",
        language="No preference. Follow his lead.",
    )
    assert block.startswith("CALL INFORMATION")
    assert "Purpose of this call:\nCall a friend" in block
    assert "PERSON YOU ARE SPEAKING WITH" in block
    assert "Name:\nDaniel" in block
    assert "Relationship to caller:\nClose friend" in block
    assert "Relevant background:\nHe lives in Dubai" in block
    assert "LANGUAGE PREFERENCE:\nNo preference." in block


def test_core_carries_the_full_persona_not_a_summary():
    for section in (
        "# IDENTITY",
        "# CONVERSATIONAL IDENTITY",
        "# WHO YOU ARE SPEAKING WITH",
        "# LANGUAGE AND CULTURAL IDENTITY",
        "## AMHARIC CONVERSATION",
        "# NATURAL SPOKEN CONVERSATION",
        "# LISTENING AND TURN-TAKING",
        "# HUMOR AND PERSONALITY",
        "# CONTEXT AND MEMORY",
        "# CALL PURPOSE",
        "# HONESTY AND IDENTITY",
        "# ENDING CONVERSATIONS",
        "# SPOKEN OUTPUT",
    ):
        assert section in CORE_PROMPT
    # The persona must not carry a single call's facts: those arrive as the
    # first turn.
    assert "provided dynamically through call intent" in CORE_PROMPT


def test_direction_says_who_dialed():
    inbound = build_call_prompt(direction="inbound")
    assert "They called you" in inbound
    outbound = build_call_prompt(direction="outbound")
    assert "You called them" in outbound


def test_profile_and_thread_are_part_of_the_block():
    block = build_call_prompt(
        intent="Ask about the order",
        direction="outbound",
        name="Daniel",
        profile="Works in Dubai",
        session="Ordered two doro wat to Bole.",
    )
    assert "ONGOING CONVERSATION" in block
    assert "Ordered two doro wat to Bole." in block
    assert "Known from previous calls:\nWorks in Dubai" in block
    # The history is read before the ask: resume, then act.
    assert block.index("ONGOING CONVERSATION") < block.index("Purpose of this call:")


def test_unknown_fields_are_omitted_not_invented():
    block = build_call_prompt(intent="Say hi")
    assert "Daniel" not in block
    assert "Relationship" not in block
    assert "LANGUAGE" not in block
    # Nothing known at all: no block, so the core stands alone.
    assert build_call_prompt() == ""
