from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.ids import ensure_utc
from app.domain.models import Call, CallEvent, Recording


class RecordingService:
    def __init__(self, settings, session_factory: async_sessionmaker) -> None:
        self.settings = settings
        self.session_factory = session_factory

    async def get(self, recording_id: str) -> Recording | None:
        async with self.session_factory() as session:
            return await session.get(Recording, recording_id)

    async def file_for(self, recording: Recording) -> Path:
        path = Path(recording.storage_path)
        if not path.exists():
            spool = Path(self.settings.asterisk_spool_dir)
            candidate = spool / f"{recording.id}.wav"
            if recording.storage_path.startswith(f"rec-{recording.call_id}"):
                candidate = spool / f"{recording.storage_path}.wav"
            filename = Path(recording.storage_path).name
            alt = Path(self.settings.recordings_dir) / recording.call_id / filename
            for option in (path, candidate, alt):
                if option.exists():
                    return option
            raise HTTPException(404, "recording file not found on disk")
        return path


def _fmt(dt) -> str | None:
    return ensure_utc(dt).isoformat().replace("+00:00", "Z") if dt else None


async def call_to_dict(session_factory: async_sessionmaker, call: Call, include_events: bool = False) -> dict:
    payload = {
        "call_id": call.id,
        "direction": call.direction,
        "status": call.status,
        "outcome": call.outcome or None,
        "from": call.from_number,
        "to": call.to_number,
        "started_at": call.created_at.isoformat(),
        "queued_at": _fmt(call.queued_at),
        "dialing_at": _fmt(call.dialing_at),
        "ringing_at": _fmt(call.ringing_at),
        "answered_at": _fmt(call.answered_at),
        "ended_at": _fmt(call.ended_at),
        "duration_seconds": call.duration_seconds,
        "hangup_cause": call.hangup_cause,
        "error_code": call.error_code,
        "metadata": call.metadata_json or {},
    }
    async with session_factory() as session:
        recording_result = await session.execute(
            select(Recording)
            .where(Recording.call_id == call.id)
            .order_by(Recording.created_at.desc())
            .limit(1)
        )
        recording = recording_result.scalar_one_or_none()
        payload["recording"] = (
            {"available": True, "recording_id": recording.id, "duration_ms": recording.duration_ms}
            if recording
            else {"available": False, "recording_id": None}
        )
        payload["transcript"] = {
            "status": recording.transcript_status if recording else "disabled",
            "text": recording.transcript_text if recording else None,
        }
        if include_events:
            events_result = await session.execute(
                select(CallEvent).where(CallEvent.call_id == call.id).order_by(CallEvent.seq)
            )
            payload["events"] = [
                {
                    "event_type": event_.event_type,
                    "occurred_at": _fmt(event_.occurred_at),
                    "source": event_.source,
                }
                for event_ in events_result.scalars()
            ]
    return payload
