from __future__ import annotations

import re
from datetime import datetime, timedelta

from app.core.errors import ApiError
from app.core.ids import now
from app.domain.call_state import CallStatus


class PolicyError(ApiError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(status_code=422 if code != "rate_limited" else 429, code=code, message=message)


_E164 = re.compile(r"^\+[1-9]\d{6,14}$")


def normalize_number(raw: str) -> str:
    cleaned = re.sub(r"[\s\-().]", "", raw.strip())
    if not cleaned:
        raise PolicyError("invalid_number", "phone number is empty")
    if not cleaned.startswith("+"):
        cleaned = f"+{cleaned}"
    if not _E164.match(cleaned):
        raise PolicyError("invalid_number", f"'{raw}' is not a valid E.164 number")
    return cleaned


def check_allowlist(number: str, allowlist: tuple[str, ...]) -> None:
    if not allowlist:
        raise PolicyError("allowlist_empty", "outbound allowlist is empty; outbound calls are disabled")
    for entry in allowlist:
        if entry.endswith("*") and number.startswith(entry[:-1]):
            return
        if number == entry:
            return
    raise PolicyError("number_not_allowed", f"{number} is not in the outbound allowlist")


class HourRateLimiter:
    def __init__(self) -> None:
        self._origination_times: list[datetime] = []

    def check_and_record(self, limit_per_hour: int) -> None:
        cutoff = now() - timedelta(hours=1)
        self._origination_times = [t for t in self._origination_times if t > cutoff]
        if len(self._origination_times) >= limit_per_hour:
            raise PolicyError("rate_limited", f"outbound call rate limit reached ({limit_per_hour}/hour)")
        self._origination_times.append(now())


def daily_minutes_used(durations_seconds: list[int], active_calls_elapsed_seconds: int = 0) -> int:
    return sum(durations_seconds) + max(0, active_calls_elapsed_seconds)


def check_daily_cap(minutes_used: int, projected_call_seconds: int, cap_minutes: int) -> None:
    projected = minutes_used + projected_call_seconds / 60.0
    if projected > cap_minutes:
        raise PolicyError(
            "daily_cap_reached",
            f"daily talk-time cap of {cap_minutes} minutes would be exceeded",
        )


ACTIVE_STATUSES = frozenset({CallStatus.DIALING, CallStatus.RINGING})
