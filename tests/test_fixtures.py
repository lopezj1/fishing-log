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

def test_fetch_sunrise_offline(mock_requests_get):
    from pipeline import fetch_env

    calls = mock_requests_get({"sunrise-sunset.org": "sunrise_sunset"})
    result = fetch_env.fetch_sunrise(37.0, -76.3, date(2024, 6, 15))

    assert len(calls) == 1
    assert calls[0][1]["date"] == "2024-06-15"
    assert result["sunrise"] == datetime(2024, 6, 15, 9, 45, 3, tzinfo=timezone.utc)
    assert result["solar_noon"] == datetime(2024, 6, 15, 17, 5, 52, tzinfo=timezone.utc)
    assert result["sunset"] == datetime(2024, 6, 16, 0, 26, 41, tzinfo=timezone.utc)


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


@pytest.mark.xfail(
    strict=True,
    reason="Bug in fetch_env.fetch_tides_noaa: requests units=metric (values "
    "already in metres) but then multiplies by 0.3048 as if they were feet.",
)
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
