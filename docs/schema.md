# Schema v2

The database follows the **Log** tab of the "Fishing Log" spreadsheet. Every
sheet column is tagged by where its value comes from:

- **manual**: what you entered or reported (sheet, SMS/Telegram, CLI).
- **API**: fetched by `fishing-log enrich` into `environmental_data`.
- **derived**: computed from other columns.

Several conditions have both an observed (manual) and an API value. They are
stored side by side: observed values live on `trips` as `obs_*` columns, API
values live in `environmental_data`. The **observed value wins** when present.
This rule is implemented in the `trip_conditions` view and in
`pipeline.db.effective_conditions()` / `effective_value()`.

## Migrations

`PRAGMA user_version` holds the schema version. `pipeline/migrations/` holds
numbered files (`NNNN_name.sql`, or `NNNN_name.py` with `migrate(conn)`),
applied in order by `pipeline.db.migrate()`. Each one runs in its own
transaction together with its version bump, with foreign keys off and a
`PRAGMA foreign_key_check` before commit. `init_db()` (called by every CLI
command) runs pending migrations. `fishing-log db migrate` does the same
explicitly.

| Version | File | What it does |
|---|---|---|
| 1 | `0001_initial.sql` | Original FIT-centric schema (`IF NOT EXISTS`, so pre-runner DBs at `user_version = 0` pass through) |
| 2 | `0002_schema_v2.sql` | Spots, trips rebuild (nullable lat/lon), trip_spots/trip_lures, observations (migrated from `catches`, which is dropped), tips, new env columns, views |
| 3 | `0003_backfill_local_times.py` | Fills `tz`, `start_local`, `end_local` for migrated trips from their UTC times |
| 4 | `0004_enrichment.sql` | Enrichment columns on `environmental_data` (weather code/condition, tide stages, high tides, station name, moon phase name, season), `condition_snapshots` table, views rebuilt |
| 5 | `0005_xlsx_import.sql` | `trips.source_key` (unique), `trips.import_flags` (JSON), `trips.obs_moon_illumination_pct` / `obs_moon_phase`, `tips.source_key` (unique), for `import-xlsx` |
| 6 | `0006_trip_capture.sql` | Trip capture: `trips.parsed_json`/`parser_schema_version`/`parsed_at`, `spots.needs_review`, `observations.from_parser`, `tips.trip_id`, tables `trip_messages`, `trip_photos`, `bot_drafts`, `bot_seen_messages` |
| 7 | `0007_observed_daily.sql` | Measured marine data on `environmental_data` (`observed_water_temp_c`, `water_temp_source`, `buoy_*`, `wave_height_source`), `rain_72h_mm`; tables `daily_conditions`, `river_discharge`; view `spot_daily_conditions`; `trip_conditions` rebuilt to prefer measured values |
| 8 | `0008_bot_followups.sql` | Table `bot_followups`: debrief follow-up questions the bot asked about a saved trip (`keys`, `questions`, `status` open/answered/skipped/expired); at most one open round per chat |
| 9 | `0009_fit_match.sql` | `trips.fit_activity_key` (unique when set) and `trips.fit_filled` (JSON) for attaching FIT activities to existing trips; index on `gps_track(trip_id, ts)` |

### FIT activities on existing trips (0009)

`fishing-log ingest` attaches a FIT activity to a trip that overlaps it in
time instead of creating a new trip (`pipeline/ingest_fit.py`, rules in its
module docstring):

- Candidates are trips without a FIT activity (`fit_file_path` and
  `fit_activity_key` NULL). A trip matches when its UTC window, widened by
  `FIT_MATCH_TOLERANCE_MIN` (default 60) minutes on each side, overlaps the
  activity's session window; a trip with one time uses it as both ends. The
  largest real overlap wins, then the closest midpoint, then the lowest id.
  With no timed match, a single untimed trip whose `trip_date` is the
  activity's local date matches; several are ambiguous and the file is not
  ingested.
