"""Offline stand-ins for the trip parser, shared by the capture/bot tests.

All data is synthetic: fictional spots ("Example Jetty", "Sample Bay") at
made-up coordinates. Never put real trips, spots or lures here.
"""

from __future__ import annotations

import copy

from pipeline import db
from pipeline.models import Spot
from pipeline.parser.schema import ParsedTrip

TZ = "America/New_York"

# Fictional spots; coordinates are arbitrary.
JETTY = Spot(name="Example Jetty", aliases=["ej", "the ej"], lat=10.5, lon=-20.5,
             type="surf", noaa_tide_station="0000001", noaa_tide_station_name="Example Harbor")
BAY = Spot(name="Sample Bay", aliases=["sb"], lat=11.5, lon=-21.5, type="boat")


def seed_spots(db_path=None) -> dict[str, int]:
    return {s.name: db.upsert_spot(s, db_path) for s in (JETTY, BAY)}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


BASE_REPORT = {
    "trip": {"date": "2026-06-06", "start_time": "19:00", "end_time": "21:30",
             "spot_raw": "the ej", "spot_name": "Example Jetty", "trip_type": "surf",
             "skunked": False},
    "my_catches": [{
        "species": "Striped Bass", "species_raw": "stripers", "qty": 3,
        "max_weight_lb": 8.5, "lure": "Bucktail", "lure_color": "white", "lure_oz": 1.0,
        "tide_stage": "outgoing", "time": "20:15", "kept": False,
        "location_detail": "north end",
    }],
    "observed_conditions": {"wind_direction": "NE", "wind_speed_mph": 10,
                            "sea_state": "light_chop", "water_clarity": "clear",
                            "sky": "overcast"},
    "bait": {"present": True, "type": "peanut bunker", "behavior": "getting pushed"},
    "others": [{"who": "a guy on the rocks", "activity": "caught two on bait",
                "species": "Striped Bass", "qty": 2}],
    "lessons": ["Fish the north end on the outgoing"],
    "technique": {"methods": ["casting"], "retrieve": "slow"},
    "uncertainties": [{"field": "trip.start_time", "issue": "no am/pm",
                       "question": "Did you start at 7pm?"}],
}


def report(**overrides) -> ParsedTrip:
    """A synthetic ParsedTrip; keyword overrides are deep-merged."""
    return ParsedTrip.model_validate(_merge(BASE_REPORT, overrides))


class StubParser:
    """Callable with the capture.ParseFn signature that records its calls.

    `responses` maps the (last) message text to a ParsedTrip, a dict of
    overrides for `report()`, or an exception to raise. Unknown texts get
    `default` (a plain `report()` unless given).
    """

    def __init__(self, responses: dict | None = None, default=None):
        self.responses = responses or {}
        self.default = default
        self.calls: list[dict] = []

    def __call__(self, text, sent_at, previous_message, tz):
        self.calls.append({"text": text, "sent_at": sent_at,
                           "previous": previous_message, "tz": tz})
        r = self.responses.get(text, self.default)
        if isinstance(r, Exception):
            raise r
        if r is None:
            return report()
        if isinstance(r, dict):
            return report(**r)
        return r
