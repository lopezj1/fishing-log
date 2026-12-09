"""Tests for pipeline.fetch_env parsing and endpoint selection (no network)."""

from datetime import datetime, timedelta, timezone

import pytest

from pipeline import derive_metrics, fetch_env

UTC = timezone.utc

# Recorded 2026-12-01 from NOAA CO-OPS, a NOAA CO-OPS station,
# product=predictions, interval=hilo, units=metric, time_zone=GMT.
NOAA_SANDY_HOOK_METRIC = {
    "predictions": [
        {"t": "2026-11-29 04:10", "v": "1.409", "type": "H"},
        {"t": "2026-11-29 10:03", "v": "0.05", "type": "L"},
        {"t": "2026-11-29 16:25", "v": "1.617", "type": "H"},
        {"t": "2026-11-29 22:58", "v": "-0.032", "type": "L"},
    ]
}
# Same request with units=english, for reference: 4.624 ft == 1.409 m.
NOAA_SANDY_HOOK_ENGLISH_FIRST_V = "4.624"

# Recorded: NOAA's response for an invalid station (HTTP 200).
NOAA_INVALID_STATION = {
    "error": {"message": " The station is not a valid station or there is system error."}
}


# ---------------------------------------------------------------------------
# NOAA tides (#4)
# ---------------------------------------------------------------------------

def test_parse_noaa_hilo_heights_are_metres_without_conversion():
    events = fetch_env.parse_noaa_hilo(NOAA_SANDY_HOOK_METRIC)
    assert [e["height_m"] for e in events] == [1.409, 0.05, 1.617, -0.032]
    assert [e["type"] for e in events] == ["H", "L", "H", "L"]
    assert events[0]["time"] == datetime(2026, 11, 29, 4, 10, tzinfo=UTC)
    # Sanity check the recorded pair: metric value matches the feet value.
    assert float(NOAA_SANDY_HOOK_ENGLISH_FIRST_V) * 0.3048 == pytest.approx(1.409, abs=1e-3)


@pytest.mark.parametrize(
    "raw, expected",
    [("H", "H"), ("L", "L"), ("HH", "H"), ("LL", "L"), ("h", "H"), (" ll ", "L"),
     ("", None), (None, None), ("X", None)],
)
def test_normalize_tide_type(raw, expected):
    assert fetch_env.normalize_tide_type(raw) == expected


def test_parse_noaa_hilo_normalizes_mixed_types_and_skips_bad_rows():
    data = {
        "predictions": [
            {"t": "2026-11-29 04:30", "v": "-0.301", "type": "LL"},
            {"t": "2026-11-29 12:03", "v": "1.527", "type": "HH"},
            {"t": "2026-11-29 16:49", "v": "", "type": "L"},       # bad height
            {"t": "2026-11-29 22:32", "v": "1.722", "type": "?"},  # unknown type
            {"t": "not a time", "v": "1.0", "type": "H"},           # bad time
        ]
    }
    events = fetch_env.parse_noaa_hilo(data)
    assert [(e["type"], e["height_m"]) for e in events] == [("L", -0.301), ("H", 1.527)]


def test_parsed_tides_feed_tide_phase():
    events = fetch_env.parse_noaa_hilo(NOAA_SANDY_HOOK_METRIC)
    # Between the 10:03 low and 16:25 high the tide is rising.
    phase, mins_high, mins_low = derive_metrics.tide_phase(
        events, datetime(2026, 11, 29, 13, 0, tzinfo=UTC)
    )
    assert phase == "rising"
    assert mins_high == 205
    assert mins_low == 598


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def test_fetch_tides_noaa_requests_metric(monkeypatch):
    calls = []

    def fake_get(url, params, timeout):
        calls.append(params)
        return _FakeResp(NOAA_SANDY_HOOK_METRIC)

    monkeypatch.setattr(fetch_env.requests, "get", fake_get)
    start = datetime(2026, 11, 29, 11, 0, tzinfo=UTC)
    events = fetch_env.fetch_tides_noaa("9999999", start, start + timedelta(hours=4))
    assert calls[0]["units"] == "metric"
    assert events[0]["height_m"] == 1.409