- Attaching writes `gps_track`, `fit_file_path`, `fit_activity_key`, and fills
  only empty values: `lat`/`lon`, missing `start_time`/`end_time` (+
  `start_local`/`end_local`, `tz`), `duration_hours`; when the trip has no
  spots, the nearest spot within `SPOT_MATCH_RADIUS_KM` and `noaa_station_id`.
  `trip_date`, `source`, notes, observed conditions and parser columns are
  never touched. `fit_filled` records the filled fields.
- `fit_activity_key` is `<manufacturer>:<serial>:<time_created>` from the FIT
  `file_id` message (else `start:<session start>`). An activity is already
  ingested when its path, its key, or (for FIT trips from before 0009) its
  start time matches a trip; it is then skipped, or with
  `skip_if_exists=False` its track is replaced, never duplicated.

### Trip capture (0006)

Trips created from messages (`fishing-log add`, Telegram bot) store their raw
messages in `trip_messages` (ordered; `kind` text or location, `sent_at` UTC,
`asked` = questions the bot asked before that message, pins keep the `spot_id`
they resolved to). Raw text is the source of truth: `fishing-log reparse`
re-runs the parser and rebuilds only the parser-owned parts: the trip columns
in `pipeline.capture.PARSER_TRIP_COLS`, `observations` with `from_parser = 1`,
`tips` with `trip_id` set, and `trip_spots`.

