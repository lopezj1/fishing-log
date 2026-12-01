"""
Decode a .FIT activity file into the trips and gps_track tables.

Requires:
  - garmin-fit-sdk  (pip install garmin-fit-sdk)
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
from typing import Optional

import config
from pipeline import db, stations
from pipeline.models import Trip


def _to_utc_str(dt) -> Optional[str]:
    """Convert a datetime (or datetime-like) to ISO 8601 UTC string."""
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    # Some FIT SDK versions return date objects — try to handle
    return str(dt)


SEMICIRCLES_TO_DEG = 180.0 / 2**31


def _to_degrees(value) -> Optional[float]:
    """FIT positions are semicircles (the SDK does not convert them)."""
    if value is None:
        return None
    return float(value) * SEMICIRCLES_TO_DEG


def ingest_fit(fit_path: Path, skip_if_exists: bool = True) -> Optional[int]:
    """
    Decode a FIT file and write trip + GPS track to the database.

    Returns the trip_id of the inserted row, or None if skipped.
    """
    try:
        from garmin_fit_sdk import Decoder, Stream  # type: ignore
    except ImportError:
        print("ERROR: garmin-fit-sdk not installed. Run: pip install garmin-fit-sdk")
        sys.exit(1)

    db.init_db()

    fit_str = str(fit_path.resolve())
    if skip_if_exists and db.trip_exists_for_fit(fit_str):
        print(f"  Skipping {fit_path.name} — already ingested.")
        return None

    stream = Stream.from_file(str(fit_path))
    decoder = Decoder(stream)
    messages, errors = decoder.read(
        apply_scale_and_offset=True,
        convert_datetimes_to_dates=True,
        convert_types_to_strings=True,
    )

    if errors:
        print(f"  WARNING: FIT decode errors in {fit_path.name}: {errors[:3]}")

    return ingest_messages(messages, fit_str, fit_path.name)


def ingest_messages(messages: dict, fit_str: str, label: str = "",
                    db_path: Optional[Path] = None) -> Optional[int]:
    """Write a decoded FIT message dict (``Decoder.read()`` output) as a trip.

    The trip is linked to the nearest spot within ``config.SPOT_MATCH_RADIUS_KM``
    of its GPS centroid, and its NOAA station follows ``stations.resolve_station``.
    """
    label = label or Path(fit_str).name
    # --- Extract session message -----------------------------------------
    sessions = messages.get("session_mesgs", [])
    if not sessions:
        print(f"  ERROR: No session data found in {label}")
        return None

    session = sessions[0]
    start_dt = session.get("start_time")
    elapsed_s = session.get("total_elapsed_time")  # seconds

    if start_dt is None:
        print(f"  ERROR: No start_time in {label}")
        return None

    start_str = _to_utc_str(start_dt)
    duration_hours: Optional[float] = None
    end_str: Optional[str] = None

    if elapsed_s is not None:
        start_dt_obj = start_dt if isinstance(start_dt, datetime) else None
        if start_dt_obj:
            if start_dt_obj.tzinfo is None:
                start_dt_obj = start_dt_obj.replace(tzinfo=timezone.utc)
            end_dt_obj = start_dt_obj + timedelta(seconds=float(elapsed_s))
            end_str = end_dt_obj.astimezone(timezone.utc).isoformat()
            duration_hours = float(elapsed_s) / 3600.0

    if end_str is None:
        end_str = start_str  # fallback

    # --- Extract GPS track records ----------------------------------------
    records = messages.get("record_mesgs", [])
    track_rows: list[dict] = []
    lats: list[float] = []
    lons: list[float] = []

    for rec in records:
        ts = rec.get("timestamp")
        lat = _to_degrees(rec.get("position_lat"))
        lon = _to_degrees(rec.get("position_long"))
        alt = rec.get("altitude")
        spd = rec.get("speed")

        ts_str = _to_utc_str(ts) if ts else start_str

        track_rows.append({
            "ts": ts_str,
            "lat": lat,
            "lon": lon,
            "altitude_m": alt,
            "speed_mps": spd,
        })
        if lat is not None and lon is not None:
            lats.append(lat)
            lons.append(lon)

    # Centroid
    centroid_lat: Optional[float]
    centroid_lon: Optional[float]
    if lats and lons:
        centroid_lat = mean(lats)
        centroid_lon = mean(lons)
    else:
        # Fall back to session start position if available
        centroid_lat = _to_degrees(session.get("start_position_lat"))
        centroid_lon = _to_degrees(session.get("start_position_long"))
        if centroid_lat is None or centroid_lon is None:
            centroid_lat = centroid_lon = None

    near = stations.nearest_spot(centroid_lat, centroid_lon, db_path=db_path)
    trip_spots = [near[0]] if near else []
    noaa_station = stations.resolve_station(trip_spots, centroid_lat, centroid_lon,
                                            db_path=db_path)

    trip_date = start_str[:10] if start_str else "unknown"

    trip = Trip(
        trip_date=trip_date,
        start_time=start_str,
        end_time=end_str,
        duration_hours=duration_hours,
        lat=centroid_lat,
        lon=centroid_lon,
        fit_file_path=fit_str,
        noaa_station_id=noaa_station,
        source="garmin",
    )

    trip_id = db.insert_trip(trip, spot_ids=[sp.id for sp in trip_spots], db_path=db_path)
    if track_rows:
        db.insert_gps_track(trip_id, track_rows, db_path=db_path)

    n_pts = len([r for r in track_rows if r["lat"] is not None])
    print(
        f"  Ingested {label}: trip_id={trip_id}, "
        f"{n_pts} GPS points, {duration_hours:.2f}h" if duration_hours else
        f"  Ingested {label}: trip_id={trip_id}, {n_pts} GPS points"
    )
    if near:
        print(f"    Spot: {near[0].name} ({near[1]:.1f} km)")
    return trip_id


def ingest_all(fits_dir: Optional[Path] = None) -> list[int]:
    """Ingest all .FIT files in fits_dir (default ``config.FITS_DIR``) that
    haven't been ingested yet."""
    fits_dir = Path(config.FITS_DIR if fits_dir is None else fits_dir)
    fits = sorted(fits_dir.glob("*.fit")) + sorted(fits_dir.glob("*.FIT"))
    if not fits:
        print(f"No .FIT files found in {fits_dir}")
        return []

    trip_ids: list[int] = []
    for f in fits:
        tid = ingest_fit(f)
        if tid is not None:
            trip_ids.append(tid)
    return trip_ids
