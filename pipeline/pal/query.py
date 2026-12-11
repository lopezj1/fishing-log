"""Pal tool: read-only, parameterized queries over the log (#75).

No SQL comes from the caller: every function takes structured filters (spot,
date range, species, outcome, season, ...) and runs fixed, parameterized
queries on a read-only connection (``db.connect_readonly``).

"My" catches are observations with ``who = 'me'``; a trip's outcome (fish
count, species, max weight, fish per hour) is ``similar.trip_outcome`` and its
tide stage / sun phase / moon / season follow ``similar.trip_conditions``, so
answers agree with the similar-trip search. Other conditions apply the
"observed wins" rule of ``db.effective_conditions`` but stay in SI units
(observed mph / degF / ft / inHg are converted).

Typical questions:

- "When did I last do well at X?" ->
  ``find_trips(spot="X", outcome="caught", min_fish=2, sort="newest", limit=1)``
- "Best months for bass?" -> ``catch_stats(group_by="month", species="bass")``
- "What did other people catch at X last fall?" ->
  ``find_observations(spot="X", who="other", season="Fall")``
"""

import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Optional

from pipeline import db, derive_metrics, similar
from pipeline.pal.common import (
    FT_TO_M, INHG_TO_HPA, MPH_TO_MPS, ToolError, clip, compact, f_to_c, local_hm, norm_season,
    parse_date, resolve_spot,
)

OUTCOMES = ("any", "caught", "skunk")
SORTS = ("newest", "oldest", "most_fish", "best_rate")
GROUP_BY = ("spot", "species", "season", "month", "year", "tide_stage", "sun_phase",
            "trip_type")
WHO = ("me", "other", "report")
TIDE_STAGES = similar.TIDE_RING
MAX_LIMIT = 50


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _load(conn: sqlite3.Connection, start: Optional[date] = None,
          end: Optional[date] = None, trip_type: Optional[str] = None) -> list[dict]:
    """Trips in the date range (inclusive) with env, spots, my catches and
    lures attached: ``{"trip", "env", "spots", "catches", "lures"}``."""
    where, params = [], []
    if start:
        where.append("trip_date >= ?")
        params.append(start.isoformat())
    if end:
        where.append("trip_date <= ?")
        params.append(end.isoformat())
    if trip_type:
        where.append("trip_type = ? COLLATE NOCASE")
        params.append(trip_type)
    sql = "SELECT * FROM trips"
    if where:
        sql += " WHERE " + " AND ".join(where)
    trips = [dict(r) for r in conn.execute(sql + " ORDER BY trip_date, start_time, id", params)]
    if not trips:
        return []
    envs = {r["trip_id"]: dict(r) for r in conn.execute("SELECT * FROM environmental_data")}
    spots: dict[int, list[dict]] = {}
    for r in conn.execute(
            """SELECT ts.trip_id, s.id, s.name, s.region, s.lat, s.lon FROM trip_spots ts
               JOIN spots s ON s.id = ts.spot_id ORDER BY ts.trip_id, ts.position"""):
        spots.setdefault(r["trip_id"], []).append(dict(r))
    catches: dict[int, list[dict]] = {}
    for r in conn.execute(
            "SELECT trip_id, species, qty, max_weight_lb FROM observations "
            "WHERE who = 'me' AND trip_id IS NOT NULL ORDER BY id"):
        catches.setdefault(r["trip_id"], []).append(dict(r))
    lures: dict[int, list[str]] = {}
    for r in conn.execute("SELECT trip_id, lure, lure_oz FROM trip_lures ORDER BY trip_id, position"):
        label = r["lure"] + (f" {r['lure_oz']:g} oz" if r["lure_oz"] is not None else "")
        lures.setdefault(r["trip_id"], []).append(label)
    return [{"trip": t, "env": envs.get(t["id"]) or {}, "spots": spots.get(t["id"], []),
             "catches": catches.get(t["id"], []), "lures": lures.get(t["id"], [])}
            for t in trips]


def _on_spot(rec: dict, spot) -> bool:
    if any(s["id"] == spot.id for s in rec["spots"]):
        return True
    # Legacy trips without trip_spots: match the free-text location.
    loc = (rec["trip"].get("location_name") or "").strip().lower()
    return not rec["spots"] and loc in {spot.name.lower(), *(a.lower() for a in spot.aliases)}


