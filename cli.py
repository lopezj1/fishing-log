#!/usr/bin/env python3
"""
Fishing Log CLI — entry point for all pipeline subcommands.

Usage:
  python cli.py ingest <fit_file>
  python cli.py ingest --all
  python cli.py log-catch <trip_id>
  python cli.py import-trips <csv_file>
  python cli.py import-catches <csv_file>
  python cli.py import-xlsx [path] [--dry-run] [--verbose]
  python cli.py enrich <trip_id>
  python cli.py enrich --all [--refresh]
  python cli.py analyze
  python cli.py analyze --by <dimension>
  python cli.py parse "<text>" [--sent-at ISO]
  python cli.py db migrate
  python cli.py spots load [path]
  python cli.py spots find <name-or-alias>
"""

import argparse
import sys
from pathlib import Path

import config
from pipeline import db


def cmd_ingest(args):
    db.init_db()
    from pipeline.ingest_fit import ingest_fit, ingest_all

    if args.all:
        trip_ids = ingest_all(config.FITS_DIR)
        print(f"Ingested {len(trip_ids)} new trip(s).")
    elif args.fit_file:
        fit_path = Path(args.fit_file)
        if not fit_path.exists():
            print(f"ERROR: File not found: {fit_path}")
            sys.exit(1)
        tid = ingest_fit(fit_path)
        if tid:
            print(f"Trip {tid} created.")
    else:
        print("ERROR: Provide a .FIT file path or --all")
        sys.exit(1)


def cmd_log_catch(args):
    from pipeline.catch_entry import log_catch_interactive
    log_catch_interactive(args.trip_id)


def cmd_import_trips(args):
    from pipeline.import_sheets import import_trips_csv
    csv_path = Path(args.csv_file)
    if not csv_path.exists():
        print(f"ERROR: File not found: {csv_path}")
        sys.exit(1)
    trip_ids = import_trips_csv(csv_path)
    print(f"{len(trip_ids)} new trip(s) imported.")


def cmd_import_catches(args):
    from pipeline.catch_entry import import_catches_csv
    csv_path = Path(args.csv_file)
    if not csv_path.exists():
        print(f"ERROR: File not found: {csv_path}")
        sys.exit(1)
    import_catches_csv(csv_path)


