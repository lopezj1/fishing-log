"""Database access: connections, migrations and CRUD helpers (schema v2).

Every helper takes an optional ``db_path``; when omitted, ``config.DB_PATH``
is read at call time (so tests and the CLI can point it elsewhere).
"""

import dataclasses
import difflib
import importlib.util
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, NamedTuple, Optional

import config
from pipeline.localtime import local_to_utc, localize, resolve_tz, utc_to_local
from pipeline.models import (
    CONFIDENCE_LEVELS, SPOT_TYPES, ConditionSnapshot, DailyConditions, EnvironmentalData,
    Observation, Spot, Tip, Trip,
)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_RE = re.compile(r"^(\d{4})_[\w-]+\.(sql|py)$")


def _path(db_path: Optional[Path]) -> Path:
    return Path(db_path) if db_path is not None else Path(config.DB_PATH)


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------

def get_conn(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Open a raw connection. Prefer ``connect()``, which also closes it."""
    conn = sqlite3.connect(_path(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def connect(db_path: Optional[Path] = None) -> Iterator[sqlite3.Connection]:
    """Connection context manager: commits on success, rolls back on error,
    and always closes."""
    conn = get_conn(db_path)
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------

def list_migrations() -> list[tuple[int, Path]]:
    """Numbered migration files (NNNN_name.sql / NNNN_name.py), in order."""
    found = []
    for p in MIGRATIONS_DIR.iterdir():
        m = _MIGRATION_RE.match(p.name)
        if m:
            found.append((int(m.group(1)), p))
    found.sort()
    versions = [v for v, _ in found]
    if len(set(versions)) != len(versions):
        raise RuntimeError(f"Duplicate migration numbers in {MIGRATIONS_DIR}")
    return found


def latest_version() -> int:
    migrations = list_migrations()
    return migrations[-1][0] if migrations else 0


def schema_version(db_path: Optional[Path] = None) -> int:
    with connect(db_path) as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


def _run_py_migration(conn: sqlite3.Connection, path: Path) -> None:
    spec = importlib.util.spec_from_file_location(f"_migration_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.migrate(conn)


def migrate(db_path: Optional[Path] = None, verbose: bool = False) -> tuple[int, int]:
    """Apply pending migrations in order. Returns (from_version, to_version).

    Each migration runs in its own transaction together with the
    ``PRAGMA user_version`` bump, so a failure leaves the DB at the last
    good version. Foreign keys are disabled while migrating (SQLite table
    rebuilds require it) and checked before each commit.
    """
    path = _path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)  # manual transactions
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        start = current = conn.execute("PRAGMA user_version").fetchone()[0]
        for version, mig in list_migrations():
            if version <= current:
                continue
            if verbose:
                print(f"  applying {mig.name}")
            conn.execute("BEGIN")
            try:
                if mig.suffix == ".sql":
                    # executescript() would COMMIT first; run statements one by one.
                    for stmt in _split_sql(mig.read_text()):
                        conn.execute(stmt)
                else:
                    _run_py_migration(conn, mig)
                bad = conn.execute("PRAGMA foreign_key_check").fetchall()
                if bad:
                    raise RuntimeError(f"{mig.name}: foreign key violations {bad[:5]}")
                conn.execute(f"PRAGMA user_version = {version}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            current = version
        return start, current
    finally:
        conn.close()


def _split_sql(script: str) -> list[str]:
    """Split a SQL script into complete statements (handles triggers/strings)."""
    stmts, buf = [], ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                stmts.append(buf)
            buf = ""
    if buf.strip() and not all(
        line.strip().startswith("--") or not line.strip() for line in buf.splitlines()
    ):
        raise ValueError(f"Incomplete SQL statement at end of migration: {buf[:80]!r}")
    return stmts


def init_db(db_path: Optional[Path] = None) -> None:
    """Create the database if needed and bring it to the latest schema."""
    migrate(db_path)


# ---------------------------------------------------------------------------
# Spots
# ---------------------------------------------------------------------------

_SPOT_COLS = [f.name for f in dataclasses.fields(Spot) if f.name not in ("id", "aliases")]


def _norm(text: str) -> str:
    """Lowercase and drop everything but letters/digits ('Ex-Jetty ' -> 'exjetty')."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _clean_choice(value: Optional[str], allowed: tuple[str, ...], label: str,
                  spot_name: str) -> Optional[str]:
    if value is None or value == "":
        return None
    v = str(value).strip().lower()
    if v not in allowed:
        print(f"  WARNING: spot '{spot_name}': invalid {label} '{value}', storing NULL")
        return None
    return v


