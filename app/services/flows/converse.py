"""Live conversation flows.

Two engines over the same call:
- turn-based (_converse): record -> STT -> brain -> TTS -> play, repeat.
- realtime (_converse_realtime): bridge the caller to the media server,
  which owns VAD, turn-taking, barge-in and the duplex engine.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.adapters.base import BackendEvent
from app.core.ids import now
from app.domain.call_state import CallStatus, Outcome

from .context import FlowContextMixin


@dataclass(slots=True)
class LiveCall:
    call_id: str
    status: CallStatus
    channel_id: str | None = None
    inbox: list[BackendEvent] = field(default_factory=list)
    progress: asyncio.Event = field(default_factory=asyncio.Event)
    remote_hangup: bool = False


class ConverseMixin(FlowContextMixin):
    if TYPE_CHECKING:
        stt: Any
        brain: Any
        tts: Any
        notifier: Any

        async def _save_recording(self, call_id: str, result: Any) -> None: ...
        async def _play_tts_line(
            self, call_id: str, live: LiveCall, sound_name: str, wav_base: str
        ) -> bool: ...

    async def _converse(
        self,
        live: LiveCall,
        *,
        deadline: float,
        direction: str,
    ) -> tuple[Outcome, str | None]:
        """Turn-based conversation: listen, think, speak, repeat.

        Each turn records the caller (silence stops it), transcribes it,
        asks the brain for the next line and plays it back. The loop ends
        when the brain returns None, the turn cap is hit, the caller hangs
        up, or the call deadline passes.
        """
        call_id = live.call_id
        turns: list[dict[str, str]] = []
        out_dir = Path(self.settings.messages_dir).parent / "conversation" / call_id
        out_dir.mkdir(parents=True, exist_ok=True)

        for _ in range(max(1, self.settings.conversation_max_turns)):
            if now().timestamp() >= deadline:
                break
            await self._transition_call(call_id, CallStatus.RECORDING)
            name = f"turn-{call_id}-{len(turns)}"
            handle = await self.backend.start_recording(
                call_id,
                max_duration_seconds=min(15, self.settings.default_record_seconds),
                silence_seconds=self.settings.record_silence_seconds,
                beep=False,
                name=name,
            )
            event_ = await self._wait_for(
                live,
                frozenset({"recording_finished", "recording_failed", "hangup"}),
                deadline,
            )
            saved = await self.backend.stop_recording(call_id, handle.recording_id)
            await self._save_recording(call_id, saved)
            if event_ is not None and event_.kind == "hangup":
                return Outcome.HUNG_UP_REMOTE, "during_conversation"

            heard = ""
            if saved.path and self.stt.name != "disabled":
                result = await self.stt.transcribe(saved.path)
                heard = result.text or ""
            if not heard.strip():
                # Nothing intelligible: give them one more shot before ending.
                turns.append({"role": "caller", "text": ""})
                if sum(1 for t in turns if t["role"] == "caller" and not t["text"]) >= 2:
                    break
                continue
            turns.append({"role": "caller", "text": heard})

            line = await self.brain.reply(turns, call_id)
            if not line:
                break
            turns.append({"role": "agent", "text": line})

            wav_base = await self.tts.synthesize(
                line, self.settings.tts_voice, str(out_dir / f"reply-{len(turns)}")
            )
            played = await self._play_tts_line(
                call_id, live, f"conv-{call_id}-{len(turns)}", wav_base
            )
            if not played:
                return Outcome.HUNG_UP_REMOTE, "during_conversation"

        # Transcript of the whole exchange goes to the operator.
        summary = "\n".join(f"{t['role']}: {t['text']}" for t in turns if t["text"])
        if summary:
            await self.notifier.notify(summary, call_id=call_id)
        await self.backend.hangup(call_id, reason="conversation_completed")
        return Outcome.HUNG_UP_LOCAL, "conversation_completed"

    async def _converse_realtime(
        self,
        live: LiveCall,
        *,
        deadline: float,
        call_info: dict[str, str] | None = None,
    ) -> tuple[Outcome, str | None]:
        """Bridge the caller to the media server and let it run the conversation.

        The media server (app/services/media_server.py) owns VAD, turn-taking,
        barge-in and the duplex engine over the live audio stream; this method
        only wires Asterisk up: externalMedia channel -> mixing bridge <- caller.
        """
        call_id = live.call_id
        backend = self.backend
        if not hasattr(backend, "create_external_media"):
            return Outcome.MEDIA_ERROR, "backend_lacks_websocket_media"

        bridge_id = f"conv-{call_id}"
        media_id = ""
        channel_id = live.channel_id or ""
        if not channel_id:
            return Outcome.MEDIA_ERROR, "no_channel_id"
        try:
            await backend.create_bridge(bridge_id)
            media_id = await backend.create_external_media(
                call_id=call_id,
                connection_id=self.settings.media_connection_id,
                app=self.settings.ari_app,
                fmt="slin",
                direction="both",
                # The id is the transport; the media server rebuilds the rest
                # from the call row (see ProfileStore.brief_for_call).
                call_info={**(call_info or {}), "call_id": call_id},
            )
            await backend.add_to_bridge(bridge_id, channel_id)
            await backend.add_to_bridge(bridge_id, media_id)
            await self._transition_call(call_id, CallStatus.ACTIVE)
            # The conversation runs in the media server. Wait for the caller to
            # hang up or for the media channel to end (engine ended the call):
            # either way the line must be closed, not left open.
            waited = await self._wait_for(
                live, frozenset({"hangup", "media_closed"}), deadline
            )
            if waited is not None and waited.kind == "hangup":
                return Outcome.HUNG_UP_REMOTE, "during_conversation"
            return Outcome.HUNG_UP_LOCAL, "conversation_completed"
        finally:
            if media_id:
                with contextlib.suppress(Exception):
                    await backend.hangup_channel(media_id)
            with contextlib.suppress(Exception):
                await backend.delete_bridge(bridge_id)
            # End the call ourselves too: a failed bridge must not leave the
            # caller hanging on an open line with no audio.
            with contextlib.suppress(Exception):
                await backend.hangup(call_id, reason="conversation_over")
