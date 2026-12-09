"""Enrichment v2 (#36, #37, #39, #40, #45): derivations, fetch_env
coordination, migration 0004 and the log_sheet columns. Offline only.

All spots, trips and catches here are fictional. Tide predictions come from
the recorded NOAA fixture (tests/fixtures/noaa_tides_hilo.json); the station
ids used with it are placeholders.
"""

import argparse
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

from pipeline import db, derive_metrics as dm, fetch_env
from pipeline.models import ConditionSnapshot, EnvironmentalData, Observation, Spot, Trip

UTC = timezone.utc


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


# Recorded hilo fixture (2024-06-15, UTC): L 02:35, H 08:17, L 14:35, H 21:01
EVENTS = [
    {"time": utc(2024, 6, 15, 2, 35), "type": "L", "height_m": 0.19},
    {"time": utc(2024, 6, 15, 8, 17), "type": "H", "height_m": 0.608},
    {"time": utc(2024, 6, 15, 14, 35), "type": "L", "height_m": 0.151},
    {"time": utc(2024, 6, 15, 21, 1), "type": "H", "height_m": 0.713},
]
HIGH = utc(2024, 6, 15, 8, 17)
LOW = utc(2024, 6, 15, 14, 35)


# ---------------------------------------------------------------------------
# Tide stage (#39)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "at, stage",
    [
        (utc(2024, 6, 15, 5, 0), "incoming"),             # after the 02:35 low
        (HIGH - timedelta(minutes=31), "incoming"),
        (HIGH - timedelta(minutes=30), "slack high"),     # window is inclusive
        (HIGH, "slack high"),
        (HIGH + timedelta(minutes=30), "slack high"),
        (HIGH + timedelta(minutes=31), "outgoing"),
        (LOW - timedelta(minutes=31), "outgoing"),
        (LOW - timedelta(minutes=30), "slack low"),
        (LOW + timedelta(minutes=30), "slack low"),
        (LOW + timedelta(minutes=31), "incoming"),
        (utc(2024, 6, 15, 23, 0), "outgoing"),            # after the last high
        (utc(2024, 6, 15, 0, 0), "outgoing"),             # before the first event (a low)
    ],
)
def test_tide_stage_edges(at, stage):
    assert dm.tide_stage(EVENTS, at).stage == stage


def test_slack_window_is_a_named_constant():
    assert dm.SLACK_WINDOW == timedelta(minutes=30)
    at = HIGH + timedelta(minutes=45)
    assert dm.tide_stage(EVENTS, at).stage == "outgoing"
    assert dm.tide_stage(EVENTS, at, slack_window=timedelta(hours=1)).stage == "slack high"


def test_tide_stage_before_first_event_that_is_a_high():
    assert dm.tide_stage(EVENTS[1:], utc(2024, 6, 15, 5, 0)).stage == "incoming"


@pytest.mark.parametrize(
    "at, hours",
    [
        (HIGH, 0.0),
        (HIGH - timedelta(hours=2), -2.0),                  # before the high: negative
        (HIGH + timedelta(hours=1, minutes=30), 1.5),       # after: positive
        (utc(2024, 6, 15, 14, 0), 5.72),                    # 08:17 is nearer than 21:01
        (utc(2024, 6, 15, 15, 0), -6.02),                   # now 21:01 is nearer
        (utc(2024, 6, 15, 18, 0), -3.02),
    ],
)
def test_hours_from_nearest_high_is_signed(at, hours):
    assert dm.tide_stage(EVENTS, at).hours_from_high == pytest.approx(hours, abs=0.01)


def test_tide_stage_without_events_or_highs():
    assert dm.tide_stage([], HIGH) == (None, None)
    lows_only = [e for e in EVENTS if e["type"] == "L"]
    assert dm.tide_stage(lows_only, utc(2024, 6, 15, 10, 0)) == ("incoming", None)


