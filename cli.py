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
  python cli.py spots review
  python cli.py add "<text>" [--sent-at ISO] [--trip ID] [--yes]
  python cli.py reparse --trip ID | --all [--dry-run]
  python cli.py bot [--whoami]
  python cli.py similar --trip ID [-n 5] [--json]
  python cli.py similar --spot NAME [--at "YYYY-MM-DD HH:MM"] [-n 5] [--json]
  python cli.py recommend [--when tonight] [--spot NAME | --region R] [--hours 3] [--json]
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


def _iso_date_arg(value: str):
    from datetime import date

    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}") from None


def cmd_daily(args):
    from pipeline import daily

    if not daily.areas() and not daily.gauges():
        print("No spots with coordinates or gauges: load spots.json first "
              "(`fishing-log spots load`).")
        return
    mode = "Backfilling" if args.backfill else "Updating"
    print(f"{mode} daily conditions...")
    summary = daily.run(backfill=args.backfill, since=args.since, until=args.until)
    n_days = sum(summary["areas"].values())
    n_flow = sum(summary["gauges"].values())
    print(f"Done. {n_days} area-day row(s) across {len(summary['areas'])} area(s), "
          f"{n_flow} discharge row(s) across {len(summary['gauges'])} gauge(s).")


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


def _parse_errors():
    import anthropic
    from pipeline.parser import ParserError
    return (ParserError, anthropic.AnthropicError, ValueError)


def cmd_add(args):
    """Parse a trip message, show it, confirm (or correct), save (#54)."""
    from pipeline import capture
    from pipeline.bot.core import classify
    from pipeline.parser.context import resolve_sent_at

    tz = args.tz or capture.default_tz()
    with db.connect() as conn:
        dup = conn.execute("SELECT trip_id FROM trip_messages WHERE kind='text' AND text=?",
                           (args.text.strip(),)).fetchone()
    if dup and not args.force:
        print(f"ERROR: this exact message is already stored on trip {dup[0]} "
              "(use --force to add it anyway).", file=sys.stderr)
        sys.exit(1)

    earlier = []
    if args.trip is not None:
        trip = db.get_trip(args.trip)
        if trip is None or not trip.get("parsed_json"):
            print(f"ERROR: trip {args.trip} not found or not created from a message.",
                  file=sys.stderr)
            sys.exit(1)
        tz = trip["tz"] or tz
        earlier = capture.load_messages(args.trip)

    sent = capture.utc_iso(resolve_sent_at(args.sent_at, tz))
    messages = [capture.RawMessage(text=args.text, sent_at=sent, source="manual")]
    while True:
        try:
            parsed = capture.parse_messages(earlier + messages, capture.default_parse_fn, tz)
        except _parse_errors() as e:
            print(f"ERROR: {e}", file=sys.stderr)
            sys.exit(1)
        spot = capture.describe_spot(parsed, earlier + messages)
        print()
        print(capture.format_summary(parsed, spot))
        qs = capture.questions(parsed)
        if qs:
            print("Questions:")
            for q in qs:
                print(f"  - {q}")
        if args.yes:
            break
        try:
            answer = input("\nSave? [y]es / [n]o / or type a correction: ").strip()
        except EOFError:
            answer = "n"
        action = classify(answer)
        if action == "confirm":
            break
        if action == "cancel" or answer.lower() in ("n", "no", "q", "quit", ""):
            print("Not saved.")
            return
        messages.append(capture.RawMessage(text=answer, sent_at=capture.utc_iso(),
                                           asked=qs, source="manual"))

    if args.trip is not None:
        trip_id = capture.merge_into_trip(args.trip, messages, parsed, source="manual")
        print(f"Updated trip {trip_id}.")
    else:
        trip_id = capture.save_new_trip(messages, parsed, "manual", tz=tz)
        print(f"Saved trip {trip_id}.")
    if not args.no_enrich:
        ok, msg = capture.enrich_best_effort(trip_id)
        print(f"Enrichment: {msg}.")


