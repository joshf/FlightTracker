"""Tests for tracking one specific flight anywhere in the world."""

from __future__ import annotations

import unittest.mock as mock
from types import SimpleNamespace

import pytest

from utilities.lookups.flights import FlightFetchOutcome, find_flight
from utilities.lookups.results import FlightObservation, LookupResult, RouteInfo
from utilities.lookups.target import parse_target
from utilities.overhead import TRACKED_HOLD_S, TRACKED_RETRY_S, Overhead


class TestParseTarget:
    @pytest.mark.parametrize("text", ["BA117", "ba 117", "BAW117", "BA0117", "BAW0117"])
    def test_airline_flight_forms(self, text):
        target = parse_target(text)
        assert target.callsign == "BAW117"
        assert target.airline_icao == "BAW"
        assert target.flight_number == "BA117"
        assert target.registration == ""

    @pytest.mark.parametrize(
        "text, callsign", [("G-SGTS", "GSGTS"), ("n886qs", "N886QS"), ("N412", "N412")]
    )
    def test_registrations(self, text, callsign):
        target = parse_target(text)
        assert target.callsign == callsign
        assert target.registration == text.upper()
        assert target.airline_icao == ""

    @pytest.mark.parametrize("text", ["", "  ", "--", None])
    def test_nothing_to_track(self, text):
        assert parse_target(text) is None

    def test_matching(self):
        target = parse_target("BA84")
        assert target.matches(callsign="BAW84  ")
        assert target.matches(callsign="BAW88C", flight_number="BA84")
        assert not target.matches(callsign="BAW841", flight_number="BA841")
        assert not target.matches()
        assert parse_target("G-SGTS").matches(callsign="LOG1", registration="G-SGTS")


def _record(**fields):
    return {
        "hex": "406df5",
        "flight": "BAW117  ",
        "alt_baro": 36000,
        "lat": 45.0,
        "lon": -40.0,
        **fields,
    }


def _session(payload, status=200):
    session = mock.Mock()
    session.get.return_value.status_code = status
    session.get.return_value.json.return_value = payload
    return session


class TestProviders:
    def _find(self, module, payload, status=200, settings=None):
        import importlib

        flights = importlib.import_module(
            f"utilities.lookups.providers.{module}.flights"
        )
        provider = flights.FlightProvider(settings or {})
        provider._session = _session(payload, status)
        return provider.find(parse_target("BA117")), provider._session

    @pytest.mark.parametrize("module", ["adsblol", "adsbfi", "airplaneslive"])
    def test_aggregators(self, module):
        result, session = self._find(module, {"ac": [_record()]})
        assert result.value[0].callsign == "BAW117"
        assert session.get.call_args.args[0].endswith("/callsign/BAW117")

    def test_aggregator_ignores_ground_traffic(self):
        result, _ = self._find("adsblol", {"ac": [_record(alt_baro="ground")]})
        assert result.is_not_found

    def test_flyitaly_bare_record_and_404(self):
        result, _ = self._find("flyitalyadsb", _record())
        assert result.is_found
        result, _ = self._find("flyitalyadsb", {"error": "not found"}, status=404)
        assert result.is_not_found

    def test_tar1090(self):
        payload = {"aircraft": [_record(flight="EZY1"), _record()]}
        result, _ = self._find("tar1090", payload, settings={"url": "http://x"})
        assert result.value[0].callsign == "BAW117"

    def test_fr24_matches_flight_number(self):
        import utilities.lookups.providers.fr24.flights as fr24

        def feed(callsign, number):
            return SimpleNamespace(
                icao_24bit="406DF5",
                callsign=callsign,
                number=number,
                registration="",
                latitude=45.0,
                longitude=-40.0,
                altitude=36000,
                ground_speed=480,
                heading=270,
                vertical_speed=0,
                origin_airport_iata="LHR",
                destination_airport_iata="JFK",
                airline_icao="BAW",
                aircraft_code="A35K",
            )

        client = mock.Mock()
        client.get_flights_matching.return_value = [
            feed("BAW6", "BA6"),
            feed("BAW9X", "BA117"),
        ]
        with mock.patch.object(fr24, "get_client", return_value=client):
            result = fr24.FlightProvider({}).find(parse_target("BA117"))
        client.get_flights_matching.assert_called_once_with(airline="BAW")
        assert result.value[0].callsign == "BAW9X"

    def test_fr24api_asks_for_one_record(self, monkeypatch):
        import utilities.lookups.providers.fr24api.client as client
        from utilities.lookups.providers.fr24api.flights import FlightProvider

        response = mock.Mock(status_code=200)
        response.json.return_value = {
            "data": [{"hex": "406df5", "callsign": "BAW9X", "lat": 1.0, "alt": 36000}]
        }
        get = mock.Mock(return_value=response)
        monkeypatch.setattr(client, "get", get)
        result = FlightProvider({"api_key": "T"}).find(parse_target("BA117"))
        assert result.is_found
        assert get.call_args.args[2] == {"limit": 1, "flights": "BA117"}


