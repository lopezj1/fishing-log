-- Enrichment v2: weather gust/condition, hourly condition snapshots, tide
-- stage + high tide times, local astronomy (sun, moon, season).
-- See docs/schema.md. Filled by `fishing-log enrich` (pipeline/fetch_env.py).

-- ---------------------------------------------------------------------------
-- environmental_data: new per-trip columns
-- ---------------------------------------------------------------------------
-- Weather (#36): most severe WMO code over the trip window + readable label.
ALTER TABLE environmental_data ADD COLUMN weather_code INTEGER;
ALTER TABLE environmental_data ADD COLUMN weather_condition TEXT;

-- Tides (#39): stage is incoming | slack high | outgoing | slack low;
-- hours_from_high is signed (negative before the nearest high, positive after).
ALTER TABLE environmental_data ADD COLUMN tide_stage TEXT;               -- trip midpoint
ALTER TABLE environmental_data ADD COLUMN tide_stage_start TEXT;
ALTER TABLE environmental_data ADD COLUMN tide_stage_end TEXT;
ALTER TABLE environmental_data ADD COLUMN hours_from_high REAL;          -- trip midpoint
ALTER TABLE environmental_data ADD COLUMN hours_from_high_start REAL;
ALTER TABLE environmental_data ADD COLUMN hours_from_high_end REAL;

-- Tides (#40): all predicted highs on the trip's local date (JSON array of
-- ISO UTC strings); high_tide_utc (v2) holds the high nearest the midpoint.
ALTER TABLE environmental_data ADD COLUMN high_tides_utc TEXT
    CHECK (high_tides_utc IS NULL OR json_valid(high_tides_utc));
ALTER TABLE environmental_data ADD COLUMN tide_station_name TEXT;

-- Astronomy (#45), computed locally with ephem.
ALTER TABLE environmental_data ADD COLUMN moon_phase_name TEXT;
ALTER TABLE environmental_data ADD COLUMN season TEXT;

-- ---------------------------------------------------------------------------
-- Hourly condition snapshots over the trip window (#37). SI units, UTC.
-- ---------------------------------------------------------------------------
CREATE TABLE condition_snapshots (
    id                  INTEGER PRIMARY KEY,
    trip_id             INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    ts                  TEXT NOT NULL,          -- ISO 8601 UTC, on the hour
    wind_speed_mps      REAL,
    wind_direction_deg  INTEGER,
    wind_gust_mps       REAL,
    air_temp_c          REAL,
    pressure_msl_hpa    REAL,
    cloudcover_pct      INTEGER,
    precipitation_mm    REAL,
    weather_code        INTEGER,
    wave_height_m       REAL,                   -- Open-Meteo Marine, when available
    water_temp_c        REAL,                   -- sea surface temperature
    UNIQUE (trip_id, ts)
);

-- ---------------------------------------------------------------------------
-- Views: rebuild with the new columns.
-- ---------------------------------------------------------------------------
DROP VIEW log_sheet;
DROP VIEW trip_conditions;

-- Effective conditions: observed value wins, else API value converted to the
-- sheet's units. Mirrors pipeline.db.CONDITION_FIELDS.
CREATE VIEW trip_conditions AS
SELECT
    t.id AS trip_id,
    COALESCE(t.obs_condition, e.weather_condition, e.weather_category)  AS condition,
    COALESCE(t.obs_wind_dir, e.wind_cardinal)                           AS wind_direction,
    COALESCE(t.obs_wind_speed_mph, ROUND(e.wind_speed_mps * 2.23694, 1)) AS wind_speed_mph,
    COALESCE(t.obs_wind_gust_mph, ROUND(e.wind_gust_mps * 2.23694, 1))   AS wind_gust_mph,
    COALESCE(t.obs_wave_height_ft, ROUND(e.wave_height_m * 3.28084, 1))  AS wave_height_ft,
    t.obs_sea_state                                                     AS sea_state,
    COALESCE(t.obs_tide, e.tide_stage, e.tide_phase)                    AS tide,
    COALESCE(t.obs_barometer_inhg, ROUND(e.pressure_msl_hpa * 0.02953, 2)) AS barometer_inhg,
    COALESCE(t.obs_water_temp_f, ROUND(e.water_temp_c * 9.0 / 5 + 32, 1)) AS water_temp_f,
    COALESCE(t.obs_air_temp_f, ROUND(e.air_temp_c * 9.0 / 5 + 32, 1))    AS air_temp_f,
    t.water_clarity                                                     AS water_clarity
FROM trips t
LEFT JOIN environmental_data e ON e.trip_id = t.id;

-- log_sheet: one row per trip with the Fishing Log sheet's 31 columns, in
-- order, in the sheet's units (mph, ft, inHg, deg F, lb, oz).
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
    COALESCE(b.season, e.season,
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
    CAST(ROUND(e.moon_illumination_pct) AS INTEGER)                 AS "Moon Phase (%)",
    c.tide                                                          AS "Tide",
    COALESCE(b.obs_high_tide_time,
        strftime('%H:%M',
            COALESCE(e.high_tide_utc,
                datetime((julianday(b.start_time) + julianday(b.end_time)) / 2,
                         CASE WHEN e.mins_to_next_high IS NOT NULL
                              THEN printf('%+d minutes', e.mins_to_next_high) END)),
            b.off_mod))                      AS "High Tide Time",
    COALESCE(b.obs_high_tide_location, e.tide_station_name, b.spot_station_name,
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
