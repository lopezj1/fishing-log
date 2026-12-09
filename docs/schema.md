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
| `gps_track` | FIT track points (unchanged) |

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
| Marine (Open-Meteo) | `water_temp_c`, `wave_height_m` | Means over the window |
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

`enrich` also sets `observations.tide_stage` for the trip's observations that
have an `observed_at` inside the predictions' range and no stage yet (stages
you entered are never overwritten).

When a trip has no GPS, `get_trip()` falls back to its first spot's lat/lon
and NOAA station, so `enrich` works for spot-only trips.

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
| 11 | Wave Height | observed → API | `obs_wave_height_ft` / `wave_height_m` × 3.28084 (ft), else `obs_sea_state` text |
| 12 | Moon Phase (%) | derived | `environmental_data.moon_illumination_pct`, rounded to a whole percent |
| 13 | Tide | observed → API | `obs_tide` (comma-separated) / `tide_stage` (midpoint) / legacy `tide_phase` |
| 14 | High Tide Time | observed → API/derived | `obs_high_tide_time`, else `high_tide_utc`, else trip midpoint + `mins_to_next_high`, as local HH:MM |
| 15 | High Tide Location | observed → API → derived | `obs_high_tide_location` / `tide_station_name` / first spot's `noaa_tide_station_name` / `tide_station_id` |
| 16 | Barometer | observed → API | `obs_barometer_inhg` / `pressure_msl_hpa` × 0.02953 (inHg) |
| 17 | Water Temp | observed → API | `obs_water_temp_f` / `water_temp_c` → °F |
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
