-- Observed marine data (#42, #43), rain in the previous 72 h (#48), daily
-- conditions series (#47) and USGS river discharge (#49).
-- See docs/schema.md. Filled by `fishing-log enrich` and `fishing-log daily`.

-- ---------------------------------------------------------------------------
-- environmental_data: observed (measured) values next to the model values
-- ---------------------------------------------------------------------------
-- Water temperature from a NOAA CO-OPS station (the trip's own, else the
-- nearest one with a sensor) or the NDBC buoy, mean over the trip window.
-- water_temp_c keeps the Open-Meteo Marine (model) value.
ALTER TABLE environmental_data ADD COLUMN observed_water_temp_c REAL;
-- Source of the preferred water temperature: coops:<id> | ndbc:<id> | open-meteo
ALTER TABLE environmental_data ADD COLUMN water_temp_source TEXT;

-- NDBC buoy observations over the trip window (spot's ndbc_buoy).
ALTER TABLE environmental_data ADD COLUMN buoy_source TEXT;             -- ndbc:<id>
ALTER TABLE environmental_data ADD COLUMN buoy_wave_height_m REAL;      -- mean WVHT
ALTER TABLE environmental_data ADD COLUMN buoy_dominant_period_s REAL;  -- mean DPD
ALTER TABLE environmental_data ADD COLUMN buoy_water_temp_c REAL;       -- mean WTMP
ALTER TABLE environmental_data ADD COLUMN buoy_wind_speed_mps REAL;     -- mean WSPD
ALTER TABLE environmental_data ADD COLUMN buoy_wind_gust_mps REAL;      -- max GST
ALTER TABLE environmental_data ADD COLUMN buoy_wind_direction_deg INTEGER; -- circular mean
-- Source of the preferred wave height: ndbc:<id> | open-meteo
ALTER TABLE environmental_data ADD COLUMN wave_height_source TEXT;

-- Total precipitation in the 72 h before the trip start (Open-Meteo hourly).
ALTER TABLE environmental_data ADD COLUMN rain_72h_mm REAL;

-- ---------------------------------------------------------------------------
-- Daily conditions per area (#47, #48). An area is the set of spots sharing
-- a NOAA tide station ('station:<id>'); a spot without a station is its own
-- area ('spot:<id>'). Weather is fetched at the mean position of the area's
-- spots. date is the local calendar date. SI units.
-- ---------------------------------------------------------------------------
CREATE TABLE daily_conditions (
    area_key            TEXT NOT NULL,
    date                TEXT NOT NULL,          -- YYYY-MM-DD, local
    lat                 REAL,                   -- point used for weather
    lon                 REAL,
    water_temp_c        REAL,                   -- daily mean
    water_temp_source   TEXT,                   -- coops:<id> | ndbc:<id> | open-meteo
    air_temp_c          REAL,                   -- daily mean
    air_temp_min_c      REAL,
    air_temp_max_c      REAL,
    wind_speed_mps      REAL,                   -- daily mean
    wind_gust_max_mps   REAL,
    wind_direction_deg  INTEGER,                -- dominant
    pressure_msl_hpa    REAL,                   -- daily mean
    precipitation_mm    REAL,                   -- daily total
    rain_72h_mm         REAL,                   -- total of the 3 previous days
    updated_at          TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (area_key, date)
);

-- Daily mean discharge per USGS gauge (#49), as written in spots.usgs_gauge.
CREATE TABLE river_discharge (
    gauge               TEXT NOT NULL,
    date                TEXT NOT NULL,          -- YYYY-MM-DD (gauge local day)
    discharge_cfs       REAL,
    approval            TEXT,                   -- Approved | Provisional
    updated_at          TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (gauge, date)
);

-- Daily rows per spot: the spot's area plus its gauge's discharge.
CREATE VIEW spot_daily_conditions AS
SELECT
    s.id AS spot_id,
    s.name AS spot,
    d.*,
    r.discharge_cfs
FROM spots s
JOIN daily_conditions d
  ON d.area_key = CASE
        WHEN s.noaa_tide_station IS NOT NULL AND s.noaa_tide_station != ''
        THEN 'station:' || s.noaa_tide_station
        ELSE 'spot:' || s.id END
LEFT JOIN river_discharge r ON r.gauge = s.usgs_gauge AND r.date = d.date;

-- ---------------------------------------------------------------------------
-- trip_conditions: observed sources beat the model. Order per condition:
-- manual (trips.obs_*) > measured (CO-OPS / NDBC) > Open-Meteo.
-- Mirrors pipeline.db.CONDITION_FIELDS. log_sheet reads its columns, so it
-- picks this up without being rebuilt.
-- ---------------------------------------------------------------------------
DROP VIEW trip_conditions;

CREATE VIEW trip_conditions AS
SELECT
    t.id AS trip_id,
    COALESCE(t.obs_condition, e.weather_condition, e.weather_category)  AS condition,
    COALESCE(t.obs_wind_dir, e.wind_cardinal)                           AS wind_direction,
    COALESCE(t.obs_wind_speed_mph, ROUND(e.wind_speed_mps * 2.23694, 1)) AS wind_speed_mph,
    COALESCE(t.obs_wind_gust_mph, ROUND(e.wind_gust_mps * 2.23694, 1))   AS wind_gust_mph,
    COALESCE(t.obs_wave_height_ft,
             ROUND(COALESCE(e.buoy_wave_height_m, e.wave_height_m) * 3.28084, 1)) AS wave_height_ft,
    t.obs_sea_state                                                     AS sea_state,
    COALESCE(t.obs_tide, e.tide_stage, e.tide_phase)                    AS tide,
    COALESCE(t.obs_barometer_inhg, ROUND(e.pressure_msl_hpa * 0.02953, 2)) AS barometer_inhg,
    COALESCE(t.obs_water_temp_f,
             ROUND(COALESCE(e.observed_water_temp_c, e.water_temp_c) * 9.0 / 5 + 32, 1)) AS water_temp_f,
    COALESCE(t.obs_air_temp_f, ROUND(e.air_temp_c * 9.0 / 5 + 32, 1))    AS air_temp_f,
    t.water_clarity                                                     AS water_clarity,
    e.buoy_dominant_period_s                                            AS wave_period_s,
    ROUND(e.rain_72h_mm / 25.4, 2)                                      AS rain_72h_in,
    CASE WHEN t.obs_water_temp_f IS NOT NULL THEN 'manual'
         ELSE e.water_temp_source END                                   AS water_temp_source,
    CASE WHEN t.obs_wave_height_ft IS NOT NULL THEN 'manual'
         ELSE e.wave_height_source END                                  AS wave_height_source
FROM trips t
LEFT JOIN environmental_data e ON e.trip_id = t.id;