def _species_match(name: Optional[str], query: str) -> bool:
    return query.lower() in (name or "").lower()


# ---------------------------------------------------------------------------
# Conditions and outcome of one trip
# ---------------------------------------------------------------------------

def _first(*values):
    return next((v for v in values if v is not None and v != ""), None)


def _conv(value, factor: float, digits: int = 1):
    return None if value is None else round(value * factor, digits)


def trip_conditions(rec: dict) -> dict:
    """Effective conditions of a trip (observed wins), SI units."""
    t, env = rec["trip"], rec["env"]
    c = similar.trip_conditions(t, env, rec["spots"])
    out = {
        "season": c.season,
        "tide_stage": c.tide_stage,
        "tide_stages": list(c.tide_stages) if len(c.tide_stages) > 1 else None,
        "hours_from_high": c.hours_from_high,
        "sun_phase": c.sun_phase,
        "moon_pct": round(c.moon_pct) if c.moon_pct is not None else None,
        "moon_phase": _first(t.get("obs_moon_phase"), env.get("moon_phase_name")),
        "condition": _first(t.get("obs_condition"), env.get("weather_condition"),
                            env.get("weather_category")),
        "wind_dir": _first(t.get("obs_wind_dir"), env.get("wind_cardinal")),
        "wind_speed_mps": _first(_conv(t.get("obs_wind_speed_mph"), MPH_TO_MPS),
                                 env.get("wind_speed_mps")),
        "wind_gust_mps": _first(_conv(t.get("obs_wind_gust_mph"), MPH_TO_MPS),
                                env.get("wind_gust_mps")),
        "air_temp_c": _first(f_to_c(t.get("obs_air_temp_f")), env.get("air_temp_c")),
        "water_temp_c": _first(f_to_c(t.get("obs_water_temp_f")),
                               env.get("observed_water_temp_c"), env.get("water_temp_c")),
        "wave_height_m": _first(_conv(t.get("obs_wave_height_ft"), FT_TO_M, 2),
                                env.get("buoy_wave_height_m"), env.get("wave_height_m")),
        "sea_state": t.get("obs_sea_state"),
        "pressure_hpa": _first(_conv(t.get("obs_barometer_inhg"), INHG_TO_HPA),
                               env.get("pressure_msl_hpa")),
        "pressure_trend": env.get("pressure_trend"),
        "rain_72h_mm": env.get("rain_72h_mm"),
        "water_clarity": t.get("water_clarity"),
    }
    return compact(out)


def _outcome(rec: dict, species: Optional[str] = None) -> similar.Outcome:
    catches = rec["catches"]
    if species:
        catches = [c for c in catches if _species_match(c["species"], species)]
    return similar.trip_outcome(rec["trip"], catches)


def _time(utc_value, tz: Optional[str]) -> Optional[str]:
    """UTC timestamp -> local HH:MM."""
    text = local_hm(utc_value, tz)
    return text[11:] if text else None


def _hm(local_iso: Optional[str]) -> Optional[str]:
    return local_iso[11:16] if local_iso and len(local_iso) >= 16 else None


def trip_summary(rec: dict) -> dict:
    """Compact description of a trip: when, where, my catch, conditions."""
    t = rec["trip"]
    o = _outcome(rec)
    catch = compact({
        "fish": o.qty,
        "species": o.species,
        "max_weight_lb": o.max_weight_lb,
        "fish_per_hour": o.fish_per_hour,
    })
    catch["skunk"] = o.skunk
    return compact({
        "trip_id": t["id"],
        "date": t["trip_date"],
        "start": _hm(t.get("start_local")),
        "end": _hm(t.get("end_local")),
        "hours": o.hours,
        "type": t.get("trip_type"),
        "spots": [s["name"] for s in rec["spots"]] or (
            [t["location_name"]] if t.get("location_name") else []),
        "catch": catch,
        "conditions": trip_conditions(rec),
        "lures": rec["lures"],
        "notes": clip(t.get("notes"), 200),
    })


