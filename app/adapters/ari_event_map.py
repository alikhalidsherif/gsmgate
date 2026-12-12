from __future__ import annotations

from dataclasses import dataclass

from app.adapters.base import (
    EVENT_ANSWERED,
    EVENT_DTMF,
    EVENT_HANGUP,
    EVENT_PLAYBACK_FINISHED,
    EVENT_RECORDING_FAILED,
    EVENT_RECORDING_FINISHED,
    EVENT_RINGING,
    BackendEvent,
)

HANGUP_CAUSE_MAP: dict[int, str] = {
    16: "hung_up_remote",
    17: "busy",
    18: "no_answer",
    19: "no_answer",
    21: "rejected",
    28: "rejected",
    34: "failed",
}


@dataclass(slots=True)
class MappedEvent:
    event: BackendEvent
    register_call_id: str | None = None
    unregister_call_id: str | None = None


def _channel_of(message: dict) -> dict:
    return message.get("channel") or {}


def map_ari_message(
    message: dict,
    call_for_channel: dict[str, str],
    call_for_recording: dict[str, str],
) -> MappedEvent | None:
    event_type = message.get("type")
    channel = _channel_of(message)
    channel_id = channel.get("id", "")

    if event_type == "StasisStart":
        args = message.get("args", [])
        if len(args) >= 2 and args[0] == "outbound":
            call_id = args[1]
            return MappedEvent(
                event=BackendEvent(EVENT_ANSWERED, call_id=call_id, channel_id=channel_id),
                register_call_id=call_id,
            )
        if args and args[0] == "inbound":
            caller = channel.get("caller", {}).get("number")
            placeholder = f"inbound-{channel_id}"
            return MappedEvent(
                event=BackendEvent(
                    EVENT_RINGING,
                    call_id=placeholder,
                    channel_id=channel_id,
                    payload={"caller_number": caller},
                ),
                register_call_id=placeholder,
            )
        return None

    call_id = call_for_channel.get(channel_id)

    if event_type == "ChannelDtmfReceived":
        digit = str(message.get("digit") or "")
        if call_id and digit:
            return MappedEvent(
                event=BackendEvent(
                    EVENT_DTMF,
                    call_id=call_id,
                    channel_id=channel_id,
                    payload={"digit": digit},
                )
            )
        return None

    if event_type == "ChannelStateChange" and channel.get("state") == "Ring":
        if call_id:
            return MappedEvent(event=BackendEvent(EVENT_RINGING, call_id=call_id, channel_id=channel_id))
        return None

    if event_type in ("StasisEnd", "ChannelDestroyed"):
        cause = message.get("cause") or channel.get("hangupcause")
        mapped = HANGUP_CAUSE_MAP.get(int(cause)) if cause else None
        event_ = BackendEvent(
            EVENT_HANGUP,
            call_id=call_id,
            channel_id=channel_id,
            payload={"cause": cause, "cause_txt": message.get("cause_txt"), "outcome_hint": mapped},
        )
        return MappedEvent(event=event_, unregister_call_id=call_id)

    if event_type == "PlaybackFinished":
        playback = message.get("playback") or {}
        # PlaybackFinished carries no 'channel' object (see ARI events.json);
        # the owning channel is only in playback.target_uri = "channel:<id>"
        # (res_stasis_playback.c set_target_uri).
        target = playback.get("target_uri") or ""
        target_channel = target.split(":", 1)[1] if ":" in target else ""
        owner = call_for_channel.get(target_channel) or call_id
        if owner:
            return MappedEvent(
                event=BackendEvent(
                    EVENT_PLAYBACK_FINISHED,
                    call_id=owner,
                    channel_id=target_channel or None,
                    payload={"playback_id": playback.get("id")},
                )
            )
        return None

    if event_type in ("RecordingFinished", "RecordingFailed"):
        name = (message.get("recording") or {}).get("name", "")
        owner = call_for_recording.get(name)
        kind = EVENT_RECORDING_FINISHED if event_type == "RecordingFinished" else EVENT_RECORDING_FAILED
        if owner:
            return MappedEvent(event=BackendEvent(kind, call_id=owner, payload={"recording_id": name}))
        return None

    return None
