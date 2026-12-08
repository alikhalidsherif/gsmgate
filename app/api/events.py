from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from app.core.auth import require_api_token
from app.core.ids import now
from app.domain.models import Call, OutboundJob

router = APIRouter(tags=["events"])


@router.get("/v1/events")
async def events(
    request: Request,
    types: str | None = None,
    since: int = 0,
    stream: bool = True,
    limit: int = 200,
    _: str = Depends(require_api_token),
):
    bus = request.app.state.bus
    type_set = frozenset(t.strip() for t in types.split(",")) if types else None

    if not stream:
        snapshot = bus.snapshot(since_seq=since, types=type_set, limit=limit)
        return {"events": [env.to_dict() for env in snapshot]}

    sub_id, queue = bus.subscribe(type_set)

    async def generator():
        try:
            yield "retry: 3000\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    envelope = await queue.get()
                except Exception:
                    break
                yield envelope.to_sse()
        finally:
            bus.unsubscribe(sub_id)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/v1/queue")
async def queue_depth(
    request: Request,
    _: str = Depends(require_api_token),
) -> dict:
    factory = request.app.state.session_factory
    async with factory() as session:
        queued_rows = await session.execute(select(OutboundJob.id).where(OutboundJob.status == "queued"))
        queued = len(queued_rows.all())
        processing = len(
            (await session.execute(select(OutboundJob.id).where(OutboundJob.status == "processing"))).all()
        )
        total_calls = len((await session.execute(select(Call.id))).all())
    return {
        "queued_jobs": queued,
        "processing_jobs": processing,
        "total_calls": total_calls,
        "generated_at": now().isoformat(),
    }