class TestFindFlight:
    def test_falls_through_misses_and_unsupported(self, monkeypatch):
        import utilities.lookups.flights as flights

        observation = FlightObservation(callsign="BAW117")
        chain = [
            ("opensky", SimpleNamespace()),
            ("tar1090", mock.Mock(find=lambda t: LookupResult.not_found("no"))),
            ("adsblol", mock.Mock(find=lambda t: LookupResult.unavailable("429"))),
            ("fr24", mock.Mock(find=lambda t: LookupResult.found([observation]))),
        ]
        quarantine = mock.Mock()
        quarantine.is_quarantined.return_value = False
        monkeypatch.setattr(flights, "_chain", lambda: chain)
        monkeypatch.setattr(flights, "QUARANTINE", quarantine)
        monkeypatch.setattr(flights.ratelimit, "gate", lambda pid: True)
        monkeypatch.setattr(flights.usage, "record", mock.Mock())

        outcome = find_flight(parse_target("BA117"))

        assert outcome.ok and outcome.provider_id == "fr24"
        assert outcome.observations[0].source == "fr24"
        quarantine.record_failure.assert_not_called()


@pytest.fixture
def wired(monkeypatch):
    """Overhead with stubbed config, clock and look-ups."""
    import setup.configuration as configuration

    config = SimpleNamespace(
        zone_home={"tl_y": 56.0, "tl_x": -5.0, "br_y": 55.0, "br_x": -3.0},
        location_home=[55.5, -4.0, 6371],
        flight_min_altitude=100.0,
        flight_max_altitude=5000.0,
        max_flight_lookup=5,
        max_flight_track_minutes=0,
        tracked_flight="BA117",
        flight_body_types="t",
        callsign_format="icao",
        flight_location_mode="simple",
        flight_radius=20.0,
        clock_24hr=True,
    )
    monkeypatch.setattr(configuration.Config, "instance", classmethod(lambda c: config))

    state = SimpleNamespace(now=1000.0, config=config)
    monkeypatch.setattr(
        "utilities.overhead.time",
        SimpleNamespace(time=lambda: state.now, sleep=lambda s: None),
    )
    found = FlightObservation(
        callsign="BAW117", latitude=45.0, longitude=-40.0, icao_type="A35K"
    )
    state.hit = FlightFetchOutcome(ok=True, observations=[found], provider_id="fr24")
    state.miss = FlightFetchOutcome(ok=False)
    state.find = mock.Mock(return_value=state.hit)
    overhead_flight = FlightObservation(callsign="LOG8TR", icao_type="AT76")
    state.fetch = mock.Mock(
        return_value=FlightFetchOutcome(ok=True, observations=[overhead_flight])
    )
    monkeypatch.setattr("utilities.lookups.flights.find_flight", state.find)
    monkeypatch.setattr("utilities.lookups.flights.fetch_flights", state.fetch)
    monkeypatch.setattr("utilities.lookups.flights.provider_interval", lambda pid: 30)
    monkeypatch.setattr("utilities.lookups.routes.prefetch_routes", mock.Mock())
    monkeypatch.setattr(
        "utilities.lookups.enrichment.enrich", mock.Mock(return_value=RouteInfo())
    )
    state.times = mock.Mock(return_value=None)
    monkeypatch.setattr("utilities.lookups.schedule.fetch_times", state.times)
    state.overhead = Overhead()

    def poll():
        state.overhead.refresh()
        assert state.overhead.error is None
        return [f.callsign for f in state.overhead.data]

    state.poll = poll
    return state


class TestOverhead:
    def test_airborne_flight_takes_over_despite_filters(self, wired):
        assert wired.poll() == ["BAW117"]
        wired.fetch.assert_not_called()
        assert not wired.overhead.processing

    def test_blank_setting_never_searches(self, wired):
        wired.config.tracked_flight = ""
        assert wired.poll() == ["LOG8TR"]
        wired.find.assert_not_called()

    def test_lookups_paced_by_answering_provider(self, wired):
        wired.poll()
        wired.now += 5
        assert wired.poll() == ["BAW117"]
        assert wired.find.call_count == 1
        wired.now += 30
        wired.poll()
        assert wired.find.call_count == 2

    def test_not_airborne_shows_overhead_and_retries_slowly(self, wired):
        wired.find.return_value = wired.miss
        assert wired.poll() == ["LOG8TR"]
        wired.now += TRACKED_RETRY_S - 1
        assert wired.poll() == ["LOG8TR"]
        assert wired.find.call_count == 1
        wired.now += 1
        wired.find.return_value = wired.hit
        assert wired.poll() == ["BAW117"]

    def test_short_gap_holds_then_releases(self, wired):
        wired.poll()
        wired.find.return_value = wired.miss
        wired.now += 30
        assert wired.poll() == ["BAW117"]
        wired.now += TRACKED_HOLD_S
        assert wired.poll() == ["LOG8TR"]


def test_config_property():
    from setup.configuration import DEFAULTS, Config

    cfg = Config.__new__(Config)
    cfg.data_store = {}
    assert cfg.tracked_flight == "" == DEFAULTS["tracked_flight"]
    cfg.data_store = {"tracked_flight": " ba117 "}
    assert cfg.tracked_flight == "BA117"
    cfg.data_store = {"tracked_flight": None}
    assert cfg.tracked_flight == ""
