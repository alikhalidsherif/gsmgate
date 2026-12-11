from __future__ import annotations

import asyncio
import logging
import time

from app.adapters.base import TelephonyBackend
from app.adapters.mobile_cli import parse_mobile_devices
from app.core.config import Settings
from app.core.ids import ensure_utc
from app.domain.call_state import CallStatus, Outcome
from app.domain.events import EventBus, build_event
from app.domain.gateway_state import GatewayRuntime, GatewayState

log = logging.getLogger(__name__)


class Reconciler:
    def __init__(
        self,
        settings: Settings,
        backend: TelephonyBackend,
        runtime: GatewayRuntime,
        bus: EventBus,
        controller,
    ) -> None:
        self.settings = settings
        self.backend = backend
        self.runtime = runtime
        self.bus = bus
        self.controller = controller

    async def run(self, interval: float = 30.0) -> None:
        while True:
            for _ in range(int(interval)):
                await asyncio.sleep(1)
                # Heal mid-interval, not only at the next tick: a stale
                # OFFLINE state must not block calls for up to 30 s after an
                # Asterisk restart.
                self.heal()
            try:
                await self.tick()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.warning("reconcile_error", extra={"error_detail": str(exc)})
            await asyncio.sleep(interval)

    def heal(self) -> None:
        """Clear a stale state when the links are actually up and nothing runs.

        The state is in-memory, so it resets on restart; but Asterisk
        restarting under us leaves it OFFLINE while ARI reconnects within
        seconds, and a crashed call can leave it ACTIVE_* forever. If the
        links are healthy and no call is active, the gateway is available.
        """
        if self.runtime.active_call_id is not None:
            return
        if not (self.runtime.links.get("ami_connected") and self.runtime.links.get("ari_connected")):
            return
        if self.runtime.state == GatewayState.OFFLINE:
            self.runtime.transition(GatewayState.AVAILABLE)
        else:
            self.runtime.release_after_call()

    async def tick(self) -> None:
        try:
            health = await self.backend.health()
        except Exception:
            health = type("H", (), {"ok": False, "details": {}})()

        details = getattr(health, "details", {}) or {}
        ami_changed = self.runtime.set_link("ami_connected", details.get("ami_connected"))
        ari_changed = self.runtime.set_link("ari_connected", details.get("ari_connected"))
        bt = details.get("bluetooth_connected")
        cellular = details.get("cellular_available")

        previous = self.runtime.state
        if not getattr(health, "ok", False):
            if self.runtime.active_call_id is None:
                self.runtime.transition(GatewayState.OFFLINE)
        elif (
            previous in (GatewayState.OFFLINE, GatewayState.COOLDOWN)
            and self.runtime.active_call_id is None
        ):
            if getattr(health, "ok", False):
                self.runtime.transition(GatewayState.AVAILABLE)
            else:
                self.runtime.recover_from_cooldown()

        if "bluetooth_connected" in details and self.runtime.phone.get("bluetooth_connected") != bt:
            self.runtime.phone["bluetooth_connected"] = bt
        if "cellular_available" in details and self.runtime.phone.get("cellular_available") != cellular:
            self.runtime.phone["cellular_available"] = cellular

        if self.settings.asterisk_cli_probe:
            await self._probe_phone_cli()

        if ami_changed or ari_changed or previous != self.runtime.state:
            self.bus.publish(
                build_event(
                    "gateway.status_changed",
                    source="reconciler",
                    payload=self.runtime.status_payload(),
                )
            )

        await self._sweep_stale_calls()


    async def _probe_phone_cli(self) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                self.settings.asterisk_bin,
                "-rx",
                "mobile show devices",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8)
            except TimeoutError:
                proc.kill()
                return
            if proc.returncode != 0:
                return
            parsed = parse_mobile_devices(stdout.decode(errors="replace"))
        except (OSError, asyncio.CancelledError):
            return
        phone = self.runtime.phone
        if parsed.get("connected") is not None:
            changed = phone.get("bluetooth_connected") != parsed["connected"]
            phone["bluetooth_connected"] = parsed["connected"]
            if changed:
                self.bus.publish(
                    build_event(
                        "gateway.status_changed",
                        source="reconciler",
                        payload={"phone": dict(phone)},
                    )
                )
        if parsed.get("state"):
            phone["cellular_available"] = parsed["state"] == "free"

    async def _sweep_stale_calls(self) -> None:
        for call_id in list(getattr(self.controller, "live", {}).keys()):
            call_row = await self.controller._load_call(call_id)
            if call_row is None:
                continue
            if call_row.status in (CallStatus.DIALING.value, CallStatus.RINGING.value):
                age = time.time() - ensure_utc(call_row.created_at).timestamp()
                if age > self.settings.max_ring_seconds + 30:
                    log.warning("stale_call_detected", extra={"call_id": call_id})
                    await self.controller._fail(
                        call_id, Outcome.MEDIA_ERROR, "stale_call",
                        "call exceeded ring window without backend events",
                    )
        # Calls stranded mid-flow (answered/active/recording) by a crash or a
        # restart have no live entry any more: nothing will ever deliver their
        # next event, so they would sit non-terminal forever (the reconciler
        # only heals the gateway STATE, not the call rows). Age them out.
        in_flight = (CallStatus.ANSWERED, CallStatus.ACTIVE, CallStatus.PLAYING,
                     CallStatus.RECORDING, CallStatus.PROCESSING)
        async with self.controller.session_factory() as session:
            from sqlalchemy import select

            from app.domain.models import Call

            rows = (
                await session.execute(
                    select(Call.id, Call.created_at).where(Call.status.in_([s.value for s in in_flight]))
                )
            ).all()
        live = getattr(self.controller, "live", {})
        for call_id, created_at in rows:
            if call_id in live or call_id == self.runtime.active_call_id:
                continue
            aware = ensure_utc(created_at)
            age = time.time() - (aware.timestamp() if aware else 0.0)
            if age > self.settings.max_call_seconds + 60:
                log.warning("stale_call_detected", extra={"call_id": call_id, "age": int(age)})
                await self.controller._fail(
                    call_id, Outcome.MEDIA_ERROR, "stale_call",
                    "call left non-terminal with no live session (crash or restart)",
                )