def test_tide_stage_accepts_unsorted_mixed_naive_events():
    mixed = [dict(e) for e in reversed(EVENTS)]
    mixed[0]["time"] = mixed[0]["time"].replace(tzinfo=None)
    naive_at = (HIGH + timedelta(hours=2)).replace(tzinfo=None)
    assert dm.tide_stage(mixed, naive_at) == ("outgoing", 2.0)


def test_tide_fields_for_trip():
    start, end = utc(2024, 6, 15, 10, 0), utc(2024, 6, 15, 14, 15)
    f = fetch_env.tide_fields(EVENTS, start, end, date(2024, 6, 15), "America/New_York")
    assert f["tide_stage_start"] == "outgoing"
    assert f["tide_stage"] == "outgoing"
    assert f["tide_stage_end"] == "slack low"          # 20 min before the 14:35 low
    assert f["hours_from_high_start"] == pytest.approx(1.72, abs=0.01)
    assert f["hours_from_high_end"] == pytest.approx(5.97, abs=0.01)
    assert f["tide_phase"] == "falling"                 # legacy field still filled
    assert f["high_tide_utc"] == HIGH.isoformat()
    # Both highs fall on the local (EDT) date 2024-06-15.
    assert json.loads(f["high_tides_utc"]) == [HIGH.isoformat(), utc(2024, 6, 15, 21, 1).isoformat()]


def test_high_tides_only_on_local_date():
    # In UTC+12 the 21:01Z high is already 2024-06-16 locally.
    f = fetch_env.tide_fields(EVENTS, utc(2024, 6, 15, 0, 0), utc(2024, 6, 15, 3, 0),
                              date(2024, 6, 15), "Pacific/Auckland")
    assert json.loads(f["high_tides_utc"]) == [HIGH.isoformat()]


def test_observation_tide_stages_only_inside_prediction_range():
    obs = [(1, "2024-06-15T08:30:00+00:00"), (2, "2024-06-15T11:00:00Z"),
           (3, "2024-06-14T12:00:00+00:00"), (4, "not a time")]
    assert fetch_env.observation_tide_stages(EVENTS, obs) == {1: "slack high", 2: "outgoing"}
    assert fetch_env.observation_tide_stages([], obs) == {}


def test_fetch_tides_window_is_padded(mock_requests_get):
    calls = mock_requests_get({"tidesandcurrents.noaa.gov": "noaa_tides_hilo"})
    fetch_env.fetch_tides_noaa("0000001", utc(2024, 6, 15, 4, 0), utc(2024, 6, 16, 4, 0))
    params = calls[0][1]
    assert params["begin_date"] == "20240614 15:00"
    assert params["end_date"] == "20240616 17:00"


def test_fetch_station_name(mock_requests_get):
    mock_requests_get({"mdapi": {"stations": [{"name": "Example Point", "state": "ZZ"}]}})
    assert fetch_env.fetch_station_name("0000001") == "Example Point, ZZ"
    mock_requests_get({"mdapi": {"stations": []}})
    assert fetch_env.fetch_station_name("0000001") is None


# ---------------------------------------------------------------------------
# Weather condition, gust and snapshots (#36, #37)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "code, label",
    [(0, "Clear"), (2, "Partly cloudy"), (3, "Overcast"), (45, "Fog"),
     (61, "Light rain"), (65.0, "Heavy rain"), (81, "Showers"), (95, "Thunderstorm"),
     (99, "Thunderstorm with heavy hail"), (4, None), (None, None)],
)
def test_weather_condition(code, label):
    assert dm.weather_condition(code) == label


def test_every_wmo_code_has_a_label():
    for code in (0, 1, 2, 3, 45, 48, 51, 53, 55, 56, 57, 61, 63, 65, 66, 67,
                 71, 73, 75, 77, 80, 81, 82, 85, 86, 95, 96, 99):
        assert dm.weather_condition(code)


def test_dominant_weather_code_is_most_severe():
    assert dm.dominant_weather_code([1, 3, None, 61, 2]) == 61
    assert dm.dominant_weather_code([None]) is None


