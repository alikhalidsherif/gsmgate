"""Call orchestration: queue worker, dispatch, lifecycle and persistence.

Flow logic (delivery, conversation, inbound) lives in app/services/flows/
and is mixed into this controller. Queueing and DB lifecycle stay here.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import timedelta

from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.base import EVENT_HANGUP, EVENT_RINGING, BackendEvent
from app.adapters.brains.brain import build_brain
from app.adapters.notify import build_notifier
from app.core.config import Settings
from app.core.ids import ensure_utc, new_id, now
from app.core.time import format_local, resolve_timezone
from app.domain.call_state import CallStatus, Outcome
from app.domain.events import EventBus, build_event
from app.domain.gateway_state import GatewayRuntime, GatewayState
from app.domain.models import Call, OutboundJob, Recording

from .flows import ConverseMixin, DeliveryMixin, InboundMixin, LiveCall, MenuMixin
from .menus import MenuRegistry

log = logging.getLogger(__name__)


def _build_stt(settings: Settings):
    from app.adapters.speech.stt.disabled import DisabledSTT
    from app.adapters.speech.stt.moonshine import MoonshineSTT
    from app.adapters.speech.stt.whisper_local import WhisperLocalSTT

    if settings.stt_provider == "whisper_local":
        # On 2-core boxes 'base' is ~6x realtime; 'small' drops to 0.4x
        # (slower than realtime) - see docs/speech-models.md.
        return WhisperLocalSTT(model_size=settings.stt_model)
    if settings.stt_provider == "moonshine":
        return MoonshineSTT()
    return DisabledSTT()


class CallController(DeliveryMixin, ConverseMixin, InboundMixin, MenuMixin):
    def __init__(
        self,
        settings: Settings,
        backend,
        bus: EventBus,
        runtime: GatewayRuntime,
        session_factory: async_sessionmaker,
        rate_limiter,
        profiles=None,
    ) -> None:
        self.settings = settings
        # Caller profiles / call sessions; None disables cross-call memory.
        self.profiles = profiles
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
            from app.adapters.speech.tts.disabled import DisabledTTS

            self.tts = DisabledTTS()
        self.live: dict[str, LiveCall] = {}
        # Named DTMF menus; flows look one up by name and run it.
        self.menus = MenuRegistry()
        self._worker_task: asyncio.Task | None = None
        self._wakeup = asyncio.Event()
        self._stopping = False
        self.stt = _build_stt(settings)
        self._stt_tasks: set[asyncio.Task] = set()
        self._inbound_tasks: set[asyncio.Task] = set()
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
        if self._inbound_tasks:
            await asyncio.gather(*self._inbound_tasks, return_exceptions=True)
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
                # Handle the call in its own task: this handler IS the ARI
                # event reader, and running the whole call flow inline would
                # stop every later event (playback finished, recording
                # finished, hangup) from ever being delivered until the
                # flow's own timeouts fire.
                live = LiveCall(
                    call_id=call_id, status=CallStatus.RINGING, channel_id=event_.channel_id
                )
                self.live[call_id] = live
                # Register synchronously so an immediate hangup finds the call.
                if self.runtime.active_call_id is None:
                    self.runtime.active_call_id = call_id
                    self.runtime.transition(GatewayState.RINGING_INBOUND)
                task = asyncio.get_running_loop().create_task(
                    self._start_inbound(event_, live)
                )
                self._inbound_tasks.add(task)
                task.add_done_callback(self._inbound_tasks.discard)
            else:
                log.warning("event_for_unknown_call", extra={"event_type": event_.kind})
            return
        if event_.kind == EVENT_HANGUP:
            live.remote_hangup = True
        live.inbox.append(event_)
        live.progress.set()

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
            # A finished call (failed, completed, whatever) must never leave
            # the gateway "active": every later call would be refused as busy.
            self.runtime.release_after_call()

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
        recording_id = new_id("rec")
        async with self.session_factory() as session:
            session.add(
                Recording(
                    id=recording_id,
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
        # Deliver the recording itself. Transcription is on demand
        # (gsmgate transcribe <recording-id>): it is slow here and the
        # English-centric model mangles Arabic/Amharic, so the audio goes out
        # promptly and a transcript is only made when asked for.
        if not result.path:
            return
        async with self.session_factory() as session:
            stored = await session.get(Call, call_id)
        from_number = (stored.from_number if stored else None) or ""
        to_number = (stored.to_number if stored else None) or ""
        stamp = ""
        if stored is not None:
            at = stored.ringing_at or stored.answered_at or stored.created_at
            if at:
                stamp = format_local(at, resolve_timezone(self.settings.timezone))
        who = from_number or to_number or "unknown"
        label = f"{who}, {stamp}" if stamp else who
        audio_name = (
            f"call-{who}-{stamp.replace(' ', '_').replace(':', '')}.wav" if stamp else f"call-{who}.wav"
        )
        await self.notifier.notify(
            f"Incoming call recorded ({label})\n\nAudio attached. Transcribe on demand: "
            f"gsmgate transcribe {recording_id}",
            call_id=call_id,
            recording_id=recording_id,
            audio_path=result.path,
            audio_name=audio_name,
        )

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
            # Who called, and when: the bare transcript gave no clue which
            # call it belonged to once it landed in the notifier.
            from_number = to_number = ""
            started = ""
            async with self.session_factory() as session:
                stored = await session.get(Call, call_id)
                if stored is not None:
                    from_number = stored.from_number or ""
                    to_number = stored.to_number or ""
                    started = format_local(
                        stored.ringing_at or stored.answered_at or stored.created_at,
                        resolve_timezone(self.settings.timezone),
                    )
            who = from_number or to_number or "unknown"
            when = started.replace("T", " ")[:16] if started else ""
            label = f"{who}, {when}" if when else who
            await self.notifier.notify(
                f"Call transcript ({label})\n\n{result.text}",
                call_id=call_id,
                recording_id=recording_id,
                audio_path=audio_path,
                audio_name=f"call-{who}-{when.replace(' ', '_').replace(':', '')}.wav" if when else None,
            )
        else:
            # Silence (or a failed transcription) still matters: the call
            # happened and the audio exists. Notify with the reason instead
            # of dropping it, or a caller hears nothing and assumes a bug.
            reason = result.status if result.status != "empty" else "no speech detected"
            async with self.session_factory() as session:
                stored = await session.get(Call, call_id)
            who = (stored.from_number or stored.to_number or "unknown") if stored else "unknown"
            await self.notifier.notify(
                f"Call from {who}: {reason} (no transcript)\n\nThe recording is attached.",
                call_id=call_id,
                recording_id=recording_id,
                audio_path=audio_path,
                audio_name=f"call-{who}.wav",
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
