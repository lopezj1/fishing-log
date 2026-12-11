# Fishing Log

Personal saltwater fishing log pipeline. Ingests Garmin `.FIT` activity files, enriches trips with environmental data from free public APIs, and analyzes catch rates against conditions like tide phase, pressure trend, and sun phase.

## Features

- **FIT ingestion** — decode Garmin activity exports into a local SQLite database with full GPS track
- **Environmental enrichment** — automatically fetches weather, water temp, wave height, tides, and solar events for each trip
- **Catch logging** — interactive CLI entry or bulk CSV import
- **Legacy import** — import historical trips from Google Sheets CSV exports
- **Similar-trip search** — past trips with the most similar conditions (spot, season, tide, moon, light, wind, pressure, water temp) and how they went
- **Fishing pal** — ask questions about your log in Telegram (or `fishing-log ask`); answers cite the trips and tips they come from
- **Go/no-go** — "should I go tonight, and where?": the best spot and window from the forecast, similar past trips and your tips (`fishing-log recommend`, `/go`)
- **Pattern analysis** — catch rate tables grouped by tide phase, pressure trend, weather, wind, and more
- **CSV export** — export summaries to `reports/` for use in spreadsheets

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (recommended) or pip

## Installation

```bash
git clone <repo-url>
cd fishing-log

# with uv (recommended)
uv sync

# or with pip
pip install -e .
```

## Configuration

Copy `.env.example` to `.env` and set your data directory:

```bash
cp .env.example .env
```

```env
# .env
FISHING_LOG_DATA_DIR=/path/to/your/nas/fishing-log   # optional
ANTHROPIC_API_KEY=sk-ant-...                          # trip parser
TELEGRAM_BOT_TOKEN=...                                # Telegram bot (see below)
TELEGRAM_ALLOWED_CHAT_ID=...
```

`config.py` loads `.env` automatically; variables already set in your shell take precedence. `.env` is gitignored, so never put keys in `.env.example`.

The database (`fishing_log.db`) and FIT files (`fits/`) both live under `FISHING_LOG_DATA_DIR`. If unset, defaults to `data/` inside the project root.

### Settings

All settings are optional environment variables (set them in `.env` or your shell). `config.py` is the single place that reads them, validates them and applies defaults; a blank value means the default.

| Variable | Default | Purpose |
|----------|---------|---------|
| `FISHING_LOG_DATA_DIR` | `data/` in the repo | Database, FIT files, `spots.json`, glossary, eval cases |
| `DEFAULT_TZ` | `America/New_York` | Timezone for trips without GPS or spot coordinates |
| `SPOT_MATCH_RADIUS_KM` | `10` | GPS trips are linked to the nearest spot within this distance |
| `DEFAULT_NOAA_STATION` | unset | Tide station when no spot provides one (unset: skip tides for those trips) |
| `WATER_TEMP_RADIUS_KM` | `40` | Use the nearest CO-OPS water temperature station within this distance when the spot's station has no sensor |
| `DAILY_SINCE` | `2018-01-01` | First day of `fishing-log daily --backfill` |
| `USGS_API_KEY` | unset | Optional api.data.gov key for the USGS Water Data API |
| `DISPLAY_TEMP_UNIT` | `F` | `C` or `F` |
| `DISPLAY_SPEED_UNIT` | `mph` | `mps`, `mph` or `knots` |
| `DISPLAY_LENGTH_UNIT` | `in` | `cm` or `in` |
| `DISPLAY_WEIGHT_UNIT` | `lb` | `kg` or `lb` |
| `RECOMMEND_MAX_WIND_MPS` | `11` | Go/no-go: sustained wind (m/s, ~25 mph) that makes a window a hard no-go |
| `RECOMMEND_MAX_GUST_MPS` | `15` | Go/no-go: gusts (m/s, ~34 mph) for a hard no-go |
| `RECOMMEND_MAX_WAVE_M` | `2.5` | Go/no-go: wave height (m) for a hard no-go |
| `RECOMMEND_CAUTION_WIND_MPS` / `_GUST_MPS` / `_WAVE_M` | `8` / `11` / `1.5` | Go/no-go: levels that cost points but are not a no-go |

> The database always stores SI units (°C, m/s, cm, kg). Display units only affect analysis output and the fishing pal's answers.

### Spots and NOAA stations

Your fishing spots (coordinates, aliases, NOAA tide station, buoy, gauge) live in `$FISHING_LOG_DATA_DIR/spots.json`, outside the repo; `seed/spots.example.json` shows the format with fictional spots. Load or update them with:

```bash
fishing-log spots load
```

A trip's NOAA tide station is resolved in this order:

1. the `noaa_tide_station` of the trip's own spots;
2. the station of the nearest spot within `SPOT_MATCH_RADIUS_KM` of the trip's GPS position (FIT ingest also links the trip to the nearest spot within that radius);
3. `DEFAULT_NOAA_STATION`, if set.

## Usage

### Ingest FIT files

Export activities from Garmin Connect ("Export Original" or bulk Data Export), place the `.fit` files in `<FISHING_LOG_DATA_DIR>/fits/`, then run:

```bash
# Ingest all new FIT files
fishing-log ingest --all

# Ingest a single file
fishing-log ingest path/to/activity.fit
```

Already-ingested files are skipped automatically.

### Enrich with environmental data

Fetches weather and tides for each trip from free public APIs (no API keys required) and computes sun, moon and season locally:

```bash
# Enrich all trips missing environmental data
fishing-log enrich --all

# Recompute every trip, including ones already enriched
fishing-log enrich --all --refresh

# Enrich (or re-enrich) a specific trip
fishing-log enrich 42
```

Besides the per-trip summary, `enrich` stores hourly condition snapshots over
the trip window (`db.conditions_at(trip_id, ts)` returns the conditions at,
say, a catch time) and fills the tide stage of timed observations that have none.

Measured values beat model values: water temperature comes from the spot's
NOAA CO-OPS station (or the nearest one with a sensor, or the spot's NDBC
buoy) before Open-Meteo Marine, and wave height from the buoy before
Open-Meteo. Both are stored, with `water_temp_source` / `wave_height_source`
tags (`coops:<id>`, `ndbc:<id>`, `open-meteo`). `enrich --all --refresh`
fills these for trips enriched before.