@pytest.mark.parametrize(
    "dirs, expected",
    [([350, 10], 0.0), ([90, 90, 90], 90.0), ([180, 270], 225.0), ([None, 45], 45.0)],
)
def test_circular_mean(dirs, expected):
    got = dm.circular_mean_deg(dirs)
    assert min(abs(got - expected), 360 - abs(got - expected)) < 1e-6


def test_circular_mean_empty_or_cancelling():
    assert dm.circular_mean_deg([]) is None
    assert dm.circular_mean_deg([0, 180]) is None


def _weather_payload(day="2024-06-15"):
    """Synthetic Open-Meteo hourly response for one UTC day."""
    times = [f"{day}T{h:02d}:00" for h in range(24)]
    return {"hourly": {
        "time": times,
        "wind_speed_10m": [float(h % 6) for h in range(24)],
        "wind_direction_10m": [350 if h % 2 else 10 for h in range(24)],
        "wind_gusts_10m": [5.0 + h * 0.5 for h in range(24)],
        "temperature_2m": [20.0] * 24,
        "pressure_msl": [1010.0 + h for h in range(24)],
        "cloudcover": [50] * 24,
        "precipitation": [0.0] * 24,
        "weather_code": [61 if h == 12 else 2 for h in range(24)],
    }}


def _marine_payload(day="2024-06-15"):
    times = [f"{day}T{h:02d}:00" for h in range(24)]
    return {"hourly": {"time": times,
                       "sea_surface_temperature": [21.0 + h * 0.1 for h in range(24)],
                       "wave_height": [0.5] * 24}}


def test_summarize_weather_gust_condition_and_wind_direction():
    start, end = utc(2024, 6, 15, 10, 0), utc(2024, 6, 15, 14, 0)
    out = fetch_env.summarize_weather(_weather_payload(), start, end)
    assert out["wind_gust_mps"] == 12.0                  # max over 10:00-14:00
    assert out["weather_code"] == 61
    assert out["weather_condition"] == "Light rain"
    assert out["wind_cardinal"] == "N"                   # 350/10 average to 0, not 180
    assert out["wind_direction_deg"] <= 5 or out["wind_direction_deg"] >= 355
    assert out["pressure_msl_hpa"] == 1022.0             # midpoint 12:00
    assert out["pressure_3h_before"] == 1017.0
    assert out["pressure_trend"] == "rising"
    assert out["cloudcover_pct"] == 50


def test_build_snapshots_cover_trip_window_hourly():
    start, end = utc(2024, 6, 15, 10, 20), utc(2024, 6, 15, 13, 40)
    snaps = fetch_env.build_snapshots(7, _weather_payload(), _marine_payload(), start, end)
    assert [s.ts for s in snaps] == [utc(2024, 6, 15, h).isoformat() for h in range(10, 15)]
    s = snaps[2]                                         # 12:00
    assert (s.trip_id, s.wind_gust_mps, s.weather_code, s.pressure_msl_hpa) == (7, 11.0, 61, 1022.0)
    assert s.water_temp_c == pytest.approx(22.2) and s.wave_height_m == 0.5
    assert isinstance(s.wind_direction_deg, int)


def test_build_snapshots_without_marine():
    start, end = utc(2024, 6, 15, 10, 0), utc(2024, 6, 15, 11, 0)
    snaps = fetch_env.build_snapshots(1, _weather_payload(), None, start, end)
    assert len(snaps) == 2 and snaps[0].water_temp_c is None
    assert fetch_env.build_snapshots(1, None, None, start, end) == []


def test_build_snapshots_keeps_previous_values_of_failed_source():
    start, end = utc(2024, 6, 15, 10, 0), utc(2024, 6, 15, 11, 0)
    previous = fetch_env.build_snapshots(1, _weather_payload(), _marine_payload(), start, end)
    # Weather failed this time; marine succeeded with new values.
    marine = _marine_payload()
    marine["hourly"]["wave_height"] = [1.5] * 24
    snaps = fetch_env.build_snapshots(1, None, marine, start, end, previous)
    assert [s.wind_gust_mps for s in snaps] == [10.0, 10.5]
    assert [s.wave_height_m for s in snaps] == [1.5, 1.5]


