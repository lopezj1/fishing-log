-- Schema v1: the original Garmin-FIT-centric schema.
-- Uses IF NOT EXISTS so that databases created before the migration runner
-- existed (user_version = 0, tables already present) pass through unchanged.

CREATE TABLE IF NOT EXISTS trips (
    id              INTEGER PRIMARY KEY,
    trip_date       TEXT NOT NULL,
    start_time      TEXT NOT NULL,
    end_time        TEXT NOT NULL,
    duration_hours  REAL,
    lat             REAL NOT NULL,
    lon             REAL NOT NULL,
    location_name   TEXT,
    water_body      TEXT DEFAULT 'saltwater',
    fit_file_path   TEXT,
    noaa_station_id TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS catches (
    id          INTEGER PRIMARY KEY,
    trip_id     INTEGER NOT NULL REFERENCES trips(id),
    caught_at   TEXT,
    species     TEXT,
    length_cm   REAL,
    weight_kg   REAL,
    kept        INTEGER DEFAULT 1,
    notes       TEXT
);

CREATE TABLE IF NOT EXISTS environmental_data (
    id                  INTEGER PRIMARY KEY,
    trip_id             INTEGER NOT NULL UNIQUE REFERENCES trips(id),
    wind_speed_mps      REAL,
    wind_direction_deg  INTEGER,
    wind_cardinal       TEXT,
    air_temp_c          REAL,
    cloudcover_pct      INTEGER,
    precipitation_mm    REAL,
    pressure_msl_hpa    REAL,
    pressure_3h_before  REAL,
    pressure_trend      TEXT,
    water_temp_c        REAL,
    wave_height_m       REAL,
    tide_station_id     TEXT,
    tide_phase          TEXT,
    mins_to_next_high   INTEGER,
    mins_to_next_low    INTEGER,
    tide_type           TEXT,
    sunrise_utc         TEXT,
    sunset_utc          TEXT,
    solar_noon_utc      TEXT,
    trip_sun_phase      TEXT,
    weather_category    TEXT,
    fetched_at          TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS gps_track (
    id         INTEGER PRIMARY KEY,
    trip_id    INTEGER NOT NULL REFERENCES trips(id),
    ts         TEXT NOT NULL,
    lat        REAL,
    lon        REAL,
    altitude_m REAL,
    speed_mps  REAL
);