def test_fetch_tides_noaa_error_body_returns_empty(monkeypatch):
    monkeypatch.setattr(
        fetch_env.requests, "get", lambda url, params, timeout: _FakeResp(NOAA_INVALID_STATION)
    )
    start = datetime(2026, 11, 29, 11, 0, tzinfo=UTC)
    assert fetch_env.fetch_tides_noaa("0000000", start, start + timedelta(hours=4)) == []


# ---------------------------------------------------------------------------
# Open-Meteo weather endpoint selection (#5)
# ---------------------------------------------------------------------------

NOW = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    "age, expected",
    [
        (timedelta(hours=2), fetch_env.HISTORICAL_FORECAST_URL),
        (timedelta(days=3), fetch_env.HISTORICAL_FORECAST_URL),
        (timedelta(days=6, hours=23), fetch_env.HISTORICAL_FORECAST_URL),
        (timedelta(days=7), fetch_env.ARCHIVE_URL),
        (timedelta(days=400), fetch_env.ARCHIVE_URL),
    ],
)
def test_weather_endpoint_by_trip_age(age, expected):
    assert fetch_env.weather_endpoint(NOW - age, now=NOW) == expected


def test_weather_endpoint_accepts_naive_datetimes():
    end = (NOW - timedelta(days=1)).replace(tzinfo=None)
    assert fetch_env.weather_endpoint(end, now=NOW) == fetch_env.HISTORICAL_FORECAST_URL


def test_weather_params_cover_72_hours_before_start():
    start = datetime(2026, 11, 30, 1, 0, tzinfo=UTC)
    params = fetch_env.weather_params(40.0, -74.0, start, start + timedelta(hours=4))
    assert params["start_date"] == "2026-11-27"           # 72 h lookback for rain
    assert params["end_date"] == "2026-11-30"
    assert params["timezone"] == "UTC"
    assert params["wind_speed_unit"] == "ms"


def _hourly(day: str, temp):
    times = [f"{day}T{h:02d}:00" for h in range(24)]
    return {"hourly": {"time": times, "temperature_2m": [temp] * 24}}


def test_fetch_weather_recent_trip_uses_historical_forecast(monkeypatch):
    urls = []

    def fake_get(url, params, timeout):
        urls.append(url)
        return _FakeResp(_hourly("2026-11-30", 12.4))

    monkeypatch.setattr(fetch_env.requests, "get", fake_get)
    start = datetime(2026, 11, 30, 11, 0, tzinfo=UTC)
    data = fetch_env.fetch_weather(40.0, -74.0, start, start + timedelta(hours=4), now=NOW)
    assert urls == [fetch_env.HISTORICAL_FORECAST_URL]
    assert data["hourly"]["temperature_2m"][12] == 12.4


def test_fetch_weather_old_trip_uses_archive(monkeypatch):
    urls = []

    def fake_get(url, params, timeout):
        urls.append(url)
        return _FakeResp(_hourly("2026-10-01", 15.0))

    monkeypatch.setattr(fetch_env.requests, "get", fake_get)
    start = datetime(2026, 10, 1, 11, 0, tzinfo=UTC)
    fetch_env.fetch_weather(40.0, -74.0, start, start + timedelta(hours=4), now=NOW)
    assert urls == [fetch_env.ARCHIVE_URL]


def test_fetch_weather_falls_back_when_archive_window_is_null(monkeypatch):
    urls = []

    def fake_get(url, params, timeout):
        urls.append(url)
        if url == fetch_env.ARCHIVE_URL:
            return _FakeResp(_hourly("2026-11-20", None))
        return _FakeResp(_hourly("2026-11-20", 9.0))

    monkeypatch.setattr(fetch_env.requests, "get", fake_get)
    start = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)
    data = fetch_env.fetch_weather(40.0, -74.0, start, start + timedelta(hours=4), now=NOW)
    assert urls == [fetch_env.ARCHIVE_URL, fetch_env.HISTORICAL_FORECAST_URL]
    assert data["hourly"]["temperature_2m"][12] == 9.0


def test_has_hourly_values_only_counts_trip_window():
    data = _hourly("2026-11-20", None)
    data["hourly"]["temperature_2m"][2] = 5.0  # outside the window below
    start = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)
    assert not fetch_env._has_hourly_values(data, start, start + timedelta(hours=4))
    assert fetch_env._has_hourly_values(data, start - timedelta(hours=10), start)
    assert not fetch_env._has_hourly_values(None, start, start)
