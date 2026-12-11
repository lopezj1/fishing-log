"""Attaching FIT activities to existing trips by time window (#67).

All data is synthetic: decoded-FIT dicts built in code (no .fit files, no
Garmin access) and fictional spots from capture_stubs.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

import config
from capture_stubs import TZ, report, seed_spots
from pipeline import capture, db
from pipeline.capture import RawMessage
from pipeline.ingest_fit import FitActivity, fill_values, ingest_messages, match_trip
from pipeline.models import Trip

SENT = "2026-06-07T01:45:00+00:00"
# report(): 2026-06-06 19:00-21:30 America/New_York = 23:00Z-01:30Z.
TRIP_START = datetime(2026, 6, 6, 23, 0, tzinfo=timezone.utc)


def _semicircles(deg: float) -> int:
    return round(deg * 2**31 / 180)


def fit_messages(start: datetime, minutes: float = 170, lat: float = 10.51,
                 lon: float = -20.50, serial: int = 1234) -> dict:
    """A decoded FIT activity (Decoder.read() shape) with a 3-point track."""
    return {
        "file_id_mesgs": [{"manufacturer": "garmin", "serial_number": serial,
                           "time_created": start}],
        "session_mesgs": [{"start_time": start, "total_elapsed_time": minutes * 60}],
        "record_mesgs": [
            {"timestamp": start + timedelta(minutes=i), "position_lat": _semicircles(lat + d),
             "position_long": _semicircles(lon), "speed": 0.5}
            for i, d in enumerate((-0.001, 0.0, 0.001))
        ],
    }


def rows(db_path, sql, *params):
    with db.connect(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params)]


def n_trips(db_path) -> int:
    return rows(db_path, "SELECT COUNT(*) AS n FROM trips")[0]["n"]


def n_points(db_path, trip_id) -> int:
    return rows(db_path, "SELECT COUNT(*) AS n FROM gps_track WHERE trip_id=?", trip_id)[0]["n"]


@pytest.fixture
def spots(db_path, monkeypatch):
    monkeypatch.setattr(config, "SPOT_MATCH_RADIUS_KM", 10.0)
    monkeypatch.setattr(config, "DEFAULT_NOAA_STATION", None)
    monkeypatch.setattr(config, "FIT_MATCH_TOLERANCE_MIN", 60.0)
    return seed_spots(db_path)


def telegram_trip(db_path, *messages, parsed=None) -> int:
    msgs = list(messages) or [RawMessage(text="ej 7-930 3 stripers", sent_at=SENT)]
    return capture.save_new_trip(msgs, parsed or report(), "telegram", tz=TZ,
                                 db_path=db_path)


# ---------------------------------------------------------------------------
# Attach instead of duplicate
# ---------------------------------------------------------------------------

def test_migration_0009_adds_fit_columns(db_path):
    cols = {r["name"] for r in rows(db_path, "PRAGMA table_info(trips)")}
    assert {"fit_activity_key", "fit_filled"} <= cols


def test_overlapping_fit_attaches_to_telegram_trip(db_path, spots):
    trip_id = telegram_trip(db_path)
    before = db.get_trip(trip_id, db_path)

    got = ingest_messages(fit_messages(TRIP_START - timedelta(minutes=10)),
                          "/fits/a.fit", db_path=db_path)

    assert got == trip_id and n_trips(db_path) == 1
    assert n_points(db_path, trip_id) == 3
    trip = rows(db_path, "SELECT * FROM trips WHERE id=?", trip_id)[0]
    # GPS fills the empty coordinates...
    assert trip["lat"] == pytest.approx(10.51, abs=1e-6)
    assert trip["lon"] == pytest.approx(-20.50, abs=1e-6)
    assert trip["fit_file_path"] == "/fits/a.fit"
    assert trip["fit_activity_key"].startswith("garmin:1234:")
    assert json.loads(trip["fit_filled"]) == ["lat", "lon"]
    # ...and never overwrites what was captured.
    for col in ("trip_date", "start_time", "end_time", "start_local", "end_local", "tz",
                "duration_hours", "source", "notes", "obs_wind_dir", "parsed_json"):
        assert trip[col] == before[col], col
    assert trip["source"] == "telegram"
    assert [s.name for s in db.get_trip_spots(trip_id, db_path)] == ["Example Jetty"]
    assert len(db.get_observations(trip_id, "me", db_path)) == 1


def test_pin_coordinates_win_over_gps(db_path, spots):
    pin = RawMessage(kind="location", lat=10.6, lon=-20.5, sent_at=SENT)
    trip_id = telegram_trip(db_path, RawMessage(text="x", sent_at=SENT), pin)

    assert ingest_messages(fit_messages(TRIP_START), "/fits/a.fit", db_path=db_path) == trip_id
    trip = rows(db_path, "SELECT * FROM trips WHERE id=?", trip_id)[0]
    assert (trip["lat"], trip["lon"]) == (10.6, -20.5)
    assert json.loads(trip["fit_filled"]) == []
    assert n_points(db_path, trip_id) == 3


def test_reingest_is_idempotent(db_path, spots):
    trip_id = telegram_trip(db_path)
    msgs = fit_messages(TRIP_START)
    assert ingest_messages(msgs, "/fits/a.fit", db_path=db_path) == trip_id
    snapshot = rows(db_path, "SELECT * FROM trips")

    # Same file again: skipped.
    assert ingest_messages(msgs, "/fits/a.fit", db_path=db_path) is None
    # Same activity under another path (moved / re-exported): skipped too.
    assert ingest_messages(msgs, "/elsewhere/a-copy.fit", db_path=db_path) is None
    assert rows(db_path, "SELECT * FROM trips") == snapshot
    assert n_points(db_path, trip_id) == 3

    # Forced re-ingest refreshes the track instead of duplicating it.
    assert ingest_messages(msgs, "/fits/a.fit", db_path=db_path,
                           skip_if_exists=False) == trip_id
    assert n_trips(db_path) == 1 and n_points(db_path, trip_id) == 3


def test_reingest_of_new_garmin_trip_is_idempotent(db_path, spots):
    msgs = fit_messages(datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc))
    trip_id = ingest_messages(msgs, "/fits/b.fit", db_path=db_path)
    assert ingest_messages(msgs, "/fits/b.fit", db_path=db_path) is None
    assert ingest_messages(msgs, "/fits/b.fit", db_path=db_path,
                           skip_if_exists=False) == trip_id
    assert n_trips(db_path) == 1 and n_points(db_path, trip_id) == 3


def test_pre_0009_fit_trip_is_recognized_by_start(db_path, spots):
    start = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    legacy = db.insert_trip(Trip(trip_date="2026-07-01", start_time=start.isoformat(),
                                 end_time=(start + timedelta(hours=1)).isoformat(),
                                 fit_file_path="/old/x.fit", source="garmin"),
                            db_path=db_path)
    assert ingest_messages(fit_messages(start), "/new/x.fit", db_path=db_path) is None
    assert ingest_messages(fit_messages(start), "/new/x.fit", db_path=db_path,
                           skip_if_exists=False) == legacy
    assert n_trips(db_path) == 1


# ---------------------------------------------------------------------------
# Window and tolerance
# ---------------------------------------------------------------------------

def test_tolerance_is_configurable(db_path, spots, monkeypatch):
    trip_id = telegram_trip(db_path)
    # Activity starts 30 min after the texted end (01:30Z).
    late = fit_messages(TRIP_START + timedelta(hours=3), serial=1)

    monkeypatch.setattr(config, "FIT_MATCH_TOLERANCE_MIN", 15.0)
    other = ingest_messages(late, "/fits/late.fit", db_path=db_path)
    assert other != trip_id and n_trips(db_path) == 2
    assert db.get_trip(other, db_path)["source"] == "garmin"

    db_path.unlink()
    db.init_db(db_path)
    seed_spots(db_path)
    trip_id = telegram_trip(db_path)
    monkeypatch.setattr(config, "FIT_MATCH_TOLERANCE_MIN", 60.0)
    assert ingest_messages(late, "/fits/late.fit", db_path=db_path) == trip_id
    assert n_trips(db_path) == 1


def test_tolerance_env_setting():
    assert config.Settings.from_env({}).fit_match_tolerance_min == 60.0
    s = config.Settings.from_env({"FIT_MATCH_TOLERANCE_MIN": "90"})
    assert s.fit_match_tolerance_min == 90.0
    with pytest.raises(ValueError):
        config.Settings.from_env({"FIT_MATCH_TOLERANCE_MIN": "-1"})


def test_non_overlapping_fit_creates_new_trip(db_path, spots):
    trip_id = telegram_trip(db_path)
    other = ingest_messages(fit_messages(TRIP_START + timedelta(days=1)), "/fits/c.fit",
                            db_path=db_path)
    assert other != trip_id and n_trips(db_path) == 2
    assert rows(db_path, "SELECT fit_file_path FROM trips WHERE id=?",
                trip_id)[0]["fit_file_path"] is None


def test_largest_overlap_wins_among_candidates(db_path, spots):
    def timed(start_local, end_local):
        return db.insert_trip(Trip(trip_date="2026-06-06", start_local=start_local,
                                   end_local=end_local, tz=TZ, source="telegram"),
                              db_path=db_path)
    early = timed("2026-06-06T17:00:00", "2026-06-06T19:15:00")  # 15 min overlap
    main = timed("2026-06-06T19:00:00", "2026-06-06T21:30:00")   # full overlap
    late = timed("2026-06-06T22:00:00", "2026-06-06T23:00:00")   # within tolerance only

    got = ingest_messages(fit_messages(TRIP_START, minutes=150), "/fits/d.fit",
                          db_path=db_path)
    assert got == main and n_trips(db_path) == 3
    for other in (early, late):
        assert rows(db_path, "SELECT fit_file_path FROM trips WHERE id=?",
                    other)[0]["fit_file_path"] is None
        assert n_points(db_path, other) == 0


def test_trip_with_a_fit_is_not_a_candidate(db_path, spots):
    trip_id = telegram_trip(db_path)
    assert ingest_messages(fit_messages(TRIP_START, serial=1), "/fits/one.fit",
                           db_path=db_path) == trip_id
    # A second, different activity over the same window keeps the first one.
    second = ingest_messages(fit_messages(TRIP_START + timedelta(minutes=5), serial=2),
                             "/fits/two.fit", db_path=db_path)
    assert second != trip_id
    assert rows(db_path, "SELECT fit_file_path FROM trips WHERE id=?",
                trip_id)[0]["fit_file_path"] == "/fits/one.fit"


# ---------------------------------------------------------------------------
# Trips without times; fields the FIT fills
# ---------------------------------------------------------------------------

def _untimed(db_path, date="2026-06-06"):
    return db.insert_trip(Trip(trip_date=date, source="telegram", notes="mine"),
                          db_path=db_path)


def test_untimed_trip_on_same_date_gets_times_and_spot(db_path, spots):
    trip_id = _untimed(db_path)
    start = datetime(2026, 6, 6, 12, 0, tzinfo=timezone.utc)
    assert ingest_messages(fit_messages(start, minutes=90), "/fits/e.fit",
                           db_path=db_path) == trip_id
    trip = rows(db_path, "SELECT * FROM trips WHERE id=?", trip_id)[0]
    assert trip["start_time"] == start.isoformat()
    assert trip["end_time"] == (start + timedelta(minutes=90)).isoformat()
    assert trip["duration_hours"] == pytest.approx(1.5)
    assert trip["tz"] and trip["start_local"] and trip["end_local"]
    assert trip["notes"] == "mine" and trip["trip_date"] == "2026-06-06"
    assert trip["noaa_station_id"] == "0000001"
    assert [s.name for s in db.get_trip_spots(trip_id, db_path)] == ["Example Jetty"]
    assert set(json.loads(trip["fit_filled"])) >= {
        "lat", "lon", "start_time", "end_time", "duration_hours", "trip_spots"}


def test_several_untimed_trips_on_date_are_ambiguous(db_path, spots):
    a, b = _untimed(db_path), _untimed(db_path)
    start = datetime(2026, 6, 6, 12, 0, tzinfo=timezone.utc)
    assert ingest_messages(fit_messages(start), "/fits/f.fit", db_path=db_path) is None
    assert n_trips(db_path) == 2
    assert rows(db_path, "SELECT COUNT(*) AS n FROM gps_track")[0]["n"] == 0
    # A timed trip in the window takes precedence over untimed ones.
    timed = db.insert_trip(Trip(trip_date="2026-06-06", start_time=start.isoformat(),
                                source="manual"), db_path=db_path)
    assert ingest_messages(fit_messages(start), "/fits/f.fit", db_path=db_path) == timed
    assert {a, b, timed} == {r["id"] for r in rows(db_path, "SELECT id FROM trips")}


def _activity(start: datetime, minutes: float = 60) -> FitActivity:
    return FitActivity(start_time=start.isoformat(),
                       end_time=(start + timedelta(minutes=minutes)).isoformat(),
                       duration_hours=minutes / 60, lat=10.5, lon=-20.5, activity_key="k")


def test_fill_values_only_fills_empty_fields():
    start = datetime(2026, 6, 6, 12, 0, tzinfo=timezone.utc)
    act = _activity(start, 120)
    # Only an end time was captured: the FIT start fills the missing side.
    trip = {"lat": 1.0, "lon": 2.0, "tz": TZ,
            "end_time": (start + timedelta(minutes=90)).isoformat()}
    fill = fill_values(trip, act)
    assert fill["start_time"] == act.start_time and "end_time" not in fill
    assert fill["duration_hours"] == pytest.approx(1.5)
    assert "lat" not in fill and "tz" not in fill
    # A fully captured trip gets nothing.
    full = trip | {"start_time": start.isoformat(), "duration_hours": 1.5,
                   "start_local": "x", "end_local": "y"}
    assert fill_values(full, act) == {}


def test_match_trip_single_instant_window():
    start = datetime(2026, 6, 6, 12, 0, tzinfo=timezone.utc)
    near = {"id": 1, "trip_date": "2026-06-06",
            "start_time": (start + timedelta(minutes=100)).isoformat()}
    far = {"id": 2, "trip_date": "2026-06-06",
           "start_time": (start + timedelta(minutes=200)).isoformat()}
    m = match_trip(_activity(start), [far, near], tolerance=timedelta(minutes=60))
    assert m.trip is near and m.others == []
    assert match_trip(_activity(start), [far], tolerance=timedelta(minutes=60)).trip is None
