from __future__ import annotations

import asyncio
import contextlib
import logging
import subprocess
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.base import (
    EVENT_ANSWERED,
    EVENT_BUSY,
    EVENT_HANGUP,
    EVENT_NO_ANSWER,
    EVENT_PLAYBACK_FINISHED,
    EVENT_RECORDING_FAILED,
    EVENT_RECORDING_FINISHED,
    EVENT_RINGING,
    BackendEvent,
    OriginateRequest,
)
from app.adapters.brain import build_brain
from app.adapters.notify import build_notifier
from app.core.config import Settings
from app.core.ids import ensure_utc, new_id, now
from app.domain.call_state import STATUS_EVENT_TYPES, CallStatus, Outcome, assert_transition
from app.domain.events import EventBus, EventEnvelope, build_event
from app.domain.gateway_state import GatewayRuntime, GatewayState
from app.domain.models import Call, CallEvent, OutboundJob, Recording


def _build_stt(settings: Settings):
    from app.adapters.stt.disabled import DisabledSTT
    from app.adapters.stt.moonshine import MoonshineSTT
    from app.adapters.stt.whisper_local import WhisperLocalSTT

    if settings.stt_provider == "whisper_local":
        # On 2-core boxes 'base' is ~6x realtime; 'small' drops to 0.4x
        # (slower than realtime) - see docs/speech-models.md.
        return WhisperLocalSTT(model_size=settings.stt_model)
    if settings.stt_provider == "moonshine":
        return MoonshineSTT()
    return DisabledSTT()

log = logging.getLogger(__name__)

PRE_ANSWER_KINDS = frozenset({EVENT_ANSWERED, EVENT_BUSY, EVENT_NO_ANSWER, EVENT_HANGUP})
_PLAYBACK_WAIT_KINDS = frozenset({EVENT_PLAYBACK_FINISHED, EVENT_HANGUP})


@dataclass(slots=True)
class LiveCall:
    call_id: str
    status: CallStatus
    channel_id: str | None = None
    inbox: list[BackendEvent] = field(default_factory=list)
    progress: asyncio.Event = field(default_factory=asyncio.Event)
    remote_hangup: bool = False