def cmd_reparse(args):
    """Re-run the parser over stored raw messages (#56)."""
    from pipeline import capture

    if args.trip is None and not args.all:
        print("ERROR: Provide --trip ID or --all")
        sys.exit(1)
    ids = [args.trip] if args.trip is not None else capture.captured_trip_ids()
    changed = failed = 0
    for trip_id in ids:
        try:
            result = capture.reparse_trip(trip_id, dry_run=args.dry_run)
        except _parse_errors() as e:
            print(f"trip {trip_id}: ERROR {e}")
            failed += 1
            continue
        if result.skipped:
            print(f"trip {trip_id}: skipped ({result.skipped})")
            continue
        if not result.changes:
            print(f"trip {trip_id}: unchanged")
            continue
        changed += 1
        verb = "would change" if args.dry_run else "updated"
        print(f"trip {trip_id}: {verb} ({len(result.changes)} field(s))")
        for line in result.changes:
            print(f"    {line}")
        if result.written and not args.no_enrich and \
                any(c.startswith("trip.") for c in result.changes):
            ok, msg = capture.enrich_best_effort(trip_id)
            print(f"    enrichment: {msg}")
    print(f"{len(ids)} trip(s): {changed} changed, {failed} failed"
          + (" (dry run, nothing written)" if args.dry_run else ""))


def cmd_bot(args):
    """Run the Telegram capture bot with long polling (#57)."""
    import os
    from datetime import timedelta

    from pipeline.bot import telegram_app
    from pipeline.bot.core import CaptureBot

    if args.whoami:
        token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
        if not token:
            print("ERROR: TELEGRAM_BOT_TOKEN is not set. Create a bot with @BotFather and "
                  "put the token in .env.", file=sys.stderr)
            sys.exit(1)
        print("Send any message to your bot in Telegram now (waiting up to 60 s)...")
        try:
            chats = telegram_app.whoami(token)
        except telegram_app.ConfigError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            sys.exit(1)
        if not chats:
            print("No messages received. Send the bot a message and try again.")
            sys.exit(1)
        for chat_id, name in chats:
            print(f"chat id {chat_id} ({name}) -> TELEGRAM_ALLOWED_CHAT_ID={chat_id}")
        return

    try:
        telegram_app.load_settings()
    except telegram_app.ConfigError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("WARNING: ANTHROPIC_API_KEY is not set; parsing will fail unless another "
              "Anthropic credential is configured.", file=sys.stderr)
    window = (timedelta(hours=args.merge_window_hours)
              if args.merge_window_hours is not None else None)
    from pipeline.pal.conversation import Pal

    print("Bot running (long polling). Ctrl-C to stop.")
    telegram_app.run(CaptureBot(merge_window=window, pal=Pal()))


def cmd_similar(args):
    import json

    from pipeline import similar

    try:
        weights = similar.load_weights()
        if args.trip is not None:
            target, matches = similar.similar_to_trip(args.trip, args.n, weights=weights)
        else:
            at = similar.parse_at(args.at) if args.at else None
            target = similar.conditions_for(args.spot, at, fetch=not args.offline)
            matches = similar.similar_to_conditions(target, args.n, weights=weights)
    except (LookupError, ValueError) as exc:
        print(exc.args[0] if exc.args else exc, file=sys.stderr)
        sys.exit(1)
    if args.json:
        print(json.dumps(similar.to_json(target, matches, weights), indent=2))
    else:
        print(similar.format_table(target, matches))


def cmd_recommend(args):
    """Go/no-go: the best spot and window to fish (#80)."""
    import json

    from pipeline.pal import recommend
    from pipeline.pal.common import ToolError

    try:
        result = recommend.recommend(when=args.when, spot=args.spot, region=args.region,
                                     hours=args.hours, limit=args.n)
    except ToolError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(recommend.format_text(result, alternatives=args.n - 1))