def upsert_spot(spot: Spot, db_path: Optional[Path] = None,
                conn: Optional[sqlite3.Connection] = None) -> int:
    """Insert or update a spot by name (case-insensitive); replaces its aliases."""
    if conn is None:
        with connect(db_path) as c:
            return upsert_spot(spot, conn=c)
    values = {k: getattr(spot, k) for k in _SPOT_COLS}
    values["type"] = _clean_choice(spot.type, SPOT_TYPES, "type", spot.name)
    values["confidence"] = _clean_choice(spot.confidence, CONFIDENCE_LEVELS,
                                         "confidence", spot.name)
    cols = ", ".join(_SPOT_COLS)
    marks = ", ".join(f":{k}" for k in _SPOT_COLS)
    updates = ", ".join(f"{k}=excluded.{k}" for k in _SPOT_COLS if k != "name")
    conn.execute(
        f"""INSERT INTO spots ({cols}) VALUES ({marks})
            ON CONFLICT(name) DO UPDATE SET {updates}, updated_at=datetime('now')""",
        values,
    )
    spot_id = conn.execute("SELECT id FROM spots WHERE name=?", (spot.name,)).fetchone()[0]
    conn.execute("DELETE FROM spot_aliases WHERE spot_id=?", (spot_id,))
    for alias in spot.aliases or []:
        alias = str(alias).strip()
        if alias:
            conn.execute(
                "INSERT OR IGNORE INTO spot_aliases (spot_id, alias) VALUES (?, ?)",
                (spot_id, alias),
            )
    return spot_id


def add_spot_alias(spot_id: int, alias: str, db_path: Optional[Path] = None) -> None:
    with connect(db_path) as conn:
        conn.execute("INSERT OR IGNORE INTO spot_aliases (spot_id, alias) VALUES (?, ?)",
                     (spot_id, alias.strip()))


def _spot_from_row(conn: sqlite3.Connection, row: sqlite3.Row) -> Spot:
    aliases = [r[0] for r in conn.execute(
        "SELECT alias FROM spot_aliases WHERE spot_id=? ORDER BY id", (row["id"],))]
    return Spot(id=row["id"], aliases=aliases, **{k: row[k] for k in _SPOT_COLS})


def get_spot(spot_id: int, db_path: Optional[Path] = None) -> Optional[Spot]:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM spots WHERE id=?", (spot_id,)).fetchone()
        return _spot_from_row(conn, row) if row else None


def list_spots(db_path: Optional[Path] = None) -> list[Spot]:
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM spots ORDER BY name").fetchall()
        return [_spot_from_row(conn, r) for r in rows]


def delete_spot(spot_id: int, db_path: Optional[Path] = None) -> bool:
    with connect(db_path) as conn:
        return conn.execute("DELETE FROM spots WHERE id=?", (spot_id,)).rowcount > 0


def find_spot(query: str, db_path: Optional[Path] = None,
              cutoff: float = 0.8) -> Optional[Spot]:
    """Look up a spot by name or alias.

    Order: exact name, exact alias (both case-insensitive), then a
    punctuation/space-insensitive match, then the closest fuzzy match
    (difflib ratio >= cutoff) over all names and aliases.
    """
    q = (query or "").strip()
    if not q:
        return None
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM spots WHERE name=?", (q,)).fetchone()
        if row is None:
            row = conn.execute(
                """SELECT s.* FROM spot_aliases a JOIN spots s ON s.id = a.spot_id
                   WHERE a.alias=? ORDER BY s.id LIMIT 1""", (q,)).fetchone()
        if row is None:
            candidates: dict[str, int] = {}
            for spot_id, label in conn.execute(
                "SELECT id, name FROM spots UNION ALL "
                "SELECT spot_id, alias FROM spot_aliases ORDER BY 1"
            ):
                candidates.setdefault(_norm(label), spot_id)
            nq = _norm(q)
            match = nq if nq in candidates else None
            if match is None and nq:
                close = difflib.get_close_matches(nq, candidates.keys(), n=1, cutoff=cutoff)
                match = close[0] if close else None
            if match is not None:
                row = conn.execute("SELECT * FROM spots WHERE id=?",
                                   (candidates[match],)).fetchone()
        return _spot_from_row(conn, row) if row else None


