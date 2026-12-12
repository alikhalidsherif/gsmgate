"""Human-facing time.

Timestamps are stored and transported in UTC (the API keeps its ``...Z``
form), because that is what a portable, open-source deployment needs. This
module only converts for people: the CLI, notification labels, prompt
stamps, and the operator's local day boundary for the daily minute cap.

The zone is ``GSMGATE_TIMEZONE``, any IANA name (``Europe/Berlin``) or a
fixed offset (``+03:00``). The default is the maintainer's zone, UTC+3.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger(__name__)

# Ethiopia has no daylight saving, so a fixed +3 would also work; the IANA
# name is used because it is the right form for every other deployment.
DEFAULT_TIMEZONE = "Africa/Addis_Ababa"

_FIXED_OFFSET = re.compile(r"^(?P<sign>[+-])(?P<hours>\d{1,2})(?::?(?P<minutes>\d{2}))?$")


def resolve_timezone(name: str | None) -> tzinfo:
    """An IANA zone or fixed offset; UTC when the name is missing/invalid.

    A bad setting should not take the gateway down, so an unknown zone logs
    once per call site and falls back to UTC rather than raising.
    """
    value = (name or "").strip()
    if not value:
        return UTC
    if value.upper() in {"UTC", "Z", "GMT"}:
        return UTC
    match = _FIXED_OFFSET.match(value)
    if match:
        hours = int(match.group("hours"))
        minutes = int(match.group("minutes") or 0)
        if hours <= 23 and minutes <= 59:
            delta = timedelta(hours=hours, minutes=minutes)
            if match.group("sign") == "-":
                delta = -delta
            return timezone(delta, value)
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("unknown_timezone", extra={"timezone": value})
        return UTC


def to_local(dt: datetime | None, tz: tzinfo) -> datetime | None:
    """Interpret a stored timestamp as UTC and convert it; None passes through."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(tz)


def format_local(
    dt: datetime | None, tz: tzinfo, fmt: str = "%Y-%m-%d %H:%M"
) -> str:
    local = to_local(dt, tz)
    return local.strftime(fmt) if local is not None else ""


def local_day_start_utc(tz: tzinfo, at: datetime | None = None) -> datetime:
    """The UTC instant when the operator's current local day began.

    The daily call cap is a human day, not a UTC day: at UTC+3 the old
    midnight reset happened at 03:00 local time.
    """
    local = to_local(at or datetime.now(UTC), tz)
    assert local is not None
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
