"""Tests for the shared fixtures, plus offline parsing of recorded API responses."""

import sqlite3
from datetime import date, datetime, timezone

import pytest

import config


def test_tmp_db_is_isolated(tmp_db, tmp_path):
    assert tmp_db.is_relative_to(tmp_path)
    assert config.DB_PATH == tmp_db
    with sqlite3.connect(tmp_db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "trips" in tables


def test_tmp_db_fresh_per_test(tmp_db):
    with sqlite3.connect(tmp_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 0


def test_load_fixture(load_fixture):
    data = load_fixture("noaa_tides_hilo")
    assert {p["type"] for p in data["predictions"]} == {"H", "L"}
    assert load_fixture("noaa_tides_hilo.json") == data


def test_mock_requests_get_rejects_unmapped_urls(mock_requests_get):
    import requests

    mock_requests_get({})
    with pytest.raises(pytest.fail.Exception):
        requests.get("https://example.com")


# ---------------------------------------------------------------------------
# Offline tests against recorded responses
# ---------------------------------------------------------------------------

def test_local_sun_times_match_recorded_sunrise_sunset_response(load_fixture):
    """ephem's sunrise/noon/sunset agree with the recorded sunrise-sunset.org
    response (which fetch_env used before going local) to within a minute."""
    from pipeline import derive_metrics

    results = load_fixture("sunrise_sunset")["results"]
    local = derive_metrics.sun_times(37.0, -76.3, date(2024, 6, 15), "America/New_York")
    for key in ("sunrise", "solar_noon", "sunset"):
        recorded = datetime.fromisoformat(results[key])
        assert abs(local[key] - recorded).total_seconds() < 60, key
    assert local["sunset"] > local["solar_noon"] > local["sunrise"]
    assert local["sunrise"].tzinfo == timezone.utc


def test_fetch_tides_noaa_offline_events(mock_requests_get):
    from pipeline import fetch_env

    mock_requests_get({"tidesandcurrents.noaa.gov": "noaa_tides_hilo"})
    events = fetch_env.fetch_tides_noaa(
        "8638610",
        datetime(2024, 6, 15, 10, tzinfo=timezone.utc),
        datetime(2024, 6, 15, 14, tzinfo=timezone.utc),
    )
    assert [(e["time"].hour, e["type"]) for e in events] == [(2, "L"), (8, "H"), (14, "L"), (21, "H")]
    assert all(e["time"].tzinfo == timezone.utc for e in events)


def test_fetch_tides_noaa_heights_in_metres(mock_requests_get, load_fixture):
    from pipeline import fetch_env

    mock_requests_get({"tidesandcurrents.noaa.gov": "noaa_tides_hilo"})
    events = fetch_env.fetch_tides_noaa(
        "8638610",
        datetime(2024, 6, 15, 10, tzinfo=timezone.utc),
        datetime(2024, 6, 15, 14, tzinfo=timezone.utc),
    )
    recorded = [float(p["v"]) for p in load_fixture("noaa_tides_hilo")["predictions"]]
    assert [e["height_m"] for e in events] == pytest.approx(recorded)
