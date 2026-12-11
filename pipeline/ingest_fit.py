"""
Decode a .FIT activity file into the trips and gps_track tables.

A FIT activity whose time window overlaps an existing trip (for example one
sent through Telegram) is attached to that trip instead of becoming a new one
(issue #67). Rules:

- **Window**: a trip matches when its window, widened by
  ``config.FIT_MATCH_TOLERANCE_MIN`` on each side, overlaps the activity's
  [start, start + elapsed]. A trip with only a start or only an end time uses
  that instant as its window. A trip with no times matches only when it is the
  single such trip on the activity's local date.
- **Candidates**: trips that have no FIT activity yet. A trip holds at most
  one activity.
- **Several candidates**: the largest real overlap wins (then the closest
  midpoint, then the lowest id); the others are reported. Several untimed
  trips on the same date are ambiguous: nothing is written and the file is
  left for a later run.
- **Fields**: the activity always attaches its GPS track, ``fit_file_path``
  and ``fit_activity_key``. It fills only empty values: ``lat``/``lon``
  (track centroid), missing start/end times (+ local times, ``tz``,
  ``duration_hours``), and, when the trip has no spots, the nearest spot and
  its tide station. Values the trip already has (captured times, pin
  coordinates, spots, date, notes, observed conditions, source) are never
  overwritten. Filled fields are listed in ``trips.fit_filled``.
- **Idempotency**: an activity already attached to a trip (same path, same
  ``fit_activity_key``, or a pre-0009 FIT trip with the same start) is skipped;
  with ``skip_if_exists=False`` its GPS track is replaced, never duplicated.

Requires:
  - garmin-fit-sdk  (pip install garmin-fit-sdk)
"""

import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
from typing import Any, Optional

import config
from pipeline import db, stations
from pipeline.localtime import resolve_tz, utc_to_local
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
    Decode a FIT file and write its activity to the database: attached to an
    overlapping trip when there is one, otherwise as a new trip.

    Returns the trip_id written to, or None if skipped.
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

    return ingest_messages(messages, fit_str, fit_path.name, skip_if_exists=skip_if_exists)


@dataclass
class FitActivity:
    """The parts of a decoded FIT file that go into the database."""
    start_time: str                     # ISO 8601 UTC
    end_time: str
    duration_hours: Optional[float]
    lat: Optional[float]                # track centroid
    lon: Optional[float]
    activity_key: str
    track: list[dict] = field(default_factory=list)

    @property
    def n_points(self) -> int:
        return len([r for r in self.track if r["lat"] is not None])


def activity_key(messages: dict, start_str: str) -> str:
    """Path-independent identity of a FIT activity.

    '<manufacturer>:<serial>:<time_created>' from the file_id message, else
    'start:<session start UTC>'.
    """
    fid = (messages.get("file_id_mesgs") or [{}])[0]
    serial, created = fid.get("serial_number"), fid.get("time_created")
    if serial is not None and created is not None:
        return f"{fid.get('manufacturer') or 'unknown'}:{serial}:{_to_utc_str(created)}"
    return f"start:{start_str}"


def decode_activity(messages: dict, label: str) -> Optional[FitActivity]:
    """Session window, GPS track and centroid from ``Decoder.read()`` output."""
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

    track_rows: list[dict] = []
    lats: list[float] = []
    lons: list[float] = []

    for rec in messages.get("record_mesgs", []):
        ts = rec.get("timestamp")
        lat = _to_degrees(rec.get("position_lat"))
        lon = _to_degrees(rec.get("position_long"))

        track_rows.append({
            "ts": _to_utc_str(ts) if ts else start_str,
            "lat": lat,
            "lon": lon,
            "altitude_m": rec.get("altitude"),
            "speed_mps": rec.get("speed"),
        })
        if lat is not None and lon is not None:
            lats.append(lat)
            lons.append(lon)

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

    return FitActivity(
        start_time=start_str, end_time=end_str, duration_hours=duration_hours,
        lat=centroid_lat, lon=centroid_lon,
        activity_key=activity_key(messages, start_str), track=track_rows,
    )


# ---------------------------------------------------------------------------
# Matching an activity to an existing trip (#67)
# ---------------------------------------------------------------------------

