import json

import pytest

from pipeline import db
from pipeline.models import Spot

SEED = [
    {
        "name": "Sandy Hook Rip", "aliases": ["sh-rip", "SH Rip", "the rip"],
        "lat": 40.47, "lon": -74.01, "type": "surf", "region": "Sandy Hook",
        "noaa_tide_station": "8531680", "noaa_tide_station_name": "Sandy Hook, NJ",
        "ndbc_buoy": "44065", "usgs_gauge": None, "confidence": "high",
        "notes": "north end",
    },
    {
        "name": "Raritan Bay", "aliases": ["rb"], "lat": 40.48, "lon": -74.18,
        "type": "boat", "region": "Raritan Bay", "noaa_tide_station": "8531545",
        "noaa_tide_station_name": "Great Kills Harbor", "ndbc_buoy": None,
        "usgs_gauge": "01407600", "confidence": "Medium", "notes": None,
    },
]


@pytest.fixture
def seeded(db_path, tmp_path):
    seed = tmp_path / "spots.json"
    seed.write_text(json.dumps(SEED))
    assert db.load_spots(seed, db_path) == 2
    return db_path


def test_load_spots_columns_and_aliases(seeded):
    spot = db.find_spot("Sandy Hook Rip", seeded)
    assert spot.aliases == ["sh-rip", "SH Rip", "the rip"]
    assert (spot.lat, spot.type, spot.ndbc_buoy, spot.confidence) == (40.47, "surf", "44065", "high")
    rb = db.find_spot("Raritan Bay", seeded)
    assert rb.confidence == "medium"  # normalized
    assert rb.usgs_gauge == "01407600"


def test_load_spots_is_idempotent_and_updates(seeded, tmp_path):
    changed = [dict(SEED[0], aliases=["shr"], notes="updated")]
    seed = tmp_path / "s2.json"
    seed.write_text(json.dumps(changed))
    db.load_spots(seed, seeded)
    spots = db.list_spots(seeded)
    assert len(spots) == 2
    sh = db.find_spot("sandy hook rip", seeded)
    assert sh.notes == "updated" and sh.aliases == ["shr"]


def test_load_spots_missing_file_is_skipped(db_path, tmp_path, capsys):
    assert db.load_spots(tmp_path / "nope.json", db_path) == 0
    assert "not found" in capsys.readouterr().out


@pytest.mark.parametrize("query, expected", [
    ("sh-rip", "Sandy Hook Rip"),
    ("SH-RIP", "Sandy Hook Rip"),
    ("  sh rip ", "Sandy Hook Rip"),       # punctuation/space-insensitive
    ("shrip", "Sandy Hook Rip"),
    ("RB", "Raritan Bay"),
    ("raritan", "Raritan Bay"),             # prefix close enough
    ("rip", None),                          # too short/ambiguous
    ("Raritn Bay", "Raritan Bay"),          # typo -> fuzzy
    ("sandy hook rp", "Sandy Hook Rip"),
    ("the ripp", "Sandy Hook Rip"),
    ("Barnegat Inlet", None),
    ("", None),
])
def test_find_spot(seeded, query, expected):
    spot = db.find_spot(query, seeded)
    assert (spot.name if spot else None) == expected


def test_resolve_spots_multi_value_cell(seeded):
    spots, unmatched = db.resolve_spots("sh-rip, RB, Nowhere, the rip", seeded)
    assert [s.name for s in spots] == ["Sandy Hook Rip", "Raritan Bay"]
    assert unmatched == ["Nowhere"]


def test_spot_crud(db_path):
    sid = db.upsert_spot(Spot(name="IBSP A7", aliases=["a7"], type="surf"), db_path)
    db.add_spot_alias(sid, "Island Beach A7", db_path)
    assert db.find_spot("island beach a7", db_path).id == sid
    assert db.get_spot(sid, db_path).aliases == ["a7", "Island Beach A7"]
    # invalid enum values are stored as NULL rather than failing the load
    db.upsert_spot(Spot(name="IBSP A7", type="pier"), db_path)
    assert db.get_spot(sid, db_path).type is None
    assert db.delete_spot(sid, db_path)
    assert db.find_spot("a7", db_path) is None
