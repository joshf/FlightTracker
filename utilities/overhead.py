"""
Overhead facade: the flight-scene data source.

One class replaces the three per-source overhead modules (fr24/osn/
tar1090).  It delegates live positions to :mod:`lookups.flights` and
per-aircraft enrichment to :mod:`lookups.enrichment`, then adapts the
results to the :class:`~utilities.flight.Flight` objects the flight scene
expects.  The threading contract is unchanged:

- ``grab_data()``    - start a background fetch (no-op while busy)
- ``refresh()``      - run a fetch synchronously
- ``wait(timeout)``  - block until the current fetch finishes
- properties         - ``new_data``/``processing``/``error``/``data``/
                       ``data_is_empty``/``last_updated``

Error state replaces the old per-source placeholder flights ("Check
tar1090 URL" etc.): when every flight provider is unavailable the scene
logs the error and falls back to the idle screen instead of displaying a
fake aircraft.
"""

from __future__ import annotations

import logging
import time
from threading import Event, Lock, Thread

logger = logging.getLogger(__name__)

# Tracked flight: seconds between searches while it is not in the air, and
# how long its last known position survives a gap in coverage.
TRACKED_RETRY_S = 60
TRACKED_HOLD_S = 180
# Seconds between refreshes of its departure/arrival times.
TRACKED_TIMES_S = 300


def _iata_callsign(observation) -> str:
    """Display callsign honouring the configured IATA/ICAO format.

    ``obs.flight_number`` (the IATA flight number, when the feed supplies
    it) takes precedence; otherwise the bundled airline table converts the
    ICAO callsign, falling back to the ICAO callsign when unmapped.
    """
    from setup.configuration import Config

    icao_callsign = observation.callsign
    if Config.instance().callsign_format != "iata":
        return icao_callsign
    if observation.flight_number:
        return observation.flight_number
    from assets.airlines.convert import icao_flight_to_iata

    return icao_flight_to_iata(icao_callsign) or icao_callsign