def cmd_import_xlsx(args):
    from pipeline.import_xlsx import format_report, import_workbook

    try:
        report = import_workbook(Path(args.path) if args.path else None,
                                 dry_run=args.dry_run)
    except (FileNotFoundError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    print(format_report(report, verbose=args.verbose))


def cmd_enrich(args):
    from pipeline.fetch_env import enrich_trip

    if args.all:
        trips = db.get_trips_missing_env(refresh=args.refresh)
        if not trips:
            print("All trips already have environmental data "
                  "(use --refresh to recompute).")
            return
        print(f"Enriching {len(trips)} trip(s)...")
        success = 0
        for trip in trips:
            if enrich_trip(trip["id"]):
                success += 1
        print(f"Done. {success}/{len(trips)} enriched successfully.")
    elif args.trip_id is not None:
        # A single trip is always (re)computed; --refresh is implied.
        if not enrich_trip(args.trip_id):
            sys.exit(1)
    else:
        print("ERROR: Provide a trip_id or --all")
        sys.exit(1)


def cmd_analyze(args):
    from pipeline.analysis import (
        print_catch_rates,
        print_pattern_summary,
        export_summary_csv,
        VALID_DIMENSIONS,
    )

    if args.export:
        dim = args.by or "tide_phase"
        out = config.REPORTS_DIR / f"summary_{dim}.csv"
        export_summary_csv(dim, out)
        return

    if args.by:
        if args.by not in VALID_DIMENSIONS:
            print(f"ERROR: --by must be one of: {', '.join(VALID_DIMENSIONS)}")
            sys.exit(1)
        print_pattern_summary(args.by)
    else:
        # Default: show all
        print_catch_rates()
        for dim in VALID_DIMENSIONS:
            print_pattern_summary(dim)


def cmd_parse(args):
    import json
    import anthropic
    from pipeline.parser import ParserError, parse_message

    try:
        parsed = parse_message(
            args.text,
            sent_at=args.sent_at,
            tz=args.tz,
            previous_message=args.previous,
        )
    except (ParserError, anthropic.AnthropicError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(parsed.model_dump(mode="json"), indent=2))


def cmd_db(args):
    if args.db_command == "migrate":
        before, after = db.migrate(verbose=True)
        if before == after:
            print(f"Database already at schema version {after}: {config.DB_PATH}")
        else:
            print(f"Migrated {config.DB_PATH} from version {before} to {after}.")
    elif args.db_command == "version":
        print(f"schema version {db.schema_version()} (latest {db.latest_version()})")


def cmd_spots(args):
    if args.spots_command == "load":
        path = Path(args.path) if args.path else config.DATA_DIR / "spots.json"
        n = db.load_spots(path)
        if n:
            print(f"Loaded {n} spot(s) from {path}.")
    elif args.spots_command == "find":
        spot = db.find_spot(args.query)
        if spot is None:
            print(f"No spot matches '{args.query}'.")
            sys.exit(1)
        aliases = ", ".join(spot.aliases) or "-"
        print(f"#{spot.id} {spot.name} ({spot.type or '?'}) aliases: {aliases}")
        print(f"  lat/lon: {spot.lat}, {spot.lon}  tide station: "
              f"{spot.noaa_tide_station or '-'} {spot.noaa_tide_station_name or ''}")


def main():
    parser = argparse.ArgumentParser(
        prog="fishing-log",
        description="Personal fishing log pipeline",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # ingest
    p_ingest = sub.add_parser(
        "ingest",
        help=(
            "Decode FIT file(s) into database. "
            "Place exported .FIT files in FISHING_LOG_FITS_DIR (default: data/fits/) "
            "then run with --all."
        ),
    )
    p_ingest.add_argument("fit_file", nargs="?", help="Path to .FIT file")
    p_ingest.add_argument(
        "--all",
        action="store_true",
        help="Process all .FIT files in FISHING_LOG_FITS_DIR (default: data/fits/)",
    )

    # log-catch
    p_log = sub.add_parser("log-catch", help="Interactive catch entry for a trip")
    p_log.add_argument("trip_id", type=int, help="Trip ID")

    # import-trips
    p_import_trips = sub.add_parser(
        "import-trips",
        help="Import legacy trip rows from a Google Sheets CSV export",
    )
    p_import_trips.add_argument("csv_file", help="Path to trips CSV file")

    # import-catches
    p_import = sub.add_parser("import-catches", help="Bulk catch import from CSV")
    p_import.add_argument("csv_file", help="Path to CSV file")

    # import-xlsx
    p_xlsx = sub.add_parser(
        "import-xlsx",
        help="Import the Fishing Log workbook (Log sheet -> trips, Notes sheets -> tips)",
    )
    p_xlsx.add_argument(
        "path", nargs="?",
        help="Path to the .xlsx (default: $FISHING_LOG_DATA_DIR/Fishing Log.xlsx)",
    )
    p_xlsx.add_argument("--dry-run", action="store_true",
                        help="Run against a throwaway copy of the database and report")
    p_xlsx.add_argument("-v", "--verbose", action="store_true",
                        help="List every warning with its sheet row")

    # enrich
    p_enrich = sub.add_parser("enrich", help="Fetch environmental data for trip(s)")
    p_enrich.add_argument("trip_id", nargs="?", type=int, help="Trip ID")
    p_enrich.add_argument("--all", action="store_true", help="Enrich all trips missing env data")
    p_enrich.add_argument(
        "--refresh",
        action="store_true",
        help="With --all, also recompute trips that already have env data",
    )

    # analyze
    p_analyze = sub.add_parser("analyze", help="Print catch rate pattern analysis")
    p_analyze.add_argument(
        "--by",
        metavar="DIMENSION",
        help="Group by: tide_phase, pressure_trend, weather_category, trip_sun_phase, wind_cardinal, tide_type",
    )
    p_analyze.add_argument(
        "--export",
        action="store_true",
        help="Export summary to CSV in reports/",
    )

    # parse
    p_parse = sub.add_parser(
        "parse", help="Parse a free-text trip message with Claude and print the structured JSON"
    )
    p_parse.add_argument("text", help="Trip message text (quote it)")
    p_parse.add_argument(
        "--sent-at",
        help="When the message was sent (ISO 8601; naive = local --tz). Default: now",
    )
    p_parse.add_argument("--tz", default="America/New_York", help="Local timezone")
    p_parse.add_argument("--previous", help="Earlier message this one corrects")


    # db
    p_db = sub.add_parser("db", help="Database maintenance")
    db_sub = p_db.add_subparsers(dest="db_command", required=True)
    db_sub.add_parser("migrate", help="Apply pending schema migrations")
    db_sub.add_parser("version", help="Show current and latest schema version")

    # spots
    p_spots = sub.add_parser("spots", help="Spot gazetteer")
    spots_sub = p_spots.add_subparsers(dest="spots_command", required=True)
    p_spots_load = spots_sub.add_parser(
        "load", help="Load/update spots from a JSON file (default: $FISHING_LOG_DATA_DIR/spots.json)"
    )
    p_spots_load.add_argument("path", nargs="?", help="Path to spots JSON")
    p_spots_find = spots_sub.add_parser("find", help="Look up a spot by name or alias")
    p_spots_find.add_argument("query", help="Spot name or alias (fuzzy)")

    args = parser.parse_args()

    # Every command works against the latest schema; `db migrate` reports itself.
    if args.command != "db":
        db.init_db()

    dispatch = {
        "ingest": cmd_ingest,
        "log-catch": cmd_log_catch,
        "import-trips": cmd_import_trips,
        "import-catches": cmd_import_catches,
        "import-xlsx": cmd_import_xlsx,
        "enrich": cmd_enrich,
        "analyze": cmd_analyze,
        "parse": cmd_parse,
        "db": cmd_db,
        "spots": cmd_spots,
    }

    dispatch[args.command](args)


if __name__ == "__main__":
    main()