def test_weather_request_includes_gust_and_code():
    params = fetch_env.weather_params(37.0, -76.3, utc(2024, 6, 15, 10), utc(2024, 6, 15, 23, 30))
    assert "wind_gusts_10m" in params["hourly"] and "weather_code" in params["hourly"]
    assert params["end_date"] == "2024-06-16"            # the hour after end is included


def test_conditions_at(db_path):
    tid = db.insert_trip(Trip(trip_date="2024-06-15"), db_path=db_path)
    db.replace_condition_snapshots(tid, [
        ConditionSnapshot(trip_id=tid, ts=utc(2024, 6, 15, h).isoformat(), air_temp_c=float(h))
        for h in (10, 11, 12)
    ], db_path)
    assert db.conditions_at(tid, "2024-06-15T11:20:00+00:00", db_path).air_temp_c == 11.0
    assert db.conditions_at(tid, utc(2024, 6, 15, 11, 40), db_path).air_temp_c == 12.0
    assert db.conditions_at(tid, datetime(2024, 6, 15, 10, 5), db_path).air_temp_c == 10.0
    # EDT input is converted to UTC first: 08:00-04:00 == 12:00Z
    assert db.conditions_at(tid, "2024-06-15T08:00:00-04:00", db_path).air_temp_c == 12.0
    assert db.conditions_at(tid, utc(2024, 6, 15, 16, 0), db_path) is None
    # replace, not append
    db.replace_condition_snapshots(tid, [], db_path)
    assert db.get_condition_snapshots(tid, db_path) == []


# ---------------------------------------------------------------------------
# Astronomy (#45)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "at, name, pct",
    [
        (utc(2024, 1, 11, 11, 57), "New Moon", 0),
        (utc(2024, 1, 14, 12, 0), "Waxing Crescent", None),
        (utc(2024, 1, 18, 3, 53), "First Quarter", 50),
        (utc(2024, 1, 21, 12, 0), "Waxing Gibbous", None),
        (utc(2024, 1, 25, 17, 54), "Full Moon", 100),
        (utc(2024, 1, 29, 12, 0), "Waning Gibbous", None),
        (utc(2024, 2, 2, 23, 18), "Last Quarter", 50),
        (utc(2024, 2, 6, 12, 0), "Waning Crescent", None),
    ],
)
def test_moon_info(at, name, pct):
    illum, phase = dm.moon_info(at)
    assert phase == name
    assert 0 <= illum <= 100
    if pct is not None:
        assert illum == pytest.approx(pct, abs=1.0)


def test_sun_times_local_day_and_polar_cases():
    # Fictional point on the US East Coast: the local date's events, in UTC.
    t = dm.sun_times(37.0, -76.3, date(2024, 12, 21), "America/New_York")
    assert t["sunrise"].date() == date(2024, 12, 21)
    assert t["sunrise"] < t["solar_noon"] < t["sunset"]
    # Polar day / polar night: no sunrise or sunset, but solar noon exists.
    for d in (date(2024, 6, 21), date(2024, 12, 21)):
        polar = dm.sun_times(78.2, 15.6, d, "Arctic/Longyearbyen")
        assert polar["sunrise"] is None and polar["sunset"] is None
        assert polar["solar_noon"] is not None


@pytest.mark.parametrize(
    "d, lat, expected",
    [(date(2024, 12, 1), 37.0, "Winter"), (date(2024, 2, 29), 37.0, "Winter"),
     (date(2024, 3, 1), 37.0, "Spring"), (date(2024, 6, 15), 37.0, "Summer"),
     (date(2024, 11, 30), 37.0, "Fall"), (date(2024, 6, 15), None, "Summer"),
     (date(2024, 6, 15), -33.9, "Winter"), (date(2024, 10, 1), -33.9, "Spring")],
)
def test_season(d, lat, expected):
    assert dm.season(d, lat) == expected