def resolve_spots(cell: str, db_path: Optional[Path] = None
                  ) -> tuple[list[Spot], list[str]]:
    """Resolve a comma-separated Spot cell. Returns (spots, unmatched names)."""
    spots, unmatched = [], []
    for part in (cell or "").split(","):
        part = part.strip()
        if not part:
            continue
        spot = find_spot(part, db_path)
        if spot is None:
            unmatched.append(part)
        elif spot.id not in {s.id for s in spots}:
            spots.append(spot)
    return spots, unmatched


def load_spots(path: Path, db_path: Optional[Path] = None) -> int:
    """Upsert spots from a spots JSON file (list of objects). Returns count.

    A missing file is not an error: prints a note and returns 0.
    """
    path = Path(path)
    if not path.exists():
        print(f"Spot seed file not found: {path} (skipping)")
        return 0
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{path}: expected a JSON list of spot objects")
    known = {f.name for f in dataclasses.fields(Spot)} - {"id"}
    count = 0
    with connect(db_path) as conn:
        for item in data:
            if not isinstance(item, dict) or not item.get("name"):
                print(f"  WARNING: skipping spot entry without a name: {item!r:.80}")
                continue
            spot = Spot(**{k: v for k, v in item.items() if k in known})
            if isinstance(spot.aliases, str):
                spot.aliases = [a.strip() for a in spot.aliases.split(",")]
            upsert_spot(spot, conn=conn)
            count += 1
    return count


# ---------------------------------------------------------------------------
# Trips
# ---------------------------------------------------------------------------

_TRIP_COLS = [f.name for f in dataclasses.fields(Trip) if f.name != "id"]


def _fill_trip_times(trip: Trip) -> dict[str, Any]:
    """Return column values with tz/local/UTC times filled from each other."""
    values = {k: getattr(trip, k) for k in _TRIP_COLS}
    if values["bait_present"] is not None:
        values["bait_present"] = int(bool(values["bait_present"]))
    if values["start_time"] or values["start_local"] or values["end_time"] or values["end_local"]:
        tz = values["tz"] or resolve_tz(trip.lat, trip.lon)
        values["tz"] = tz
        for side in ("start", "end"):
            utc, local = values[f"{side}_time"], values[f"{side}_local"]
            if local:
                values[f"{side}_local"] = localize(local, tz)
                if not utc:
                    values[f"{side}_time"] = local_to_utc(local, tz)
            elif utc:
                values[f"{side}_local"] = utc_to_local(utc, tz)
    return values


def insert_trip(trip: Trip, spot_ids: Optional[list[int]] = None,
                db_path: Optional[Path] = None) -> int:
    """Insert a trip (GPS optional) and link spots in the given order."""
    values = _fill_trip_times(trip)
    cols = ", ".join(_TRIP_COLS)
    marks = ", ".join(f":{k}" for k in _TRIP_COLS)
    with connect(db_path) as conn:
        trip_id = conn.execute(f"INSERT INTO trips ({cols}) VALUES ({marks})",
                               values).lastrowid
        _link_spots(conn, trip_id, spot_ids or [])
    return trip_id


def _link_spots(conn: sqlite3.Connection, trip_id: int, spot_ids: list[int]) -> None:
    start = conn.execute("SELECT COALESCE(MAX(position) + 1, 0) FROM trip_spots "
                         "WHERE trip_id=?", (trip_id,)).fetchone()[0]
    for i, spot_id in enumerate(spot_ids):
        conn.execute("INSERT OR IGNORE INTO trip_spots (trip_id, spot_id, position) "
                     "VALUES (?, ?, ?)", (trip_id, spot_id, start + i))


def link_trip_spots(trip_id: int, spot_ids: list[int],
                    db_path: Optional[Path] = None) -> None:
    with connect(db_path) as conn:
        _link_spots(conn, trip_id, spot_ids)


