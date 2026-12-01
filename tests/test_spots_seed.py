"""Validate seed/spots.json (issue #21 / task #22)."""

import json
from pathlib import Path

import pytest

SEED = Path(__file__).resolve().parent.parent / "seed" / "spots.json"

EXPECTED_KEYS = {
    "name", "aliases", "lat", "lon", "type", "region",
    "noaa_tide_station", "noaa_tide_station_name", "ndbc_buoy",
    "usgs_gauge", "confidence", "notes",
}

# Every raw string seen in the log's Spot column (lowercased).
RAW_SPOTS = [
    "sh-rocks", "rumson bridge", "deal-darlington rd", "arthur kill",
    "arthur kill-armory wall", "naval pier", "naval pier (leonardo)",
    "lb-pullman ave", "sb-public beach", "lb-little m", "sh-rip",
    "sh-plum island", "plum island", "oceanic bridge", "sh-bug light",
    "leonardo", "monmouth beach", "sh-channel", "flynns knoll",
    "raritan reach channel", "raritan bay east reach channel",
    "sh-north beach", "rb", "union beach", "belford", "sh bay", "sh-ocean",
    "atlantic highlands-ocean", "ssp", "ibsp-fence", "lbi",
    "old orchard shoal", "island beach motel", "cliffwood beach",
    "allenhurst jetty", "sebastian inlet north jetty",
    "sebastian inlet north pier",
]


@pytest.fixture(scope="module")
def spots():
    with SEED.open() as f:
        data = json.load(f)
    assert isinstance(data, list) and data
    return data


def test_keys_and_types(spots):
    for s in spots:
        assert set(s) == EXPECTED_KEYS, s.get("name")
        assert isinstance(s["name"], str) and s["name"].strip()
        assert isinstance(s["aliases"], list) and s["aliases"]
        for a in s["aliases"]:
            assert isinstance(a, str) and a == a.lower() and a == a.strip()
        assert isinstance(s["lat"], float) and isinstance(s["lon"], float)
        assert s["type"] in {"surf", "boat", "both"}
        assert isinstance(s["region"], str) and s["region"]
        assert isinstance(s["noaa_tide_station"], str)
        assert s["noaa_tide_station"].isdigit() and len(s["noaa_tide_station"]) == 7
        assert isinstance(s["noaa_tide_station_name"], str) and s["noaa_tide_station_name"]
        assert s["ndbc_buoy"] is None or isinstance(s["ndbc_buoy"], str)
        if s["usgs_gauge"] is not None:
            assert isinstance(s["usgs_gauge"], str) and s["usgs_gauge"].isdigit()
            assert len(s["usgs_gauge"]) >= 8
        assert s["confidence"] in {"high", "medium", "low"}
        assert isinstance(s["notes"], str)


def test_coordinates_in_bounds(spots):
    for s in spots:
        lat, lon = s["lat"], s["lon"]
        if s["region"] == "Florida":
            assert 24.0 < lat < 31.0 and -87.7 < lon < -80.0, s["name"]
        else:
            # NJ / NY Bight coast from LBI up to the Arthur Kill.
            assert 39.4 < lat < 40.7 and -74.4 < lon < -73.8, s["name"]


def test_unique_names(spots):
    names = [s["name"] for s in spots]
    assert len(names) == len(set(names))


def test_no_alias_maps_to_two_spots(spots):
    seen = {}
    for s in spots:
        for a in s["aliases"]:
            assert a not in seen, f"{a!r} in both {seen.get(a)!r} and {s['name']!r}"
            seen[a] = s["name"]


@pytest.mark.parametrize("raw", RAW_SPOTS)
def test_raw_spot_has_alias(spots, raw):
    aliases = {a for s in spots for a in s["aliases"]}
    assert raw in aliases


def test_low_confidence_has_notes(spots):
    for s in spots:
        if s["confidence"] != "high":
            assert len(s["notes"]) > 20, s["name"]
