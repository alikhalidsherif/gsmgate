from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse

from app.core.auth import require_api_token
from app.core.errors import ApiError
from app.services.call_service import RecordingService

router = APIRouter(prefix="/v1/recordings", tags=["recordings"])


@router.get("/{recording_id}")
async def get_recording(request: Request, recording_id: str, _: str = Depends(require_api_token)):
    service = RecordingService(request.app.state.settings, request.app.state.session_factory)
    normalized = recording_id if recording_id.startswith("rec_") else f"rec_{recording_id}"
    recording = await service.get(normalized)
    if recording is None:
        raise ApiError(404, "recording_not_found", f"recording {recording_id} does not exist")
    path = await service.file_for(recording)
    return FileResponse(
        path,
        media_type="audio/wav",
        filename=f"{normalized}.wav",
        headers={
            "X-Recording-Duration-Ms": str(recording.duration_ms),
            "X-Recording-Format": str(recording.format),
        },
    )


@router.post("/{recording_id}/transcribe")
async def transcribe_recording(
    request: Request,
    recording_id: str,
    language: str | None = None,
    _: str = Depends(require_api_token),
) -> dict:
    """Transcribe one recording on demand (nothing runs automatically).

    ``language`` is an optional ISO code (e.g. am, ar): the default model is
    English-centric, so name the language when it isn't English.
    """
    service = RecordingService(request.app.state.settings, request.app.state.session_factory)
    normalized = recording_id if recording_id.startswith("rec_") else f"rec_{recording_id}"
    recording = await service.get(normalized)
    if recording is None:
        raise ApiError(404, "recording_not_found", f"recording {recording_id} does not exist")
    path = await service.file_for(recording)
    result = await request.app.state.controller.stt.transcribe(str(path), language=language)
    recording.transcript_status = result.status
    recording.transcript_text = result.text
    async with request.app.state.session_factory() as session:
        session.add(recording)
        await session.commit()
    return {"recording_id": normalized, "status": result.status, "text": result.text}