def get_trip_spots(trip_id: int, db_path: Optional[Path] = None) -> list[Spot]:
    with connect(db_path) as conn:
        rows = conn.execute(
            """SELECT s.* FROM trip_spots ts JOIN spots s ON s.id = ts.spot_id
               WHERE ts.trip_id=? ORDER BY ts.position""", (trip_id,)).fetchall()
        return [_spot_from_row(conn, r) for r in rows]


def add_trip_lures(trip_id: int, lures: list[tuple[str, Optional[float]]],
                   db_path: Optional[Path] = None) -> None:
    """Append (lure, lure_oz) pairs to a trip, keeping their order."""
    with connect(db_path) as conn:
        start = conn.execute("SELECT COALESCE(MAX(position) + 1, 0) FROM trip_lures "
                             "WHERE trip_id=?", (trip_id,)).fetchone()[0]
        conn.executemany(
            "INSERT INTO trip_lures (trip_id, lure, lure_oz, position) VALUES (?,?,?,?)",
            [(trip_id, lure, oz, start + i) for i, (lure, oz) in enumerate(lures)],
        )


# Trip location falls back to the first linked spot when there is no GPS.
_TRIP_SELECT = """
    SELECT t.*,
           COALESCE(t.lat, s.lat) AS eff_lat,
           COALESCE(t.lon, s.lon) AS eff_lon,
           COALESCE(t.noaa_station_id, s.noaa_tide_station) AS eff_station
    FROM trips t
    LEFT JOIN trip_spots ts ON ts.trip_id = t.id
         AND ts.position = (SELECT MIN(position) FROM trip_spots WHERE trip_id = t.id)
    LEFT JOIN spots s ON s.id = ts.spot_id
"""


def _trip_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["lat"], d["lon"] = d.pop("eff_lat"), d.pop("eff_lon")
    d["noaa_station_id"] = d.pop("eff_station")
    return d


def get_trip(trip_id: int, db_path: Optional[Path] = None) -> Optional[dict]:
    """Trip row as a dict. lat/lon/noaa_station_id fall back to the trip's
    first spot when the trip itself has none."""
    with connect(db_path) as conn:
        row = conn.execute(_TRIP_SELECT + " WHERE t.id=?", (trip_id,)).fetchone()
    return _trip_dict(row) if row else None


def get_trips_missing_env(db_path: Optional[Path] = None,
                          refresh: bool = False) -> list[dict]:
    """Trips without environmental data that have a usable location and times.

    With ``refresh``, trips that already have data are included too.
    """
    with connect(db_path) as conn:
        rows = conn.execute(
            _TRIP_SELECT + """
            LEFT JOIN environmental_data e ON e.trip_id = t.id
            WHERE e.id IS NULL OR ?
            ORDER BY t.trip_date, t.id""", (int(refresh),)
        ).fetchall()
    trips = [_trip_dict(r) for r in rows]
    return [t for t in trips
            if t["lat"] is not None and t["lon"] is not None
            and t["start_time"] and t["end_time"]]


def get_trip_by_date_location(trip_date: str, location_name: str,
                              db_path: Optional[Path] = None) -> Optional[dict]:
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM trips WHERE trip_date=? AND location_name=?",
            (trip_date, location_name),
        ).fetchone()
    return dict(row) if row else None


def trip_exists_for_date_location(trip_date: str, location_name: str,
                                  db_path: Optional[Path] = None) -> bool:
    return get_trip_by_date_location(trip_date, location_name, db_path) is not None


def trip_exists_for_fit(fit_path: str, db_path: Optional[Path] = None) -> bool:
    with connect(db_path) as conn:
        row = conn.execute("SELECT id FROM trips WHERE fit_file_path=?",
                           (fit_path,)).fetchone()
    return row is not None


