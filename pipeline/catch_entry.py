"""
Catch logging: interactive CLI prompt and CSV batch import.

Catches are stored as observations (who='me' by default) with a quantity,
max weight in lb and lure weight in oz, matching the Fishing Log sheet.
"""

import csv
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import config
from pipeline import db
from pipeline.models import OBSERVERS, Observation


def _parse_local_time(time_str: str, trip_date: str, tz_str: str) -> Optional[str]:
    """
    Parse "HH:MM" local time string, combine with trip_date, and convert to UTC ISO string.
    Returns None if parsing fails.
    """
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        try:
            from backports.zoneinfo import ZoneInfo  # type: ignore
        except ImportError:
            ZoneInfo = None

    try:
        dt_local = datetime.strptime(f"{trip_date} {time_str}", "%Y-%m-%d %H:%M")
        if ZoneInfo and tz_str and tz_str != "UTC":
            dt_local = dt_local.replace(tzinfo=ZoneInfo(tz_str))
        else:
            dt_local = dt_local.replace(tzinfo=timezone.utc)
        return dt_local.astimezone(timezone.utc).isoformat()
    except Exception:
        return None


def _prompt(label: str, default: str = "") -> str:
    if default:
        return input(f"  {label} [{default}]: ").strip() or default
    return input(f"  {label}: ").strip()


def log_catch_interactive(trip_id: int) -> int:
    """
    Interactively prompt for catch entries for a trip.
    Returns number of catches entered.
    """
    db.init_db()
    trip = db.get_trip(trip_id)
    if trip is None:
        print(f"ERROR: Trip {trip_id} not found.")
        return 0

    trip_date = trip["trip_date"]
    lat = trip["lat"]
    lon = trip["lon"]

    tz_str = trip["tz"]
    if not tz_str:
        if lat is not None and lon is not None:
            from pipeline.derive_metrics import get_timezone
            tz_str = get_timezone(lat, lon)
        else:
            tz_str = config.DEFAULT_TZ

    print(f"\nLogging catches for trip {trip_id} ({trip_date})")
    print(f"Local timezone: {tz_str}")
    print("Type 'done' at any prompt to finish.\n")

    count = 0
    while True:
        species = _prompt("Species (or 'done' to finish)")
        if species.lower() in ("done", ""):
            break

        time_raw = _prompt("Time caught (HH:MM local, or blank if unknown)")
        caught_at: Optional[str] = None
        if time_raw and time_raw.lower() != "done":
            caught_at = _parse_local_time(time_raw, trip_date, tz_str)
            if caught_at is None:
                print(f"  (could not parse '{time_raw}', leaving time unknown)")

        qty_raw = _prompt("Quantity", "1")
        qty = int(qty_raw) if qty_raw.isdigit() else 1

        weight_raw = _prompt("Max weight (lb, or blank)")
        max_weight_lb: Optional[float] = float(weight_raw) if weight_raw else None

        lure = _prompt("Lure (or blank)")
        lure_oz_raw = _prompt("Lure weight (oz, or blank)")
        lure_oz: Optional[float] = float(lure_oz_raw) if lure_oz_raw else None

        kept_raw = _prompt("Kept? (y/n)", "n")
        kept = 1 if kept_raw.lower() in ("y", "yes") else 0

        notes = _prompt("Notes (or blank)")

        obs = Observation(
            trip_id=trip_id,
            who="me",
            species=species,
            qty=qty,
            observed_at=caught_at,
            max_weight_lb=max_weight_lb,
            lure=lure or None,
            lure_oz=lure_oz,
            kept=kept,
            notes=notes or None,
        )
        catch_id = db.insert_observation(obs)
        count += 1
        print(f"  Saved catch #{catch_id}\n")

    print(f"Done. {count} catch(es) logged for trip {trip_id}.")
    return count


def import_catches_csv(csv_path: Path) -> int:
    """
    Bulk-import catches from a CSV file.

    Expected columns (order doesn't matter, header required):
      trip_id      Integer trip ID (required unless trip_date + location_name are provided)
      trip_date    YYYY-MM-DD — used when trip_id is blank to look up the trip
      location_name Paired with trip_date to find the trip when trip_id is blank
      caught_at    ISO 8601 or blank (time unknown)
      species      Text
      qty          Integer, default 1
      max_weight_lb Float (lb); legacy weight_kg is converted if given instead
      length_cm    Float (legacy; stored as max_length_in)
      lure         Text
      lure_oz      Float (lure weight in oz)
      who          me (default) | other | report
      tide_stage   Text
      kept         1 or 0 (blank = unknown)
      notes        Text

    Returns number of rows imported.
    """
    db.init_db()
    count = 0

    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for i, row in enumerate(reader, start=2):
            def _float(v: str) -> Optional[float]:
                v = v.strip()
                return float(v) if v else None

            def _int(v: Optional[str]) -> Optional[int]:
                v = (v or "").strip()
                return int(v) if v else None

            trip_id_raw = row.get("trip_id", "").strip()
            if trip_id_raw:
                trip_id = int(trip_id_raw)
            else:
                trip_date = row.get("trip_date", "").strip()
                location_name = row.get("location_name", "").strip()
                if not trip_date or not location_name:
                    print(f"  Row {i}: SKIPPED — no trip_id and missing trip_date/location_name")
                    continue
                trip_row = db.get_trip_by_date_location(trip_date, location_name)
                if trip_row is None:
                    print(
                        f"  Row {i}: SKIPPED — no trip found for {trip_date} / {location_name}"
                    )
                    continue
                trip_id = trip_row["id"]

            max_weight_lb = _float(row.get("max_weight_lb") or "")
            if max_weight_lb is None:
                weight_kg = _float(row.get("weight_kg") or "")
                max_weight_lb = round(weight_kg * 2.20462, 2) if weight_kg is not None else None
            length_cm = _float(row.get("length_cm") or "")
            who = (row.get("who") or "").strip().lower() or "me"
            if who not in OBSERVERS:
                print(f"  Row {i}: SKIPPED — invalid who '{who}'")
                continue

            obs = Observation(
                trip_id=trip_id,
                who=who,
                observed_at=(row.get("caught_at") or "").strip() or None,
                species=(row.get("species") or "").strip() or None,
                qty=_int(row.get("qty")) or 1,
                max_weight_lb=max_weight_lb,
                max_length_in=round(length_cm / 2.54, 2) if length_cm is not None else None,
                lure=(row.get("lure") or "").strip() or None,
                lure_oz=_float(row.get("lure_oz") or ""),
                tide_stage=(row.get("tide_stage") or "").strip() or None,
                kept=_int(row.get("kept")),
                notes=(row.get("notes") or "").strip() or None,
            )
            db.insert_observation(obs)
            count += 1

    print(f"Imported {count} catches from {csv_path.name}.")
    return count
