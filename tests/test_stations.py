"""Spot-based station lookup, FIT nearest-spot linking and CSV import (fictional spots)."""

import json
from datetime import datetime, timezone

import pytest

import config
from pipeline import db, stations
from pipeline.import_sheets import import_trips_csv
from pipeline.ingest_fit import ingest_messages
from pipeline.models import Spot

# Fictional spots in open ocean. 0.01 deg of latitude is ~1.11 km.
SPOTS = [
    {"name": "Example Jetty", "aliases": ["ex-jetty", "the jetty"], "lat": 10.50,
     "lon": -20.50, "type": "surf", "noaa_tide_station": "0000001"},
    {"name": "Sample Flats", "aliases": ["flats"], "lat": 10.55, "lon": -20.50,
     "type": "boat", "noaa_tide_station": None},
    {"name": "Demo Point", "aliases": ["dp"], "lat": 10.70, "lon": -20.50,
     "type": "surf", "noaa_tide_station": "0000002"},
    {"name": "Nowhere Cove", "aliases": ["cove"], "type": "surf",
     "noaa_tide_station": "0000003"},
]


@pytest.fixture
def spots_db(db_path, tmp_path, monkeypatch):
    seed = tmp_path / "spots.json"
    seed.write_text(json.dumps(SPOTS))
    db.load_spots(seed, db_path)
    monkeypatch.setattr(config, "SPOT_MATCH_RADIUS_KM", 10.0)
    monkeypatch.setattr(config, "DEFAULT_NOAA_STATION", None)
    return db_path


def test_haversine_km():
    assert stations.haversine_km(10.0, -20.0, 10.0, -20.0) == 0
    # One degree of latitude is ~111.2 km.
    assert stations.haversine_km(10.0, -20.0, 11.0, -20.0) == pytest.approx(111.2, abs=0.1)


def test_nearest_spot_within_radius(spots_db):
    spot, dist = stations.nearest_spot(10.56, -20.50)
    assert spot.name == "Sample Flats" and dist == pytest.approx(1.11, abs=0.01)
    # Only spots with a station: Example Jetty is closer than Demo Point.
    spot, _ = stations.nearest_spot(10.56, -20.50, require_station=True)
    assert spot.name == "Example Jetty"


def test_nearest_spot_outside_radius(spots_db, monkeypatch):
    assert stations.nearest_spot(11.0, -20.5) is None  # ~33 km from Demo Point
    assert stations.nearest_spot(10.56, -20.5, radius_km=0.5) is None
    monkeypatch.setattr(config, "SPOT_MATCH_RADIUS_KM", 50.0)
    assert stations.nearest_spot(11.0, -20.5)[0].name == "Demo Point"
    assert stations.nearest_spot(None, None) is None


def test_resolve_station_prefers_trip_spots(spots_db):
    cove = db.find_spot("cove")
    flats = db.find_spot("flats")
    # (1) first trip spot with a station wins, even far from the position.
    assert stations.resolve_station([flats, cove], 10.50, -20.50) == "0000003"


def test_resolve_station_falls_back_to_nearest_spot(spots_db):
    flats = db.find_spot("flats")
    # (2) trip spot has no station: nearest spot with one within the radius.
    assert stations.resolve_station([flats], 10.68, -20.50) == "0000002"
    assert stations.resolve_station([], 10.51, -20.50) == "0000001"


def test_resolve_station_default(spots_db, monkeypatch):
    # (3) nothing within the radius: DEFAULT_NOAA_STATION (or None).
    assert stations.resolve_station([], 12.0, -20.5) is None
    assert stations.resolve_station([], None, None) is None
    monkeypatch.setattr(config, "DEFAULT_NOAA_STATION", "9999999")
    assert stations.resolve_station([], 12.0, -20.5) == "9999999"
    assert stations.resolve_station([Spot(name="x")]) == "9999999"


# ---------------------------------------------------------------------------
# FIT ingest
# ---------------------------------------------------------------------------

def _semicircles(deg: float) -> int:
    return round(deg * 2**31 / 180)


def _fit_messages(lat: float, lon: float) -> dict:
    start = datetime(2001, 1, 1, 12, 0, tzinfo=timezone.utc)
    return {
        "session_mesgs": [{"start_time": start, "total_elapsed_time": 3600}],
        "record_mesgs": [
            {"timestamp": start, "position_lat": _semicircles(lat + d),
             "position_long": _semicircles(lon), "speed": 0.5}
            for d in (-0.001, 0.0, 0.001)
        ],
    }


def test_fit_ingest_links_nearest_spot(spots_db):
    trip_id = ingest_messages(_fit_messages(10.51, -20.50), "/fits/example-1.fit")
    trip = db.get_trip(trip_id)
    assert trip["lat"] == pytest.approx(10.51, abs=1e-6)  # semicircles -> degrees
    assert trip["lon"] == pytest.approx(-20.50, abs=1e-6)
    assert trip["noaa_station_id"] == "0000001"
    assert [s.name for s in db.get_trip_spots(trip_id)] == ["Example Jetty"]


def test_fit_ingest_nearest_spot_without_station(spots_db):
    # Linked to Sample Flats (closest), station from the nearest spot with one.
    trip_id = ingest_messages(_fit_messages(10.56, -20.50), "/fits/example-2.fit")
    assert [s.name for s in db.get_trip_spots(trip_id)] == ["Sample Flats"]
    assert db.get_trip(trip_id)["noaa_station_id"] == "0000001"


def test_fit_ingest_no_spot_in_radius(spots_db, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_NOAA_STATION", "9999999")
    trip_id = ingest_messages(_fit_messages(12.0, -20.5), "/fits/example-3.fit")
    assert db.get_trip_spots(trip_id) == []
    assert db.get_trip(trip_id)["noaa_station_id"] == "9999999"


# ---------------------------------------------------------------------------
# Legacy CSV import
# ---------------------------------------------------------------------------

def test_csv_import_resolves_aliases(spots_db, tmp_path, capsys):
    csv_path = tmp_path / "trips.csv"
    csv_path.write_text(
        "date,location_name,start_time,end_time,notes\n"
        "2001-02-03,the jetty,06:00,08:30,first\n"
        "2001-02-04,Flats,,,\n"
        "2001-02-05,cove,,,\n"
        "2001-02-06,Unknown Place,,,\n"
    )
    ids = import_trips_csv(csv_path)
    assert len(ids) == 3
    assert "'Unknown Place' is not a spot" in capsys.readouterr().out

    jetty, flats, cove = (db.get_trip(i) for i in ids)
    assert (jetty["lat"], jetty["lon"]) == (10.50, -20.50)
    assert jetty["noaa_station_id"] == "0000001"
    assert jetty["duration_hours"] == pytest.approx(2.5)
    assert [s.name for s in db.get_trip_spots(ids[0])] == ["Example Jetty"]
    # Spot without a station: nearest spot's station within the radius.
    assert flats["noaa_station_id"] == "0000001"
    # Spot without coordinates still imports, with its own station.
    assert cove["lat"] is None and cove["noaa_station_id"] == "0000003"
    assert cove["tz"] == config.DEFAULT_TZ

    # Re-import is idempotent.
    assert import_trips_csv(csv_path) == []