def find_trip_for_fit(fit_path: str, activity_key: Optional[str] = None,
                      start_time: Optional[str] = None,
                      db_path: Optional[Path] = None) -> Optional[dict]:
    """The trip a FIT activity is already attached to, if any.

    Matches the file path, else the activity key (a moved or re-exported copy),
    else a FIT trip ingested before activity keys existed whose ``start_time``
    is the activity's start.
    """
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM trips WHERE fit_file_path=? ORDER BY id",
                           (fit_path,)).fetchone()
        if row is None and activity_key:
            row = conn.execute("SELECT * FROM trips WHERE fit_activity_key=?",
                               (activity_key,)).fetchone()
        if row is None and start_time:
            row = conn.execute(
                "SELECT * FROM trips WHERE fit_file_path IS NOT NULL "
                "AND fit_activity_key IS NULL AND start_time=? ORDER BY id",
                (start_time,)).fetchone()
    return dict(row) if row else None


def fit_match_candidates(start_time: str, end_time: str,
                         db_path: Optional[Path] = None) -> list[dict]:
    """Trips without a FIT activity whose date is within a day of the window.

    A coarse pre-filter on ``trip_date``; ``pipeline.ingest_fit.match_trip``
    applies the actual time-window rules. Rows are raw ``trips`` columns (no
    spot fallback for lat/lon) plus ``n_spots``.
    """
    lo = (_as_utc(start_time) - timedelta(days=1)).date().isoformat()
    hi = (_as_utc(end_time) + timedelta(days=1)).date().isoformat()
    with connect(db_path) as conn:
        rows = conn.execute(
            """SELECT t.*, (SELECT COUNT(*) FROM trip_spots ts WHERE ts.trip_id = t.id)
                      AS n_spots
               FROM trips t
               WHERE t.fit_file_path IS NULL AND t.fit_activity_key IS NULL
                 AND t.trip_date BETWEEN ? AND ?
               ORDER BY t.id""", (lo, hi)).fetchall()
    return [dict(r) for r in rows]


def insert_gps_track(trip_id: int, records: list[dict],
                     db_path: Optional[Path] = None, replace: bool = False,
                     conn: Optional[sqlite3.Connection] = None) -> None:
    """Bulk-insert GPS track records; ``replace`` drops the trip's old track first."""
    if conn is None:
        with connect(db_path) as c:
            return insert_gps_track(trip_id, records, replace=replace, conn=c)
    if replace:
        conn.execute("DELETE FROM gps_track WHERE trip_id=?", (trip_id,))
    conn.executemany(
        """INSERT INTO gps_track (trip_id, ts, lat, lon, altitude_m, speed_mps)
           VALUES (:trip_id, :ts, :lat, :lon, :altitude_m, :speed_mps)""",
        [{"trip_id": trip_id, **r} for r in records],
    )


# ---------------------------------------------------------------------------
# Observations
# ---------------------------------------------------------------------------

_OBS_COLS = [f.name for f in dataclasses.fields(Observation) if f.name != "id"]


def insert_observation(obs: Observation, db_path: Optional[Path] = None) -> int:
    values = {k: getattr(obs, k) for k in _OBS_COLS}
    cols = ", ".join(_OBS_COLS)
    marks = ", ".join(f":{k}" for k in _OBS_COLS)
    with connect(db_path) as conn:
        return conn.execute(f"INSERT INTO observations ({cols}) VALUES ({marks})",
                            values).lastrowid


def get_observations(trip_id: int, who: Optional[str] = None,
                     db_path: Optional[Path] = None) -> list[Observation]:
    sql = "SELECT * FROM observations WHERE trip_id=?"
    params: list[Any] = [trip_id]
    if who:
        sql += " AND who=?"
        params.append(who)
    with connect(db_path) as conn:
        rows = conn.execute(sql + " ORDER BY id", params).fetchall()
    return [Observation(id=r["id"], **{k: r[k] for k in _OBS_COLS}) for r in rows]


# ---------------------------------------------------------------------------
# Tips
# ---------------------------------------------------------------------------

def insert_tip(tip: Tip, db_path: Optional[Path] = None) -> int:
    with connect(db_path) as conn:
        return conn.execute(
            "INSERT INTO tips (text, spot_id, season, conditions, source) VALUES (?,?,?,?,?)",
            (tip.text, tip.spot_id, tip.season,
             json.dumps(tip.conditions) if tip.conditions is not None else None,
             tip.source),
        ).lastrowid


