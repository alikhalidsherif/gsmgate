"""Timezone helpers: UTC storage, configurable human-facing time."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.core.time import format_local, local_day_start_utc, resolve_timezone


def test_addis_ababa_is_utc_plus_three():
    tz = resolve_timezone("Africa/Addis_Ababa")
    noon_utc = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
    assert noon_utc.astimezone(tz).hour == 12
    assert noon_utc.astimezone(tz).utcoffset() == timedelta(hours=3)


def test_fixed_offset_is_accepted():
    tz = resolve_timezone("+03:00")
    noon_utc = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
    assert noon_utc.astimezone(tz).hour == 12


def test_unknown_timezone_falls_back_to_utc():
    tz = resolve_timezone("Not/AZone")
    assert tz.utcoffset(None) == timedelta(0)


def test_format_local_renders_a_stored_naive_utc_value():
    tz = resolve_timezone("Africa/Addis_Ababa")
    assert format_local(datetime(2026, 1, 1, 21, 5), tz) == "2026-01-02 00:05"
    assert format_local(None, tz) == ""


def test_daily_boundary_is_local_midnight_in_utc():
    # 00:30 UTC is 03:30 in Addis; that local day began at 21:00 UTC before.
    tz = resolve_timezone("Africa/Addis_Ababa")
    at = datetime(2026, 1, 1, 0, 30, tzinfo=UTC)
    assert local_day_start_utc(tz, at) == datetime(2025, 12, 31, 21, 0, tzinfo=UTC)
