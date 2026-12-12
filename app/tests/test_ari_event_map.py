"""Unit tests for ARI event mapping.

These encode event shapes taken from Asterisk's own ARI spec
(rest-api/api-docs/events.json), not from guesses: PlaybackFinished carries
only a 'playback' object, and its owning channel is only reachable through
playback.target_uri = "channel:<id>" (res_stasis_playback.c set_target_uri).
"""

from __future__ import annotations

from app.adapters.ari_event_map import map_ari_message
from app.adapters.base import EVENT_DTMF, EVENT_HANGUP, EVENT_PLAYBACK_FINISHED


def test_playback_finished_maps_via_target_uri_not_channel():
    # Real ARI payload shape: no 'channel' key at all.
    message = {
        "type": "PlaybackFinished",
        "playback": {
            "id": "call_abc-msg_123",
            "media_uri": "sound:msg_123",
            "target_uri": "channel:ast-chan-0001",
            "state": "done",
        },
    }
    mapped = map_ari_message(message, {"ast-chan-0001": "call_abc"}, {})
    assert mapped is not None
    assert mapped.event.kind == EVENT_PLAYBACK_FINISHED
    assert mapped.event.call_id == "call_abc"
    assert mapped.event.channel_id == "ast-chan-0001"


def test_playback_finished_unknown_channel_is_dropped():
    message = {
        "type": "PlaybackFinished",
        "playback": {"id": "pb1", "target_uri": "channel:unknown"},
    }
    assert map_ari_message(message, {}, {}) is None


def test_dtmf_received_maps_to_the_owning_call():
    # Real ARI payload: 'digit' is top level, the channel identifies the call.
    message = {
        "type": "ChannelDtmfReceived",
        "digit": "5",
        "duration_ms": 80,
        "direction": "received",
        "channel": {"id": "ast-chan-0001", "state": "Up"},
    }
    mapped = map_ari_message(message, {"ast-chan-0001": "call_abc"}, {})
    assert mapped is not None
    assert mapped.event.kind == EVENT_DTMF
    assert mapped.event.call_id == "call_abc"
    assert mapped.event.payload["digit"] == "5"


def test_dtmf_received_unknown_channel_is_dropped():
    message = {
        "type": "ChannelDtmfReceived",
        "digit": "5",
        "channel": {"id": "unknown"},
    }
    assert map_ari_message(message, {}, {}) is None


def test_stasis_end_maps_hangup_and_unregisters():
    message = {
        "type": "StasisEnd",
        "channel": {"id": "ast-chan-0001", "state": "Up"},
    }
    mapped = map_ari_message(message, {"ast-chan-0001": "call_abc"}, {})
    assert mapped is not None
    assert mapped.event.kind == EVENT_HANGUP
    assert mapped.event.call_id == "call_abc"
    assert mapped.unregister_call_id == "call_abc"