def query_tips(spot_id: Optional[int] = None, season: Optional[str] = None,
               conditions: Optional[dict] = None, include_general: bool = True,
               db_path: Optional[Path] = None) -> list[Tip]:
    """Tips matching the filters.

    With ``include_general`` (default), tips that leave a filtered field
    unset (no spot, no season, or no value for a condition key) still match.
    """
    where, params = [], []

    def add(expr: str, value: Any) -> None:
        if include_general:
            where.append(f"({expr} IS NULL OR {expr} = ? COLLATE NOCASE)")
        else:
            where.append(f"{expr} = ? COLLATE NOCASE")
        params.append(value)

    if spot_id is not None:
        add("spot_id", spot_id)
    if season is not None:
        add("season", season)
    for key, value in (conditions or {}).items():
        if not re.fullmatch(r"\w+", key):
            raise ValueError(f"Invalid condition key: {key!r}")
        add(f"json_extract(conditions, '$.{key}')", value)
    sql = "SELECT * FROM tips"
    if where:
        sql += " WHERE " + " AND ".join(where)
    with connect(db_path) as conn:
        rows = conn.execute(sql + " ORDER BY id", params).fetchall()
    return [Tip(id=r["id"], text=r["text"], spot_id=r["spot_id"], season=r["season"],
                conditions=json.loads(r["conditions"]) if r["conditions"] else None,
                source=r["source"]) for r in rows]


# ---------------------------------------------------------------------------
# Environmental data and effective (observed-vs-API) conditions
# ---------------------------------------------------------------------------

_ENV_COLS = [f.name for f in dataclasses.fields(EnvironmentalData) if f.name != "id"]


def upsert_env(env: EnvironmentalData, db_path: Optional[Path] = None) -> None:
    """Insert or replace environmental (API) data for a trip."""
    cols = ", ".join(_ENV_COLS)
    marks = ", ".join(f":{k}" for k in _ENV_COLS)
    updates = ", ".join(f"{k}=excluded.{k}" for k in _ENV_COLS if k != "trip_id")
    with connect(db_path) as conn:
        conn.execute(
            f"""INSERT INTO environmental_data ({cols}, fetched_at)
                VALUES ({marks}, datetime('now'))
                ON CONFLICT(trip_id) DO UPDATE SET {updates}, fetched_at=datetime('now')""",
            {k: getattr(env, k) for k in _ENV_COLS},
        )


def get_env(trip_id: int, db_path: Optional[Path] = None) -> Optional[dict]:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM environmental_data WHERE trip_id=?",
                           (trip_id,)).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Hourly condition snapshots
# ---------------------------------------------------------------------------

_SNAP_COLS = [f.name for f in dataclasses.fields(ConditionSnapshot) if f.name != "id"]


def replace_condition_snapshots(trip_id: int, snapshots: list[ConditionSnapshot],
                                db_path: Optional[Path] = None) -> None:
    """Replace all hourly snapshots of a trip."""
    cols = ", ".join(_SNAP_COLS)
    marks = ", ".join(f":{k}" for k in _SNAP_COLS)
    with connect(db_path) as conn:
        conn.execute("DELETE FROM condition_snapshots WHERE trip_id=?", (trip_id,))
        conn.executemany(
            f"INSERT INTO condition_snapshots ({cols}) VALUES ({marks})",
            [{k: getattr(s, k) for k in _SNAP_COLS} | {"trip_id": trip_id}
             for s in snapshots],
        )


def get_condition_snapshots(trip_id: int, db_path: Optional[Path] = None
                            ) -> list[ConditionSnapshot]:
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM condition_snapshots WHERE trip_id=? ORDER BY ts",
                            (trip_id,)).fetchall()
    return [ConditionSnapshot(id=r["id"], **{k: r[k] for k in _SNAP_COLS}) for r in rows]


def _as_utc(value: Any) -> datetime:
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def conditions_at(trip_id: int, at: Any, db_path: Optional[Path] = None,
                  max_gap: timedelta = timedelta(minutes=90)
                  ) -> Optional[ConditionSnapshot]:
    """The trip's hourly snapshot nearest to ``at`` (datetime or ISO string,
    naive = UTC), e.g. a catch's ``observed_at``. None if there is no
    snapshot within ``max_gap``."""
    target = _as_utc(at)
    best = min(get_condition_snapshots(trip_id, db_path),
               key=lambda s: abs(_as_utc(s.ts) - target), default=None)
    if best is None or abs(_as_utc(best.ts) - target) > max_gap:
        return None
    return best