def test_astronomy_fields_without_station_or_api():
    start, end = utc(2024, 6, 15, 10, 0), utc(2024, 6, 15, 14, 0)
    f = fetch_env.astronomy_fields(37.0, -76.3, date(2024, 6, 15), "America/New_York", start, end)
    assert f["sunrise_utc"].startswith("2024-06-15T09:45")
    assert f["trip_sun_phase"] == "morning"              # midpoint 12:00Z, noon 17:05Z
    assert f["season"] == "Summer"
    assert f["moon_phase_name"] in dm.MOON_PHASES
    assert f["tide_type"] in ("spring", "neap")


# ---------------------------------------------------------------------------
# enrich_trip end to end (mocked HTTP)
# ---------------------------------------------------------------------------

def _routes(**overrides):
    routes = {
        "mdapi": {"stations": [{"name": "Placeholder Station", "state": "ZZ"}]},
        "tidesandcurrents.noaa.gov": "noaa_tides_hilo",
        "marine-api.open-meteo.com": _marine_payload(),
        "open-meteo.com": _weather_payload(),
    }
    routes.update(overrides)
    return routes


def _spot_trip(db_path, station_name="Example Harbor", **trip_kwargs):
    spot = db.upsert_spot(Spot(name="Test Pier", lat=37.0, lon=-76.3, type="surf",
                               noaa_tide_station="0000001",
                               noaa_tide_station_name=station_name), db_path)
    kwargs = dict(trip_date="2024-06-15", start_local="2024-06-15T06:00",
                  end_local="2024-06-15T10:15", tz="America/New_York", trip_type="surf")
    kwargs.update(trip_kwargs)
    return db.insert_trip(Trip(**kwargs), spot_ids=[spot], db_path=db_path)


NOW = utc(2026, 1, 1)


def test_enrich_trip_fills_everything(db_path, mock_requests_get):
    tid = _spot_trip(db_path)
    db.insert_observation(Observation(trip_id=tid, species="Fish A",
                                      observed_at="2024-06-15T08:30:00+00:00"), db_path)
    db.insert_observation(Observation(trip_id=tid, species="Fish B"), db_path)
    db.insert_observation(Observation(trip_id=tid, species="Fish C", tide_stage="reported",
                                      observed_at="2024-06-15T11:00:00+00:00"), db_path)
    calls = mock_requests_get(_routes())

    assert fetch_env.enrich_trip(tid, db_path, now=NOW)

    urls = [u for u, _ in calls]
    assert not any("sunrise-sunset" in u for u in urls)
    assert not any("/stations/" in u for u in urls)      # name known from the spot
    env = db.get_env(tid, db_path)
    assert env["wind_gust_mps"] == 12.0
    assert (env["weather_code"], env["weather_condition"]) == (61, "Light rain")
    assert (env["tide_stage_start"], env["tide_stage"], env["tide_stage_end"]) == (
        "outgoing", "outgoing", "slack low")
    assert env["hours_from_high_start"] == pytest.approx(1.72, abs=0.01)
    assert env["tide_station_id"] == "0000001"
    assert env["tide_station_name"] == "Example Harbor"
    assert env["high_tide_utc"] == HIGH.isoformat()
    assert len(json.loads(env["high_tides_utc"])) == 2
    assert env["sunrise_utc"].startswith("2024-06-15T09:45")
    assert env["moon_phase_name"] in dm.MOON_PHASES and env["moon_illumination_pct"] > 0
    assert env["season"] == "Summer"
    assert env["water_temp_c"] is not None

    snaps = db.get_condition_snapshots(tid, db_path)
    assert snaps[0].ts == utc(2024, 6, 15, 10).isoformat()
    assert snaps[-1].ts == utc(2024, 6, 15, 15).isoformat()  # ceil of 14:15
    assert snaps[0].water_temp_c is not None

    stages = {o.species: o.tide_stage for o in db.get_observations(tid, db_path=db_path)}
    assert stages == {"Fish A": "slack high", "Fish B": None, "Fish C": "reported"}

    row = db.log_sheet(db_path)[0]
    assert row["Sunrise"] == "05:45" and row["Sunset"] == "20:26"
    assert row["Moon Phase (%)"] == round(env["moon_illumination_pct"])
    assert row["Season"] == "Summer"
    assert row["Condition"] == "Light rain"
    assert row["Wind Gust"] == pytest.approx(26.8)
    assert row["Tide"] == "outgoing"
    assert row["High Tide Time"] == "04:17"
    assert row["High Tide Location"] == "Example Harbor"