def cmd_ask(args):
    """Ask the fishing pal one question from the terminal (#78)."""
    from pipeline.pal.conversation import Pal, PalError

    try:
        answer = Pal().ask(args.chat, " ".join(args.question))
    except PalError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    print(answer.text)
    if args.verbose:
        for call in answer.tool_calls:
            flag = " (error)" if call["is_error"] else ""
            print(f"  tool {call['name']} {call['input']}{flag}", file=sys.stderr)
        print(f"  {answer.iterations} request(s), usage {answer.usage}", file=sys.stderr)


def cmd_pal(args):
    import json

    from pipeline.pal import registry

    if args.tool is None:
        for d in registry.definitions():
            print(f"{d['name']}: {', '.join(d['input_schema']['properties'])}")
        return
    try:
        arguments = json.loads(args.input) if args.input else {}
    except json.JSONDecodeError as exc:
        print(f"Input is not valid JSON: {exc}", file=sys.stderr)
        sys.exit(1)
    text, is_error = registry.run(args.tool, arguments)
    print(json.dumps(json.loads(text), indent=2, ensure_ascii=False))
    if is_error:
        sys.exit(1)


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
            # Placeholder spots now described in the seed file count as reviewed.
            import json
            names = [s["name"] for s in json.loads(path.read_text(encoding="utf-8"))
                     if isinstance(s, dict) and s.get("name")]
            with db.connect() as conn:
                conn.executemany("UPDATE spots SET needs_review=0 WHERE name=?",
                                 [(nm,) for nm in names])
    elif args.spots_command == "find":
        spot = db.find_spot(args.query)
        if spot is None:
            print(f"No spot matches '{args.query}'.")
            sys.exit(1)
        aliases = ", ".join(spot.aliases) or "-"
        print(f"#{spot.id} {spot.name} ({spot.type or '?'}) aliases: {aliases}")
        print(f"  lat/lon: {spot.lat}, {spot.lon}  tide station: "
              f"{spot.noaa_tide_station or '-'} {spot.noaa_tide_station_name or ''}")
    elif args.spots_command == "review":
        with db.connect() as conn:
            rows = conn.execute("SELECT id, name, lat, lon FROM spots WHERE needs_review=1 "
                                "ORDER BY id").fetchall()
        if not rows:
            print("No spots need review.")
        for r in rows:
            where = f"{r['lat']:.5f}, {r['lon']:.5f}" if r["lat"] is not None else "no coordinates"
            print(f"#{r['id']} {r['name']} ({where})")
        if rows:
            print("Add them (same name, with coordinates and aliases) to spots.json and run "
                  "`fishing-log spots load`; that clears the flag.")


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
    p_daily = sub.add_parser(
        "daily",
        help="Update the daily conditions series and river discharge (nightly job)",
        description="Without --backfill, resumes a few days before the last stored day "
                    "of each area and gauge (suitable for a nightly cron job).")
    p_daily.add_argument("--backfill", action="store_true",
                         help="Fetch everything from --since (default DAILY_SINCE, 2018-01-01)")
    p_daily.add_argument("--since", type=_iso_date_arg, help="First day (YYYY-MM-DD)")
    p_daily.add_argument("--until", type=_iso_date_arg,
                         help="Last day (YYYY-MM-DD; default yesterday)")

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
    spots_sub.add_parser("review", help="List placeholder spots created from messages/pins")

    # add
    p_add = sub.add_parser(
        "add", help="Parse a trip message, show the result, confirm or correct, and save it"
    )
    p_add.add_argument("text", help="Trip message text (quote it)")
    p_add.add_argument("--sent-at", help="When the message was sent (ISO 8601; naive = "
                       "local --tz). Default: now")
    p_add.add_argument("--tz", help="Local timezone (default: FISHING_LOG_TZ or America/New_York)")
    p_add.add_argument("--trip", type=int, help="Add as a follow-up to this captured trip")
    p_add.add_argument("--yes", "-y", action="store_true", help="Save without asking")
    p_add.add_argument("--force", action="store_true", help="Save even if the text is already stored")
    p_add.add_argument("--no-enrich", action="store_true", help="Skip environmental enrichment")

    # reparse
    p_reparse = sub.add_parser(
        "reparse", help="Re-run the parser over stored raw messages and rebuild parsed data"
    )
    p_reparse.add_argument("--trip", type=int, help="Trip ID")
    p_reparse.add_argument("--all", action="store_true", help="Every trip with stored messages")
    p_reparse.add_argument("--dry-run", action="store_true", help="Show changes, write nothing")
    p_reparse.add_argument("--no-enrich", action="store_true",
                           help="Do not re-run enrichment when trip fields change")

    # bot
    p_bot = sub.add_parser("bot", help="Run the Telegram capture bot (long polling)")
    p_bot.add_argument("--whoami", action="store_true",
                       help="Print the chat id of whoever messages the bot, then exit")
    p_bot.add_argument("--merge-window-hours", type=float,
                       help="Follow-up merge window (default: TELEGRAM_MERGE_WINDOW_HOURS or 3)")

    # similar
    p_similar = sub.add_parser(
        "similar", help="Past trips with the most similar conditions, and how they went"
    )
    target = p_similar.add_mutually_exclusive_group(required=True)
    target.add_argument("--trip", type=int, help="Compare with this trip")
    target.add_argument("--spot", help="Spot name or alias (with --at; default: now)")
    p_similar.add_argument("--at", help='Local time at the spot, "YYYY-MM-DD HH:MM" '
                           "(default: now). Future times use the weather forecast")
    p_similar.add_argument("-n", type=int, default=5, help="How many trips to show (default 5)")
    p_similar.add_argument("--json", action="store_true", help="Machine-readable output")
    p_similar.add_argument("--offline", action="store_true",
                           help="With --spot: skip tide/weather lookups (sun, moon, season only)")

    # recommend: go/no-go with spot and window
    p_rec = sub.add_parser(
        "recommend", help="Go/no-go: best spot and window from forecast, similar trips, tips")
    p_rec.add_argument("--when", help="now, today, tonight, tomorrow [morning|evening], "
                       "this weekend, saturday, YYYY-MM-DD or YYYY-MM-DDTHH:MM "
                       "(default: the next 48 hours)")
    rec_where = p_rec.add_mutually_exclusive_group()
    rec_where.add_argument("--spot", help="Only this spot (default: spots with trips)")
    rec_where.add_argument("--region", help="Only spots whose region contains this text")
    p_rec.add_argument("--hours", type=float, help="Window length in hours (default 3)")
    p_rec.add_argument("-n", type=int, default=3, help="Candidates to show (default 3)")
    p_rec.add_argument("--json", action="store_true",
                       help="Machine-readable output (with the prediction record)")

    # pal: run the fishing pal's tools by hand
    p_pal = sub.add_parser("pal", help="Run a fishing pal tool (no arguments: list them)")
    p_pal.add_argument("tool", nargs="?", help="Tool name, e.g. find_trips")
    p_pal.add_argument("input", nargs="?",
                       help='Tool input as JSON, e.g. \'{"spot": "Example Jetty"}\'')

    # ask: the fishing pal from the terminal
    p_ask = sub.add_parser("ask", help="Ask the fishing pal a question about the log")
    p_ask.add_argument("question", nargs="+", help="The question")
    p_ask.add_argument("--chat", type=int, default=0,
                       help="Conversation memory to use (default 0, the terminal; "
                            "a Telegram chat id continues that chat)")
    p_ask.add_argument("-v", "--verbose", action="store_true",
                       help="Also print the tool calls and token usage")

    args = parser.parse_args()
    if args.command == "similar" and args.at and args.trip is not None:
        parser.error("--at goes with --spot, not --trip")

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
        "daily": cmd_daily,
        "analyze": cmd_analyze,
        "parse": cmd_parse,
        "db": cmd_db,
        "spots": cmd_spots,
        "add": cmd_add,
        "reparse": cmd_reparse,
        "bot": cmd_bot,
        "similar": cmd_similar,
        "recommend": cmd_recommend,
        "pal": cmd_pal,
        "ask": cmd_ask,
    }

    dispatch[args.command](args)


if __name__ == "__main__":
    main()