# ---------------------------------------------------------------------------
# Filters shared by find_trips / catch_stats
# ---------------------------------------------------------------------------

def _check_choice(value: Optional[str], allowed: tuple, label: str) -> Optional[str]:
    if value in (None, ""):
        return None
    v = str(value).strip().lower()
    if v not in allowed:
        raise ToolError(f"{label} must be one of {', '.join(allowed)}, got {value!r}.")
    return v


def _limit(value: Optional[int], default: int) -> int:
    n = default if value is None else int(value)
    return max(1, min(n, MAX_LIMIT))


def _filtered(conn, spot=None, start_date=None, end_date=None, season=None, trip_type=None,
              tide_stage=None) -> tuple[list[dict], dict, Optional[object]]:
    start, end = parse_date(start_date, "start_date"), parse_date(end_date, "end_date")
    if start and end and start > end:
        raise ToolError("start_date is after end_date.")
    season = norm_season(season)
    trip_type = _check_choice(trip_type, ("surf", "boat"), "trip_type")
    tide_stage = _check_choice(tide_stage, TIDE_STAGES, "tide_stage")
    spot_obj = resolve_spot(conn, spot) if spot else None
    recs = _load(conn, start, end, trip_type)
    if spot_obj:
        recs = [r for r in recs if _on_spot(r, spot_obj)]
    if season or tide_stage:
        kept = []
        for r in recs:
            cond = trip_conditions(r)
            if season and cond.get("season") != season:
                continue
            stages = cond.get("tide_stages") or [cond.get("tide_stage")]
            if tide_stage and tide_stage not in stages:
                continue
            kept.append(r)
        recs = kept
    filters = compact({"spot": spot_obj.name if spot_obj else None,
                       "start_date": start.isoformat() if start else None,
                       "end_date": end.isoformat() if end else None,
                       "season": season, "trip_type": trip_type, "tide_stage": tide_stage})
    return recs, filters, spot_obj


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def find_trips(spot: Optional[str] = None, start_date: Optional[str] = None,
               end_date: Optional[str] = None, species: Optional[str] = None,
               outcome: str = "any", min_fish: Optional[int] = None,
               season: Optional[str] = None, trip_type: Optional[str] = None,
               tide_stage: Optional[str] = None, sort: str = "newest",
               limit: Optional[int] = 10, db_path: Optional[Path] = None) -> dict:
    """Trips matching the filters, with my catch and conditions.

    ``species`` is a case-insensitive substring ("bass" matches "Striped
    Bass"); with it, ``outcome`` and ``min_fish`` count only that species.
    ``outcome``: any | caught | skunk. ``sort``: newest | oldest | most_fish |
    best_rate (fish per hour). ``totals`` cover every matching trip, not just
    the returned ones.
    """
    outcome = _check_choice(outcome or "any", OUTCOMES, "outcome")
    sort = _check_choice(sort or "newest", SORTS, "sort")
    if min_fish is not None and int(min_fish) > 0 and outcome == "skunk":
        raise ToolError("min_fish cannot be combined with outcome='skunk'.")
    with db.connect_readonly(db_path) as conn:
        recs, filters, _ = _filtered(conn, spot, start_date, end_date, season, trip_type,
                                     tide_stage)
    if species:
        filters["species"] = species
    if outcome != "any":
        filters["outcome"] = outcome
    if min_fish:
        filters["min_fish"] = int(min_fish)

    scored = []
    for r in recs:
        o = _outcome(r, species)
        if outcome == "caught" and o.qty <= 0:
            continue
        if outcome == "skunk" and o.qty > 0:
            continue
        if min_fish and o.qty < int(min_fish):
            continue
        scored.append((r, o))

    def newest(item):
        t = item[0]["trip"]
        return (t["trip_date"], t.get("start_time") or "", t["id"])

    if sort == "oldest":
        scored.sort(key=newest)
    elif sort == "most_fish":
        scored.sort(key=lambda it: (it[1].qty, newest(it)), reverse=True)
    elif sort == "best_rate":
        scored.sort(key=lambda it: (it[1].fish_per_hour or 0.0, it[1].qty, newest(it)),
                    reverse=True)
    else:
        scored.sort(key=newest, reverse=True)

    n = _limit(limit, 10)
    with_fish = sum(1 for _, o in scored if o.qty > 0)
    return {
        "filters": filters,
        "totals": {"trips": len(scored), "with_fish": with_fish,
                   "skunks": len(scored) - with_fish,
                   "fish": sum(o.qty for _, o in scored)},
        "trips": [trip_summary(r) for r, _ in scored[:n]],
    }