ParsedTrip → schema v2: `trip.date/start_time/end_time` → `trip_date`,
`start_local`/`end_local` (+ UTC, `tz`, `duration_hours`); `trip_type` (kayak →
boat, noted in `notes`); `bait.present/type` → `bait_present`/`bait_type`;
observed wind/sea/clarity/temps/sky → `obs_*`/`water_clarity`; catch and bait
tide stages → `obs_tide`; notes, technique and extra observations → `notes`;
`my_catches` → observations `who='me'`; `others` → `who='other'`; `lessons` →
`tips` (trip's first spot, season from the date). The spot is looked up by
name/alias (`find_spot`); an unknown one becomes a placeholder spot with
`needs_review = 1` (coordinates from a location pin when there is one).

### Debrief follow-ups (0008)

After the bot saves a trip it asks for manual-only fields the parse left empty
(`pipeline/bot/followups.py`, in priority order: catch outcome, lure, water
clarity, baitfish, lure oz), skipping fields the parser already flagged as
uncertain. Each round is a `bot_followups` row; the keys of every round for a
trip count towards a cap of two questions per trip and are never asked again.
The answer is stored like any other message in `trip_messages` (its `asked`
holds the questions) and the trip is re-parsed from all its messages, so
`fishing-log reparse` reproduces it.

v1 → v2 data mapping: trips keep id, times, GPS, location_name, notes, FIT
path and station. `source` becomes `garmin` if a FIT path is set, otherwise
`xlsx` (the only other v1 importer is the Google Sheets CSV). Each `catches`
row becomes one `observations` row with `who='me'`, `qty=1`,
`weight_kg → max_weight_lb` (×2.20462) and `length_cm → max_length_in` (÷2.54).

## Tables

| Table | Purpose |
|---|---|
| `spots` | Gazetteer. Columns match the spots JSON format (`$FISHING_LOG_DATA_DIR/spots.json`, example in `seed/spots.example.json`): `name` (unique, case-insensitive), `lat`, `lon`, `type` (surf/boat/both), `region`, `noaa_tide_station`, `noaa_tide_station_name`, `ndbc_buoy`, `usgs_gauge`, `confidence` (high/medium/low), `notes` |
| `spot_aliases` | `aliases` from the seed, one row each (case-insensitive) |
| `trips` | One row per trip. `trip_date`, UTC `start_time`/`end_time`, local `start_local`/`end_local` (ISO with offset) + `tz`, optional `lat`/`lon`, `trip_type` (surf/boat), `season` override, `bait_present`, `bait_type`, `water_clarity`, `notes`, `comments`, `raw_text`, `source` (sms/telegram/xlsx/garmin/manual), observed conditions `obs_*` |
| `trip_spots` | Ordered spots per trip (multi-spot trips) |
| `trip_lures` | Ordered lures used per trip with `lure_oz` |
| `observations` | Catches and reports: `who` (me/other/report), `species`, `qty`, `max_weight_lb`, `max_length_in`, `lure`, `lure_oz`, `kept`, `observed_at` (UTC), `tide_stage`, optional `spot_id`, `notes` |
| `environmental_data` | API and computed values per trip (SI units, UTC). See below |
| `condition_snapshots` | Hourly conditions over the trip window: `ts` (UTC, on the hour, from the hour at/before start to the hour at/after end), `wind_speed_mps`, `wind_direction_deg`, `wind_gust_mps`, `air_temp_c`, `pressure_msl_hpa`, `cloudcover_pct`, `precipitation_mm`, `weather_code`, plus `wave_height_m` and `water_temp_c` (SST) when the Marine API covers the point. Unique per (`trip_id`, `ts`) |
| `tips` | `text`, optional `spot_id`, `season`, `conditions` (JSON object), `source` |
| `gps_track` | FIT track points; the trip they belong to may be a captured trip the activity was attached to (0009) |

Helpers in `pipeline/db.py`: `connect()` (connection context manager),
`migrate()`, `upsert_spot` / `get_spot` / `list_spots` / `delete_spot` /
`add_spot_alias`, `find_spot()` (exact name → alias → punctuation-insensitive →
difflib fuzzy, all case-insensitive), `resolve_spots()` (comma-separated Spot
cells), `load_spots()`, `insert_trip(trip, spot_ids)`, `add_trip_lures`,
`insert_observation` / `get_observations`, `insert_tip` / `query_tips`,
`effective_conditions`, `log_sheet`, `get_env`, `replace_condition_snapshots` /
`get_condition_snapshots`, and `conditions_at(trip_id, ts)` (the snapshot
nearest a timestamp such as an observation's `observed_at`, or None if none is
within 90 minutes).

### `environmental_data`

Filled by `fishing-log enrich` (`pipeline/fetch_env.py`; derivations in
`pipeline/derive_metrics.py`). `enrich --all` handles trips without a row;
`--all --refresh` recomputes every trip; `enrich <id>` always recomputes. On a
recompute, if one API fails, the previously stored values for that source are
kept.

| Group | Columns | How |
|---|---|---|
| Weather (Open-Meteo) | `wind_speed_mps`, `air_temp_c` (means), `wind_direction_deg` (circular mean) / `wind_cardinal`, `wind_gust_mps` (max), `cloudcover_pct`, `precipitation_mm` (sum), `pressure_msl_hpa` (at midpoint), `pressure_3h_before`, `pressure_trend`, `weather_category` | Hourly values within the trip window |
| | `weather_code`, `weather_condition` | Most severe WMO code in the window (same rule as Open-Meteo's daily code) and its label, e.g. `Partly cloudy`, `Light rain`, `Thunderstorm` |
| Marine (Open-Meteo) | `water_temp_c`, `wave_height_m` | Model means over the window (kept even when a measured value exists) |
| Rain | `rain_72h_mm` | Open-Meteo hourly precipitation summed over the 72 h before the trip start (NULL if more than 6 of those hours are missing) |
| Measured water temp (NOAA CO-OPS) | `observed_water_temp_c` | Mean hourly `water_temperature` within the window (±30 min) at the trip's tide station; if it has no reading, the nearest CO-OPS stations with a water temperature sensor (metadata API `type=watertemp`, up to 3 within `WATER_TEMP_RADIUS_KM`); else the buoy's `buoy_water_temp_c` |
| Buoy (NDBC) | `buoy_source` (`ndbc:<id>`), `buoy_wave_height_m`, `buoy_dominant_period_s`, `buoy_water_temp_c`, `buoy_wind_speed_mps` (means), `buoy_wind_gust_mps` (max), `buoy_wind_direction_deg` (circular mean) | Standard meteorological records within the window (±30 min) from the first trip spot with an `ndbc_buoy` (GPS trips: nearest spot within `SPOT_MATCH_RADIUS_KM`). Yearly `historical/stdmet` files for finished years, monthly files for the current year, `realtime2` for the last 45 days |
| Sources | `water_temp_source`, `wave_height_source` | Which value is preferred: `coops:<id>` / `ndbc:<id>` (measured) before `open-meteo` (model). The views and `effective_conditions()` follow the same order |
| Tides (NOAA hilo) | `tide_station_id`, `tide_station_name` | Station used (trip's own, else first spot's). Name from the spots gazetteer, else NOAA metadata API |
| | `tide_stage_start`, `tide_stage` (midpoint), `tide_stage_end` | `incoming` / `slack high` / `outgoing` / `slack low`. Slack = within `derive_metrics.SLACK_WINDOW` (30 min, inclusive) of a predicted high/low; otherwise incoming after a low, outgoing after a high |
| | `hours_from_high_start`, `hours_from_high`, `hours_from_high_end` | Signed hours from the nearest high: negative before it, positive after |
| | `high_tide_utc`, `high_tides_utc` | The high nearest the trip midpoint; JSON array of all highs on the trip's local date |
| | `tide_phase`, `mins_to_next_high`, `mins_to_next_low` | Legacy rising/falling at midpoint (kept for `analyze`) |
| Astronomy (ephem, local) | `sunrise_utc`, `sunset_utc`, `solar_noon_utc` | For the trip's local date; NULL sunrise/sunset during polar day/night |
| | `trip_sun_phase` | pre-dawn / dawn / morning / afternoon / dusk / night at midpoint |
| | `moon_illumination_pct`, `moon_phase_name` | At midpoint. Name from moon–sun elongation in eight 45° sectors (New Moon, Waxing Crescent, First Quarter, ...) |
| | `season` | Meteorological season of the local date, flipped south of the equator |
| | `tide_type` | spring/neap (within 2 days of new/full moon) |

Buoy wind is stored but not used for the Wind columns: buoys are usually
offshore and measure at 4–5 m, so the Open-Meteo wind at the spot stays the
effective value. `trip_conditions` also has `wave_period_s` (buoy dominant
period), `rain_72h_in`, and `water_temp_source` / `wave_height_source`
(`manual` when the observed `obs_*` value wins).

`enrich` also sets `observations.tide_stage` for the trip's observations that
have an `observed_at` inside the predictions' range and no stage yet (stages
you entered are never overwritten).

When a trip has no GPS, `get_trip()` falls back to its first spot's lat/lon
and NOAA station, so `enrich` works for spot-only trips.

## Daily conditions (`fishing-log daily`)

`pipeline/daily.py` keeps a conditions series for every day, not just trip
days, so trends and base rates can be computed.

**Grouping key.** An *area* is the set of spots that share a NOAA tide
station, keyed `station:<id>`; a spot without a station is its own area,
keyed `spot:<id>` (`db.area_key()`). Spots with the same station are close to
each other and share a water temperature source, so this needs one set of
requests per station rather than per spot. Weather is fetched at the mean
position of the area's spots, in the area's local timezone. Spots without
coordinates are left out.

| Table / view | Key | Columns |
|---|---|---|
| `daily_conditions` | (`area_key`, `date`) | `lat`/`lon` (weather point), `water_temp_c` (daily mean) + `water_temp_source`, `air_temp_c` (mean), `air_temp_min_c`, `air_temp_max_c`, `wind_speed_mps` (mean), `wind_gust_max_mps`, `wind_direction_deg` (dominant), `pressure_msl_hpa` (mean), `precipitation_mm` (total), `rain_72h_mm`, `updated_at` |
| `river_discharge` | (`gauge`, `date`) | `discharge_cfs` (USGS daily mean, parameter 00060 / statistic 00003), `approval` (Approved / Provisional). `gauge` is `spots.usgs_gauge` as written |
| `spot_daily_conditions` (view) | per spot and date | The spot's area row plus its gauge's `discharge_cfs` |

Sources per day:

- **Weather**: Open-Meteo daily aggregates, one request per calendar year
  (archive; historical-forecast for the last `ARCHIVE_LAG_DAYS`).
- **Water temperature**: daily mean of hourly CO-OPS readings (station local
  time, at least 6 readings) at the area's station, else at the nearest
  stations with a sensor, else the daily mean of an area spot's NDBC buoy,
  else Open-Meteo Marine SST.
- **`rain_72h_mm`**: total precipitation of the three days before `date`, i.e.
  the 72 h before local midnight that starts the day (NULL if one is
  missing). On trips the same feature is `environmental_data.rain_72h_mm`,
  measured back from the trip start.
- **Discharge**: USGS Water Data OGC API
  (`api.waterdata.usgs.gov/ogcapi/v1/collections/daily`), which replaces the
  legacy Water Services `/nwis/dv` endpoint. The legacy endpoint is only a
  fallback while it still answers. Set `USGS_API_KEY` for a higher rate limit.

`fishing-log daily --backfill [--since YYYY-MM-DD]` fetches from `--since`
(default `DAILY_SINCE`, 2018-01-01) to yesterday. Plain `fishing-log daily`
resumes 10 days (`daily.LOOKBACK_DAYS`) before each area's and gauge's last
stored day, which also replaces provisional values, so it suits a nightly
cron job, for example:

```cron
30 5 * * *  cd /path/to/fishing-log && uv run fishing-log daily >> data/daily.log 2>&1
```

A refetch that returns nothing for a column keeps the stored value.

## HTTP cache and retries

`pipeline/httpcache.py` wraps the public APIs: timeouts, up to 2 retries
with exponential backoff on connection errors, HTTP 429 and 5xx (read
timeouts are retried once, Open-Meteo calls once in total), and an on-disk
cache under `$FISHING_LOG_DATA_DIR/cache/`. NDBC yearly and finished monthly
files and data for date ranges that ended 45+ days ago are kept forever;
recent ranges for 6 h (NDBC realtime: 1 h); the CO-OPS station list for 30
days; a 404 is remembered for a day. Delete the directory to start over.

## `log_sheet` view: column → source

One row per trip, the sheet's 31 columns in order, in the sheet's units.
"Observed → API" means the observed `trips.obs_*` value wins, otherwise the
`environmental_data` value converted to sheet units.

| # | Column | Source | Expression |
|---|---|---|---|
| 1 | Date | manual | `trips.trip_date` |
| 2 | Season | derived | `trips.season` if set, else `environmental_data.season`, else from month (Dec–Feb Winter, Mar–May Spring, Jun–Aug Summer, Sep–Nov Fall) |
| 3 | Start Time | manual | `trips.start_local` → HH:MM |
| 4 | End Time | manual | `trips.end_local` → HH:MM |
| 5 | Sunrise | derived | `environmental_data.sunrise_utc` → local HH:MM |
| 6 | Sunset | derived | `environmental_data.sunset_utc` → local HH:MM |
| 7 | Condition | observed → API | `obs_condition` / `weather_condition` / `weather_category` |
| 8 | Wind Direction | observed → API | `obs_wind_dir` / `wind_cardinal` |
| 9 | Wind Speed (Avg) | observed → API | `obs_wind_speed_mph` / `wind_speed_mps` × 2.23694 (mph) |
| 10 | Wind Gust | observed → API | `obs_wind_gust_mph` / `wind_gust_mps` × 2.23694 (mph) |
| 11 | Wave Height | observed → measured → API | `obs_wave_height_ft` / `buoy_wave_height_m` / `wave_height_m`, × 3.28084 (ft), else `obs_sea_state` text |
| 12 | Moon Phase (%) | derived | `environmental_data.moon_illumination_pct`, rounded to a whole percent |
| 13 | Tide | observed → API | `obs_tide` (comma-separated) / `tide_stage` (midpoint) / legacy `tide_phase` |
| 14 | High Tide Time | observed → API/derived | `obs_high_tide_time`, else `high_tide_utc`, else trip midpoint + `mins_to_next_high`, as local HH:MM |
| 15 | High Tide Location | observed → API → derived | `obs_high_tide_location` / `tide_station_name` / first spot's `noaa_tide_station_name` / `tide_station_id` |
| 16 | Barometer | observed → API | `obs_barometer_inhg` / `pressure_msl_hpa` × 0.02953 (inHg) |
| 17 | Water Temp | observed → measured → API | `obs_water_temp_f` / `observed_water_temp_c` (CO-OPS or NDBC) / `water_temp_c` (Open-Meteo), → °F |
| 18 | Ambient Temp | observed → API | `obs_air_temp_f` / `air_temp_c` → °F |
| 19 | Bait Present | manual | `trips.bait_present` → Yes/No |
| 20 | Bait Type | manual | `trips.bait_type` |
| 21 | Spot | manual | linked spot names in order (`trip_spots`), else legacy `location_name` |
| 22 | Fish Caught | derived | Yes if my observations' total `qty` > 0, else No |
| 23 | Lures | manual | `trip_lures.lure` in order, else distinct lures on my observations |
| 24 | Weight | manual | lure weights in oz (`trip_lures.lure_oz`, else from observations) |
| 25 | Notes | manual | `trips.notes` |
| 26 | Type | manual | `trips.trip_type` → Surf/Boat |
| 27 | Comments | manual | `trips.comments` |
| 28 | Species | derived | distinct species of my observations (`who='me'`), first-seen order |
| 29 | Qty | derived | sum of my observations' `qty` (0 if none) |
| 30 | Max Weight | derived | max of my observations' `max_weight_lb` |
| 31 | Water Clarity | manual | `trips.water_clarity` (no API source) |

Multi-valued cells (Spot, Lures, Weight, Tide, Species) are joined with `", "`.
Local times use the UTC offset stored in `trips.start_local`. They are NULL
when the trip has no local start time.

## Workbook import (`fishing-log import-xlsx`)

`pipeline/import_xlsx.py` maps each Log sheet column to the fields above
(full table in its module docstring). Observed values go to the `obs_*`
columns; the moon phase goes to `trips.obs_moon_illumination_pct` /
`obs_moon_phase` (the `log_sheet` view still shows the API value only).
Sunrise and Sunset are not stored: enrichment computes them, and the importer
only uses them to repair end times.

- **Idempotency**: `trips.source_key` hashes the sheet name, date, start time,
  normalized Spot cell and the occurrence number of that combination;
  `tips.source_key` hashes the sheet name and normalized note text. Existing
  keys are skipped; a row edited since its import is reported
  (`changed_since_import`) but not updated.
- **Repairs** are listed per trip in `trips.import_flags` as
  `{"category", "message", "original", ...}` objects and counted in the report:
  `excel_date_range` (a typed "a-b" range that Excel stored as a date; midpoint
  stored, wave-height ranges also kept in `obs_sea_state`), `range_value`,
  `open_ended_value` ("NN+"), `time_missing_pm`, `time_overnight`,
  `time_ambiguous`, `unknown_spot`, `spot_fuzzy_match`, `catch_qty_unknown`,
  `catch_conflict`, `catch_mismatch`, `weight_lure_mismatch`, `unparsed_value`.
- **Placeholder rows** (only date, season and times) are skipped with an
  `incomplete_row` warning rather than imported as fishless trips.
- **Unknown spots** become placeholder `spots` rows (no coordinates,
  `confidence = 'low'`); add them to spots.json under the same name or as an
  alias to fill them in.
- **Tips**: each note row is a tip (`source = 'xlsx:<sheet>'`). Multi-cell
  rows read as "label: text"; a short lone cell at the top of a block (or a
  year / season phrase) is a heading prefixed to the notes below it. Season
  comes from season words, a leading M/D date or month names; the spot from a
  label naming a spot or the single spot the text mentions. FL Notes tips get
  `conditions = {"region": "Florida"}`.

## Workbook export (`fishing-log export-xlsx`)

`pipeline/export_xlsx.py` writes the `log_sheet` view to a **Log** sheet with
the headers above, in order. Every header must map to an import-xlsx field
(`import_xlsx.log_field`), so an export can be imported again. Date and the
time columns are written as date / time-of-day cells; the other values as the
view returns them, except that a single lure Weight becomes a number and, for
trips with several species, Qty and Max Weight hold one value per species
(when the per-species catches add up to the view's total). `--since` /
`--until` filter on Date.
