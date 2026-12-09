from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from pydantic import BaseModel

from app.core.auth import require_messages
from app.core.errors import ApiError
from app.domain.events import build_event

router = APIRouter(prefix="/v1/messages", tags=["messages"])


class MessageResponse(BaseModel):
    message_id: str
    status: str
    duration_ms: int
    text: str | None


@router.post("", response_model=MessageResponse)
async def create_message(
    request: Request,
    file: UploadFile | None = File(default=None),
    text: str | None = Form(default=None),
    voice: str | None = Form(default=None),
    _: str = Depends(require_messages),
) -> MessageResponse:
    service = request.app.state.messages
    if file is None and not text:
        raise ApiError(422, "missing_input", "provide either a WAV upload or text")
    if file is not None:
        content = await file.read()
        message = await service.create_from_upload(content, file.filename, text, voice)
    else:
        message = await service.create_from_text(text or "", voice)
    request.app.state.bus.publish(
        build_event("message.created", source="api", payload={"message_id": message.id})
    )
    return MessageResponse(
        message_id=message.id,
        status=message.status,
        duration_ms=message.duration_ms,
        text=message.text,
    )


@router.get("/{message_id}")
async def get_message(request: Request, message_id: str, _: str = Depends(require_messages)) -> dict:
    from app.domain.models import Message

    async with request.app.state.session_factory() as session:
        message = await session.get(Message, f"msg_{message_id.removeprefix('msg_')}")
        if message is None:
            raise ApiError(404, "message_not_found", f"message {message_id} does not exist")
        return {
            "message_id": message.id,
            "status": message.status,
            "duration_ms": message.duration_ms,
            "text": message.text,
            "source": message.source,
            "created_at": message.created_at.isoformat(),
        }


@router.delete("/{message_id}")
async def delete_message(request: Request, message_id: str, _: str = Depends(require_messages)) -> dict:
    """Remove a message: row, audio files and the installed sound."""
    deleted = await request.app.state.messages.delete(message_id)
    if not deleted:
        raise ApiError(404, "message_not_found", f"message {message_id} does not exist")
    request.app.state.bus.publish(
        build_event("message.deleted", source="api", payload={"message_id": message_id})
    )
    return {"message_id": message_id, "deleted": True}

