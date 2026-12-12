from __future__ import annotations

import asyncio
import logging
import wave

from app.adapters.ari_event_map import map_ari_message
from app.adapters.asterisk_ami import AmiClient
from app.adapters.asterisk_ari import AriClient
from app.adapters.base import (
    BackendCall,
    BackendEvent,
    BackendHealth,
    BackendListener,
    OriginateRequest,
    PlaybackResult,
    RecordingHandle,
    RecordingResult,
)
from app.core.config import Settings

log = logging.getLogger(__name__)


def _wav_duration_ms(path: str) -> int:
    try:
        with wave.open(path, "rb") as wav:
            return int(wav.getnframes() / wav.getframerate() * 1000)
    except (OSError, EOFError, wave.Error):
        return 0


class ChanMobileBackend:
    kind = "asterisk"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.ami = AmiClient(
            settings.ami_host, settings.ami_port, settings.ami_username, settings.ami_password
        )
        self.ari = AriClient(
            settings.ari_base_url, settings.ari_username, settings.ari_password, settings.ari_app
        )
        self._listener: BackendListener | None = None
        self._channel_to_call: dict[str, str] = {}
        self._call_to_channel: dict[str, str] = {}
        self._recording_call: dict[str, str] = {}
        # The live externalMedia channel: {"id": ..., "call_id": ...}.
        self._media_channel: dict[str, str] = {"id": "", "call_id": ""}
        self._ami_task: asyncio.Task | None = None

    def set_listener(self, listener: BackendListener) -> None:
        self._listener = listener

    async def start(self) -> None:
        self.ari.set_event_handler(self._on_ari_message)
        await self.ari.start()
        await self._ami_connect()
        # AMI does not reconnect by itself: an Asterisk restart would leave
        # the gateway stuck OFFLINE until the whole service is restarted.
        # Supervise the link instead, so bring-up and recovery are the same
        # code path.
        self._ami_task = asyncio.get_running_loop().create_task(self._ami_supervisor())

    async def _ami_connect(self) -> None:
        try:
            await self.ami.connect()
        except (OSError, RuntimeError) as exc:
            log.error("ami_connect_failed", extra={"error_detail": str(exc)})

    async def _ami_supervisor(self) -> None:
        while True:
            await asyncio.sleep(3)
            if not self.ami.connected:
                await self._ami_connect()

    async def stop(self) -> None:
        if self._ami_task is not None:
            self._ami_task.cancel()
            self._ami_task = None
        await self.ari.stop()
        await self.ami.close()

    async def health(self) -> BackendHealth:
        ami_ok = await self.ami.status()
        # Ask the phone channel itself: an ARI/AMI reconnect does not mean
        # the Bluetooth HFP link is up, and claiming it is would make the
        # gateway "available" with no phone behind it.
        device_state = await self.ari.device_state(f"Mobile/{self.settings.phone_device}")
        up_states = ("NOT_INUSE", "INUSE", "BUSY", "RINGING")
        bluetooth = None if device_state is None else device_state in up_states
        return BackendHealth(
            ok=ami_ok and self.ari.connected and bluetooth is not False,
            details={
                "ami_connected": ami_ok,
                "ari_connected": self.ari.connected,
                "bluetooth_connected": bluetooth,
                "cellular_available": None,
                "channel": f"Mobile/{self.settings.phone_device}",
            },
        )

    async def _on_ari_message(self, message: dict) -> None:
        # The externalMedia channel is not a call: when it goes away the
        # media path is over, and the conversation flow must stop waiting.
        media_channel = (message.get("channel") or {}).get("id", "")
        if media_channel and media_channel == self._media_channel.get("id"):
            if message.get("type") in ("ChannelDestroyed", "StasisEnd"):
                self._media_channel["id"] = ""
                if self._listener is not None:
                    call_id = self._media_channel.get("call_id") or ""
                    if call_id:
                        await self._listener(
                            BackendEvent("media_closed", call_id=call_id, channel_id=media_channel)
                        )
                return
        mapped = map_ari_message(message, self._channel_to_call, self._recording_call)
        if mapped is None or self._listener is None:
            return
        if mapped.register_call_id and mapped.event.channel_id:
            call_id = mapped.register_call_id
            channel_id = mapped.event.channel_id
            self._channel_to_call[channel_id] = call_id
            self._call_to_channel[call_id] = channel_id
        await self._listener(mapped.event)
        if mapped.unregister_call_id:
            self._forget(mapped.unregister_call_id)

    def _forget(self, call_id: str) -> None:
        channel_id = self._call_to_channel.pop(call_id, None)
        if channel_id:
            self._channel_to_call.pop(channel_id, None)

    async def originate(self, request: OriginateRequest) -> BackendCall:
        channel = f"Mobile/{self.settings.phone_device}/{request.number}"
        variables = {"CALL_ID": request.call_id, **request.variables}
        response = await self.ami.originate(
            channel=channel,
            context="gsm-outbound",
            exten="s",
            timeout_seconds=request.timeout_seconds,
            variables=variables,
            caller_id=request.caller_id_name,
        )
        if response.get("Response") != "Success":
            raise RuntimeError(f"originate failed: {response.get('Message')}")
        unique_id = response.get("Uniqueid") or str(response.get("ActionID") or "")
        placeholder = f"pending-{request.call_id}"
        self._register(request.call_id, placeholder)
        return BackendCall(call_id=request.call_id, channel_id=placeholder, unique_id=unique_id)

    def _register(self, call_id: str, channel_id: str) -> None:
        self._channel_to_call[channel_id] = call_id
        self._call_to_channel[call_id] = channel_id

    async def answer(self, call_id: str) -> None:
        channel_id = self._call_to_channel[call_id]
        await self.ari.answer(channel_id)

    async def play_audio(self, call_id: str, media_id: str) -> PlaybackResult:
        channel_id = self._call_to_channel[call_id]
        playback_id = f"{call_id}-{media_id}"
        await self.ari.play(channel_id, media_id, playback_id)
        return PlaybackResult(playback_id=playback_id)

    async def send_dtmf(self, call_id: str, digits: str) -> None:
        channel_id = self._call_to_channel.get(call_id)
        if not channel_id:
            return
        await self.ari.send_dtmf(channel_id, digits)

    async def start_recording(
        self,
        call_id: str,
        *,
        max_duration_seconds: int = 30,
        silence_seconds: int = 4,
        beep: bool = True,
        name: str | None = None,
    ) -> RecordingHandle:
        recording_name = name or f"rec-{call_id}"
        # The channel id is registered by the StasisStart that announced the
        # call; an inbound that is answered and reaches recording before that
        # mapping exists must not crash the whole flow with a KeyError.
        channel_id = self._call_to_channel.get(call_id, "")
        if not channel_id:
            raise RuntimeError(f"no channel registered for call {call_id}")
        self._recording_call[recording_name] = call_id
        try:
            await self.ari.record(
                channel_id,
                recording_name,
                max_duration_seconds=max_duration_seconds,
                silence_seconds=silence_seconds,
                beep=beep,
            )
        except Exception:
            self._recording_call.pop(recording_name, None)
            raise
        return RecordingHandle(recording_id=recording_name)

    async def stop_recording(self, call_id: str, recording_id: str) -> RecordingResult:
        await self.ari.stop_record(recording_id)
        # The file lives in Asterisk's spool (owned by the asterisk user), so
        # copy it out over ARI rather than reading it from the filesystem.
        local_path = f"{self.settings.recordings_dir}/{call_id}/{recording_id}.wav"
        fetched = await self.ari.download_recording(recording_id, local_path)
        return RecordingResult(
            recording_id=recording_id,
            path=local_path if fetched else None,
            format="wav",
            duration_ms=_wav_duration_ms(local_path) if fetched else 0,
        )

    async def hangup(self, call_id: str, reason: str | None = None) -> None:
        channel_id = self._call_to_channel.get(call_id)
        if not channel_id:
            return
        await self.ari.hangup(channel_id)

    async def create_bridge(self, bridge_id: str) -> str:
        return await self.ari.create_bridge(bridge_id)

    async def add_to_bridge(self, bridge_id: str, channel_id: str) -> None:
        await self.ari.add_to_bridge(bridge_id, channel_id)

    async def create_external_media(self, call_id: str = "", **kwargs) -> str:
        channel_id = await self.ari.create_external_media(**kwargs)
        self._media_channel["id"] = channel_id
        self._media_channel["call_id"] = call_id
        return channel_id

    async def delete_bridge(self, bridge_id: str) -> None:
        await self.ari.delete_bridge(bridge_id)

    async def hangup_channel(self, channel_id: str) -> None:
        await self.ari.hangup(channel_id)