# ---------------------------------------------------------------------------
# Observation tide stages
# ---------------------------------------------------------------------------

def observations_missing_tide_stage(trip_id: int, db_path: Optional[Path] = None
                                    ) -> list[tuple[int, str]]:
    """(id, observed_at) of the trip's observations with a time but no stage."""
    with connect(db_path) as conn:
        return [(r[0], r[1]) for r in conn.execute(
            "SELECT id, observed_at FROM observations WHERE trip_id=? "
            "AND observed_at IS NOT NULL AND (tide_stage IS NULL OR tide_stage = '') "
            "ORDER BY id", (trip_id,))]


def set_observation_tide_stages(stages: dict[int, str],
                                db_path: Optional[Path] = None) -> None:
    with connect(db_path) as conn:
        conn.executemany("UPDATE observations SET tide_stage=? WHERE id=?",
                         [(stage, obs_id) for obs_id, stage in stages.items()])


def tide_station_name(station_id: str, db_path: Optional[Path] = None) -> Optional[str]:
    """A station name known from the spots gazetteer, if any."""
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT noaa_tide_station_name FROM spots WHERE noaa_tide_station=? "
            "AND noaa_tide_station_name IS NOT NULL AND noaa_tide_station_name != '' "
            "ORDER BY id LIMIT 1", (station_id,)).fetchone()
    return row[0] if row else None


class EffectiveValue(NamedTuple):
    value: Any
    source: Optional[str]       # "observed" | "api" | None


def effective_value(observed: Any, api: Any) -> EffectiveValue:
    """Observed wins when present (not None / not blank); else the API value."""
    if observed is not None and observed != "":
        return EffectiveValue(observed, "observed")
    if api is not None:
        return EffectiveValue(api, "api")
    return EffectiveValue(None, None)


def _conv(factor: float, digits: int, offset: float = 0.0):
    return lambda v: round(v * factor + offset, digits)


# name -> (observed trips column, API environmental_data column(s), API->sheet unit
# converter). A tuple of API columns means "first non-NULL": measured values
# (CO-OPS / NDBC) come before the Open-Meteo model.
# Keep in sync with the trip_conditions view (migrations/0007_observed_daily.sql).
CONDITION_FIELDS: dict[str, tuple[Optional[str], Any, Any]] = {
    "condition":       ("obs_condition", ("weather_condition", "weather_category"), None),
    "wind_direction":  ("obs_wind_dir", "wind_cardinal", None),
    "wind_speed_mph":  ("obs_wind_speed_mph", "wind_speed_mps", _conv(2.23694, 1)),
    "wind_gust_mph":   ("obs_wind_gust_mph", "wind_gust_mps", _conv(2.23694, 1)),
    "wave_height_ft":  ("obs_wave_height_ft", ("buoy_wave_height_m", "wave_height_m"),
                        _conv(3.28084, 1)),
    "sea_state":       ("obs_sea_state", None, None),
    "tide":            ("obs_tide", ("tide_stage", "tide_phase"), None),
    "barometer_inhg":  ("obs_barometer_inhg", "pressure_msl_hpa", _conv(0.02953, 2)),
    "water_temp_f":    ("obs_water_temp_f", ("observed_water_temp_c", "water_temp_c"),
                        _conv(1.8, 1, 32)),
    "air_temp_f":      ("obs_air_temp_f", "air_temp_c", _conv(1.8, 1, 32)),
    "water_clarity":   ("water_clarity", None, None),
    "wave_period_s":   (None, "buoy_dominant_period_s", None),
    "rain_72h_in":     (None, "rain_72h_mm", _conv(1 / 25.4, 2)),
}


def effective_conditions(trip_id: int, db_path: Optional[Path] = None
                         ) -> dict[str, EffectiveValue]:
    """Resolve each condition for a trip: observed value if present, else the
    API value converted to the sheet's units. Empty dict if trip not found."""
    with connect(db_path) as conn:
        trip = conn.execute("SELECT * FROM trips WHERE id=?", (trip_id,)).fetchone()
        env = conn.execute("SELECT * FROM environmental_data WHERE trip_id=?",
                           (trip_id,)).fetchone()
    if trip is None:
        return {}
    out = {}
    for name, (obs_col, api_cols, conv) in CONDITION_FIELDS.items():
        if isinstance(api_cols, str):
            api_cols = (api_cols,)
        api = None
        for col in (api_cols or ()) if env is not None else ():
            if env[col] is not None:
                api = env[col]
                break
        if api is not None and conv is not None:
            api = conv(api)
        out[name] = effective_value(trip[obs_col] if obs_col else None, api)
    return out


