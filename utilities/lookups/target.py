"""
The user's tracked flight: parsing and matching.

People type what is on the ticket ("BA117"), what ATC uses ("BAW117") or
what is painted on the tail ("G-SGTS").  :func:`parse_target` turns any of
those into a :class:`FlightTarget` that flight providers can query with
and check their records against.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from assets.airlines import airline_codes

_ICAO_RE = re.compile(r"^([A-Z]{3})0*([0-9][0-9A-Z]*)$")
_IATA_RE = re.compile(r"^([0-9A-Z]{2})0*([0-9]+[A-Z]?)$")
# US registrations never start with a zero, so N0 stays an airline code.
_US_REGISTRATION_RE = re.compile(r"^N[1-9][0-9]{0,4}[A-Z]{0,2}$")


def _compact(text) -> str:
    return re.sub(r"[^0-9A-Z]", "", str(text or "").upper())


def _canonical(text) -> str:
    """Compact form without zero padding after an airline prefix."""
    compact = _compact(text)
    match = _ICAO_RE.match(compact)
    return match.group(1) + match.group(2) if match else compact


@dataclass(frozen=True)
class FlightTarget:
    """One specific flight to look for, anywhere in the world."""

    callsign: str  # best guess at the transmitted callsign ("BAW117")
    airline_icao: str = ""  # "BAW"; blank when tracking a registration
    flight_number: str = ""  # IATA form ("BA117"), when known
    registration: str = ""  # as typed ("G-SGTS"); blank for airline flights

    def matches(self, callsign="", flight_number="", registration="") -> bool:
        """True when any identifier of a feed record is this flight."""
        if _canonical(callsign) == self.callsign:
            return True
        if self.flight_number and _compact(flight_number) == self.flight_number:
            return True
        return bool(self.registration) and _compact(registration) == self.callsign


def parse_target(text) -> FlightTarget | None:
    """Parse user input into a target; None when there is nothing to track."""
    compact = _compact(text)
    if not compact:
        return None

    if not _US_REGISTRATION_RE.match(compact):
        match = _ICAO_RE.match(compact)
        if match:
            icao, suffix = match.groups()
            iata = airline_codes.icao_to_iata.get(icao)
            return FlightTarget(
                callsign=icao + suffix,
                airline_icao=icao,
                flight_number=iata + suffix if iata else "",
            )

        match = _IATA_RE.match(compact)
        icao = airline_codes.iata_to_icao.get(match.group(1)) if match else None
        if icao:
            iata, suffix = match.groups()
            return FlightTarget(
                callsign=icao + suffix,
                airline_icao=icao,
                flight_number=iata + suffix,
            )

    return FlightTarget(callsign=compact, registration=str(text).strip().upper())
