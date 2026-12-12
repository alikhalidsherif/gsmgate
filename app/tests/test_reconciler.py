from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.domain.call_state import CallStatus, Outcome
from app.domain.models import Call
from app.workers.reconciler import Reconciler

from .conftest import auth


def _stranded_call(client, status: CallStatus, age_seconds: int) -> str:
    """Persist a call stuck in a non-terminal state (a crash leftover)."""
    call_id = f"call_stranded{status.value}"
    created = datetime.now(UTC) - timedelta(seconds=age_seconds)
    settings = client.app.state.settings

    async def add() -> None:
        async with client.app.state.session_factory() as session:
            session.add(
                Call(
                    id=call_id,
                    correlation_id="req_stranded",
                    direction="inbound",
                    status=status.value,
                    phone_device=settings.phone_device,
                    created_at=created,
                    ringing_at=created,
                    metadata_json={},
                )
            )
            await session.commit()

    client.portal.call(add)
    return call_id


def _sweep(client) -> None:
    settings = client.app.state.settings
    runtime = client.app.state.runtime
    backend = client.app.state.backend
    controller = client.app.state.controller
    reconciler = Reconciler(settings, backend, runtime, client.app.state.bus, controller)
    client.portal.call(reconciler._sweep_stale_calls)


def test_reconciler_fails_stranded_recording_call(client):
    # A call left in RECORDING with no live session (crash/restart) would sit
    # non-terminal forever: the reconciler must age it out.
    call_id = _stranded_call(client, CallStatus.RECORDING, age_seconds=3600)
    _sweep(client)
    detail = client.get(f"/v1/calls/{call_id}", headers=auth()).json()
    assert detail["status"] == "failed"
    assert detail["outcome"] == Outcome.MEDIA_ERROR.value
    assert detail["error_code"] == "stale_call"


def test_reconciler_leaves_fresh_calls_alone(client):
    # Within the budget a non-terminal call is normal work in progress.
    call_id = _stranded_call(client, CallStatus.RECORDING, age_seconds=5)
    _sweep(client)
    detail = client.get(f"/v1/calls/{call_id}", headers=auth()).json()
    assert detail["status"] == "recording"


def test_heal_does_not_treat_unknown_links_as_down(client):
    # The fake/dev backend exposes no AMI/ARI connection objects, so heal()
    # cannot know the links. It used to read that as "down" and flip a healthy
    # gateway to OFFLINE a second after start, refusing every outbound call.
    from app.domain.gateway_state import GatewayState

    runtime = client.app.state.runtime
    reconciler = Reconciler(
        client.app.state.settings,
        client.app.state.backend,
        runtime,
        client.app.state.bus,
        client.app.state.controller,
    )
    runtime.transition(GatewayState.AVAILABLE)
    reconciler.heal()
    assert runtime.state == GatewayState.AVAILABLE
