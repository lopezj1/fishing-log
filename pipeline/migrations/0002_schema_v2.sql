-- Schema v2: spot gazetteer, sheet-shaped trips, observations, tips and the
-- log_sheet view. See docs/schema.md for the column -> source mapping.
--
-- The runner executes this with foreign_keys OFF (required for the trips
-- table rebuild) and runs PRAGMA foreign_key_check before committing.

-- ---------------------------------------------------------------------------
-- Spots (gazetteer). Column contract matches the spots JSON format (seed/spots.example.json).
-- ---------------------------------------------------------------------------
CREATE TABLE spots (
    id                      INTEGER PRIMARY KEY,
    name                    TEXT NOT NULL UNIQUE COLLATE NOCASE,
    lat                     REAL,
    lon                     REAL,
    type                    TEXT CHECK (type IN ('surf', 'boat', 'both')),
    region                  TEXT,
    noaa_tide_station       TEXT,
    noaa_tide_station_name  TEXT,
    ndbc_buoy               TEXT,
    usgs_gauge              TEXT,
    confidence              TEXT CHECK (confidence IN ('high', 'medium', 'low')),
    notes                   TEXT,
    created_at              TEXT DEFAULT (datetime('now')),
    updated_at              TEXT DEFAULT (datetime('now'))
);

CREATE TABLE spot_aliases (
    id       INTEGER PRIMARY KEY,
    spot_id  INTEGER NOT NULL REFERENCES spots(id) ON DELETE CASCADE,
    alias    TEXT NOT NULL COLLATE NOCASE,
    UNIQUE (spot_id, alias)
);
CREATE INDEX idx_spot_aliases_alias ON spot_aliases(alias);

-- ---------------------------------------------------------------------------
-- Trips v2 (table rebuild: lat/lon become nullable, start/end UTC optional).
-- ---------------------------------------------------------------------------
CREATE TABLE trips_v2 (
    id                      INTEGER PRIMARY KEY,
    trip_date               TEXT NOT NULL,              -- YYYY-MM-DD (local)
    start_time              TEXT,                       -- ISO 8601 UTC
    end_time                TEXT,                       -- ISO 8601 UTC
    start_local             TEXT,                       -- ISO 8601 with UTC offset
    end_local               TEXT,
    tz                      TEXT,                       -- IANA name, e.g. America/New_York
    duration_hours          REAL,
    lat                     REAL,                       -- optional GPS centroid
    lon                     REAL,
    location_name           TEXT,                       -- legacy free-text location
    trip_type               TEXT CHECK (trip_type IN ('surf', 'boat')),
    season                  TEXT,                       -- override; log_sheet derives it otherwise
    water_body              TEXT DEFAULT 'saltwater',
    bait_present            INTEGER CHECK (bait_present IN (0, 1)),
    bait_type               TEXT,
    water_clarity           TEXT,                       -- observed only (no API source)
    notes                   TEXT,
    comments                TEXT,
    raw_text                TEXT,                       -- original message / sheet row
    source                  TEXT CHECK (source IN ('sms', 'telegram', 'xlsx', 'garmin', 'manual')),
    fit_file_path           TEXT,
    noaa_station_id         TEXT,
    -- Observed conditions (what was reported); API values live in
    -- environmental_data. Observed wins when present (see trip_conditions).
    obs_condition           TEXT,
    obs_wind_dir            TEXT,                       -- cardinal, e.g. 'SW'
    obs_wind_speed_mph      REAL,
    obs_wind_gust_mph       REAL,
    obs_wave_height_ft      REAL,
    obs_sea_state           TEXT,                       -- e.g. 'calm', 'choppy', '2-3 ft'
    obs_tide                TEXT,                       -- comma-separated, e.g. 'Incoming, High'
    obs_high_tide_time      TEXT,                       -- HH:MM local
    obs_high_tide_location  TEXT,
    obs_barometer_inhg      REAL,
    obs_water_temp_f        REAL,
    obs_air_temp_f          REAL,
    created_at              TEXT DEFAULT (datetime('now')),
    updated_at              TEXT DEFAULT (datetime('now'))
);

INSERT INTO trips_v2
    (id, trip_date, start_time, end_time, duration_hours, lat, lon,
     location_name, water_body, fit_file_path, noaa_station_id, notes,
     source, created_at, updated_at)
SELECT id, trip_date, start_time, end_time, duration_hours, lat, lon,
       location_name, water_body, fit_file_path, noaa_station_id, notes,
       CASE WHEN fit_file_path IS NOT NULL THEN 'garmin' ELSE 'xlsx' END,
       created_at, created_at
FROM trips;

DROP TABLE trips;
ALTER TABLE trips_v2 RENAME TO trips;

CREATE INDEX idx_trips_date ON trips(trip_date);
CREATE INDEX idx_trips_fit ON trips(fit_file_path);

-- Multi-spot trips, ordered as entered.
CREATE TABLE trip_spots (
    trip_id   INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    spot_id   INTEGER NOT NULL REFERENCES spots(id) ON DELETE CASCADE,
    position  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (trip_id, spot_id)
);
CREATE INDEX idx_trip_spots_spot ON trip_spots(spot_id);