def _group_keys(rec: dict, group_by: str, species: Optional[str]) -> list:
    t = rec["trip"]
    if group_by == "spot":
        names = [s["name"] for s in rec["spots"]]
        return names or [t.get("location_name") or "(no spot)"]
    if group_by == "species":
        return list(dict.fromkeys(
            c["species"] or "unknown" for c in rec["catches"]
            if (c["qty"] or 0) > 0 and (not species or _species_match(c["species"], species))))
    if group_by == "month":
        return [date.fromisoformat(t["trip_date"]).strftime("%m %b")]
    if group_by == "year":
        return [t["trip_date"][:4]]
    if group_by == "trip_type":
        return [t.get("trip_type") or "(unknown)"]
    cond = trip_conditions(rec)
    return [cond.get(group_by) or "(unknown)"]


def catch_stats(group_by: str = "spot", spot: Optional[str] = None,
                start_date: Optional[str] = None, end_date: Optional[str] = None,
                species: Optional[str] = None, season: Optional[str] = None,
                trip_type: Optional[str] = None, tide_stage: Optional[str] = None,
                db_path: Optional[Path] = None) -> dict:
    """My trips and catches grouped by spot / species / season / month / year /
    tide_stage / sun_phase / trip_type: trips, trips with fish, fish, fish per
    trip and per hour, biggest fish, last trip date and the best trip's id.

    With ``species``, fish counts are that species only (trips still count
    every trip in the group, so skunks on it show). Grouping by species lists
    only trips where that species was caught.
    """
    group_by = _check_choice(group_by or "spot", GROUP_BY, "group_by")
    with db.connect_readonly(db_path) as conn:
        recs, filters, _ = _filtered(conn, spot, start_date, end_date, season, trip_type,
                                     tide_stage)
    if species:
        filters["species"] = species
    groups: dict[str, dict] = {}
    for r in recs:
        t = r["trip"]
        for key in _group_keys(r, group_by, species):
            if group_by == "species":
                o = similar.trip_outcome(t, [c for c in r["catches"] if c["species"] == key
                                             or (key == "unknown" and not c["species"])])
            else:
                o = _outcome(r, species)
            g = groups.setdefault(key, {"trips": 0, "with_fish": 0, "fish": 0, "hours": 0.0,
                                        "max_weight_lb": None, "last_date": None,
                                        "best": None})
            g["trips"] += 1
            g["fish"] += o.qty
            g["with_fish"] += 1 if o.qty > 0 else 0
            g["hours"] += o.hours or 0.0
            if o.max_weight_lb is not None:
                g["max_weight_lb"] = max(g["max_weight_lb"] or 0.0, o.max_weight_lb)
            g["last_date"] = max(g["last_date"] or "", t["trip_date"])
            if o.qty > 0 and (g["best"] is None or o.qty > g["best"][0]):
                g["best"] = (o.qty, t["id"], t["trip_date"])
    rows = []
    for key, g in groups.items():
        rows.append(compact({
            "group": key,
            "trips": g["trips"],
            "with_fish": g["with_fish"],
            "fish": g["fish"],
            "fish_per_trip": round(g["fish"] / g["trips"], 2),
            "fish_per_hour": round(g["fish"] / g["hours"], 2) if g["hours"] else None,
            "max_weight_lb": g["max_weight_lb"],
            "last_date": g["last_date"],
            "best_trip_id": g["best"][1] if g["best"] else None,
        }))
    if group_by in ("month", "year"):
        rows.sort(key=lambda r: r["group"])
    else:
        rows.sort(key=lambda r: (-r["fish"], -r["trips"], r["group"]))
    return {"group_by": group_by, "filters": filters, "trips": len(recs), "groups": rows}


