from __future__ import annotations

import asyncio
import time
from enum import StrEnum

from app.core.ids import iso, now


class GatewayState(StrEnum):
    OFFLINE = "offline"
    PAIRING = "pairing"
    AVAILABLE = "available"
    RINGING_INBOUND = "ringing_inbound"
    ACTIVE_INBOUND = "active_inbound"
    DIALING_OUTBOUND = "dialing_outbound"
    ACTIVE_OUTBOUND = "active_outbound"
    ERROR = "error"
    COOLDOWN = "cooldown"


class GatewayRuntime:
    def __init__(self, phone_device: str, armed: bool) -> None:
        self.phone_device = phone_device
        self.armed = armed
        self.kill_switch = False
        self.state = GatewayState.OFFLINE
        self.active_call_id: str | None = None
        self.last_error: dict | None = None
        self.updated_at: str = iso(now()) or ""
        self.phone_lock = asyncio.Lock()
        self.links: dict[str, bool | None] = {"ami_connected": None, "ari_connected": None}
        self.phone: dict = {
            "name": phone_device,
            "channel": f"Mobile/{phone_device}",
            "bluetooth_connected": None,
            "cellular_available": None,
        }
        self.metrics: dict[str, int] = {}
        self._cooldown_until: float = 0.0

    def enter_cooldown(self, seconds: int) -> bool:
        self._cooldown_until = time.time() + max(0, seconds)
        return self.transition(GatewayState.COOLDOWN)

    def cooldown_expired(self) -> bool:
        return time.time() >= self._cooldown_until

    def recover_from_cooldown(self) -> bool:
        if self.state == GatewayState.COOLDOWN and self.cooldown_expired() and self.active_call_id is None:
            return self.transition(GatewayState.AVAILABLE)
        return False

    def release_after_call(self) -> bool:
        """Return to AVAILABLE after a call ends, whatever its outcome.

        DIALING_OUTBOUND / ACTIVE_OUTBOUND / ACTIVE_INBOUND / RINGING_INBOUND
        are only meaningful while a call is in progress; leaving one set after
        the call is gone refuses every later call as busy.
        """
        if self.active_call_id is not None:
            return False
        if self.state in (
            GatewayState.DIALING_OUTBOUND,
            GatewayState.ACTIVE_OUTBOUND,
            GatewayState.RINGING_INBOUND,
            GatewayState.ACTIVE_INBOUND,
        ):
            return self.transition(GatewayState.AVAILABLE)
        return False

    def transition(self, state: GatewayState) -> bool:
        if self.state == state:
            return False
        self.state = state
        self.updated_at = iso(now()) or ""
        return True

    def can_accept_outbound(self) -> tuple[bool, str]:
        if self.kill_switch:
            return False, "kill_switch_engaged"
        if not self.armed:
            return False, "gateway_disarmed"
        if self.state == GatewayState.COOLDOWN and not self.cooldown_expired():
            return True, ""
        if self.state not in (GatewayState.AVAILABLE, GatewayState.COOLDOWN):
            return False, f"state_{self.state.value}"
        return True, ""

    def incr(self, name: str, amount: int = 1) -> None:
        self.metrics[name] = self.metrics.get(name, 0) + amount

    def set_link(self, name: str, connected: bool | None) -> bool:
        previous = self.links.get(name)
        self.links[name] = connected
        self.updated_at = iso(now()) or ""
        return previous != connected

    def status_payload(self) -> dict:
        return {
            "gateway_state": self.state.value,
            "armed": self.armed,
            "kill_switch": self.kill_switch,
            "phone": dict(self.phone),
            "asterisk": dict(self.links),
            "active_call_id": self.active_call_id,
            "updated_at": self.updated_at,
        }