def test_enrich_trip_fetches_station_name_when_unknown(db_path, mock_requests_get):
    tid = _spot_trip(db_path, station_name=None)
    calls = mock_requests_get(_routes())
    assert fetch_env.enrich_trip(tid, db_path, now=NOW)
    assert any("/stations/" in u for u, _ in calls)
    assert db.get_env(tid, db_path)["tide_station_name"] == "Placeholder Station, ZZ"
    assert db.log_sheet(db_path)[0]["High Tide Location"] == "Placeholder Station, ZZ"


def test_enrich_trip_without_station_still_computes_astronomy(db_path, mock_requests_get):
    tid = db.insert_trip(Trip(trip_date="2024-06-15", lat=37.0, lon=-76.3,
                              start_local="2024-06-15T06:00", end_local="2024-06-15T10:00",
                              tz="America/New_York"), db_path=db_path)
    calls = mock_requests_get(_routes())
    assert fetch_env.enrich_trip(tid, db_path, now=NOW)
    assert not any(p.get("product") == "predictions" for _, p in calls)
    env = db.get_env(tid, db_path)
    assert env["tide_stage"] is None and env["sunrise_utc"] is not None


def test_enrich_trip_rejects_trip_without_location_or_times(db_path, mock_requests_get):
    mock_requests_get({})
    tid = db.insert_trip(Trip(trip_date="2024-06-15"), db_path=db_path)
    assert fetch_env.enrich_trip(tid, db_path) is False
    assert fetch_env.enrich_trip(9999, db_path) is False


def test_refresh_keeps_values_of_a_failed_source(db_path, mock_requests_get, monkeypatch):
    tid = _spot_trip(db_path)
    mock_requests_get(_routes())
    fetch_env.enrich_trip(tid, db_path, now=NOW)
    n_snaps = len(db.get_condition_snapshots(tid, db_path))

    monkeypatch.setattr(fetch_env, "fetch_weather", lambda *a, **k: None)
    monkeypatch.setattr(fetch_env, "fetch_marine", lambda *a, **k: None)
    mock_requests_get(_routes(**{"tidesandcurrents.noaa.gov": {"error": {"message": "down"}}}))
    assert fetch_env.enrich_trip(tid, db_path, now=NOW)
    env = db.get_env(tid, db_path)
    assert env["wind_gust_mps"] == 12.0 and env["weather_condition"] == "Light rain"
    assert env["tide_stage_end"] == "slack low" and env["water_temp_c"] is not None
    assert len(db.get_condition_snapshots(tid, db_path)) == n_snaps


def test_get_trips_missing_env_refresh(db_path):
    tid = _spot_trip(db_path)
    assert [t["id"] for t in db.get_trips_missing_env(db_path)] == [tid]
    db.upsert_env(EnvironmentalData(trip_id=tid), db_path)
    assert db.get_trips_missing_env(db_path) == []
    assert [t["id"] for t in db.get_trips_missing_env(db_path, refresh=True)] == [tid]


def test_cli_enrich_all_refresh(db_path, monkeypatch):
    import cli

    tid = _spot_trip(db_path)
    db.upsert_env(EnvironmentalData(trip_id=tid), db_path)
    seen = []
    monkeypatch.setattr(fetch_env, "enrich_trip", lambda trip_id: seen.append(trip_id) or True)
    cli.cmd_enrich(argparse.Namespace(all=True, refresh=False, trip_id=None))
    assert seen == []
    cli.cmd_enrich(argparse.Namespace(all=True, refresh=True, trip_id=None))
    assert seen == [tid]
    cli.cmd_enrich(argparse.Namespace(all=False, refresh=False, trip_id=tid))
    assert seen == [tid, tid]


