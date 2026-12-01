"""
Catch rate analysis and pattern summaries.
"""

import csv
from pathlib import Path

import config
from pipeline import db

# Environmental dimensions available for GROUP BY analysis
VALID_DIMENSIONS = [
    "tide_phase",
    "pressure_trend",
    "weather_category",
    "trip_sun_phase",
    "wind_cardinal",
    "tide_type",
]


def _col_width(rows: list[list], col: int, header_len: int) -> int:
    data_max = max((len(str(r[col])) for r in rows), default=0)
    return max(data_max, header_len) + 2


def _print_table(headers: list[str], rows: list[list]) -> None:
    widths = [_col_width(rows, i, len(h)) for i, h in enumerate(headers)]
    sep = "+" + "+".join("-" * w for w in widths) + "+"
    def fmt_row(r):
        return "|" + "|".join(f" {str(v):<{w-2}} " for v, w in zip(r, widths)) + "|"
    print(sep)
    print(fmt_row(headers))
    print(sep)
    for row in rows:
        print(fmt_row(row))
    print(sep)


# Per-trip count of my fish (observations.who = 'me', summed by qty).
_MY_CATCHES = """
    SELECT trip_id, SUM(qty) AS n FROM observations
    WHERE who = 'me' GROUP BY trip_id
"""

# SQL expression per dimension. Observed values win over API values where the
# schema has both (see the trip_conditions view).
_DIMENSION_SQL = {
    "tide_phase": "e.tide_phase",
    "pressure_trend": "e.pressure_trend",
    "weather_category": "e.weather_category",
    "trip_sun_phase": "e.trip_sun_phase",
    "wind_cardinal": "COALESCE(t.obs_wind_dir, e.wind_cardinal)",
    "tide_type": "e.tide_type",
}


def catch_rate_by_trip(db_path=None) -> list[dict]:
    """Return per-trip catch rate (my fish / hour)."""
    with db.connect(db_path) as conn:
        rows = conn.execute(f"""
            SELECT
                t.id,
                t.trip_date,
                COALESCE(
                    (SELECT group_concat(name, ', ') FROM (
                        SELECT s.name FROM trip_spots ts JOIN spots s ON s.id = ts.spot_id
                        WHERE ts.trip_id = t.id ORDER BY ts.position)),
                    t.location_name) AS location_name,
                t.duration_hours,
                COALESCE(c.n, 0) AS catch_count,
                CASE
                    WHEN t.duration_hours > 0
                    THEN ROUND(COALESCE(c.n, 0) * 1.0 / t.duration_hours, 2)
                    ELSE NULL
                END AS catch_rate
            FROM trips t
            LEFT JOIN ({_MY_CATCHES}) c ON c.trip_id = t.id
            ORDER BY t.trip_date DESC
        """).fetchall()
    return [dict(r) for r in rows]


def pattern_summary(group_by: str, db_path=None) -> list[dict]:
    """
    Return catch rate grouped by an environmental dimension.

    Parameters
    ----------
    group_by : str
        One of VALID_DIMENSIONS.
    """
    if group_by not in VALID_DIMENSIONS:
        raise ValueError(
            f"Invalid group_by '{group_by}'. Choose from: {', '.join(VALID_DIMENSIONS)}"
        )
    expr = _DIMENSION_SQL[group_by]

    with db.connect(db_path) as conn:
        rows = conn.execute(f"""
            SELECT
                {expr} AS condition,
                COUNT(t.id) AS trips,
                SUM(t.duration_hours) AS total_hours,
                SUM(COALESCE(c.n, 0)) AS total_catches,
                CASE
                    WHEN SUM(t.duration_hours) > 0
                    THEN ROUND(SUM(COALESCE(c.n, 0)) * 1.0 / SUM(t.duration_hours), 3)
                    ELSE NULL
                END AS catch_rate
            FROM trips t
            JOIN environmental_data e ON e.trip_id = t.id
            LEFT JOIN ({_MY_CATCHES}) c ON c.trip_id = t.id
            GROUP BY {expr}
            ORDER BY catch_rate DESC
        """).fetchall()
    return [dict(r) for r in rows]


def print_catch_rates(db_path=None) -> None:
    """Print per-trip catch rate table."""
    rows = catch_rate_by_trip(db_path)
    if not rows:
        print("No trips found. Run 'ingest' first.")
        return
    table_rows = [
        [r["id"], r["trip_date"], r["location_name"] or "—",
         f"{r['duration_hours']:.2f}h" if r["duration_hours"] else "—",
         r["catch_count"],
         r["catch_rate"] if r["catch_rate"] is not None else "—"]
        for r in rows
    ]
    print("\n=== Catch Rate by Trip ===")
    _print_table(
        ["ID", "Date", "Location", "Duration", "Catches", "Rate/hr"],
        table_rows,
    )


def print_pattern_summary(group_by: str, db_path=None) -> None:
    """Print pattern summary table for a given dimension."""
    rows = pattern_summary(group_by, db_path)
    if not rows:
        print(f"No data for dimension '{group_by}'. Enrich trips first.")
        return

    table_rows = [
        [r["condition"] or "NULL", r["trips"],
         f"{r['total_hours']:.1f}" if r["total_hours"] else "—",
         r["total_catches"],
         r["catch_rate"] if r["catch_rate"] is not None else "—"]
        for r in rows
    ]
    print(f"\n=== Catch Rate by {group_by} ===")
    _print_table(
        [group_by, "Trips", "Total Hours", "Catches", "Rate/hr"],
        table_rows,
    )


def export_summary_csv(group_by: str, out_path: Path, db_path=None) -> None:
    """Export pattern summary to CSV."""
    rows = pattern_summary(group_by, db_path)
    config.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=["condition", "trips", "total_hours", "total_catches", "catch_rate"]
        )
        writer.writeheader()
        writer.writerows(rows)
    print(f"Exported {len(rows)} rows to {out_path}")
