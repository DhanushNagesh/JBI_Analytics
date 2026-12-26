"""When "today" starts: midnight in Pacific time, daylight saving included.

Written out by hand because the Workers Python runtime may not ship a time zone database.
US rule since 2007: clocks go forward on the second Sunday of March and back on the first
Sunday of November, both at 2 AM. Stored times are all unix seconds, so nothing in the
database depends on this."""

from datetime import datetime, timedelta, timezone

DAY = 86400
STANDARD, DAYLIGHT = 8 * 3600, 7 * 3600  # seconds behind UTC


def _sunday(year: int, month: int, nth: int, hour_utc: int) -> int:
    first = datetime(year, month, 1, hour_utc, tzinfo=timezone.utc)
    return int((first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))).timestamp())


def behind_utc(t: int) -> int:
    year = datetime.fromtimestamp(t, timezone.utc).year
    # 2 AM standard time is 10:00 UTC, 2 AM daylight time is 09:00 UTC.
    return DAYLIGHT if _sunday(year, 3, 2, 10) <= t < _sunday(year, 11, 1, 9) else STANDARD


def day_start(now: int) -> int:
    midnight = (now - behind_utc(now)) // DAY * DAY  # as if Pacific time were UTC
    # On the two days the clocks change, midnight came before the change, so use the offset
    # from early that day, not the one in force now.
    return midnight + behind_utc(midnight + STANDARD)
