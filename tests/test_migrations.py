import sqlite3

import pytest

from pipeline import db

# Frozen copy of the pre-migration-runner (v1) schema, as created by the old
# init_db(). Kept here so later edits to migrations can't mask an upgrade bug.
V1_SCHEMA = (db.MIGRATIONS_DIR / "0001_initial.sql").read_text()


def make_v1_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA)
    conn.executescript("""
        INSERT INTO trips (id, trip_date, start_time, end_time, duration_hours,
                           lat, lon, location_name, fit_file_path, noaa_station_id, notes)
        VALUES
          (1, '2024-06-01', '2024-06-01T10:00:00+00:00', '2024-06-01T13:00:00+00:00',
           3.0, 40.10, -74.03, NULL, '/fits/a.fit', '8531680', 'fit trip'),
          (2, '2023-10-15', '2023-10-15T22:30:00+00:00', '2023-10-16T01:00:00+00:00',
           2.5, 37.0, -76.3, 'Chesapeake Bay', NULL, '8638610', 'csv trip');
        INSERT INTO catches (trip_id, caught_at, species, length_cm, weight_kg, kept, notes)
        VALUES
          (1, '2024-06-01T11:00:00+00:00', 'Striped Bass', 71.12, 4.0, 0, 'on the drop'),
          (1, NULL, 'Bluefish', NULL, NULL, 1, NULL),
          (2, NULL, 'Red Drum', 50.8, NULL, 1, NULL);
        INSERT INTO environmental_data (trip_id, wind_speed_mps, wind_cardinal,
                                        water_temp_c, tide_phase)
        VALUES (1, 5.0, 'SW', 20.0, 'incoming');
        INSERT INTO gps_track (trip_id, ts, lat, lon) VALUES
          (1, '2024-06-01T10:00:00+00:00', 40.1, -74.03);
    """)
    conn.close()  # user_version stays 0, like real pre-runner databases


def test_fresh_db_reaches_latest_version(tmp_path):
    path = tmp_path / "new.db"
    before, after = db.migrate(path)
    assert before == 0
    assert after == db.latest_version() >= 3
    assert db.schema_version(path) == after
    # idempotent
    assert db.migrate(path) == (after, after)


def test_v1_db_upgrades_without_data_loss(tmp_path):
    path = tmp_path / "v1.db"
    make_v1_db(path)

    db.migrate(path)

    with db.connect(path) as conn:
        trips = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM trips")}
        assert set(trips) == {1, 2}
        t1, t2 = trips[1], trips[2]
        assert (t1["lat"], t1["lon"], t1["duration_hours"]) == (40.10, -74.03, 3.0)
        assert t1["fit_file_path"] == "/fits/a.fit" and t1["source"] == "garmin"
        assert t1["notes"] == "fit trip" and t1["noaa_station_id"] == "8531680"
        assert t2["location_name"] == "Chesapeake Bay" and t2["source"] == "xlsx"
        # local times backfilled from UTC
        assert t1["tz"] == "America/New_York"
        assert t1["start_local"] == "2024-06-01T06:00:00-04:00"
        assert t2["end_local"].startswith("2023-10-15T21:00:00")

        # catches -> observations (qty 1, units converted)
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE name='catches'").fetchone() is None
        obs = conn.execute("SELECT * FROM observations ORDER BY id").fetchall()
        assert len(obs) == 3
        bass = dict(obs[0])
        assert bass["who"] == "me" and bass["qty"] == 1
        assert bass["species"] == "Striped Bass"
        assert bass["max_weight_lb"] == pytest.approx(8.82, abs=0.01)
        assert bass["max_length_in"] == pytest.approx(28.0, abs=0.01)
        assert bass["kept"] == 0 and bass["notes"] == "on the drop"
        assert bass["observed_at"] == "2024-06-01T11:00:00+00:00"

        # child tables untouched and still pointing at trips
        assert conn.execute("SELECT COUNT(*) FROM gps_track").fetchone()[0] == 1
        env = conn.execute("SELECT * FROM environmental_data").fetchone()
        assert env["trip_id"] == 1 and env["wind_cardinal"] == "SW"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    # lat/lon are now nullable: a trip without GPS can be inserted
    from pipeline.models import Trip
    tid = db.insert_trip(Trip(trip_date="2024-07-04", trip_type="surf", source="sms"),
                         db_path=path)
    assert db.get_trip(tid, path)["lat"] is None


def test_failed_migration_rolls_back(tmp_path, monkeypatch):
    path = tmp_path / "x.db"
    db.migrate(path)
    version = db.schema_version(path)
    bad = tmp_path / "migs"
    bad.mkdir()
    for _, p in db.list_migrations():
        (bad / p.name).write_text(p.read_text())
    (bad / f"{version + 1:04d}_broken.sql").write_text(
        "CREATE TABLE half_done (id INTEGER);\nSELECT * FROM no_such_table;\n")
    monkeypatch.setattr(db, "MIGRATIONS_DIR", bad)
    with pytest.raises(sqlite3.OperationalError):
        db.migrate(path)
    assert db.schema_version(path) == version
    with db.connect(path) as conn:
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE name='half_done'").fetchone() is None
