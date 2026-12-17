"""Outbound delivery flow: dial, play a message, optionally record, hang up.

Square 1 (deliver a message and end the call) and square 2 (deliver, beep,
record the response) are both recipes of this flow, selected by flags on the
outbound call.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from app.adapters.base import OriginateRequest
from app.core.ids import ensure_utc, now
from app.domain.call_state import CallStatus, Outcome
from app.domain.gateway_state import GatewayState
from app.domain.models import Call
from app.services.profiles import build_call_info

from .context import log
from .converse import ConverseMixin, LiveCall

_PLAYBACK_WAIT_KINDS = frozenset({"playback_finished", "hangup"})


class DeliveryMixin(ConverseMixin):
    rate_limiter: Any
    notifier: Any
    stt: Any

    async def _execute_outbound(self, call_row: Call) -> None:
        call_id = call_row.id
        meta = call_row.metadata_json or {}
        simulate = meta.get("simulate", "answer")
        message_id = meta.get("message_id")
        record_response = bool(meta.get("record_response"))
        hangup_after_playback = bool(meta.get("hangup_after_playback"))
        timeout = int(meta.get("answer_timeout_seconds") or self.settings.default_answer_timeout_seconds)

        # Outbound knows who it is calling and why. The profile always exists
        # for a number we dial, and an open thread for that number is resumed
        # (order food at noon -> ask about the delivery at two).
        brief = None
        if self.profiles is not None and call_row.to_number:
            brief = await build_call_info(
                self.profiles,
                call_row.to_number,
                direction="outbound",
                intent=str(meta.get("intent") or ""),
                context=str(meta.get("context") or ""),
                session_id=str(meta.get("session_id") or ""),
                # A plain delivery is not part of a conversation thread just
                # because it dials the same number.
                attach_session=bool(meta.get("converse")),
            )
            await self.profiles.link_call(
                call_id, profile_id=brief.profile_id, session_id=brief.session_id
            )

        self.runtime.active_call_id = call_id
        self.runtime.transition(GatewayState.DIALING_OUTBOUND)
        self.rate_limiter.check_and_record(self.settings.max_calls_per_hour)
        await self._transition_call(call_id, CallStatus.DIALING, dialing_at=now())

        request = OriginateRequest(
            call_id=call_id,
            number=call_row.to_number or "",
            timeout_seconds=min(timeout, self.settings.max_ring_seconds),
            correlation_id=call_row.correlation_id,
            extra={"simulate": simulate},
        )
        try:
            backend_call = await self.backend.originate(request)
        except Exception as exc:
            await self._fail(call_id, Outcome.MODEM_UNAVAILABLE, "originate_failed", str(exc))
            self.runtime.enter_cooldown(self.settings.cooldown_seconds)
            return

        live = LiveCall(call_id=call_id, status=CallStatus.DIALING, channel_id=backend_call.channel_id)
        self.live[call_id] = live
        ring_deadline = now().timestamp() + min(timeout, self.settings.max_ring_seconds)

        first = await self._wait_for(
            live, frozenset({"answered", "busy", "no_answer", "hangup"}), ring_deadline
        )
        if first is None or first.kind == "no_answer":
            await self._remember_unanswered(call_row, meta, "nobody answered after ringing")
            await self._finalize(call_id, Outcome.NO_ANSWER, "ring_timeout", "outbound")
        elif first.kind == "busy":
            await self._remember_unanswered(call_row, meta, "the line was busy")
            await self._finalize(call_id, Outcome.BUSY, "user_busy", "outbound")
        elif first.kind == "hangup":
            await self._remember_unanswered(call_row, meta, "they hung up before answering")
            await self._finalize(call_id, Outcome.HUNG_UP_REMOTE, "remote_before_answer", "outbound")
        else:
            if first.channel_id:
                # The StasisStart event carries the real channel id; the
                # originate response may only have a placeholder.
                live.channel_id = first.channel_id
            await self._transition_call(call_id, CallStatus.ANSWERED, answered_at=now())
            self.runtime.transition(GatewayState.ACTIVE_OUTBOUND)
            elapsed = int((now() - ensure_utc(call_row.created_at)).total_seconds())
            # The caller can ask for a specific conversation length; otherwise
            # the global cap applies. This is what ends a live call, so it must
            # be honest about the request, not silently 120 s.
            requested = int(meta.get("max_answered_seconds") or 0)
            budget = requested or self.settings.max_call_seconds
            outcome, cause = await self._answered_flow(
                live,
                message_id=message_id,
                record_response=record_response,
                max_answered_seconds=max(10, budget - elapsed),
                direction="outbound",
                hangup_after_playback=hangup_after_playback,
                record_seconds=int(meta.get("max_response_seconds") or 0) or None,
                converse=bool(meta.get("converse")),
                call_info=brief.info if brief else None,
            )
            await self._finalize(call_id, outcome, cause, "outbound")

        self.live.pop(call_id, None)
        self.runtime.enter_cooldown(self.settings.cooldown_seconds)

    async def _remember_unanswered(self, call_row: Call, meta: dict, detail: str) -> None:
        """Leave a missed call's reason on a thread so the next call continues it.

        A conversation call that never connects has no transcript, so without
        this the intent died with the call: the callback arrived with a
        profile note and nothing to pick up. The thread is opened (or
        refreshed) around the call's own intent, and the attempt is appended
        to its summary.
        """
        if self.profiles is None or not meta.get("converse") or not call_row.to_number:
            return
        try:
            thread = await self.profiles.ensure_session_for_intent(
                call_row.to_number,
                str(meta.get("intent") or ""),
                context=str(meta.get("context") or ""),
            )
            if thread is not None:
                await self.profiles.update_session(
                    thread.id,
                    summary=(
                        f"AX placed this call about the topic above: {detail}. "
                        "No conversation happened - continue the topic on the next call "
                        "(inbound or outbound) instead of starting cold."
                    ),
                    ttl_hours=self.settings.session_ttl_hours,
                )
        except Exception as exc:  # noqa: BLE001 - memory must not break the call
            log.warning("remember_unanswered_failed", extra={"error_detail": str(exc)})

    async def _answered_flow(
        self,
        live: LiveCall,
        *,
        message_id: str | None,
        record_response: bool,
        max_answered_seconds: int,
        direction: str,
        greeting_message_id: str | None = None,
        greeting_sound: str | None = None,
        record_seconds: int | None = None,
        record_silence_seconds: int | None = None,
        hangup_after_playback: bool = False,
        converse: bool = False,
        call_info: dict[str, str] | None = None,
    ) -> tuple[Outcome, str | None]:
        call_id = live.call_id
        deadline = now().timestamp() + max_answered_seconds
        await self._transition_call(call_id, CallStatus.ACTIVE)

        target = greeting_message_id or message_id
        sound_name = greeting_sound
        if target:
            sound_name = f"msg_{target.removeprefix('msg_')}"
        if sound_name:
            sound_file = Path(self.settings.asterisk_sounds_dir) / f"{sound_name}.wav"
            if not sound_file.exists():
                # Asterisk also resolves .ulaw/.sln16/.gsm variants of the
                # same name; a stock prompt (vm-intro) may only ship .gsm.
                if not any(
                    (Path(self.settings.asterisk_sounds_dir) / f"{sound_name}{ext}").exists()
                    for ext in (".gsm", ".ulaw", ".sln16")
                ):
                    # Playing a missing sound "finishes" instantly, which would
                    # look like a delivered message and end the call.
                    log.error("message_sound_missing", extra={"sound": sound_name})
                    return Outcome.MEDIA_ERROR, "message_sound_missing"
            await self._transition_call(call_id, CallStatus.PLAYING)
            await self.backend.play_audio(call_id, sound_name)
            playback_deadline = min(deadline, now().timestamp() + 65)
            event_ = await self._wait_for(live, _PLAYBACK_WAIT_KINDS, playback_deadline)
            if event_ is not None and event_.kind == "hangup":
                return Outcome.HUNG_UP_REMOTE, "during_playback"
            if event_ is None:
                return Outcome.MEDIA_ERROR, "playback_timeout"
        if converse:
            # A live conversation is a complete recipe on its own: it must
            # run even without record_response, and hangup_after_playback
            # must not cut it off right after the greeting.
            if self.settings.conversation_mode == "realtime":
                return await self._converse_realtime(
                    live, deadline=deadline, call_info=call_info
                )
            return await self._converse(live, deadline=deadline, direction=direction)

        if target and hangup_after_playback:
            # Message delivered: end the call ourselves instead of
            # waiting for the recipient to hang up.
            await self.backend.hangup(call_id, reason="message_delivered")
            return Outcome.HUNG_UP_LOCAL, "after_playback"

        if record_response:
            seconds = min(record_seconds or self.settings.default_record_seconds, max_answered_seconds)
            await self._transition_call(call_id, CallStatus.RECORDING)
            handle = await self.backend.start_recording(
                call_id,
                max_duration_seconds=seconds,
                silence_seconds=record_silence_seconds or self.settings.record_silence_seconds,
                beep=True,
                name=f"rec-{call_id}",
            )
            event_ = await self._wait_for(
                live,
                frozenset({"recording_finished", "recording_failed", "hangup"}),
                deadline,
            )
            # Always persist the recording, whatever ended it (remote hangup,
            # silence, max duration). Earlier this only saved after a clean
            # RecordingFinished, so a caller hanging up mid-record lost audio.
            saved = await self.backend.stop_recording(call_id, handle.recording_id)
            await self._save_recording(call_id, saved)
            if event_ is not None and event_.kind == "hangup":
                return Outcome.HUNG_UP_REMOTE, "during_recording"

        await self.backend.hangup(call_id, reason="automation_completed")
        return Outcome.HUNG_UP_LOCAL, None

    async def _play_tts_line(self, call_id: str, live: LiveCall, sound_name: str, wav_base: str) -> bool:
        """Convert a TTS wav into the Asterisk sounds dir and play it.

        Returns False when the caller hung up during playback.
        """
        sound_path = Path(self.settings.asterisk_sounds_dir) / f"{sound_name}.wav"
        sound_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ffmpeg", "-y", "-i", wav_base, "-ar", "8000", "-ac", "1", str(sound_path)],
            check=True,
            capture_output=True,
        )
        await self._transition_call(call_id, CallStatus.PLAYING)
        await self.backend.play_audio(call_id, sound_name)
        played = await self._wait_for(live, _PLAYBACK_WAIT_KINDS, now().timestamp() + 65)
        return not (played is not None and played.kind == "hangup")