**APIs used:**
| Data | Source |
|---|---|
| Weather (wind, gust, temp, pressure, clouds, rain, rain in previous 72 h, WMO condition) | [Open-Meteo Archive / Historical Forecast](https://open-meteo.com/) |
| Water temp, wave height (model) | [Open-Meteo Marine](https://marine-api.open-meteo.com/) |
| Tide predictions (high/low), station name, measured water temp | [NOAA CO-OPS](https://tidesandcurrents.noaa.gov/api/) |
| Wave height, dominant period, water temp, wind (measured) | [NDBC buoys](https://www.ndbc.noaa.gov/) |
| River discharge (daily mean) | [USGS Water Data API](https://api.waterdata.usgs.gov/) |
| Sunrise, sunset, solar noon, moon illumination and phase, season | computed locally with [ephem](https://rhodesmill.org/pyephem/) |

Responses are cached under `$FISHING_LOG_DATA_DIR/cache/` (NDBC yearly files
especially) and failed requests are retried with backoff.

### Daily conditions series

Conditions for every day, per area (spots that share a tide station), plus
daily river discharge for every `usgs_gauge` in your spots:

```bash
# First run: everything since DAILY_SINCE (default 2018-01-01), or --since
fishing-log daily --backfill
fishing-log daily --backfill --since 2022-01-01

# Nightly: resumes a few days before the last stored day
fishing-log daily
```

Rows go to `daily_conditions` and `river_discharge`; the
`spot_daily_conditions` view joins them per spot. See
[docs/schema.md](docs/schema.md#daily-conditions-fishing-log-daily).

### Log catches

Interactive prompt to add catches to an existing trip:

```bash
fishing-log log-catch <trip_id>
```

Prompts for species, quantity, time caught, max weight (lb), lure and lure weight (oz), kept/released, and notes. Time is entered in local time and stored as UTC. Catches are stored in the `observations` table.

### Import legacy data

**The Fishing Log workbook (.xlsx):**

```bash
fishing-log import-xlsx --dry-run     # report only (runs on a throwaway DB copy)
fishing-log import-xlsx               # default: $FISHING_LOG_DATA_DIR/Fishing Log.xlsx
fishing-log import-xlsx path/to/log.xlsx --verbose
```

The **Log** sheet becomes trips (with spots, lures and catches); the **Notes**
and **FL Notes** sheets become tips (FL Notes tagged `region: Florida`). Re-runs
skip rows already imported. The report lists imported/skipped rows and warnings
by category (repaired Excel date ranges, guessed am/pm, unknown spots, ...).
See `pipeline/import_xlsx.py` and docs/schema.md for the column mapping.

**Trips from Google Sheets CSV:**

```bash
fishing-log import-trips trips.csv
```

Expected columns: `date`, `location_name`, `start_time` (HH:MM), `end_time` (HH:MM), `duration_hours`, `water_body`, `notes`. Only `date` and `location_name` are required. `location_name` must be a spot name or alias in the `spots` table (see [Spots and NOAA stations](#spots-and-noaa-stations)); the trip takes its coordinates and tide station from that spot.

**Catches from CSV:**

```bash
fishing-log import-catches catches.csv
```

Expected columns: `trip_id` (or `trip_date` + `location_name`), `caught_at`, `species`, `qty`, `max_weight_lb` (or legacy `weight_kg`), `length_cm`, `lure`, `lure_oz`, `who` (`me`/`other`/`report`), `tide_stage`, `kept`, `notes`.

### Analyze

```bash
# Show all catch rate tables
fishing-log analyze

# Group by a specific dimension
fishing-log analyze --by tide_phase
fishing-log analyze --by pressure_trend
fishing-log analyze --by weather_category
fishing-log analyze --by trip_sun_phase
fishing-log analyze --by wind_cardinal
fishing-log analyze --by tide_type

# Export to CSV
fishing-log analyze --by tide_phase --export
```

Available dimensions: `tide_phase`, `pressure_trend`, `weather_category`, `trip_sun_phase`, `wind_cardinal`, `tide_type`.

### Similar trips

Past trips whose conditions were most like a given trip, or like a spot at a
moment (default: now), and how they went: my catches (qty, species, max
weight), hours, fish per hour, skunks included.

```bash
fishing-log similar --trip 42 -n 5
fishing-log similar --spot "Example Jetty" --at "2026-06-12 19:30"
fishing-log similar --spot ej --json          # now, machine-readable
fishing-log similar --spot ej --offline       # sun/moon/season only, no API calls
```

For `--spot`, tides come from the spot's NOAA station, sun/moon/season are
computed locally (as in `enrich`), and wind, pressure trend, air/water
temperature and 72 h rain come from the Open-Meteo forecast (up to 16 days
ahead; older dates use the archive).

The score (0-1) is a weighted mean of per-feature similarities: spot (same spot
> nearby > same region > distance), day of year and season (circular), tide
stage and hours from high (circular over a tide cycle), moon illumination, sun
phase, wind direction (circular, ignored when calm) and speed, pressure trend,
water temperature (observed preferred), air temperature and rain in the prior
72 h. Features either side lacks are left out and the weights renormalized, so
missing data neither helps nor hurts; the output shows what share of the
weight was compared. Each match lists its top three reasons ("same spot",
"same tide stage (outgoing)", "moon within 10%").

Weights default to `DEFAULT_WEIGHTS` in `pipeline/similar.py`. Override any of
them in `$FISHING_LOG_DATA_DIR/similar_weights.json` (0 turns a feature off):

```json
{"spot": 4, "water_temp": 2, "air_temp": 0}
```

### Fishing pal tools

`pipeline/pal/` holds the read-only tools the fishing pal (Claude, through
tool use) calls to answer questions from your log. None of them runs SQL
from its input or writes to the database (they open it read-only):

| Tool | What it answers |
|---|---|
| `find_trips` | Trips by spot, dates, species, outcome (caught/skunk, `min_fish`), season, type, tide stage; "when did I last do well at X" |
| `get_trip` | One trip in full: observations, tide/sun times, notes, tips |
| `catch_stats` | Trips and fish grouped by spot, species, season, month, year, tide stage, sun phase, type |
| `find_observations` | Individual catches and sightings (mine, other anglers', reports) |
| `list_spots` | Known spots with trip counts |
| `forecast_conditions` | Weather, water temp, waves, tides, sun and moon for a spot and future window, with the same fields as enrichment |
| `find_tips` | Your tips ranked by spot, season and conditions, with ids to cite |
| `similar_trips` | Past trips most like a given trip, or like a spot at a moment (forecast or past), and how they went |
| `recommend_trip` | Go/no-go: the best spots and windows in a time range, with reasons citing trips and tips (see below) |

`pipeline.pal.registry.definitions()` gives the Messages API tool definitions
and `registry.tool_result(tool_use_block)` runs one. Try them by hand:

```bash
fishing-log pal                                   # list tools and their arguments
fishing-log pal find_trips '{"spot": "Example Jetty", "outcome": "caught", "limit": 1}'
fishing-log pal forecast_conditions '{"spot": "ej", "start": "2026-06-12T18:00", "hours": 4}'
```

Conditions are in SI units (m/s, °C, hPa, mm, m), as stored; catch weights
and lengths in lb / in.

### Ask the fishing pal

The pal is Claude with the tools above: it looks things up in your log, then
answers briefly (sized for a phone) and cites what it used, trips as
`date, spot (#trip_id)` and tips as `tip #id`. It says so when the data is thin,
and converts units to your `DISPLAY_*` settings. In Telegram, just ask (see
below); from the terminal:

```bash
fishing-log ask "when did I last do well at Example Jetty?"
fishing-log ask -v "should I fish the cove tomorrow evening?"   # -v: tool calls, tokens
```

It remembers the last 6 questions and answers per chat for 2 hours, so
follow-ups like "and in the fall?" work (`/forget` in Telegram clears it).
Settings: `FISHING_LOG_PAL_MODEL` (default `claude-opus-5-5`) and
`FISHING_LOG_PAL_EFFORT` (default `medium`; `high` digs deeper, costs more).
Each question is a handful of API requests; the tool definitions and system
prompt are prompt-cached.

### Go / no-go: where and when to fish

`fishing-log recommend` answers "should I go, and where?" for a time range
(default: the next 48 hours):

```bash
fishing-log recommend                              # next 48 h, every spot you have fished
fishing-log recommend --when tonight
fishing-log recommend --when "tomorrow morning" --spot ej
fishing-log recommend --when saturday --region "Example Coast" --hours 4
fishing-log recommend --when tonight --json        # full result, with the prediction record
```

`--when` takes now, today, tonight, this morning/afternoon/evening, tomorrow
(morning/afternoon/evening/night), this weekend, a weekday, a date or a local
start time (`2026-06-12T18:00`). Candidate spots are those with trips and
coordinates (the 8 most fished), or `--spot` / `--region`. Each spot's forecast
is fetched once for the range; every window of `--hours` (default 3) is then
scored:

- **Safety**: sustained wind, gusts or waves at the `RECOMMEND_MAX_*` limits,
  or a thunderstorm, make the window a hard **no-go**; the `RECOMMEND_CAUTION_*`
  levels and rain cost points.
- **History**: the window's conditions (spot, date, season, tide, sun, moon,
  wind, pressure, temperatures) are matched against every trip with the
  similar-trip search. Matches at least 50% similar vote, weighted by
  similarity (trips at other spots count less), on the share of trips that
  caught fish and on fish per hour. Both are pulled towards your overall
  averages, so one lucky trip is not a pattern.
- **Tips**: your tips for the spot, season, tide stage, sun phase and wind;
  tips that match the window's conditions add points.

The score is 0-100. Confidence (low / medium / high) depends on how many
similar trips there are and how many were at the same spot. The verdict is
**go** from 55 with at least medium confidence and a weather forecast,
**no-go** under 35 or on a safety limit, and **maybe** otherwise. The top
non-overlapping windows per spot are ranked. Each candidate's reasons cite the
trips (`date, spot (#trip_id)`) and tips (`tip #id`) behind it.

The JSON result has `verdict`, `headline`, `best`, `candidates` (spot, local
and UTC window, score, confidence, `no_go` rules, sample size, conditions,
reasons, `trip_ids`, `tip_ids`), `notes` and `prediction`. `prediction` is a
flat record (verdict, rating, spot, window, evidence ids, scoring version) for
storing pre-trip predictions. In Telegram, `/go [when] [spot]` sends the same
answer. Asking "should I go tonight?" lets the pal call the `recommend_trip`
tool; the pal words the answer but keeps the computed verdict.

### Parse a free-text trip message

Turns a texted trip report into structured JSON with Claude (`claude-opus-5-5`, structured outputs). Nothing is saved yet. Needs Anthropic credentials (`ANTHROPIC_API_KEY` or `ant auth login`).

```bash
fishing-log parse "fished 6-7:30 at Example Jetty, 2 schoolies on a metal lip, light NE breeze" --sent-at 2025-09-05T20:05
```

- Schema: `pipeline/parser/schema.py` (versioned; exported to `pipeline/parser/parsed_trip.schema.json`, regenerate with `uv run python -m pipeline.parser.export_schema`).
- Context passed to the model: the sent-at time and timezone (`--tz`, default `America/New_York`), spot aliases from `$FISHING_LOG_DATA_DIR/spots.json` (optional, private), and species/lure aliases from the generic `seed/glossary.example.json` merged with an optional private `$FISHING_LOG_DATA_DIR/glossary.json` (same format; same-named entries replace the example ones). Keep personal spots and lures in the data dir, not in the repo.
- Eval (live API, costs a few cents; excluded from plain `pytest`, run with `pytest -m eval`): `uv run python -m pipeline.parser.evaluation --verbose` scores field accuracy on the synthetic fixtures in `tests/eval/fixtures/` and, if present, on private cases in `$FISHING_LOG_DATA_DIR/eval/parser_cases.json` (gitignored; keep real messages there, never in the repo).

### Add a trip from a message

Parses the message, shows a summary and the parser's questions, then saves on
`y`. Anything else you type is a correction: the message is re-parsed with the
earlier text (and the questions) as context. After saving, environmental data
is fetched (best effort; a failure never loses the trip).

```bash
fishing-log add "Example Jetty 7-9:30, 3 stripers on a white bucktail, outgoing, NE wind"
fishing-log add "forgot: bait was peanuts" --trip 12   # follow-up to trip 12
fishing-log add "..." --sent-at 2026-06-06T21:45 --yes  # backfill without prompting
```

The raw messages are the source of truth (`trip_messages`); the parsed JSON and
the parser schema version are stored on the trip. After a parser improvement:

```bash
fishing-log reparse --trip 12 --dry-run   # show field changes only
fishing-log reparse --all                 # rebuild parsed data for every captured trip
```

Re-parsing rebuilds only what came from the parser (trip fields, parsed
catches, tips, spots); hand-entered catches, GPS and comments are kept, and an
unchanged result writes nothing.

### Telegram bot

Log trips by texting a bot from the water. It uses long polling, so it needs no
public URL; run it on any machine that is online.

1. In Telegram, open **@BotFather**, send `/newbot`, pick a name and a username
   ending in `bot`. Copy the token it gives you.
2. Put it in `.env`: `TELEGRAM_BOT_TOKEN=123456:ABC...` (never commit `.env`).
3. Get your chat id: run `fishing-log bot --whoami`, then send your bot any
   message within 60 seconds; it prints `TELEGRAM_ALLOWED_CHAT_ID=<id>`.
4. Add that line to `.env`, plus `ANTHROPIC_API_KEY` for the parser.
5. Run `fishing-log bot` (Ctrl-C stops it).

Only the allowed chat id can use the bot; messages from anyone else are ignored
and logged by chat id only. The token is redacted from logs.

How a conversation works:

- Send a trip report. The bot replies with a compact summary and questions.
- Reply `ok` (or 👍) to save, or send a correction / answer; the draft is
  re-parsed with the earlier messages as context. `/cancel` discards it.
- A message within 3 hours of the last saved trip is offered as an update to
  that trip; reply `ok` to merge or `new` for a separate trip. Set the window
  with `TELEGRAM_MERGE_WINDOW_HOURS` or `fishing-log bot --merge-window-hours`.
- Send a location pin to set the spot: the nearest known spot within 500 m
  (`FISHING_LOG_SPOT_RADIUS_M`), otherwise a new spot with those coordinates,
  flagged for review.
- Send photos to attach them; they are stored under
  `$FISHING_LOG_DATA_DIR/photos/` and linked to the trip (and to the catch when
  the trip has a single catch group). A caption is parsed like a message.
- `/status` shows the draft, `/retry` re-parses it (e.g. after an API error).
- Ask a question instead ("when did I last do well at Example Jetty?") and the
  fishing pal answers it from your log. A message goes to the pal when it is
  clearly a question (ends in `?`, or starts like "what/when/where/how...",
  "did I...", "show me...") and no draft is open. Anything unclear goes to the
  trip parser first, and only if the parser says it is not a trip report does
  the pal answer it, so a report is never lost. While a draft is open, replies
  are answers to the draft's questions.
- `/ask <question>` always goes to the pal (also with a draft open);
  `/log <report>` always logs a trip; `/forget` clears the pal's memory.
- `/go [when] [spot]` (e.g. `/go`, `/go tonight`, `/go tomorrow morning ej`)
  gives a go/no-go call with the best spot and window, plus the trips and tips
  behind it. It is computed directly, without Claude, so it is instant and
  free. It goes into the pal's memory, so you can follow up with "why not the
  cove?".

Drafts and the pal's short conversation memory are kept in the database, so
restarting the bot loses nothing.

### Spots

```bash
fishing-log spots load               # load/update $FISHING_LOG_DATA_DIR/spots.json (skipped if missing)
fishing-log spots load seed/spots.example.json
fishing-log spots find ej            # case-insensitive, fuzzy name/alias lookup
fishing-log spots review             # placeholder spots created from messages/pins
```

Unknown spots named in a message become placeholder spots without coordinates
(`needs_review`). Add them to `spots.json` under the same name with coordinates
and aliases, then `fishing-log spots load` clears the flag.

Your real spot list is personal data: keep it in `FISHING_LOG_DATA_DIR`, outside
the repo. `seed/spots.example.json` shows the format with fictional spots.

## Database Schema

The schema is versioned with `PRAGMA user_version` and upgraded by numbered
migrations in `pipeline/migrations/`. Every command migrates automatically;
to do it explicitly:

```bash
fishing-log db migrate
fishing-log db version
```

| Table / view | Description |
|---|---|
| `spots`, `spot_aliases` | Spot gazetteer — coordinates, type, NOAA/NDBC/USGS stations, aliases |
| `trips` | One row per trip — local + UTC times, spot(s), type, bait, observed conditions, raw text, source; GPS optional |
| `trip_spots`, `trip_lures` | Ordered spots and lures (with oz) per trip |
| `observations` | My catches, others' catches and reports — species, qty, max weight, lure, lure oz |
| `environmental_data` | One row per trip — API weather, tides, solar, marine conditions |
| `condition_snapshots` | Hourly weather/marine conditions over each trip window |
| `daily_conditions`, `river_discharge` | Daily series per area (water temp, air temp, wind, pressure, rain, rain in previous 72 h) and daily discharge per USGS gauge |
| `spot_daily_conditions` (view) | Daily rows per spot with its gauge's discharge |
| `tips` | Lessons learned, optionally linked to a spot, season and conditions |
| `gps_track` | Full GPS track points from FIT files |
| `trip_messages`, `trip_photos` | Raw messages (text and location pins) and photos per captured trip |
| `bot_drafts`, `bot_seen_messages` | Telegram bot state: unconfirmed drafts and handled message ids |
| `trip_conditions` (view) | Effective conditions: observed value wins, else API value |
| `log_sheet` (view) | One row per trip in the Fishing Log sheet's 31 columns |

See [docs/schema.md](docs/schema.md) for the column → source mapping.

## Project Structure

```
fishing-log/
├── cli.py               # CLI entry point
├── config.py            # Typed settings from env/.env (paths, timezone, units)
├── .env.example         # Environment variable template
├── pipeline/
│   ├── models.py        # Spot, Trip, Observation, Tip, EnvironmentalData dataclasses
│   ├── db.py            # Connections, migration runner and query helpers
│   ├── migrations/      # Numbered schema migrations (NNNN_name.sql / .py)
│   ├── localtime.py     # Timezone helpers
│   ├── ingest_fit.py    # Garmin FIT file decoder
│   ├── stations.py      # Spot-based NOAA tide station lookup
│   ├── fetch_env.py     # External API calls (weather, tides) + local astronomy
│   ├── observed.py      # Measured data: CO-OPS water temp, NDBC buoys, USGS discharge
│   ├── daily.py         # Daily conditions series (`fishing-log daily`)
│   ├── httpcache.py     # Retries with backoff + on-disk response cache
│   ├── derive_metrics.py# Pure functions: tide phase, pressure trend, sun phase, etc.
│   ├── analysis.py      # Catch rate queries and table output
│   ├── similar.py       # Similar-trip search (weighted, explainable)
│   ├── forecast.py      # Read-only Open-Meteo forecast lookups for a moment
│   ├── pal/             # Fishing pal: tools (query, conditions, tips, similar trips, go/no-go), registry, conversation loop
│   ├── import_sheets.py # Legacy Google Sheets CSV import
│   ├── catch_entry.py   # Interactive catch logging and CSV import
│   └── fit_watcher.py   # FIT file directory scanner
│   ├── capture.py       # Messages -> parsed trip -> DB; reparse
│   ├── bot/             # Telegram bot (core.py logic, telegram_app.py adapter)
├── docs/schema.md       # Schema v2 and log_sheet column sources
├── tests/               # pytest suite
├── data/                # Default data directory (db + fits/)
└── reports/             # CSV export output
```