def find_observations(species: Optional[str] = None, who: Optional[str] = None,
                      spot: Optional[str] = None, start_date: Optional[str] = None,
                      end_date: Optional[str] = None, season: Optional[str] = None,
                      min_weight_lb: Optional[float] = None, sort: str = "newest",
                      limit: Optional[int] = 20, db_path: Optional[Path] = None) -> dict:
    """Individual catch / sighting / report rows (``who``: me | other |
    report; default all), with lure, size, time and tide stage.
    ``sort``: newest | oldest | biggest."""
    who = _check_choice(who, WHO, "who")
    sort = _check_choice(sort or "newest", ("newest", "oldest", "biggest"), "sort")
    start, end = parse_date(start_date, "start_date"), parse_date(end_date, "end_date")
    season = norm_season(season)
    with db.connect_readonly(db_path) as conn:
        spot_obj = resolve_spot(conn, spot) if spot else None
        where, params = [], []
        if who:
            where.append("o.who = ?")
            params.append(who)
        if species:
            where.append("o.species LIKE ? ESCAPE '\\'")
            params.append("%" + species.replace("\\", "\\\\").replace("%", "\\%")
                          .replace("_", "\\_") + "%")
        if min_weight_lb is not None:
            where.append("o.max_weight_lb >= ?")
            params.append(float(min_weight_lb))
        if spot_obj:
            where.append("(o.spot_id = ? OR (o.spot_id IS NULL AND o.trip_id IN "
                         "(SELECT trip_id FROM trip_spots WHERE spot_id = ?)))")
            params += [spot_obj.id, spot_obj.id]
        sql = """SELECT o.*, t.trip_date, t.tz, t.season AS trip_season,
                        os.name AS obs_spot,
                        (SELECT group_concat(s.name, ', ') FROM trip_spots ts
                           JOIN spots s ON s.id = ts.spot_id
                          WHERE ts.trip_id = o.trip_id) AS trip_spots
                 FROM observations o
                 LEFT JOIN trips t ON t.id = o.trip_id
                 LEFT JOIN spots os ON os.id = o.spot_id"""
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = [dict(r) for r in conn.execute(sql, params)]
        env_season = {r["trip_id"]: r["season"] for r in conn.execute(
            "SELECT trip_id, season FROM environmental_data")}

    out = []
    for r in rows:
        day = r["trip_date"] or (r["observed_at"] or "")[:10] or None
        d = date.fromisoformat(day) if day else None
        if start and (d is None or d < start):
            continue
        if end and (d is None or d > end):
            continue
        if season:
            s = r["trip_season"] or env_season.get(r["trip_id"]) or (
                derive_metrics.season(d) if d else None)
            if s != season:
                continue
        out.append((d, r))
    if sort == "biggest":
        out.sort(key=lambda x: (x[1]["max_weight_lb"] or 0, x[1]["max_length_in"] or 0),
                 reverse=True)
    else:
        out.sort(key=lambda x: (x[0] or date.min, x[1]["observed_at"] or "", x[1]["id"]),
                 reverse=(sort == "newest"))
    n = _limit(limit, 20)
    items = []
    for d, r in out[:n]:
        items.append(compact({
            "observation_id": r["id"],
            "trip_id": r["trip_id"],
            "date": d.isoformat() if d else None,
            "time": _time(r["observed_at"], r["tz"]),
            "who": r["who"],
            "species": r["species"],
            "qty": r["qty"],
            "max_weight_lb": r["max_weight_lb"],
            "max_length_in": r["max_length_in"],
            "lure": r["lure"],
            "lure_oz": r["lure_oz"],
            "kept": bool(r["kept"]) if r["kept"] is not None else None,
            "tide_stage": r["tide_stage"],
            "spot": r["obs_spot"] or r["trip_spots"],
            "notes": clip(r["notes"], 200),
        }))
    filters = compact({"species": species, "who": who,
                       "spot": spot_obj.name if spot_obj else None,
                       "start_date": start.isoformat() if start else None,
                       "end_date": end.isoformat() if end else None,
                       "season": season, "min_weight_lb": min_weight_lb})
    return {"filters": filters, "matched": len(out), "observations": items}