class CallController:
    def __init__(
        self,
        settings: Settings,
        backend,
        bus: EventBus,
        runtime: GatewayRuntime,
        session_factory: async_sessionmaker,
        rate_limiter,
    ) -> None:
        self.settings = settings
        self.backend = backend
        self.bus = bus
        self.runtime = runtime
        self.session_factory = session_factory
        self.rate_limiter = rate_limiter
        self.notifier = build_notifier(settings.notify_url, settings.notify_secret)
        self.brain = build_brain(
            settings.brain_provider,
            settings.brain_url,
            settings.brain_secret,
            settings.brain_timeout_seconds,
        )
        if settings.tts_provider == "kokoro":
            self.tts = None  # injected by the app factory; avoids a second model copy
        else:
            from app.adapters.tts.disabled import DisabledTTS

            self.tts = DisabledTTS()
        self.live: dict[str, LiveCall] = {}
        self._worker_task: asyncio.Task | None = None
        self._wakeup = asyncio.Event()
        self._stopping = False
        self.stt = _build_stt(settings)
        self._stt_tasks: set[asyncio.Task] = set()
        backend.set_listener(self.on_backend_event)

    def nudge(self) -> None:
        self._wakeup.set()

    async def start_worker(self) -> None:
        if self._worker_task is None:
            self._worker_task = asyncio.get_running_loop().create_task(self._run_queue())

    async def shutdown(self) -> None:
        self._stopping = True
        self.nudge()
        if self._stt_tasks:
            # Let in-flight transcriptions finish (bounded: they're short).
            await asyncio.gather(*self._stt_tasks, return_exceptions=True)
        if self._worker_task:
            self._worker_task.cancel()
            # Await the cancel: a still-cancelling worker holding an aiosqlite
            # connection deadlocks TestClient/portal teardown at loop close.
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None

    async def enqueue(self, call_id: str, idempotency_key: str | None) -> None:
        async with self.session_factory() as session:
            session.add(
                OutboundJob(
                    id=new_id("job"),
                    call_id=call_id,
                    scheduled_for=now(),
                    idempotency_key=idempotency_key or new_id("idem"),
                    created_at=now(),
                    updated_at=now(),
                )
            )
            await session.commit()
        self.nudge()

    async def on_backend_event(self, event_: BackendEvent) -> None:
        call_id = event_.call_id
        if not call_id:
            return
        live = self.live.get(call_id)
        if live is None:
            if event_.kind == EVENT_RINGING:
                await self._start_inbound(event_)
            else:
                log.warning("event_for_unknown_call", extra={"event_type": event_.kind})
            return
        if event_.kind == EVENT_HANGUP:
            live.remote_hangup = True
        live.inbox.append(event_)
        live.progress.set()

    async def _wait_for(self, live: LiveCall, kinds: frozenset[str], deadline: float) -> BackendEvent | None:
        while True:
            for index, candidate in enumerate(live.inbox):
                if candidate.kind in kinds:
                    del live.inbox[index]
                    return candidate
            remaining = deadline - now().timestamp()
            if remaining <= 0:
                return None
            live.progress.clear()
            try:
                await asyncio.wait_for(live.progress.wait(), timeout=min(remaining, 0.5))
            except TimeoutError:
                continue
            except RuntimeError:
                return None

    async def _run_queue(self) -> None:
        while not self._stopping:
            if self.runtime.state == GatewayState.COOLDOWN and not self.runtime.cooldown_expired():
                self._wakeup.clear()
                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=0.5)
                except TimeoutError:
                    pass
                continue
            try:
                job = await self._claim_job()
                if job is None:
                    self._wakeup.clear()
                    try:
                        await asyncio.wait_for(self._wakeup.wait(), timeout=1.0)
                    except TimeoutError:
                        pass
                    continue
                await self._process_job(job)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.exception("queue_error", extra={"error_detail": str(exc)})
                await asyncio.sleep(1)

    async def _claim_job(self) -> OutboundJob | None:
        async with self.session_factory() as session:
            result = await session.execute(_CLAIM_SQL, {"now_dt": now()})
            row = result.first()
            if row is None:
                return None
            job = await session.get(OutboundJob, row[0])
            await session.commit()
            return job

    async def _set_job_status(self, job_id: str, status: str) -> None:
        async with self.session_factory() as session:
            stored = await session.get(OutboundJob, job_id)
            if stored:
                stored.status = status
                stored.updated_at = now()
                await session.commit()

    async def _process_job(self, job: OutboundJob) -> None:
        if self.runtime.kill_switch:
            await self._set_job_status(job.id, "cancelled")
            await self._cancel_call_row(job.call_id)
            return
        call_row = await self._load_call(job.call_id)
        if call_row is None or call_row.status != CallStatus.QUEUED.value:
            await self._set_job_status(job.id, "cancelled")
            return
        if self.runtime.phone_lock.locked():
            async with self.session_factory() as session:
                stored = await session.get(OutboundJob, job.id)
                if stored:
                    stored.scheduled_for = now() + timedelta(seconds=2)
                    stored.status = "queued"
                    await session.commit()
            return
        await self.runtime.phone_lock.acquire()
        try:
            try:
                await self._execute_outbound(call_row)
                terminal_status = (await self._load_call(call_row.id)).status
                await self._set_job_status(
                    job.id, "completed" if terminal_status == CallStatus.COMPLETED.value else "failed"
                )
            except Exception as exc:
                log.exception("outbound_failed", extra={"call_id": call_row.id})
                await self._fail(call_row.id, Outcome.FAILED, "controller_error", str(exc))
                await self._set_job_status(job.id, "failed")
        finally:
            self.runtime.phone_lock.release()
            self.runtime.active_call_id = None

    async def _execute_outbound(self, call_row: Call) -> None:
        call_id = call_row.id
        meta = call_row.metadata_json or {}
        simulate = meta.get("simulate", "answer")
        message_id = meta.get("message_id")
        record_response = bool(meta.get("record_response"))
        hangup_after_playback = bool(meta.get("hangup_after_playback"))
        timeout = int(meta.get("answer_timeout_seconds") or self.settings.default_answer_timeout_seconds)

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

        first = await self._wait_for(live, PRE_ANSWER_KINDS, ring_deadline)
        if first is None or first.kind == EVENT_NO_ANSWER:
            await self._finalize(call_id, Outcome.NO_ANSWER, "ring_timeout", "outbound")
        elif first.kind == EVENT_BUSY:
            await self._finalize(call_id, Outcome.BUSY, "user_busy", "outbound")
        elif first.kind == EVENT_HANGUP:
            await self._finalize(call_id, Outcome.HUNG_UP_REMOTE, "remote_before_answer", "outbound")
        else:
            if first.channel_id:
                # The StasisStart event carries the real channel id; the
                # originate response may only have a placeholder.
                live.channel_id = first.channel_id
            await self._transition_call(call_id, CallStatus.ANSWERED, answered_at=now())
            self.runtime.transition(GatewayState.ACTIVE_OUTBOUND)
            elapsed = int((now() - ensure_utc(call_row.created_at)).total_seconds())
            outcome, cause = await self._answered_flow(
                live,
                message_id=message_id,
                record_response=record_response,
                max_answered_seconds=max(10, self.settings.max_call_seconds - elapsed),
                direction="outbound",
                hangup_after_playback=hangup_after_playback,
                record_seconds=int(meta.get("max_response_seconds") or 0) or None,
                converse=bool(meta.get("converse")),
            )
            await self._finalize(call_id, outcome, cause, "outbound")

        self.live.pop(call_id, None)
        self.runtime.enter_cooldown(self.settings.cooldown_seconds)

    async def _answered_flow(
        self,
        live: LiveCall,
        *,
        message_id: str | None,
        record_response: bool,
        max_answered_seconds: int,
        direction: str,
        greeting_message_id: str | None = None,
        record_seconds: int | None = None,
        hangup_after_playback: bool = False,
        converse: bool = False,
    ) -> tuple[Outcome, str | None]:
        call_id = live.call_id
        deadline = now().timestamp() + max_answered_seconds
        await self._transition_call(call_id, CallStatus.ACTIVE)

        target = greeting_message_id or message_id
        if target:
            await self._transition_call(call_id, CallStatus.PLAYING)
            await self.backend.play_audio(call_id, f"msg_{target.removeprefix('msg_')}")
            playback_deadline = min(deadline, now().timestamp() + 65)
            event_ = await self._wait_for(live, _PLAYBACK_WAIT_KINDS, playback_deadline)
            if event_ is not None and event_.kind == EVENT_HANGUP:
                return Outcome.HUNG_UP_REMOTE, "during_playback"
            if event_ is None:
                return Outcome.MEDIA_ERROR, "playback_timeout"
            if hangup_after_playback:
                # Message delivered: end the call ourselves instead of
                # waiting for the recipient to hang up.
                await self.backend.hangup(call_id, reason="message_delivered")
                return Outcome.HUNG_UP_LOCAL, "after_playback"

        if record_response and converse:
            if self.settings.conversation_mode == "realtime":
                return await self._converse_realtime(live, deadline=deadline)
            return await self._converse(live, deadline=deadline, direction=direction)

        if record_response:
            seconds = min(record_seconds or self.settings.default_record_seconds, max_answered_seconds)
            await self._transition_call(call_id, CallStatus.RECORDING)
            handle = await self.backend.start_recording(
                call_id,
                max_duration_seconds=seconds,
                silence_seconds=self.settings.record_silence_seconds,
                beep=True,
                name=f"rec-{call_id}",
            )
            event_ = await self._wait_for(
                live,
                frozenset({EVENT_RECORDING_FINISHED, EVENT_RECORDING_FAILED, EVENT_HANGUP}),
                deadline,
            )
            # Always persist the recording, whatever ended it (remote hangup,
            # silence, max duration). Earlier this only saved after a clean
            # RecordingFinished, so a caller hanging up mid-record lost audio.
            saved = await self.backend.stop_recording(call_id, handle.recording_id)
            await self._save_recording(call_id, saved)
            if event_ is not None and event_.kind == EVENT_HANGUP:
                return Outcome.HUNG_UP_REMOTE, "during_recording"

        await self.backend.hangup(call_id, reason="automation_completed")
        return Outcome.HUNG_UP_LOCAL, None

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
                frozenset({EVENT_RECORDING_FINISHED, EVENT_RECORDING_FAILED, EVENT_HANGUP}),
                deadline,
            )
            saved = await self.backend.stop_recording(call_id, handle.recording_id)
            await self._save_recording(call_id, saved)
            if event_ is not None and event_.kind == EVENT_HANGUP:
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
            sound_name = f"conv-{call_id}-{len(turns)}"
            sound_path = Path(self.settings.asterisk_sounds_dir) / f"{sound_name}.wav"
            sound_path.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["ffmpeg", "-y", "-i", wav_base, "-ar", "8000", "-ac", "1", str(sound_path)],
                check=True,
                capture_output=True,
            )
            await self._transition_call(call_id, CallStatus.PLAYING)
            await self.backend.play_audio(call_id, sound_name)
            played = await self._wait_for(live, _PLAYBACK_WAIT_KINDS, min(deadline, now().timestamp() + 65))
            if played is not None and played.kind == EVENT_HANGUP:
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
    ) -> tuple[Outcome, str | None]:
        """Bridge the caller to the media server and let it run the conversation.

        The media server (app/services/media_server.py) owns VAD, turn-taking,
        barge-in, STT, brain and TTS over the live audio stream; this method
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
                connection_id=self.settings.media_connection_id,
                app=self.settings.ari_app,
                fmt="slin",
                direction="both",
            )
            await backend.add_to_bridge(bridge_id, channel_id)
            await backend.add_to_bridge(bridge_id, media_id)
            await self._transition_call(call_id, CallStatus.ACTIVE)
            waited = await self._wait_for(live, frozenset({EVENT_HANGUP}), deadline)
            if waited is not None:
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

    async def _start_inbound(self, event_: BackendEvent) -> None:
        call_id = event_.call_id or new_id("call")
        caller_number = event_.payload.get("caller_number")
        call_row = Call(
            id=call_id,
            correlation_id=new_id("req"),
            direction="inbound",
            status=CallStatus.RINGING.value,
            from_number=caller_number,
            phone_device=self.settings.phone_device,
            created_at=now(),
            ringing_at=now(),
            metadata_json={},
        )
        async with self.session_factory() as session:
            session.add(call_row)
            await session.commit()

        live = LiveCall(call_id=call_id, status=CallStatus.RINGING, channel_id=event_.channel_id)
        self.live[call_id] = live
        self.runtime.active_call_id = call_id
        self.runtime.transition(GatewayState.RINGING_INBOUND)
        await self._emit_and_store(call_id, build_event(
            "call.ringing", call_id=call_id, direction="inbound", source="backend",
            payload={"caller_number": caller_number},
        ))
        await self.backend.answer(call_id)

        if not await self._acquire_lock():
            await self.backend.hangup(call_id, reason="busy")
            await self._finalize(call_id, Outcome.BUSY, "phone_busy", "inbound")
            self._teardown_inbound(call_id)
            return
        try:
            self.runtime.transition(GatewayState.ACTIVE_INBOUND)
            await self._transition_call(call_id, CallStatus.ANSWERED, answered_at=now())
            outcome, cause = await self._answered_flow(
                live,
                message_id=None,
                record_response=True,
                record_seconds=int(self.settings.default_record_seconds * 1.5),
                max_answered_seconds=self.settings.max_call_seconds,
                direction="inbound",
            )
            await self._finalize(call_id, outcome, cause, "inbound")
        except Exception:
            log.exception("inbound_flow_error", extra={"call_id": call_id})
            await self._finalize(call_id, Outcome.FAILED, "flow_error", "inbound")
            await self.backend.hangup(call_id, reason="error")
        finally:
            self.runtime.phone_lock.release()
            self._teardown_inbound(call_id)

    def _teardown_inbound(self, call_id: str) -> None:
        self.live.pop(call_id, None)
        self.runtime.active_call_id = None
        self.runtime.transition(GatewayState.AVAILABLE)

    async def _acquire_lock(self, attempts: int = 40, delay: float = 0.05) -> bool:
        for _ in range(attempts):
            if not self.runtime.phone_lock.locked():
                await self.runtime.phone_lock.acquire()
                return True
            await asyncio.sleep(delay)
        return False

    async def _transition_call(self, call_id: str, target: CallStatus, **timestamps) -> None:
        live = self.live.get(call_id)
        previous = live.status if live else None
        if live:
            assert_transition(previous, target)
            live.status = target
        async with self.session_factory() as session:
            stored = await session.get(Call, call_id)
            if stored:
                stored.status = target.value
                for column, value in timestamps.items():
                    setattr(stored, column, value)
                await session.commit()
        direction = "inbound" if call_id.startswith("inbound-") else "outbound"
        event_type = STATUS_EVENT_TYPES.get(target)
        if event_type:
            await self._emit_and_store(call_id, build_event(
                event_type, call_id=call_id, direction=direction, source="controller",
            ))

    async def _emit_and_store(self, call_id: str, envelope: EventEnvelope) -> None:
        self.bus.publish(envelope)
        exists = await self._call_exists(call_id)
        async with self.session_factory() as session:
            session.add(
                CallEvent(
                    event_id=envelope.event_id,
                    call_id=call_id if exists else None,
                    event_type=envelope.event_type,
                    source=envelope.source,
                    occurred_at=now(),
                    payload_json=envelope.payload,
                )
            )
            await session.commit()

    async def _call_exists(self, call_id: str) -> bool:
        async with self.session_factory() as session:
            return await session.get(Call, call_id) is not None

    async def preload_stt(self) -> None:
        """Warm the STT model so the first transcript is fast. Never fatal."""
        preload = getattr(self.stt, "preload", None)
        if preload is None:
            return
        try:
            await preload()
        except Exception as exc:  # noqa: BLE001 - preload is best-effort
            log.warning("stt_preload_failed", extra={"error_detail": str(exc)})

    async def _save_recording(self, call_id: str, result) -> None:
        async with self.session_factory() as session:
            session.add(
                Recording(
                    id=new_id("rec"),
                    call_id=call_id,
                    storage_path=result.path or "",
                    format=result.format,
                    duration_ms=result.duration_ms,
                    started_at=now(),
                    ended_at=now(),
                    transcript_status="disabled" if self.settings.stt_provider == "disabled" else "pending",
                    created_at=now(),
                )
            )
            await session.commit()
        self.bus.publish(build_event("recording.saved", call_id=call_id, source="media"))
        if self.stt.name != "disabled" and result.path:
            task = asyncio.get_running_loop().create_task(
                self._transcribe_recording(call_id, result.path)
            )
            self._stt_tasks.add(task)
            task.add_done_callback(self._stt_tasks.discard)

    async def _transcribe_recording(self, call_id: str, audio_path: str) -> None:
        """Post-call STT: runs detached so it never delays call completion."""
        from sqlalchemy import select

        result = await self.stt.transcribe(audio_path)
        recording_id = None
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    select(Recording)
                    .where(Recording.call_id == call_id)
                    .order_by(Recording.created_at.desc())
                )
            ).scalars().all()
            if not rows:
                return
            row = rows[0]
            recording_id = row.id
            row.transcript_status = result.status
            row.transcript_text = result.text
            await session.commit()
        self.bus.publish(
            build_event(
                "call.transcript_created" if result.text else "call.transcript_failed",
                call_id=call_id,
                source="stt",
                payload={"status": result.status, "text": result.text},
            )
        )
        if result.text:
            await self.notifier.notify(
                result.text,
                call_id=call_id,
                recording_id=recording_id,
                audio_path=audio_path,
            )

    async def _finalize(self, call_id: str, outcome: Outcome, cause: str | None, direction: str) -> None:
        ended = now()
        duration = None
        async with self.session_factory() as session:
            stored = await session.get(Call, call_id)
            if stored:
                stored.outcome = outcome.value
                stored.hangup_cause = cause
                stored.ended_at = ended
                stored.status = (
                    CallStatus.COMPLETED.value
                    if outcome not in (Outcome.FAILED, Outcome.CANCELLED)
                    else CallStatus.FAILED.value
                )
                answered_at_db = ensure_utc(stored.answered_at)
                if answered_at_db:
                    duration = int((ended - answered_at_db).total_seconds())
                    stored.duration_seconds = max(0, duration)
                await session.commit()
        envelope = build_event(
            "call.completed" if outcome != Outcome.FAILED else "call.failed",
            call_id=call_id,
            direction=direction,
            source="controller",
            payload={"outcome": outcome.value, "hangup_cause": cause, "duration_seconds": duration},
        )
        await self._emit_and_store(call_id, envelope)
        self.runtime.incr("calls_completed_total")

    async def _fail(self, call_id: str, outcome: Outcome, code: str, detail: str) -> None:
        async with self.session_factory() as session:
            stored = await session.get(Call, call_id)
            if stored:
                stored.status = CallStatus.FAILED.value
                stored.outcome = outcome.value
                stored.error_code = code
                stored.error_detail = detail[:500]
                stored.ended_at = now()
                await session.commit()
        envelope = build_event(
            "call.failed", call_id=call_id, direction="outbound", source="controller",
            payload={"outcome": outcome.value, "error_code": code, "detail": detail[:200]},
        )
        await self._emit_and_store(call_id, envelope)
        self.runtime.last_error = {"code": code, "detail": detail[:200], "at": now().isoformat()}
        self.runtime.incr("calls_failed_total")

    async def _cancel_call_row(self, call_id: str) -> None:
        async with self.session_factory() as session:
            stored = await session.get(Call, call_id)
            if stored and stored.status == CallStatus.QUEUED.value:
                stored.status = CallStatus.CANCELLED.value
                stored.outcome = Outcome.CANCELLED.value
                stored.ended_at = now()
                await session.commit()

    async def _load_call(self, call_id: str) -> Call | None:
        async with self.session_factory() as session:
            return await session.get(Call, call_id)

    async def cancel_queued(self) -> int:
        async with self.session_factory() as session:
            result = await session.execute(
                update(OutboundJob)
                .where(OutboundJob.status == "queued")
                .values(status="cancelled", updated_at=now())
            )
            await session.execute(
                update(Call)
                .where(Call.status == CallStatus.QUEUED.value, Call.direction == "outbound")
                .values(status=CallStatus.CANCELLED.value, outcome=Outcome.CANCELLED.value, ended_at=now())
            )
            await session.commit()
            return result.rowcount or 0

    async def hangup_active(self, reason: str) -> bool:
        call_id = self.runtime.active_call_id
        if not call_id:
            return False
        await self.backend.hangup(call_id, reason=reason)
        return True


_CLAIM_SQL = text(
    """
    UPDATE outbound_call_jobs
    SET status = 'processing', attempt_count = attempt_count + 1, updated_at = :now_dt
    WHERE id = (
        SELECT id FROM outbound_call_jobs
        WHERE status = 'queued' AND scheduled_for <= :now_dt
        ORDER BY priority, scheduled_for
        LIMIT 1
    )
    RETURNING id
    """
)