-- Lures used on a trip (sheet "Lures" + "Weight" columns), ordered as entered.
CREATE TABLE trip_lures (
    id        INTEGER PRIMARY KEY,
    trip_id   INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    lure      TEXT NOT NULL,
    lure_oz   REAL,
    position  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_trip_lures_trip ON trip_lures(trip_id);

-- ---------------------------------------------------------------------------
-- Observations: my catches, other anglers' catches and reports.
-- Replaces the one-row-per-fish catches table.
-- ---------------------------------------------------------------------------
CREATE TABLE observations (
    id              INTEGER PRIMARY KEY,
    trip_id         INTEGER REFERENCES trips(id) ON DELETE CASCADE,
    spot_id         INTEGER REFERENCES spots(id) ON DELETE SET NULL,
    who             TEXT NOT NULL DEFAULT 'me' CHECK (who IN ('me', 'other', 'report')),
    species         TEXT,
    qty             INTEGER NOT NULL DEFAULT 1 CHECK (qty >= 0),
    max_weight_lb   REAL,
    max_length_in   REAL,
    lure            TEXT,
    lure_oz         REAL,
    kept            INTEGER CHECK (kept IN (0, 1)),
    observed_at     TEXT,                               -- ISO 8601 UTC; NULL = unknown
    tide_stage      TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX idx_observations_trip ON observations(trip_id);

INSERT INTO observations
    (trip_id, who, species, qty, max_weight_lb, max_length_in, kept, observed_at, notes)
SELECT trip_id, 'me', species, 1,
       ROUND(weight_kg * 2.20462, 2),
       ROUND(length_cm / 2.54, 2),
       kept, caught_at, notes
FROM catches;

DROP TABLE catches;

-- ---------------------------------------------------------------------------
-- Tips / insights.
-- ---------------------------------------------------------------------------
CREATE TABLE tips (
    id          INTEGER PRIMARY KEY,
    text        TEXT NOT NULL,
    spot_id     INTEGER REFERENCES spots(id) ON DELETE SET NULL,
    season      TEXT,
    conditions  TEXT CHECK (conditions IS NULL OR json_valid(conditions)),
    source      TEXT,
    created_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX idx_tips_spot ON tips(spot_id);

-- ---------------------------------------------------------------------------
-- API-side columns needed by the sheet that v1 did not have.
-- ---------------------------------------------------------------------------
ALTER TABLE environmental_data ADD COLUMN wind_gust_mps REAL;
ALTER TABLE environmental_data ADD COLUMN moon_illumination_pct REAL;
ALTER TABLE environmental_data ADD COLUMN high_tide_utc TEXT;

-- ---------------------------------------------------------------------------
-- Effective conditions: observed value wins, else API value converted to the
-- sheet's units. Mirrors pipeline.db.CONDITION_FIELDS.
-- ---------------------------------------------------------------------------
CREATE VIEW trip_conditions AS
SELECT
    t.id AS trip_id,
    COALESCE(t.obs_condition, e.weather_category)                       AS condition,
    COALESCE(t.obs_wind_dir, e.wind_cardinal)                           AS wind_direction,
    COALESCE(t.obs_wind_speed_mph, ROUND(e.wind_speed_mps * 2.23694, 1)) AS wind_speed_mph,
    COALESCE(t.obs_wind_gust_mph, ROUND(e.wind_gust_mps * 2.23694, 1))   AS wind_gust_mph,
    COALESCE(t.obs_wave_height_ft, ROUND(e.wave_height_m * 3.28084, 1))  AS wave_height_ft,
    t.obs_sea_state                                                     AS sea_state,
    COALESCE(t.obs_tide, e.tide_phase)                                  AS tide,
    COALESCE(t.obs_barometer_inhg, ROUND(e.pressure_msl_hpa * 0.02953, 2)) AS barometer_inhg,
    COALESCE(t.obs_water_temp_f, ROUND(e.water_temp_c * 9.0 / 5 + 32, 1)) AS water_temp_f,
    COALESCE(t.obs_air_temp_f, ROUND(e.air_temp_c * 9.0 / 5 + 32, 1))    AS air_temp_f,
    t.water_clarity                                                     AS water_clarity
FROM trips t
LEFT JOIN environmental_data e ON e.trip_id = t.id;

-- ---------------------------------------------------------------------------
-- log_sheet: one row per trip with the Fishing Log sheet's 31 columns, in
-- order, in the sheet's units (mph, ft, inHg, deg F, lb, oz).
-- ---------------------------------------------------------------------------
CREATE VIEW log_sheet AS
WITH base AS (
    SELECT
        t.*,
        -- local offset in minutes, recovered from start_local's ISO offset
        -- (NULL when unknown, so local-time columns stay NULL rather than
        -- silently showing UTC)
        CASE WHEN t.start_local IS NOT NULL THEN
            printf('%+d minutes', CAST(ROUND((julianday(substr(t.start_local, 1, 19))
                                  - julianday(t.start_local)) * 1440) AS INTEGER))
        END AS off_mod,
        (SELECT s.noaa_tide_station_name
           FROM trip_spots ts JOIN spots s ON s.id = ts.spot_id
          WHERE ts.trip_id = t.id
          ORDER BY ts.position LIMIT 1) AS spot_station_name
    FROM trips t
),
mine AS (
    SELECT trip_id,
           SUM(qty) AS qty,
           MAX(max_weight_lb) AS max_weight_lb
    FROM observations
    WHERE who = 'me'
    GROUP BY trip_id
)
SELECT
    b.trip_date                                                     AS "Date",
    COALESCE(b.season,
        CASE CAST(strftime('%m', b.trip_date) AS INTEGER)
            WHEN 12 THEN 'Winter' WHEN 1 THEN 'Winter' WHEN 2 THEN 'Winter'
            WHEN 3 THEN 'Spring' WHEN 4 THEN 'Spring' WHEN 5 THEN 'Spring'
            WHEN 6 THEN 'Summer' WHEN 7 THEN 'Summer' WHEN 8 THEN 'Summer'
            WHEN 9 THEN 'Fall' WHEN 10 THEN 'Fall' WHEN 11 THEN 'Fall'
        END)                                                        AS "Season",
    strftime('%H:%M', substr(b.start_local, 1, 19))                 AS "Start Time",
    strftime('%H:%M', substr(b.end_local, 1, 19))                   AS "End Time",
    strftime('%H:%M', e.sunrise_utc, b.off_mod) AS "Sunrise",
    strftime('%H:%M', e.sunset_utc, b.off_mod)  AS "Sunset",
    c.condition                                                     AS "Condition",
    c.wind_direction                                                AS "Wind Direction",
    c.wind_speed_mph                                                AS "Wind Speed (Avg)",
    c.wind_gust_mph                                                 AS "Wind Gust",
    COALESCE(c.wave_height_ft, c.sea_state)                         AS "Wave Height",
    e.moon_illumination_pct                                         AS "Moon Phase (%)",
    c.tide                                                          AS "Tide",
    COALESCE(b.obs_high_tide_time,
        strftime('%H:%M',
            COALESCE(e.high_tide_utc,
                datetime((julianday(b.start_time) + julianday(b.end_time)) / 2,
                         CASE WHEN e.mins_to_next_high IS NOT NULL
                              THEN printf('%+d minutes', e.mins_to_next_high) END)),
            b.off_mod))                      AS "High Tide Time",
    COALESCE(b.obs_high_tide_location, b.spot_station_name,
             e.tide_station_id)                                     AS "High Tide Location",
    c.barometer_inhg                                                AS "Barometer",
    c.water_temp_f                                                  AS "Water Temp",
    c.air_temp_f                                                    AS "Ambient Temp",
    CASE b.bait_present WHEN 1 THEN 'Yes' WHEN 0 THEN 'No' END      AS "Bait Present",
    b.bait_type                                                     AS "Bait Type",
    COALESCE(
        (SELECT group_concat(name, ', ') FROM (
            SELECT s.name FROM trip_spots ts JOIN spots s ON s.id = ts.spot_id
             WHERE ts.trip_id = b.id ORDER BY ts.position)),
        b.location_name)                                            AS "Spot",
    CASE WHEN COALESCE(m.qty, 0) > 0 THEN 'Yes' ELSE 'No' END       AS "Fish Caught",
    COALESCE(
        (SELECT group_concat(lure, ', ') FROM (
            SELECT lure FROM trip_lures WHERE trip_id = b.id ORDER BY position, id)),
        (SELECT group_concat(lure, ', ') FROM (
            SELECT DISTINCT lure FROM observations
             WHERE trip_id = b.id AND who = 'me' AND lure IS NOT NULL)))
                                                                    AS "Lures",
    COALESCE(
        (SELECT group_concat(oz, ', ') FROM (
            SELECT printf('%g', lure_oz) AS oz FROM trip_lures
             WHERE trip_id = b.id AND lure_oz IS NOT NULL ORDER BY position, id)),
        (SELECT group_concat(oz, ', ') FROM (
            SELECT DISTINCT printf('%g', lure_oz) AS oz FROM observations
             WHERE trip_id = b.id AND who = 'me' AND lure_oz IS NOT NULL)))
                                                                    AS "Weight",
    b.notes                                                         AS "Notes",
    CASE b.trip_type WHEN 'surf' THEN 'Surf' WHEN 'boat' THEN 'Boat' END AS "Type",
    b.comments                                                      AS "Comments",
    (SELECT group_concat(species, ', ') FROM (
        SELECT species FROM observations
         WHERE trip_id = b.id AND who = 'me' AND species IS NOT NULL
         GROUP BY species ORDER BY MIN(id)))                        AS "Species",
    COALESCE(m.qty, 0)                                              AS "Qty",
    m.max_weight_lb                                                 AS "Max Weight",
    c.water_clarity                                                 AS "Water Clarity"
FROM base b
LEFT JOIN environmental_data e ON e.trip_id = b.id
LEFT JOIN trip_conditions c ON c.trip_id = b.id
LEFT JOIN mine m ON m.trip_id = b.id
ORDER BY b.trip_date, b.start_local, b.id;
