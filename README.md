# Fishing Log

Personal saltwater fishing log pipeline. Ingests Garmin `.FIT` activity files, enriches trips with environmental data from free public APIs, and analyzes catch rates against conditions like tide phase, pressure trend, and sun phase.

## Features

- **FIT ingestion** — decode Garmin activity exports into a local SQLite database with full GPS track
- **Environmental enrichment** — automatically fetches weather, water temp, wave height, tides, and solar events for each trip
- **Catch logging** — interactive CLI entry or bulk CSV import
- **Legacy import** — import historical trips from Google Sheets CSV exports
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
TELEGRAM_BOT_TOKEN=...                                # Telegram bot (coming)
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
| `DISPLAY_TEMP_UNIT` | `F` | `C` or `F` |
| `DISPLAY_SPEED_UNIT` | `mph` | `mps`, `mph` or `knots` |
| `DISPLAY_LENGTH_UNIT` | `in` | `cm` or `in` |
| `DISPLAY_WEIGHT_UNIT` | `lb` | `kg` or `lb` |

> The database always stores SI units (°C, m/s, cm, kg). Display units only affect analysis output.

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

**APIs used:**
| Data | Source |
|---|---|
| Weather (wind, gust, temp, pressure, clouds, rain, WMO condition) | [Open-Meteo Archive / Historical Forecast](https://open-meteo.com/) |
| Water temp, wave height | [Open-Meteo Marine](https://marine-api.open-meteo.com/) |
| Tide predictions (high/low), station name | [NOAA CO-OPS](https://tidesandcurrents.noaa.gov/api/) |
| Sunrise, sunset, solar noon, moon illumination and phase, season | computed locally with [ephem](https://rhodesmill.org/pyephem/) |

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

### Parse a free-text trip message

Turns a texted trip report into structured JSON with Claude (`claude-opus-5-5`, structured outputs). Nothing is saved yet. Needs Anthropic credentials (`ANTHROPIC_API_KEY` or `ant auth login`).

```bash
fishing-log parse "fished 6-7:30 at Example Jetty, 2 schoolies on a metal lip, light NE breeze" --sent-at 2025-09-05T20:05
```

- Schema: `pipeline/parser/schema.py` (versioned; exported to `pipeline/parser/parsed_trip.schema.json`, regenerate with `uv run python -m pipeline.parser.export_schema`).
- Context passed to the model: the sent-at time and timezone (`--tz`, default `America/New_York`), spot aliases from `$FISHING_LOG_DATA_DIR/spots.json` (optional, private), and species/lure aliases from the generic `seed/glossary.example.json` merged with an optional private `$FISHING_LOG_DATA_DIR/glossary.json` (same format; same-named entries replace the example ones). Keep personal spots and lures in the data dir, not in the repo.
- Eval (live API, costs a few cents; excluded from plain `pytest`, run with `pytest -m eval`): `uv run python -m pipeline.parser.evaluation --verbose` scores field accuracy on the synthetic fixtures in `tests/eval/fixtures/` and, if present, on private cases in `$FISHING_LOG_DATA_DIR/eval/parser_cases.json` (gitignored; keep real messages there, never in the repo).

### Spots

```bash
fishing-log spots load               # load/update $FISHING_LOG_DATA_DIR/spots.json (skipped if missing)
fishing-log spots load seed/spots.example.json
fishing-log spots find ej            # case-insensitive, fuzzy name/alias lookup
```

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
| `tips` | Lessons learned, optionally linked to a spot, season and conditions |
| `gps_track` | Full GPS track points from FIT files |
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
│   ├── derive_metrics.py# Pure functions: tide phase, pressure trend, sun phase, etc.
│   ├── analysis.py      # Catch rate queries and table output
│   ├── import_sheets.py # Legacy Google Sheets CSV import
│   ├── catch_entry.py   # Interactive catch logging and CSV import
│   └── fit_watcher.py   # FIT file directory scanner
├── docs/schema.md       # Schema v2 and log_sheet column sources
├── tests/               # pytest suite
├── data/                # Default data directory (db + fits/)
└── reports/             # CSV export output
```
