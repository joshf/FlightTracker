"""Formatting helpers shared by the LED scenes and the web interface.

The number_separator and clock_24hr settings describe how the user wants
values displayed, so the rules live here once and both consumers call the
same functions.
"""

from __future__ import annotations

import datetime


def format_number(value: int, separator: str) -> str:
    """Format an integer with the requested thousands separator.

    * ``"none"``   - ``10000``
    * ``"comma"``  - ``10,000``
    * ``"period"`` - ``10.000``
    """
    if separator == "comma":
        return f"{value:,}"
    if separator == "period":
        return f"{value:,}".replace(",", ".")
    return str(value)


def format_clock(timestamp, utc_offset, clock_24hr: bool) -> str:
    """Format an epoch timestamp as a time of day: ``17:29`` / ``5:29 PM``.

    *utc_offset* (seconds) picks the zone the clock is in; None means this
    device's own.  Returns "" for None or unusable values.
    """
    if timestamp is None:
        return ""
    try:
        zone = None
        if utc_offset is not None:
            zone = datetime.timezone(datetime.timedelta(seconds=utc_offset))
        moment = datetime.datetime.fromtimestamp(timestamp, zone)
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    if clock_24hr:
        return moment.strftime("%H:%M")
    suffix = "AM" if moment.hour < 12 else "PM"
    return f"{moment.hour % 12 or 12}:{moment:%M} {suffix}"


def format_timestamp(timestamp, clock_24hr: bool, seconds: bool = True) -> str:
    """Format an epoch timestamp as ``YYYY-MM-DD HH:MM[:SS]``.

    In 12-hour mode the hour loses its leading zero and an AM/PM suffix is
    appended, matching the LED clock style: ``2026-12-04 2:03:07 PM``.

    Returns "" for None or unusable values - the same contract the status
    page's previous formatter kept.
    """
    if timestamp is None:
        return ""
    try:
        moment = datetime.datetime.fromtimestamp(timestamp)
        date_part = moment.strftime("%Y-%m-%d")
        if clock_24hr:
            time_part = moment.strftime("%H:%M:%S" if seconds else "%H:%M")
            return f"{date_part} {time_part}"
        # 12-hour: 0 -> 12 AM, 13 -> 1 PM (same rule as the LED themes).
        hour = moment.hour % 12 or 12
        suffix = "AM" if moment.hour < 12 else "PM"
        rest = moment.strftime("%M:%S" if seconds else "%M")
        return f"{date_part} {hour}:{rest} {suffix}"
    except (TypeError, ValueError, OSError):
        return ""
