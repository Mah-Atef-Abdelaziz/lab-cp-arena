from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

CAIRO_TZ = ZoneInfo("Africa/Cairo")
UTC_TZ = timezone.utc


def utc_now() -> datetime:
    return datetime.now(UTC_TZ)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def ts_to_utc_iso(ts_seconds: int) -> str:
    return datetime.fromtimestamp(ts_seconds, tz=UTC_TZ).isoformat()


def get_week_start_info(ts_seconds: int | None = None) -> tuple[str, int]:
    """Return (week_start_date_str, week_start_epoch_seconds) for Saturday 00:00 Africa/Cairo."""
    if ts_seconds is None:
        dt_utc = utc_now()
    else:
        dt_utc = datetime.fromtimestamp(ts_seconds, tz=UTC_TZ)

    local_dt = dt_utc.astimezone(CAIRO_TZ)
    # Python weekday(): Monday=0 ... Friday=4, Saturday=5, Sunday=6
    days_since_saturday = (local_dt.weekday() - 5) % 7
    saturday_date = local_dt.date() - timedelta(days=days_since_saturday)
    week_start_local = datetime(
        saturday_date.year,
        saturday_date.month,
        saturday_date.day,
        0,
        0,
        0,
        tzinfo=CAIRO_TZ,
    )
    return saturday_date.isoformat(), int(week_start_local.timestamp())


def get_recent_weeks(count: int = 8) -> list[str]:
    """Return the current and previous `count - 1` week_start strings in descending order."""
    current_str, _ = get_week_start_info()
    current_date = datetime.strptime(current_str, "%Y-%m-%d").date()
    return [(current_date - timedelta(weeks=i)).isoformat() for i in range(count)]


def format_cairo_short(iso_str: str) -> str:
    """Format an ISO-8601 timestamp into a concise Africa/Cairo display string."""
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC_TZ)
    return dt.astimezone(CAIRO_TZ).strftime("%b %d, %H:%M")


def now_cairo_display() -> str:
    return utc_now().astimezone(CAIRO_TZ).strftime("%Y-%m-%d %H:%M:%S")

