"""Tests for the tracked flight's departure and arrival times."""

from __future__ import annotations

import unittest.mock as mock
from types import SimpleNamespace

import pytest

from tests.test_tracked_flight import wired  # noqa: F401 - fixture
from utilities.display_format import format_clock
from utilities.flight import Flight
from utilities.lookups import schedule
from utilities.lookups.results import FlightObservation
from utilities.lookups.schedule import FlightTimes, fetch_times, select_times

NOW = 1_800_000_000  # 08:00 UTC
HOUR = 3600


def _times(**fields):
    base = {
        "scheduled_departure": NOW - 2 * HOUR,
        "scheduled_arrival": NOW + 2 * HOUR,
        "departure_offset": 0,
        "arrival_offset": HOUR,
    }
    return FlightTimes(**{**base, **fields})


def _line(times, clock_24hr=True):
    return times.display_fields(NOW, clock_24hr)["flight_times"]


class TestFormatClock:
    def test_formats(self):
        assert format_clock(NOW, 0, True) == "08:00"
        assert format_clock(NOW, 5 * HOUR, False) == "1:00 PM"
        assert format_clock(NOW, -8 * HOUR, False) == "12:00 AM"
        assert format_clock(None, 0, True) == ""


class TestDisplay:
    def test_in_flight(self):
        times = _times(
            actual_departure=NOW - 2 * HOUR + 600,
            estimated_arrival=NOW + 2 * HOUR + 840,
        )
        assert _line(times) == "DEP 06:10 | ETA 11:14 | 2h 14m left | 14m late"
        assert "ETA 11:14 AM" in _line(times, clock_24hr=False)

    def test_scheduled_uses_departure_delay(self):
        times = _times(
            scheduled_departure=NOW + HOUR, estimated_departure=NOW + HOUR + 1200
        )
        assert _line(times) == "ETD 09:20 | ETA 11:00 | 20m late"

    def test_landed(self):
        times = _times(
            actual_departure=NOW - 2 * HOUR,
            scheduled_arrival=NOW,
            actual_arrival=NOW - 600,
        )
        assert _line(times) == "LANDED 08:50 | 10m early"

    def test_cancelled(self):
        assert _line(_times(cancelled=True)) == "CANCELLED | DEP 06:00"

    def test_nothing_known(self):
        assert _line(FlightTimes(live=True)) == ""


class TestSelect:
    def test_in_air_wins_and_airborne_excludes_others(self):
        tomorrow = _times(scheduled_departure=NOW + HOUR)
        flying = _times(actual_departure=NOW - HOUR)
        assert select_times([tomorrow, flying], NOW, airborne=True) is flying
        assert select_times([tomorrow], NOW, airborne=True) is None

    def test_landed_window(self):
        landed = _times(actual_departure=NOW - 9 * HOUR, actual_arrival=NOW - 1000)
        assert select_times([landed], NOW, airborne=False) is landed
        assert select_times([landed], NOW + HOUR, airborne=False) is None

    def test_departure_window(self):
        flight = _times(scheduled_departure=NOW + 4 * HOUR)
        assert select_times([flight], NOW, airborne=False) is None
        assert select_times([flight], NOW + 2 * HOUR, airborne=False) is flight
        assert select_times([flight], NOW + 6 * HOUR, airborne=False) is None

    def test_abandoned_record_ignored(self):
        lost = _times(actual_departure=NOW - 9 * HOUR, scheduled_arrival=NOW - 7200)
        assert select_times([lost], NOW, airborne=False) is None


class TestFetch:
    @pytest.fixture
    def client(self, monkeypatch):
        client = mock.Mock()
        monkeypatch.setattr(
            "utilities.lookups.providers.fr24.client.get_client", lambda: client
        )
        monkeypatch.setattr(schedule.ratelimit, "gate", lambda pid: True)
        monkeypatch.setattr(schedule.usage, "record", mock.Mock())
        monkeypatch.setattr(
            schedule, "QUARANTINE", mock.Mock(is_quarantined=lambda pid: False)
        )
        return client

    @staticmethod
    def _cfg(enabled=True):
        return SimpleNamespace(
            flight_providers=[{"provider": "fr24", "enabled": enabled}],
            route_providers=[],
        )

    def test_parses_and_tolerates_nulls(self, client):
        client.flight_list.return_value = [
            {
                "identification": {"number": {"default": "BA117"}, "callsign": None},
                "status": {"live": True, "generic": None},
                "aircraft": None,
                "airport": {
                    "origin": {"code": {"iata": "LHR"}, "timezone": {"offset": 0}},
                    "destination": None,
                },
                "time": {"scheduled": {"departure": 5}, "real": None},
            }
        ]
        (row,) = fetch_times(self._cfg(), flight_number="BA117")
        assert row.scheduled_departure == 5 and row.live
        assert row.observation.origin == "LHR"
        assert row.observation.destination == row.observation.callsign == ""

    def test_failure_is_none(self, client):
        client.flight_list.side_effect = RuntimeError("blocked")
        assert fetch_times(self._cfg(), flight_number="BA117") is None

    def test_not_asked_when_fr24_disabled(self, client):
        assert fetch_times(self._cfg(enabled=False), flight_number="BA117") is None
        client.flight_list.assert_not_called()


class TestOverheadTimes:
    def test_airborne_flight_gains_times(self, wired):  # noqa: F811
        wired.hit.observations[0].flight_number = "BA84"
        wired.times.return_value = [_times(live=True)]
        wired.now = NOW
        wired.overhead.refresh()
        (flight,) = wired.overhead.data
        assert flight.eta == "11:00" and flight.time_left == "2h 0m"
        assert wired.times.call_args.kwargs["flight_number"] == "BA84"

    def test_before_departure_leads_the_rotation(self, wired):  # noqa: F811
        wired.find.return_value = wired.miss
        wired.now = NOW
        wired.times.return_value = [
            _times(
                scheduled_departure=NOW + HOUR,
                observation=FlightObservation(flight_number="BA117", origin="LHR"),
            )
        ]
        assert wired.poll() == ["BAW117", "LOG8TR"]
        wired.now += 60
        assert wired.poll() == ["BAW117", "LOG8TR"]
        assert wired.times.call_count == 1


class TestDetailsBar:
    @staticmethod
    def _text(details, **fields):
        from scenes.flight.flight_scene import FlightScene

        scene = FlightScene.__new__(FlightScene)
        scene.flights = [Flight(callsign="BAW117", plane="Airbus A350", **fields)]
        scene.flight_index = 0
        cfg = SimpleNamespace(
            details=details,
            details_custom_template="{eta}{% if delay %} {delay}{% endif %}",
            details_correct_casing=True,
            number_separator="none",
            height_unit="ft",
            speed_unit="kts",
        )
        return "".join(span.text for span in scene.build_spans(cfg))

    def test_times_lead_standard_modes(self):
        assert self._text(0, flight_times="ETD 09:00") == "ETD 09:00 | Airbus A350"
        assert self._text(1, flight_times="ETD 09:00") == "ETD 09:00"
        flying = self._text(1, flight_times="ETA 11:00", altitude=36000)
        assert flying.startswith("ETA 11:00 | ^36000ft")

    def test_other_flights_unchanged(self):
        assert self._text(0) == "Airbus A350"

    def test_custom_template(self):
        assert self._text(2, eta="11:00", delay="9m early") == "11:00 9m early"
