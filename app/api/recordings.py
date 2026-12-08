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
            "X-Recording-Format": recording.format,
        },
    )
