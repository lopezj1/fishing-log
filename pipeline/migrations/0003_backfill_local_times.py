"""Backfill trips.tz / start_local / end_local for trips migrated from v1.

v1 stored only UTC start/end; the log_sheet view needs local times.
"""

from pipeline.localtime import resolve_tz, utc_to_local


def migrate(conn) -> None:
    rows = conn.execute(
        "SELECT id, lat, lon, tz, start_time, end_time FROM trips "
        "WHERE start_local IS NULL AND start_time IS NOT NULL"
    ).fetchall()
    for row_id, lat, lon, tz, start, end in rows:
        tz = tz or resolve_tz(lat, lon)
        conn.execute(
            "UPDATE trips SET tz=?, start_local=?, end_local=? WHERE id=?",
            (tz, utc_to_local(start, tz), utc_to_local(end, tz), row_id),
        )
