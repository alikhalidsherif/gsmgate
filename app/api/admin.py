from __future__ import annotations

import html

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy import select

from app.core.auth import require_admin
from app.core.errors import ApiError

router = APIRouter(prefix="/v1/admin", tags=["admin"])


class KillSwitchRequest(BaseModel):
    enabled: bool


class ArmRequest(BaseModel):
    armed: bool


@router.post("/kill-switch")
async def kill_switch(request: Request, body: KillSwitchRequest, _: str = Depends(require_admin)) -> dict:
    runtime = request.app.state.runtime
    previous = runtime.kill_switch
    runtime.kill_switch = body.enabled
    request.app.state.persist_runtime()
    if body.enabled and not previous:
        cancelled = await request.app.state.controller.cancel_queued()
        await request.app.state.controller.hangup_active("kill_switch")
        return {"kill_switch": True, "queued_jobs_cancelled": cancelled, "active_call_hangup_requested": True}
    return {"kill_switch": runtime.kill_switch}


@router.post("/arm")
async def arm(request: Request, body: ArmRequest, _: str = Depends(require_admin)) -> dict:
    runtime = request.app.state.runtime
    if runtime.kill_switch and body.armed:
        raise ApiError(409, "kill_switch_engaged", "disengage the kill switch before arming")
    runtime.armed = body.armed
    request.app.state.persist_runtime()
    return {"armed": runtime.armed}


@router.get("/diagnostics")
async def diagnostics(request: Request, _: str = Depends(require_admin)) -> dict:
    return await _diagnostics_payload(request)


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, _: str = Depends(require_admin)) -> HTMLResponse:
    data = await _diagnostics_payload(request)
    rows = "".join(
        f"<tr><td>{html.escape(str(c['call_id'])[:18])}</td><td>{c['direction']}</td>"
        f"<td>{c['status']}</td><td>{c['outcome'] or ''}</td></tr>"
        for c in data["recent_calls"]
    )
    gw = data["gateway"]
    return HTMLResponse(f"""<html><head><title>gsmgate</title>
<style>body{{font-family:monospace;background:#111;color:#ddd;margin:2em}}
table{{border-collapse:collapse}}td,th{{border:1px solid #444;padding:4px 10px}}
.ok{{color:#7c7}}.bad{{color:#c77}}</style></head><body>
<h1>gsmgate dashboard</h1>
<p>state: <b class="{'ok' if gw['gateway_state']=='available' else 'bad'}">{gw['gateway_state']}</b>
 | armed: {gw['armed']} | kill_switch: {gw['kill_switch']}</p>
<p>asterisk: ami={gw['asterisk'].get('ami_connected')} ari={gw['asterisk'].get('ari_connected')}
 | bluetooth={gw['phone'].get('bluetooth_connected')}</p>
<p>active_call: {gw['active_call_id']} | queue_depth: {data['queue_depth']}</p>
<h2>recent calls</h2><table><tr><th>call_id</th><th>dir</th><th>status</th><th>outcome</th></tr>{rows}</table>
</body></html>""")


async def _diagnostics_payload(request: Request) -> dict:
    factory = request.app.state.session_factory
    runtime = request.app.state.runtime
    from app.domain.models import Call, OutboundJob

    async with factory() as session:
        queued_rows = await session.execute(select(OutboundJob.id).where(OutboundJob.status == "queued"))
        queued = len(queued_rows.all())
        recent = (
            (await session.execute(select(Call).order_by(Call.created_at.desc()).limit(20))).scalars().all()
        )
    return {
        "gateway": runtime.status_payload(),
        "metrics": dict(runtime.metrics),
        "last_error": runtime.last_error,
        "queue_depth": queued,
        "recent_calls": [
            {
                "call_id": c.id,
                "direction": c.direction,
                "status": c.status,
                "outcome": c.outcome,
                "to": c.to_number,
                "from": c.from_number,
                "created_at": c.created_at.isoformat(),
            }
            for c in recent
        ],
    }