def _utc(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


@dataclass
class TripMatch:
    trip: Optional[dict]                # the trip to attach to, if any
    others: list[dict]                  # other candidates (reported, not touched)
    ambiguous: bool = False             # several untimed trips on the date: don't guess


def match_trip(activity: FitActivity, candidates: list[dict],
               tolerance: Optional[timedelta] = None) -> TripMatch:
    """Pick the trip a FIT activity belongs to (rules in the module docstring).

    ``candidates`` are trips without a FIT activity (``db.fit_match_candidates``).
    """
    if tolerance is None:
        tolerance = timedelta(minutes=config.FIT_MATCH_TOLERANCE_MIN)
    a_start, a_end = _utc(activity.start_time), _utc(activity.end_time)
    a_mid = a_start + (a_end - a_start) / 2

    timed: list[tuple[float, float, int, dict]] = []
    untimed: list[dict] = []
    for trip in candidates:
        t_start, t_end = _utc(trip.get("start_time")), _utc(trip.get("end_time"))
        if t_start is None and t_end is None:
            untimed.append(trip)
            continue
        t_start, t_end = t_start or t_end, t_end or t_start
        if t_end < t_start:
            t_start, t_end = t_end, t_start
        if a_start > t_end + tolerance or a_end < t_start - tolerance:
            continue
        overlap = (min(a_end, t_end) - max(a_start, t_start)).total_seconds()
        gap = abs((t_start + (t_end - t_start) / 2 - a_mid).total_seconds())
        timed.append((-max(overlap, 0.0), gap, trip["id"], trip))

    if timed:
        timed.sort(key=lambda x: x[:3])
        return TripMatch(timed[0][3], [t[3] for t in timed[1:]])

    tz = resolve_tz(activity.lat, activity.lon)
    local_date = (utc_to_local(activity.start_time, tz) or activity.start_time)[:10]
    same_day = [t for t in untimed if t.get("trip_date") == local_date]
    if len(same_day) == 1:
        return TripMatch(same_day[0], [])
    if len(same_day) > 1:
        return TripMatch(None, same_day, ambiguous=True)
    return TripMatch(None, [])


def fill_values(trip: dict, activity: FitActivity) -> dict[str, Any]:
    """Trip columns the activity fills: only those the trip leaves empty.

    ``trip`` is a raw ``trips`` row (no spot fallback for lat/lon).
    """
    fill: dict[str, Any] = {}
    if (trip.get("lat") is None or trip.get("lon") is None) and activity.lat is not None:
        fill["lat"], fill["lon"] = activity.lat, activity.lon

    start, end = trip.get("start_time"), trip.get("end_time")
    a_start, a_end = activity.start_time, activity.end_time
    if start is None and end is None:
        start = fill["start_time"] = a_start
        end = fill["end_time"] = a_end
    elif start is None and _utc(a_start) < _utc(end):
        start = fill["start_time"] = a_start
    elif end is None and _utc(a_end) > _utc(start):
        end = fill["end_time"] = a_end

    if {"start_time", "end_time"} & fill.keys():
        tz = trip.get("tz")
        if not tz:
            tz = fill["tz"] = resolve_tz(fill.get("lat", trip.get("lat")),
                                         fill.get("lon", trip.get("lon")))
        for side in ("start", "end"):
            if f"{side}_time" in fill and not trip.get(f"{side}_local"):
                fill[f"{side}_local"] = utc_to_local(fill[f"{side}_time"], tz)
    if trip.get("duration_hours") is None and start and end:
        fill["duration_hours"] = (_utc(end) - _utc(start)).total_seconds() / 3600.0
    return fill


def _attach(trip: dict, activity: FitActivity, fit_str: str,
            db_path: Optional[Path]) -> list[str]:
    """Attach an activity to an existing trip. Returns the filled field names."""
    fill = fill_values(trip, activity)
    spot_ids: list[int] = []
    if not trip.get("n_spots"):
        near = stations.nearest_spot(activity.lat, activity.lon, db_path=db_path)
        if near:
            spot_ids = [near[0].id]
        if trip.get("noaa_station_id") is None:
            station = stations.resolve_station([near[0]] if near else [],
                                               activity.lat, activity.lon, db_path=db_path)
            if station is not None:
                fill["noaa_station_id"] = station
    filled = list(fill) + (["trip_spots"] if spot_ids else [])

    values = fill | {"fit_file_path": fit_str, "fit_activity_key": activity.activity_key,
                     "fit_filled": json.dumps(filled)}
    sets = ", ".join(f"{k}=:{k}" for k in values)
    with db.connect(db_path) as conn:
        conn.execute(f"UPDATE trips SET {sets} WHERE id=:id", values | {"id": trip["id"]})
        if spot_ids:
            db._link_spots(conn, trip["id"], spot_ids)
        if activity.track:
            db.insert_gps_track(trip["id"], activity.track, replace=True, conn=conn)
    return filled


def ingest_messages(messages: dict, fit_str: str, label: str = "",
                    db_path: Optional[Path] = None,
                    skip_if_exists: bool = True) -> Optional[int]:
    """Write a decoded FIT message dict (``Decoder.read()`` output).

    Attaches the activity to an overlapping trip (rules in the module
    docstring), else creates a trip linked to the nearest spot within
    ``config.SPOT_MATCH_RADIUS_KM`` of its GPS centroid, with its NOAA station
    from ``stations.resolve_station``. Returns the trip id, or None if skipped.
    """
    label = label or Path(fit_str).name
    activity = decode_activity(messages, label)
    if activity is None:
        return None

    existing = db.find_trip_for_fit(fit_str, activity.activity_key, activity.start_time,
                                    db_path=db_path)
    if existing is not None:
        if skip_if_exists:
            print(f"  Skipping {label} — already ingested (trip {existing['id']}).")
            return None
        with db.connect(db_path) as conn:
            conn.execute("UPDATE trips SET fit_file_path=?, fit_activity_key=? WHERE id=?",
                         (fit_str, activity.activity_key, existing["id"]))
            db.insert_gps_track(existing["id"], activity.track, replace=True, conn=conn)
        print(f"  Re-ingested {label}: trip_id={existing['id']}, "
              f"{activity.n_points} GPS points (track replaced)")
        return existing["id"]

    match = match_trip(activity, db.fit_match_candidates(
        activity.start_time, activity.end_time, db_path=db_path))
    if match.ambiguous:
        ids = ", ".join(str(t["id"]) for t in match.others)
        print(f"  WARNING: {label} could belong to trips {ids} (same date, no times); "
              "not ingested. Add times to the right trip and run ingest again.")
        return None
    if match.trip is not None:
        return _attach_and_report(match, activity, fit_str, label, db_path)
    return _insert_new(activity, fit_str, label, db_path)


def _attach_and_report(match: TripMatch, activity: FitActivity, fit_str: str,
                       label: str, db_path: Optional[Path]) -> int:
    trip_id = match.trip["id"]
    filled = _attach(match.trip, activity, fit_str, db_path)
    print(f"  Attached {label} to trip {trip_id} ({match.trip.get('source') or 'no source'}): "
          f"{activity.n_points} GPS points; filled: {', '.join(filled) or 'nothing'}")
    if match.others:
        print("    Other overlapping trips left alone: "
              + ", ".join(str(t["id"]) for t in match.others))
    if {"lat", "start_time", "end_time"} & set(filled) and db.get_env(trip_id, db_path):
        print(f"    Location/times changed: run `fishing-log enrich {trip_id}` to refresh.")
    return trip_id


def _insert_new(activity: FitActivity, fit_str: str, label: str,
                db_path: Optional[Path]) -> int:
    near = stations.nearest_spot(activity.lat, activity.lon, db_path=db_path)
    trip_spots = [near[0]] if near else []
    noaa_station = stations.resolve_station(trip_spots, activity.lat, activity.lon,
                                            db_path=db_path)

    trip = Trip(
        trip_date=activity.start_time[:10],
        start_time=activity.start_time,
        end_time=activity.end_time,
        duration_hours=activity.duration_hours,
        lat=activity.lat,
        lon=activity.lon,
        fit_file_path=fit_str,
        fit_activity_key=activity.activity_key,
        noaa_station_id=noaa_station,
        source="garmin",
    )

    trip_id = db.insert_trip(trip, spot_ids=[sp.id for sp in trip_spots], db_path=db_path)
    if activity.track:
        db.insert_gps_track(trip_id, activity.track, db_path=db_path)

    hours = f", {activity.duration_hours:.2f}h" if activity.duration_hours else ""
    print(f"  Ingested {label}: trip_id={trip_id}, {activity.n_points} GPS points{hours}")
    if near:
        print(f"    Spot: {near[0].name} ({near[1]:.1f} km)")
    return trip_id


def ingest_all(fits_dir: Optional[Path] = None) -> list[int]:
    """Ingest all .FIT files in fits_dir (default ``config.FITS_DIR``) that
    haven't been ingested yet. Returns the trip ids written to (new or
    attached)."""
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
