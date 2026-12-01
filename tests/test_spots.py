import json

import pytest

from pipeline import db
from pipeline.models import Spot

SEED = [
    {
        "name": "Example Jetty", "aliases": ["ex-jetty", "EX Jetty", "the jetty"],
        "lat": 10.5, "lon": -20.5, "type": "surf", "region": "Example Coast",
        "noaa_tide_station": "0000001", "noaa_tide_station_name": "Example Harbor",
        "ndbc_buoy": "00003", "usgs_gauge": None, "confidence": "high",
        "notes": "north end",
    },
    {
        "name": "Sample Bay", "aliases": ["sb"], "lat": 11.5, "lon": -21.5,
        "type": "boat", "region": "Sample Bay", "noaa_tide_station": "0000002",
        "noaa_tide_station_name": "Great Kills Harbor", "ndbc_buoy": None,
        "usgs_gauge": "00000004", "confidence": "Medium", "notes": None,
    },
]


@pytest.fixture
def seeded(db_path, tmp_path):
    seed = tmp_path / "spots.json"
    seed.write_text(json.dumps(SEED))
    assert db.load_spots(seed, db_path) == 2
    return db_path


def test_load_spots_columns_and_aliases(seeded):
    spot = db.find_spot("Example Jetty", seeded)
    assert spot.aliases == ["ex-jetty", "EX Jetty", "the jetty"]
    assert (spot.lat, spot.type, spot.ndbc_buoy, spot.confidence) == (10.5, "surf", "00003", "high")
    sample_bay = db.find_spot("Sample Bay", seeded)
    assert sample_bay.confidence == "medium"  # normalized
    assert sample_bay.usgs_gauge == "00000004"


def test_load_spots_is_idempotent_and_updates(seeded, tmp_path):
    changed = [dict(SEED[0], aliases=["shr"], notes="updated")]
    seed = tmp_path / "s2.json"
    seed.write_text(json.dumps(changed))
    db.load_spots(seed, seeded)
    spots = db.list_spots(seeded)
    assert len(spots) == 2
    example_jetty = db.find_spot("example jetty", seeded)
    assert example_jetty.notes == "updated" and example_jetty.aliases == ["shr"]


def test_load_spots_missing_file_is_skipped(db_path, tmp_path, capsys):
    assert db.load_spots(tmp_path / "nope.json", db_path) == 0
    assert "not found" in capsys.readouterr().out


@pytest.mark.parametrize("query, expected", [
    ("ex-jetty", "Example Jetty"),
    ("EX-JETTY", "Example Jetty"),
    ("  ex jetty ", "Example Jetty"),       # punctuation/space-insensitive
    ("exjetty", "Example Jetty"),
    ("SB", "Sample Bay"),
    ("sample", "Sample Bay"),             # prefix close enough
    ("bay", None),                          # too short/ambiguous
    ("Sampel Bay", "Sample Bay"),          # typo -> fuzzy
    ("example jety", "Example Jetty"),
    ("the jety", "Example Jetty"),
    ("Nowhere Point", None),
    ("", None),
])
def test_find_spot(seeded, query, expected):
    spot = db.find_spot(query, seeded)
    assert (spot.name if spot else None) == expected


def test_resolve_spots_multi_value_cell(seeded):
    spots, unmatched = db.resolve_spots("ex-jetty, SB, Nowhere, the jetty", seeded)
    assert [s.name for s in spots] == ["Example Jetty", "Sample Bay"]
    assert unmatched == ["Nowhere"]


def test_spot_crud(db_path):
    sid = db.upsert_spot(Spot(name="Test Pier 7", aliases=["tp7"], type="surf"), db_path)
    db.add_spot_alias(sid, "Pier Seven", db_path)
    assert db.find_spot("pier seven", db_path).id == sid
    assert db.get_spot(sid, db_path).aliases == ["tp7", "Pier Seven"]
    # invalid enum values are stored as NULL rather than failing the load
    db.upsert_spot(Spot(name="Test Pier 7", type="pier"), db_path)
    assert db.get_spot(sid, db_path).type is None
    assert db.delete_spot(sid, db_path)
    assert db.find_spot("tp7", db_path) is None