# ---------------------------------------------------------------------------
# Migration 0004 and log_sheet
# ---------------------------------------------------------------------------

def test_migration_0004_from_v3(tmp_path, monkeypatch):
    path = tmp_path / "v3.db"
    v3_dir = tmp_path / "v3_migrations"
    v3_dir.mkdir()
    for version, p in db.list_migrations():
        if version <= 3:
            (v3_dir / p.name).write_text(p.read_text())
    real_dir = db.MIGRATIONS_DIR
    monkeypatch.setattr(db, "MIGRATIONS_DIR", v3_dir)
    assert db.migrate(path) == (0, 3)

    # A v3 trip enriched by the old fetch_env (tide_phase only).
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO trips (id, trip_date, start_local, end_local) "
                 "VALUES (1, '2024-06-15', '2024-06-15T06:00:00-04:00', "
                 "'2024-06-15T09:00:00-04:00')")
    conn.execute("INSERT INTO environmental_data (trip_id, tide_phase, weather_category) "
                 "VALUES (1, 'rising', 'sunny')")
    conn.commit()
    conn.close()

    monkeypatch.setattr(db, "MIGRATIONS_DIR", real_dir)
    assert db.migrate(path)[0] == 3
    assert db.schema_version(path) >= 4
    with db.connect(path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(environmental_data)")}
        assert {"weather_code", "weather_condition", "tide_stage", "tide_stage_start",
                "tide_stage_end", "hours_from_high", "hours_from_high_start",
                "hours_from_high_end", "high_tides_utc", "tide_station_name",
                "moon_phase_name", "season"} <= cols
        snap_cols = {r[1] for r in conn.execute("PRAGMA table_info(condition_snapshots)")}
        assert {"trip_id", "ts", "wind_gust_mps", "weather_code", "wave_height_m",
                "water_temp_c"} <= snap_cols
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE environmental_data SET high_tides_utc='not json'")
    # Old rows still show through the rebuilt views.
    row = db.log_sheet(path)[0]
    assert row["Tide"] == "rising" and row["Condition"] == "sunny"
    assert db.effective_conditions(1, path)["tide"] == ("rising", "api")


def test_log_sheet_season_precedence(db_path):
    t1 = db.insert_trip(Trip(trip_date="2024-06-15"), db_path=db_path)
    t2 = db.insert_trip(Trip(trip_date="2024-06-16", season="Late Spring"), db_path=db_path)
    t3 = db.insert_trip(Trip(trip_date="2024-06-17"), db_path=db_path)
    db.upsert_env(EnvironmentalData(trip_id=t1, season="Winter"), db_path)  # southern spot
    db.upsert_env(EnvironmentalData(trip_id=t2, season="Winter"), db_path)
    seasons = {r["Date"]: r["Season"] for r in db.log_sheet(db_path)}
    assert seasons == {"2024-06-15": "Winter", "2024-06-16": "Late Spring",
                       "2024-06-17": "Summer"}
    assert t3


def test_effective_conditions_prefer_new_columns(db_path):
    tid = db.insert_trip(Trip(trip_date="2024-06-15"), db_path=db_path)
    db.upsert_env(EnvironmentalData(trip_id=tid, tide_phase="falling", tide_stage="slack low",
                                    weather_category="rain", weather_condition="Showers",
                                    wind_gust_mps=10.0), db_path)
    eff = db.effective_conditions(tid, db_path)
    assert eff["tide"] == ("slack low", "api")
    assert eff["condition"] == ("Showers", "api")
    assert eff["wind_gust_mph"] == (22.4, "api")
    with db.connect(db_path) as conn:
        view = dict(conn.execute("SELECT * FROM trip_conditions WHERE trip_id=?",
                                 (tid,)).fetchone())
    assert {k: v.value for k, v in eff.items()} == {k: view[k] for k in eff}
