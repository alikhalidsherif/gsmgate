"""Barge-in must end the reply locally, not leave the engine mid-reply."""

from __future__ import annotations

import asyncio

from app.adapters.gemini_live import GeminiLiveSession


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
