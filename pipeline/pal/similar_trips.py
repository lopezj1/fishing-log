"""Pal tool: past trips most like a given trip or a spot at a moment (#78).

Wraps ``pipeline.similar`` (the same ranking as ``fishing-log similar``) on a
read-only connection. The target is either a stored trip (``trip_id``) or a
spot at a local time (default now); for the latter tides and weather are
looked up like ``similar.conditions_for`` (``fetch=False`` keeps it offline,
matching on spot, date, season, moon and sun only).

Output uses SI units like the other pal tools (``similar`` works in mph and
degF internally).
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from pipeline import db, derive_metrics, similar
from pipeline.pal.common import MPH_TO_MPS, ToolError, compact, f_to_c

DEFAULT_N = 5
MAX_N = 15


def _conditions(c: similar.Conditions) -> dict:
    wind_dir = (derive_metrics.wind_cardinal(c.wind_dir_deg)
                if c.wind_dir_deg is not None else None)
    return compact({
        "season": c.season,
        "tide_stage": c.tide_stage,
        "hours_from_high": c.hours_from_high,
        "sun_phase": c.sun_phase,
        "moon_illumination_pct": c.moon_pct,
        "wind_cardinal": wind_dir,
        "wind_speed_mps": (round(c.wind_speed_mph * MPH_TO_MPS, 1)
                           if c.wind_speed_mph is not None else None),
        "pressure_trend": c.pressure_trend,
        "water_temp_c": f_to_c(c.water_temp_f),
        "water_temp_source": c.water_temp_source,
        "air_temp_c": f_to_c(c.air_temp_f),
        "rain_72h_mm": c.rain_72h_mm,
    })


def _match(m: similar.Match) -> dict:
    o = m.outcome
    return compact({
        "trip_id": m.conditions.trip_id,
        "date": m.conditions.day.isoformat() if m.conditions.day else None,
        "spots": list(m.conditions.spot_names),
        "score": round(m.score, 2),
        "coverage": round(m.coverage, 2),
        "why_similar": m.reasons,
        "outcome": compact({
            "fish": o.qty,
            "skunk": o.skunk,
            "species": o.species,
            "max_weight_lb": o.max_weight_lb,
            "hours": o.hours,
            "fish_per_hour": o.fish_per_hour,
        }),
        "conditions": _conditions(m.conditions),
    })


def similar_trips(trip_id: Optional[int] = None, spot: Optional[str] = None,
                  at: Optional[str] = None, fetch_conditions: bool = True,
                  n: Optional[int] = None, db_path: Optional[Path] = None,
                  now: Optional[datetime] = None) -> dict:
    """Top-``n`` past trips most similar to trip ``trip_id``, or to ``spot`` at
    local time ``at`` (default now)."""
    if (trip_id is None) == (spot is None):
        raise ToolError("Give either trip_id (trips like that one) or spot (trips like "
                        "conditions at that spot, optionally at a time), not both.")
    if at and spot is None:
        raise ToolError("at only applies with spot.")
    n = min(int(n or DEFAULT_N), MAX_N)
    weights = similar.load_weights()
    with db.connect_readonly(db_path) as conn:
        trips = similar.load_trips(conn=conn)
        if trip_id is not None:
            target = next((c for c, _ in trips if c.trip_id == trip_id), None)
            if target is None:
                raise ToolError(f"No trip with id {trip_id}. Use find_trips to look up ids.")
        else:
            at_local = None
            if at:
                try:
                    at_local = similar.parse_at(at)
                except ValueError:
                    raise ToolError(f"at must be a local time like 2025-06-01T19:30, "
                                    f"got {at!r}.") from None
            try:
                target = similar.conditions_for(
                    spot, at_local, now=now or datetime.now(timezone.utc),
                    fetch=fetch_conditions, conn=conn)
            except LookupError as exc:
                raise ToolError(f"{exc} Use list_spots to see the known spots.") from None
    matches = similar.rank(target, trips, n, weights)
    caught = [m for m in matches if not m.outcome.skunk]
    fish = sum(m.outcome.qty for m in matches)
    out = {
        "target": compact({
            "label": target.label or None,
            "trip_id": target.trip_id,
            "date": target.day.isoformat() if target.day else None,
            "spots": list(target.spot_names),
            "conditions": _conditions(target),
        }),
        "matches": [_match(m) for m in matches],
        "summary": (f"{len(caught)} of {len(matches)} similar trips caught fish; "
                    f"{fish} fish in total.") if matches else "No other trips in the log.",
    }
    if len(trips) < 10:
        out["note"] = (f"Only {len(trips)} trips in the log: similarity rankings are "
                       "anecdotes, not patterns.")
    return out
