"""
Departure and arrival times for the tracked flight.

FlightRadar24's flight list is the only bundled source that knows a
flight's scheduled, estimated and actual times - including before take-off,
when no live feed carries the aircraft at all.  It is asked only when the
user has FR24 enabled somewhere in the provider lists.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from utilities.display_format import format_clock
from utilities.lookups import ratelimit, usage
from utilities.lookups.quarantine import QUARANTINE
from utilities.lookups.results import FlightObservation
from utilities.overhead_utilities import clean_field

logger = logging.getLogger(__name__)

PROVIDER_ID = "fr24"

# When a flight that isn't in the air is worth showing (seconds).
SHOW_BEFORE_DEPARTURE_S = 3 * 3600
SHOW_AFTER_LANDING_S = 30 * 60
# How far past its estimate a flight may run before its record is considered
# abandoned rather than late.
OVERDUE_S = 3600

# Differences smaller than this read as "on time" (minutes).
ON_TIME_MIN = 5


def _duration(seconds: float) -> str:
    """Compact duration: "2h 14m", "45m"."""
    hours, minutes = divmod(max(0, int(seconds)) // 60, 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


@dataclass
class FlightTimes:
    """One operation of a flight.  Times are epoch seconds, None = unknown."""

    scheduled_departure: int | None = None
    scheduled_arrival: int | None = None
    estimated_departure: int | None = None
    estimated_arrival: int | None = None
    actual_departure: int | None = None
    actual_arrival: int | None = None
    # Airport UTC offsets, so times read as they do on the ticket.
    departure_offset: int | None = None
    arrival_offset: int | None = None
    live: bool = False
    cancelled: bool = False
    # Identity for showing the flight while no live feed carries it.
    observation: FlightObservation = field(default_factory=FlightObservation)

    @property
    def departure(self) -> int | None:
        return (
            self.actual_departure
            or self.estimated_departure
            or self.scheduled_departure
        )

    @property
    def arrival(self) -> int | None:
        return self.actual_arrival or self.estimated_arrival or self.scheduled_arrival

    @property
    def in_air(self) -> bool:
        return self.live or bool(self.actual_departure and not self.actual_arrival)

    def _delay(self) -> str:
        """Lateness at the next (or last) milestone: "12m late", "on time"."""
        if self.in_air or self.actual_arrival:
            expected, scheduled = self.arrival, self.scheduled_arrival
        else:
            expected, scheduled = self.departure, self.scheduled_departure
        if self.cancelled or not expected or not scheduled:
            return ""
        minutes = int((expected - scheduled) / 60)
        if abs(minutes) < ON_TIME_MIN:
            return "on time"
        return f"{_duration(abs(minutes) * 60)} {'late' if minutes > 0 else 'early'}"

    def display_fields(self, now: float, clock_24hr: bool) -> dict[str, str]:
        """The Flight fields describing these times, formatted for display."""
        etd = format_clock(self.departure, self.departure_offset, clock_24hr)
        eta = format_clock(self.arrival, self.arrival_offset, clock_24hr)
        delay = self._delay()
        time_left = ""

        if self.cancelled:
            status = "Cancelled"
            parts = ["CANCELLED", etd and f"DEP {etd}"]
        elif self.actual_arrival:
            status = "Landed"
            parts = [f"LANDED {eta}", delay]
        elif self.in_air:
            status = "In flight"
            if self.arrival and self.arrival > now:
                time_left = _duration(self.arrival - now)
            parts = [
                etd and f"DEP {etd}",
                eta and f"ETA {eta}",
                time_left and f"{time_left} left",
                delay,
            ]
        else:
            status = "Scheduled"
            parts = [etd and f"ETD {etd}", eta and f"ETA {eta}", delay]

        return {
            "etd": etd,
            "eta": eta,
            "time_left": time_left,
            "delay": delay,
            "flight_status": status,
            "flight_times": " | ".join(part for part in parts if part),
        }


def select_times(rows: list[FlightTimes], now: float, airborne: bool):
    """The operation to show now, or None.

    A daily flight has a record per day.  With the aircraft in a live feed
    only the one in the air qualifies; otherwise a flight in the air but
    out of coverage, one that just landed, or the next one leaving soon.
    """
    in_air = [
        row
        for row in rows
        if row.in_air and (row.live or (row.arrival or 0) > now - OVERDUE_S)
    ]
    if in_air:
        return max(in_air, key=lambda row: (row.live, row.departure or 0))
    if airborne:
        return None

    landed = [
        row
        for row in rows
        if row.actual_arrival and 0 <= now - row.actual_arrival < SHOW_AFTER_LANDING_S
    ]
    if landed:
        return max(landed, key=lambda row: row.actual_arrival)

    upcoming = [
        row
        for row in rows
        if not row.actual_departure
        and not row.actual_arrival
        and row.departure
        and -OVERDUE_S < row.departure - now < SHOW_BEFORE_DEPARTURE_S
    ]
    return min(upcoming, key=lambda row: row.departure) if upcoming else None


def _parse(record: dict) -> FlightTimes:
    """Map one FR24 flight-list record; any part of it may be null."""

    def dig(*path):
        value = record
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        return value

    return FlightTimes(
        scheduled_departure=dig("time", "scheduled", "departure"),
        scheduled_arrival=dig("time", "scheduled", "arrival"),
        estimated_departure=dig("time", "estimated", "departure"),
        estimated_arrival=dig("time", "estimated", "arrival"),
        actual_departure=dig("time", "real", "departure"),
        actual_arrival=dig("time", "real", "arrival"),
        departure_offset=dig("airport", "origin", "timezone", "offset"),
        arrival_offset=dig("airport", "destination", "timezone", "offset"),
        live=bool(dig("status", "live")),
        cancelled=dig("status", "generic", "status", "text")
        in ("canceled", "cancelled"),
        observation=FlightObservation(
            icao=clean_field(dig("aircraft", "hex")).lower(),
            callsign=clean_field(dig("identification", "callsign")),
            flight_number=clean_field(dig("identification", "number", "default")),
            plane=clean_field(dig("aircraft", "model", "text")),
            icao_type=clean_field(dig("aircraft", "model", "code")),
            registration=clean_field(dig("aircraft", "registration")),
            origin=clean_field(dig("airport", "origin", "code", "iata")),
            destination=clean_field(dig("airport", "destination", "code", "iata")),
            airline_icao=clean_field(dig("airline", "code", "icao")),
            source=PROVIDER_ID,
        ),
    )


def fetch_times(cfg, flight_number: str = "", registration: str = ""):
    """All known operations of a flight, or None when they can't be had.

    Never raises.  Failures don't quarantine FR24: times are an extra and
    must not cost the user their live positions.
    """
    if not (flight_number or registration):
        return None
    enabled = any(
        entry.get("provider") == PROVIDER_ID and entry.get("enabled")
        for entry in [*cfg.flight_providers, *cfg.route_providers]
    )
    if (
        not enabled
        or QUARANTINE.is_quarantined(PROVIDER_ID)
        or not ratelimit.gate(PROVIDER_ID)
    ):
        return None

    usage.record("flights", PROVIDER_ID, "api_call")
    try:
        from utilities.lookups.providers.fr24.client import get_client

        records = get_client().flight_list(
            flight_number=flight_number, registration=registration
        )
        return [_parse(record) for record in records]
    except Exception as e:  # broad: curl_cffi raises its own types
        logger.warning("Flight times look-up failed: %s", e)
        return None
