from __future__ import annotations

import asyncio

from app.adapters.brains.brain import CannedBrain, HttpBrain, build_brain


def test_build_brain_defaults_to_canned():
    brain = build_brain("canned")
    assert isinstance(brain, CannedBrain)


def test_build_brain_http_requires_url():
    assert isinstance(build_brain("http", url=""), CannedBrain)
    assert isinstance(build_brain("http", url="http://127.0.0.1:9/x"), HttpBrain)


def test_canned_brain_listens_then_closes():
    brain = CannedBrain(max_turns=2)
    assert "listening" in asyncio.run(brain.reply([], "call_x")).lower()
    reply = asyncio.run(brain.reply([{"role": "caller", "text": "hello there"}], "call_x"))
    assert reply == "Got it. Anything else?"
    assert asyncio.run(brain.reply([{"role": "caller", "text": "bye now"}], "call_x")) is None
    two = [{"role": "caller", "text": "a"}, {"role": "caller", "text": "b"}]
    assert asyncio.run(brain.reply(two, "call_x")) is None


def test_http_brain_returns_none_on_failure():
    brain = HttpBrain("http://127.0.0.1:1/nope", timeout_seconds=1)
    assert asyncio.run(brain.reply([{"role": "caller", "text": "hi"}], "call_x")) is None