# ---------------------------------------------------------------------------
# Daily conditions and river discharge
# ---------------------------------------------------------------------------

_DAILY_COLS = [f.name for f in dataclasses.fields(DailyConditions)]


def area_key(spot: Spot) -> Optional[str]:
    """Daily-conditions area of a spot: its tide station, else the spot itself.
    Must match the spot_daily_conditions view."""
    if spot.noaa_tide_station:
        return f"station:{spot.noaa_tide_station}"
    return f"spot:{spot.id}" if spot.id is not None else None


def upsert_daily_conditions(rows: list[DailyConditions],
                            db_path: Optional[Path] = None) -> int:
    cols = ", ".join(_DAILY_COLS)
    marks = ", ".join(f":{k}" for k in _DAILY_COLS)
    # A refetch that returns nothing for a column keeps the stored value.
    updates = ", ".join(f"{k}=COALESCE(excluded.{k}, daily_conditions.{k})" for k in _DAILY_COLS
                        if k not in ("area_key", "date"))
    with connect(db_path) as conn:
        conn.executemany(
            f"""INSERT INTO daily_conditions ({cols}) VALUES ({marks})
                ON CONFLICT(area_key, date) DO UPDATE SET {updates},
                updated_at=datetime('now')""",
            [dataclasses.asdict(r) for r in rows])
    return len(rows)


def get_daily_conditions(area: str, start: Optional[str] = None, end: Optional[str] = None,
                         db_path: Optional[Path] = None) -> list[DailyConditions]:
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM daily_conditions WHERE area_key=? AND date >= ? AND date <= ? "
            "ORDER BY date", (area, start or "0000", end or "9999")).fetchall()
    return [DailyConditions(**{k: r[k] for k in _DAILY_COLS}) for r in rows]


def last_daily_date(area: str, db_path: Optional[Path] = None) -> Optional[str]:
    with connect(db_path) as conn:
        return conn.execute("SELECT MAX(date) FROM daily_conditions WHERE area_key=?",
                            (area,)).fetchone()[0]


def upsert_discharge(gauge: str, values: dict[str, tuple],
                     db_path: Optional[Path] = None) -> int:
    """Store {date: (discharge_cfs, approval)} for a gauge."""
    with connect(db_path) as conn:
        conn.executemany(
            """INSERT INTO river_discharge (gauge, date, discharge_cfs, approval)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(gauge, date) DO UPDATE SET discharge_cfs=excluded.discharge_cfs,
               approval=excluded.approval, updated_at=datetime('now')""",
            [(gauge, d, v, a) for d, (v, a) in sorted(values.items())])
    return len(values)


def last_discharge_date(gauge: str, db_path: Optional[Path] = None) -> Optional[str]:
    with connect(db_path) as conn:
        return conn.execute("SELECT MAX(date) FROM river_discharge WHERE gauge=?",
                            (gauge,)).fetchone()[0]


# ---------------------------------------------------------------------------
# log_sheet view
# ---------------------------------------------------------------------------

LOG_SHEET_COLUMNS = [
    "Date", "Season", "Start Time", "End Time", "Sunrise", "Sunset", "Condition",
    "Wind Direction", "Wind Speed (Avg)", "Wind Gust", "Wave Height", "Moon Phase (%)",
    "Tide", "High Tide Time", "High Tide Location", "Barometer", "Water Temp",
    "Ambient Temp", "Bait Present", "Bait Type", "Spot", "Fish Caught", "Lures",
    "Weight", "Notes", "Type", "Comments", "Species", "Qty", "Max Weight",
    "Water Clarity",
]


def log_sheet(db_path: Optional[Path] = None) -> list[dict]:
    """Rows of the log_sheet view (one per trip, sheet column order)."""
    with connect(db_path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM log_sheet")]