class Overhead:
    """Flight data source facade - same contract the scene always had."""

    def __init__(self):
        self.lock = Lock()
        self.done = Event()

        self.thread = None
        self.data_store = []
        self.new_data_store = False
        self.processing_store = False
        self.error_store = None
        self.last_updated = None
        # Outcome of the last fetch attempt - dict or None (status page).
        self.last_fetch = None
        # In-memory first-sighting timestamps keyed by Flight.track_key.
        # Backs the max-flight-track timeout; deliberately not persisted -
        # tracking history restarting on reboot is fine.
        self._track_first_seen: dict[str, float] = {}
        # Tracked-flight state: last observation, when it was seen, and when
        # the next look-up is due.
        self._tracked_observation = None
        self._tracked_seen_at = 0.0
        self._tracked_next_at = 0.0
        # Its flight number as reported by a feed, and its known operations
        # (list of FlightTimes).
        self._tracked_number = ""
        self._tracked_rows = []
        self._tracked_times_at = 0.0

    # ------------------------------------------------------------------
    # Scene contract (threaded fetch)
    # ------------------------------------------------------------------

    def grab_data(self):
        with self.lock:
            if self.processing_store:
                return False

            self.processing_store = True
            self.new_data_store = False
            self.error_store = None
            self.done.clear()
            self.thread = Thread(target=self.grab_data_impl, name="overhead-grabber")

        self.thread.start()
        return True

    def refresh(self):
        with self.lock:
            if self.processing_store:
                return False

            self.processing_store = True
            self.new_data_store = False
            self.error_store = None
            self.done.clear()

        self.grab_data_impl()
        return True

    def wait(self, timeout=None):
        finished = self.done.wait(timeout)
        if finished and self.thread is not None:
            self.thread.join()

        return finished

    # ------------------------------------------------------------------
    # Fetch implementation
    # ------------------------------------------------------------------

    def grab_data_impl(self):
        from setup.configuration import Config
        from utilities.lookups import cache, enrichment, flights, routes
        from utilities.lookups.results import FlightQuery

        cfg = Config.instance()
        data = []

        try:
            tracked = self._find_tracked(cfg, flights)
            times = self._tracked_times(cfg, tracked)
            if tracked is not None:
                # The tracked flight has the display to itself, exempt from
                # the zone, altitude, body and timeout filters.
                flight = self._to_flight(tracked, enrichment, home=cfg.location_home)
                self._apply_times(flight, times, cfg)
                self._store([flight])
                return

            query = FlightQuery(
                zone=cfg.zone_home,
                home=cfg.location_home,
                min_altitude_m=cfg.flight_min_altitude,
                max_altitude_m=cfg.flight_max_altitude,
                max_results=cfg.max_flight_lookup,
                allowed_body_types=frozenset(cfg.flight_body_types),
                # Simple mode: the search radius caps what can display, and
                # the metric is the same map distance the scroller shows
                # (#167).  Advanced mode: the hand-drawn box is authoritative.
                max_distance_km=(
                    cfg.flight_radius if cfg.flight_location_mode == "simple" else None
                ),
            )

            outcome = flights.fetch_flights(query)

            # Remember this attempt for the status page regardless of how
            # the poll turns out below.
            self._record_fetch(outcome)

            if not outcome.ok:
                # Every enabled flight provider is unavailable - surface the
                # error state (scene logs it, falls back to the idle screen).
                self._set_error(LookupUnavailableError(outcome.errors))
                return

            # Batch-friendly route providers (adsb.im wants callsigns
            # grouped for at least 30 seconds) warm their answers with
            # one request covering this poll; the per-aircraft
            # enrichment below then serves from those answers.
            routes.prefetch_routes(
                [enrichment.build_context(o) for o in outcome.observations],
                cfg=cfg,
            )

            for observation in outcome.observations:
                try:
                    data.append(
                        self._to_flight(observation, enrichment, home=query.home)
                    )
                except (KeyError, AttributeError, TypeError):
                    continue

        except Exception as e:
            # Broad catch - providers raise a zoo of transport exceptions.
            logger.warning("Flight fetch failed: %s: %s", type(e).__name__, e)
            self._record_failure(e)
            self._set_error(e)
        else:
            data = self._apply_body_filter(data, cfg)
            data = self._apply_track_timeout(data, cfg)
            if times is not None:
                # Not in a live feed, but leaving soon or just landed: it
                # leads the rotation without taking over the display.
                flight = self._to_flight(times.observation, enrichment)
                self._apply_times(flight, times, cfg)
                data = [flight, *(f for f in data if f != flight)]
            self._store(data)

        finally:
            self._finish_cycle(cache)

    def _store(self, data: list) -> None:
        """Publish a successful fetch to the scene."""
        with self.lock:
            self.data_store = data
            self.new_data_store = True
            self.error_store = None
            self.last_updated = time.time()
        logger.debug("Fetch complete - %d flight(s) tracked", len(data))

    def _find_tracked(self, cfg, flights):
        """The user's tracked flight if it is airborne, else None.

        Look-ups are paced by the provider that answered rather than by the
        display poll, which a local receiver can drive several times a
        second.
        """
        from utilities.lookups.target import parse_target

        target = parse_target(cfg.tracked_flight)
        if target is None:
            return None

        now = time.time()
        if now < self._tracked_next_at:
            return self._tracked_observation

        outcome = flights.find_flight(target)
        if outcome.ok:
            if self._tracked_observation is None:
                logger.info(
                    "Tracked flight %s found via %s",
                    cfg.tracked_flight,
                    outcome.source_name,
                )
                # Any times held are from before departure.
                self._tracked_times_at = 0.0
            self._record_fetch(outcome)
            self._tracked_observation = outcome.observations[0]
            self._tracked_seen_at = now
            self._tracked_next_at = now + flights.provider_interval(outcome.provider_id)
            return self._tracked_observation

        self._tracked_next_at = now + TRACKED_RETRY_S
        if self._tracked_observation is not None:
            if now - self._tracked_seen_at < TRACKED_HOLD_S:
                return self._tracked_observation
            logger.info("Tracked flight %s lost", cfg.tracked_flight)
            self._tracked_observation = None

        # The overhead fetch follows immediately, usually to the same host;
        # the community feeds allow one request per second.
        time.sleep(1.1)
        return None

    def _tracked_times(self, cfg, tracked):
        """Times of the tracked flight's current operation, or None.

        *tracked* is its live observation, None while it isn't in a feed.
        """
        from utilities.lookups import schedule
        from utilities.lookups.target import parse_target

        target = parse_target(cfg.tracked_flight)
        if target is None:
            return None

        if tracked is not None and tracked.flight_number:
            # Outranks the parsed one: callsign BAW88C is flight BA84.
            self._tracked_number = tracked.flight_number

        now = time.time()
        if now >= self._tracked_times_at:
            self._tracked_times_at = now + TRACKED_TIMES_S
            rows = schedule.fetch_times(
                cfg,
                flight_number=self._tracked_number or target.flight_number,
                registration=target.registration,
            )
            if rows is not None:
                self._tracked_rows = rows

        times = schedule.select_times(
            self._tracked_rows, now, airborne=tracked is not None
        )
        if times is not None and not times.observation.callsign:
            # The list only carries a callsign once the flight is active.
            times.observation.callsign = target.callsign
        return times

    @staticmethod
    def _apply_times(flight, times, cfg) -> None:
        if times is not None:
            fields = times.display_fields(time.time(), cfg.clock_24hr)
            for name, value in fields.items():
                setattr(flight, name, value)

    def _to_flight(self, observation, enrichment, home=None):
        """Enrich one live observation into a display Flight.

        *home* is the observer position ``[lat, lng, radius_km]`` from the
        fetch query; when supplied (and the feed reported a position) the
        observer distance and bearing are computed for the custom scroller's
        ``{distance_to_home}``, ``{distance_to_home_3d}`` and
        ``{bearing_from_home}`` fields.
        """
        from utilities.flight import Flight
        from utilities.overhead_utilities import (
            DISTANCE_SENTINEL_KM,
            bearing_from_home,
            distance_from_home,
            ground_distance_from_home,
        )

        route = enrichment.enrich(observation)

        # A local receiver's own aircraft-type database (or the feed's free
        # model text) outranks the lookup pipelines.
        plane = observation.plane or route.plane

        distance_to_home = 0.0
        distance_to_home_3d = 0.0
        bearing_deg = None
        if (
            home is not None
            and observation.latitude is not None
            and observation.longitude is not None
        ):
            distance_km = ground_distance_from_home(
                observation.latitude,
                observation.longitude,
                home,
            )
            # The sentinel marks invalid input - display that as unknown
            # (0) rather than a million-kilometre aircraft.
            if distance_km < DISTANCE_SENTINEL_KM:
                distance_to_home = distance_km

            slant_km = distance_from_home(
                observation.latitude,
                observation.longitude,
                observation.altitude_ft or 0,
                home,
            )
            if slant_km < DISTANCE_SENTINEL_KM:
                distance_to_home_3d = slant_km

            bearing_deg = bearing_from_home(
                observation.latitude,
                observation.longitude,
                home,
            )
            # The sentinel marks invalid input - display that as unknown
            # rather than a bogus "due north" (0 degrees is a real
            # bearing, so None carries the unknown state).
            if bearing_deg < 0:
                bearing_deg = None

        return Flight.from_route(
            route,
            plane=plane,
            icao_type=observation.icao_type or route.icao_type,
            callsign=_iata_callsign(observation),
            icao_callsign=observation.callsign,
            altitude=observation.altitude_ft or 0,
            ground_speed=int(observation.ground_speed_kt or 0),
            heading=int(observation.heading_deg or 0),
            vertical_speed=int(observation.vertical_speed_fpm or 0),
            squawk=observation.squawk,
            distance_to_home=distance_to_home,
            distance_to_home_3d=distance_to_home_3d,
            bearing_from_home=bearing_deg,
        )

    def _apply_body_filter(self, flights: list, cfg) -> list:
        """Drop aircraft whose body class the user filtered out.

        The display-layer half of the body filter: by here every flight
        carries its final ``icao_type`` (feed prefill outranks fills, per the
        enrichment merge semantics), so classification is a table lookup.
        The fetch/pre-cap half lives in the providers via
        ``FlightQuery.allowed_body_types`` - that is the half which saves
        route/identity lookups; this layer only governs display, including
        the Unknown checkbox for unclassified designators.
        """
        from utilities.aircraft_types import is_allowed

        allowed = frozenset(cfg.flight_body_types)
        kept = [f for f in flights if is_allowed(f.icao_type, allowed)]
        if len(kept) != len(flights):
            logger.debug("Body filter dropped %d flight(s)", len(flights) - len(kept))
        return kept

    def _apply_track_timeout(self, flights: list, cfg) -> list:
        """Drop aircraft that have been sighted for longer than the timeout.

        Keeps aircraft circling overhead from dominating the display.  The
        clock starts at an aircraft's first sighting and runs while it is
        continuously present in fetch results.  An aircraft absent from a
        successful fetch is considered gone - if it reappears it is treated
        as a new sighting with a fresh clock.

        Disabled when ``cfg.max_flight_track_minutes`` is 0 (default).
        """
        max_minutes = cfg.max_flight_track_minutes
        if max_minutes <= 0:
            self._track_first_seen.clear()
            return flights

        now = time.time()
        max_seconds = max_minutes * 60
        seen: set[str] = set()
        kept = []
        dropped = 0

        for flight in flights:
            key = flight.flight_id
            if not key:
                # Unidentifiable aircraft - nothing to time out.
                kept.append(flight)
                continue

            seen.add(key)
            first_seen = self._track_first_seen.setdefault(key, now)
            if now - first_seen <= max_seconds:
                kept.append(flight)
            else:
                dropped += 1

        # Forget aircraft missing from this fetch so a later return is
        # tracked as a new flight.  Runs on successful fetches only, so a
        # provider outage never wipes tracking state.
        if seen:
            self._track_first_seen = {
                key: ts for key, ts in self._track_first_seen.items() if key in seen
            }
        else:
            self._track_first_seen.clear()

        if dropped:
            logger.debug(
                "Track timeout: dropped %d flight(s) over %d min", dropped, max_minutes
            )
        return kept

    def _record_fetch(self, outcome):
        """Keep the last fetch attempt's outcome for the status page."""
        with self.lock:
            self.last_fetch = {
                "at": time.time(),
                "ok": outcome.ok,
                "provider_id": outcome.provider_id,
                "source_name": outcome.source_name,
                "errors": list(outcome.errors),
            }

    def _record_failure(self, error):
        """Record an out-of-band failure (crash between fetch and render)."""
        with self.lock:
            self.last_fetch = {
                "at": time.time(),
                "ok": False,
                "provider_id": "",
                "source_name": "",
                "errors": [str(error)],
            }

    def _set_error(self, error):
        with self.lock:
            self.data_store = []
            self.new_data_store = False
            self.error_store = error
        logger.warning("Flight fetch failed: %s", error)

    def _finish_cycle(self, cache):
        """Release the processing flag and flush the lookup cache.

        The cache is flushed once per poll cycle rather than on every
        individual put() to reduce SD-card writes on a Raspberry Pi.
        The usage tally's debounced flush rides the same cycle.
        """
        with self.lock:
            self.processing_store = False
        self.done.set()
        cache.flush()
        from utilities.lookups import (
            usage as _usage,  # light import, same pattern as fetch
        )

        _usage.flush_if_due()

    # ------------------------------------------------------------------
    # Properties (scene contract)
    # ------------------------------------------------------------------

    @property
    def new_data(self):
        with self.lock:
            return self.new_data_store

    @property
    def processing(self):
        with self.lock:
            return self.processing_store

    @property
    def error(self):
        with self.lock:
            return self.error_store

    @property
    def data(self):
        with self.lock:
            self.new_data_store = False
            return list(self.data_store)

    @property
    def data_is_empty(self):
        with self.lock:
            return len(self.data_store) == 0


class LookupUnavailableError(Exception):
    """Raised to move a FlightFetchOutcome's errors into the error state."""

    def __init__(self, errors):
        self.errors = list(errors or [])
        super().__init__("; ".join(self.errors) or "no flight data available")