def get_trip(trip_id: int, db_path: Optional[Path] = None) -> dict:
    """One trip in full: summary plus every observation (mine, others',
    reports), tide/sun times in local time, bait, notes, comments and the tips
    recorded with it."""
    with db.connect_readonly(db_path) as conn:
        row = conn.execute("SELECT trip_date FROM trips WHERE id = ?", (int(trip_id),)).fetchone()
        if row is None:
            raise ToolError(f"Trip {trip_id} not found.")
        day = date.fromisoformat(row["trip_date"])
        rec = next(r for r in _load(conn, day, day) if r["trip"]["id"] == int(trip_id))
        obs = [dict(r) for r in conn.execute(
            "SELECT * FROM observations WHERE trip_id = ? ORDER BY id", (int(trip_id),))]
        tips = [dict(r) for r in conn.execute(
            "SELECT id, text FROM tips WHERE trip_id = ? ORDER BY id", (int(trip_id),))]
    t, env = rec["trip"], rec["env"]
    tz = t.get("tz")
    out = trip_summary(rec)
    out["notes"] = clip(t.get("notes"), 1000)
    try:
        highs = [_time(h, tz) for h in json.loads(env.get("high_tides_utc") or "[]")]
    except (ValueError, TypeError):
        highs = []
    out.update(compact({
        "comments": clip(t.get("comments"), 500),
        "bait": compact({"present": bool(t["bait_present"])
                         if t.get("bait_present") is not None else None,
                         "type": t.get("bait_type")}),
        "sun": compact({"sunrise": _time(env.get("sunrise_utc"), tz),
                        "sunset": _time(env.get("sunset_utc"), tz)}),
        "tide": compact({"station": env.get("tide_station_name") or env.get("tide_station_id"),
                         "stage_start": env.get("tide_stage_start"),
                         "stage_end": env.get("tide_stage_end"),
                         "high_tides": highs,
                         "type": env.get("tide_type")}),
        "observations": [compact({
            "observation_id": o["id"], "who": o["who"], "species": o["species"],
            "qty": o["qty"], "max_weight_lb": o["max_weight_lb"],
            "max_length_in": o["max_length_in"], "lure": o["lure"], "lure_oz": o["lure_oz"],
            "kept": bool(o["kept"]) if o["kept"] is not None else None,
            "time": _time(o["observed_at"], tz),
            "tide_stage": o["tide_stage"], "notes": clip(o["notes"], 200)}) for o in obs],
        "tips": [{"tip_id": tp["id"], "text": clip(tp["text"])} for tp in tips],
        "source": t.get("source"),
    }))
    return out


def list_spots(region: Optional[str] = None, db_path: Optional[Path] = None) -> dict:
    """Known spots with region, type, aliases, number of trips, my fish and
    the last trip date. ``region`` filters case-insensitively (substring)."""
    with db.connect_readonly(db_path) as conn:
        rows = conn.execute(
            """SELECT s.*,
                      (SELECT COUNT(*) FROM trip_spots ts WHERE ts.spot_id = s.id) AS trips,
                      (SELECT MAX(t.trip_date) FROM trip_spots ts JOIN trips t ON t.id = ts.trip_id
                        WHERE ts.spot_id = s.id) AS last_trip,
                      (SELECT COALESCE(SUM(o.qty), 0) FROM trip_spots ts
                         JOIN observations o ON o.trip_id = ts.trip_id AND o.who = 'me'
                        WHERE ts.spot_id = s.id) AS fish,
                      (SELECT group_concat(alias, ', ') FROM spot_aliases a
                        WHERE a.spot_id = s.id) AS aliases
               FROM spots s ORDER BY s.name""").fetchall()
    spots = []
    for r in rows:
        if region and region.lower() not in (r["region"] or "").lower():
            continue
        spots.append(compact({
            "name": r["name"], "aliases": r["aliases"], "region": r["region"],
            "type": r["type"], "trips": r["trips"], "fish": r["fish"],
            "last_trip": r["last_trip"],
            "has_tides": bool(r["noaa_tide_station"]),
            "has_coordinates": r["lat"] is not None and r["lon"] is not None,
        }))
    return {"spots": spots}
