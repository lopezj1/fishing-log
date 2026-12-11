"""Go/no-go recommendation: where and when to fish next (#80).

``recommend()`` scores every (spot, window) candidate in a time range and
returns a ranked, JSON-serializable answer. It is deterministic: the verdict
comes from this module, never from the language model (the pal only words it).

For each candidate spot (default: spots with trips and coordinates) the
forecast for the whole range is fetched once (``fetch_forecast``: Open-Meteo
weather and marine, NOAA tide predictions, the latest measured water
temperature). Windows of ``hours`` (default 3) start on whole hours across the
range. For each window:

1. Safety: sustained wind, gusts and waves at or above the ``Thresholds``
   maxima, or a thunderstorm, make it a hard no-go. Caution levels (and rain)
   cost points.
2. History: the window becomes a ``similar.Conditions`` target (spot, date,
   season, tide, sun, moon, wind, pressure, temperatures) and is ranked against
   every logged trip with ``similar.rank``. Matches at or above
   ``MIN_SIMILARITY`` vote with their similarity as weight (less for trips at
   other spots, ``match_weight``): the share that caught fish and their fish
   per hour, both shrunk towards my overall rates (``PRIOR_TRIPS``
   pseudo-trips), so a single lucky trip is not a pattern.
3. Tips: ``find_tips`` for the spot, season, tide stage, sun phase and wind;
   tips that match the window's conditions add points.

score = 100 * (0.75 * catch share + 0.25 * rate) - penalties + tip points,
clipped to 0-100. Confidence comes from the sample: the summed weight of the
matches and how many are at the same spot. Verdict per candidate: "no-go" on
a safety rule or a score under ``MAYBE_SCORE``; "go" from ``GO_SCORE`` with
at least medium confidence and a weather forecast; otherwise "maybe". The
overall verdict is the best candidate's.

Every candidate carries ``reasons`` citing trips (``date, spot (#id)``) and
tips (``tip #id``), plus ``trip_ids`` / ``tip_ids``. ``result["prediction"]``
is a flat record of the call (rating, spot, window, evidence) for storing
pre-trip predictions later (#87).

Forecast, similar-trip and tip lookups are injectable (``forecast_fn``,
``similar_fn``, ``tips_fn``) so tests run offline.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import config
from pipeline import db, derive_metrics, fetch_env, forecast, similar
from pipeline.localtime import resolve_tz
from pipeline.models import Spot
from pipeline.pal import tips as tips_tool
from pipeline.pal.common import ToolError, clip, compact, resolve_spot

VERSION = "recommend-1"        # bump when the scoring changes (stored with predictions)

DEFAULT_RANGE_HOURS = 48
MAX_RANGE_HOURS = 72
DEFAULT_WINDOW_HOURS = 3.0
MAX_WINDOW_HOURS = 12.0
DEFAULT_LIMIT = 3
MAX_LIMIT = 10
MAX_SPOTS = 8                  # default candidates: the most-fished spots
PER_SPOT = 2                   # non-overlapping windows kept per spot

SIMILAR_N = 10
MIN_SIMILARITY = 0.5
PRIOR_TRIPS = 2.0              # pseudo-trips at my overall rates (shrinkage)
SPOT_FLOOR = 0.4               # vote of a similar trip at a far-away spot (same spot: 1)
RATE_GOOD = 1.0                # fish per hour that counts as a full rate score
W_CATCH, W_RATE = 0.75, 0.25
TIP_POINTS, TIP_MAX = 4.0, 8.0
CITE_TRIPS, CITE_TIPS = 3, 2
GO_SCORE, MAYBE_SCORE = 55.0, 35.0
RAIN_CAUTION_MM = 2.0
THUNDER_CODE = 95              # WMO 95-99: thunderstorms
PENALTY = {"wind": 10.0, "gust": 8.0, "wave": 8.0, "rain": 8.0}

VERDICTS = ("go", "maybe", "no-go")
_RANK = {v: i for i, v in enumerate(VERDICTS)}
MPS_TO_MPH = 2.23694


@dataclass(frozen=True)
class Thresholds:
    """Safety limits (SI). ``max_*``: hard no-go; ``caution_*``: points off."""
    max_wind_mps: float = 11.0
    max_gust_mps: float = 15.0
    max_wave_m: float = 2.5
    caution_wind_mps: float = 8.0
    caution_gust_mps: float = 11.0
    caution_wave_m: float = 1.5

    @classmethod
    def from_config(cls) -> "Thresholds":
        return cls(config.RECOMMEND_MAX_WIND_MPS, config.RECOMMEND_MAX_GUST_MPS,
                   config.RECOMMEND_MAX_WAVE_M, config.RECOMMEND_CAUTION_WIND_MPS,
                   config.RECOMMEND_CAUTION_GUST_MPS, config.RECOMMEND_CAUTION_WAVE_M)


# Providers: (spot, start_utc, end_utc, now) -> {"weather", "marine",
# "tide_events", "observed_water_temp_c", "notes"}; (target) -> [Match];
# (spot, season, conditions) -> [tip dicts as find_tips returns them].
ForecastFn = Callable[[Spot, datetime, datetime, datetime], dict]
SimilarFn = Callable[[similar.Conditions], list]
TipsFn = Callable[[Spot, str, dict], list]


# ---------------------------------------------------------------------------
# Display units (reason texts are read by people)
# ---------------------------------------------------------------------------

def fmt_speed(mps: Optional[float]) -> str:
    if mps is None:
        return "?"
    unit = config.DISPLAY_SPEED_UNIT
    if unit == "mph":
        return f"{mps * MPS_TO_MPH:.0f} mph"
    if unit == "knots":
        return f"{mps * 1.94384:.0f} kn"
    return f"{mps:.0f} m/s"


def fmt_height(m: Optional[float]) -> str:
    if m is None:
        return "?"
    if config.DISPLAY_LENGTH_UNIT == "in":
        return f"{m / 0.3048:.1f} ft"
    return f"{m:.1f} m"


def fmt_temp(c: Optional[float]) -> str:
    if c is None:
        return "?"
    if config.DISPLAY_TEMP_UNIT == "F":
        return f"{c * 1.8 + 32:.0f}°F"
    return f"{c:.0f}°C"


# ---------------------------------------------------------------------------
# Time range
# ---------------------------------------------------------------------------

_DAYPARTS = {                  # local hours (end may pass midnight)
    "morning": (4, 12),
    "afternoon": (12, 18),
    "evening": (16, 26),
    "night": (16, 26),
}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
WHEN_HELP = ("now, today, tonight, this morning/afternoon/evening, tomorrow, tomorrow "
             "morning/afternoon/evening/night, this weekend, a weekday (saturday), "
             "a date (2026-06-12) or a local time (2026-06-12T18:00)")


def _weekday(word: str) -> Optional[int]:
    """0-6 for 'saturday', 'sat', 'thurs' (a full name or a prefix of 3+ letters)."""
    if len(word) < 3:
        return None
    return next((i for i, w in enumerate(_WEEKDAYS) if w.startswith(word)), None)


def _floor_hour(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def _start_hour(now: datetime) -> datetime:
    """The first window start: this hour if it is under 30 min old, else the next."""
    floor = _floor_hour(now)
    return floor if now - floor <= timedelta(minutes=30) else floor + timedelta(hours=1)


def _at(day: date, hour: float, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, zone) + timedelta(hours=hour)


def _norm_when(text: str) -> str:
    t = re.sub(r"[^a-z0-9:\- ]", " ", text.lower())
    t = re.sub(r"\b(this|the|next|coming|in)\b", " ", t) if not re.match(r"^\d", t) else t
    return " ".join(t.split())


def parse_when(when: Optional[str], now: datetime, tz: str,
               window_hours: float = DEFAULT_WINDOW_HOURS) -> tuple[datetime, datetime, str]:
    """(start, end, label): the local range to search for ``when``.

    None means the next ``DEFAULT_RANGE_HOURS``. Phrases: see ``WHEN_HELP``.
    A local time means windows starting at that time."""
    zone = ZoneInfo(tz)
    local_now = _start_hour(now.astimezone(zone))
    today = now.astimezone(zone).date()
    raw = (when or "").strip()
    t = _norm_when(raw)
    if not t or t in ("soon", "48h", "next 48h", "next 48 hours", "anytime", "any time"):
        return local_now, local_now + timedelta(hours=DEFAULT_RANGE_HOURS), "next 48 hours"
    if t in ("now", "right now", "asap"):
        return local_now, local_now + timedelta(hours=window_hours + 1), "now"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
        day = date.fromisoformat(t)
        return _at(day, 0, zone), _at(day, 24, zone), day.isoformat()
    if re.match(r"^\d{4}-\d{2}-\d{2}[t ]\d{1,2}:\d{2}", t):
        try:
            start = datetime.fromisoformat(raw.replace(" ", "T", 1))
        except ValueError:
            raise ToolError(f"when {raw!r}: expected e.g. 2026-06-12T18:00.") from None
        start = start.replace(tzinfo=zone) if start.tzinfo is None else start.astimezone(zone)
        return start, start + timedelta(hours=window_hours), start.strftime("%a %H:%M")

    words = t.split()
    day, part = None, None
    if words[0] in ("today", "tonight"):
        day = today
        part = "night" if words[0] == "tonight" else None
        words = words[1:]
    elif words[0] == "tomorrow":
        day = today + timedelta(days=1)
        words = words[1:]
    elif words[0] in ("weekend",):
        sat = today + timedelta(days=(5 - today.weekday()) % 7)
        if today.weekday() == 6:
            sat = today - timedelta(days=1)
        return _at(sat, 0, zone), _at(sat, 48, zone), "this weekend"
    elif _weekday(words[0]) is not None:
        idx = _weekday(words[0])
        day = today + timedelta(days=(idx - today.weekday()) % 7)
        words = words[1:]
    elif words[0] in _DAYPARTS:            # "morning" = this morning
        day = today
    if words and words[0] in _DAYPARTS:
        part = words[0]
        words = words[1:]
    if day is None or words:
        raise ToolError(f"Unknown time {raw!r}. Use {WHEN_HELP}.")
    if part:
        lo, hi = _DAYPARTS[part]
        start, end = _at(day, lo, zone), _at(day, hi, zone)
    else:
        start, end = _at(day, 0, zone), _at(day, 24, zone)
    label = raw.lower() if raw else start.strftime("%a")
    return start, end, label


def time_range(when: Optional[str], start: Optional[str], end: Optional[str],
               window_hours: float, now: datetime, tz: str) -> tuple[datetime, datetime, str]:
    """Range from ``start``/``end`` (local ISO) or the ``when`` phrase,
    clipped to start no earlier than now and to ``MAX_RANGE_HOURS``."""
    zone = ZoneInfo(tz)
    if start or end:
        s = datetime.fromisoformat(start) if start else now.astimezone(zone)
        if start and len(start.strip()) == 10:
            e_default = s + timedelta(days=1)
        else:
            e_default = s + timedelta(hours=window_hours)
        e = datetime.fromisoformat(end) if end else e_default
        if end and len(end.strip()) == 10:
            e += timedelta(days=1)
        s = s.replace(tzinfo=zone) if s.tzinfo is None else s
        e = e.replace(tzinfo=zone) if e.tzinfo is None else e
        label = f"{s:%a %Y-%m-%d %H:%M} to {e:%a %H:%M}"
    else:
        s, e, label = parse_when(when, now, tz, window_hours)
    first = _start_hour(now.astimezone(zone))
    if s < first:
        s = first
    if e - s > timedelta(hours=MAX_RANGE_HOURS):
        e = s + timedelta(hours=MAX_RANGE_HOURS)
    if e <= s:
        raise ToolError(f"That time ({label}) has already passed; ask about a later one.")
    return s, e, label


def windows(start: datetime, end: datetime, hours: float) -> list[tuple[datetime, datetime]]:
    """Window starts on whole hours (every hour for a range up to a day, else
    every 2 h) such that the window ends within the range. A range shorter
    than ``hours`` is one window."""
    length = timedelta(hours=hours)
    if end - start <= length:
        return [(start, end)]
    step = timedelta(hours=1 if end - start <= timedelta(hours=24) else 2)
    s = start if start == _floor_hour(start) else _floor_hour(start) + timedelta(hours=1)
    out = []
    while s + length <= end:
        out.append((s, s + length))
        s += step
    return out or [(start, start + length)]


# ---------------------------------------------------------------------------
# Forecast provider
# ---------------------------------------------------------------------------

MEASURED_AHEAD = timedelta(days=3)


def fetch_forecast(spot: Spot, start: datetime, end: datetime, now: datetime) -> dict:
    """Weather (with the 72 h before, for rain and pressure trend), marine and
    tide predictions for a spot over [start, end] (UTC), plus the latest
    measured water temperature when the range starts within 3 days."""
    notes = []
    weather = forecast.fetch_hourly_weather(spot.lat, spot.lon, start - forecast.RAIN_WINDOW,
                                            end, now=now)
    if weather is None:
        if end > now + timedelta(days=forecast.FORECAST_AHEAD_DAYS):
            notes.append(f"no weather forecast more than {forecast.FORECAST_AHEAD_DAYS} "
                         "days ahead")
        else:
            notes.append("weather forecast unavailable")
    marine = fetch_env.fetch_marine(spot.lat, spot.lon, start, end)
    station = spot.noaa_tide_station or config.DEFAULT_NOAA_STATION
    events = fetch_env.fetch_tides_noaa(station, start, end) if station else []
    if not station:
        notes.append("no tide station")
    observed = None
    if start - now <= MEASURED_AHEAD:
        observed, _ = fetch_env.measured_water_temp(
            station, spot.lat, spot.lon, now - timedelta(hours=24), now, today=now.date())
    return {"weather": weather, "marine": marine, "tide_events": events,
            "observed_water_temp_c": observed, "notes": notes}


# ---------------------------------------------------------------------------
# Per-window features
# ---------------------------------------------------------------------------

def _hours_between(data: Optional[dict], keys: dict, s: datetime, e: datetime) -> list[dict]:
    return [v for t, v in sorted(fetch_env._by_hour(data, keys).items()) if s <= t <= e]


def _max(values) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return max(vals) if vals else None


def window_conditions(fc: dict, s: datetime, e: datetime) -> dict:
    """Weather, waves and water temperature over a window (SI)."""
    out: dict = {}
    weather, marine = fc.get("weather"), fc.get("marine")
    hours = _hours_between(weather, fetch_env._SNAPSHOT_WEATHER_KEYS, s, e)
    if any(h.get("wind_speed_mps") is not None for h in hours):
        w = fetch_env.summarize_weather(weather, s, e)
        out.update({k: w.get(k) for k in (
            "wind_speed_mps", "wind_direction_deg", "wind_cardinal", "air_temp_c",
            "precipitation_mm", "pressure_trend", "weather_code", "weather_condition",
            "rain_72h_mm", "cloudcover_pct")})
        out["wind_gust_mps"] = w.get("wind_gust_mps")
        out["max_wind_mps"] = _max(h.get("wind_speed_mps") for h in hours)
    marine_hours = _hours_between(marine, fetch_env._SNAPSHOT_MARINE_KEYS, s, e)
    if marine_hours:
        out["wave_height_m"] = _max(h.get("wave_height_m") for h in marine_hours)
        temps = [h["water_temp_c"] for h in marine_hours if h.get("water_temp_c") is not None]
        if temps:
            out["water_temp_c"] = sum(temps) / len(temps)
    if fc.get("observed_water_temp_c") is not None:
        out["water_temp_c"] = fc["observed_water_temp_c"]
        out["water_temp_source"] = "measured"
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in out.items()
            if v is not None}


def target_conditions(spot: Spot, tz: str, s: datetime, e: datetime, wx: dict,
                      events: list, sun_cache: dict) -> similar.Conditions:
    """The window as a ``similar`` feature vector (similar works in mph, degF)."""
    mid = s + (e - s) / 2
    mid_local = mid.astimezone(ZoneInfo(tz))
    day = mid_local.date()
    c = similar.Conditions(
        label=f"{spot.name} {s.astimezone(ZoneInfo(tz)):%Y-%m-%d %H:%M}",
        when_local=mid_local.isoformat(), day=day, season=derive_metrics.season(day, spot.lat),
        spot_ids=(spot.id,), spot_names=(spot.name,),
        regions=(spot.region,) if spot.region else (), lat=spot.lat, lon=spot.lon)
    c.moon_pct = derive_metrics.moon_info(mid)[0]
    if day not in sun_cache:
        sun_cache[day] = derive_metrics.sun_times(spot.lat, spot.lon, day, tz)
    sun = sun_cache[day]
    if all(sun.values()):
        c.sun_phase = derive_metrics.sun_phase(sun["sunrise"], sun["sunset"],
                                               sun["solar_noon"], mid)
    if events:
        stage = derive_metrics.tide_stage(events, mid)
        c.tide_stage, c.hours_from_high = stage.stage, stage.hours_from_high
        stages = [derive_metrics.tide_stage(events, t).stage for t in (s, mid, e)]
        c.tide_stages = tuple(dict.fromkeys(x for x in stages if x))
    if wx.get("wind_direction_deg") is not None:
        c.wind_dir_deg = float(wx["wind_direction_deg"])
    if wx.get("wind_speed_mps") is not None:
        c.wind_speed_mph = wx["wind_speed_mps"] * MPS_TO_MPH
    c.pressure_trend = wx.get("pressure_trend")
    if wx.get("air_temp_c") is not None:
        c.air_temp_f = wx["air_temp_c"] * 1.8 + 32
    if wx.get("water_temp_c") is not None:
        c.water_temp_f = wx["water_temp_c"] * 1.8 + 32
        c.water_temp_source = "observed" if wx.get("water_temp_source") else "api"
    c.rain_72h_mm = wx.get("rain_72h_mm")
    return c


def safety(wx: dict, th: Thresholds) -> tuple[list[str], list[tuple[str, float, str]]]:
    """(no-go rule texts, [(caution key, points, text)])."""
    rules, cautions = [], []
    wind, gust, wave = wx.get("max_wind_mps"), wx.get("wind_gust_mps"), wx.get("wave_height_m")
    code = wx.get("weather_code")
    if wind is not None and wind >= th.max_wind_mps:
        rules.append(f"wind {fmt_speed(wind)} (limit {fmt_speed(th.max_wind_mps)})")
    elif wind is not None and wind >= th.caution_wind_mps:
        cautions.append(("wind", PENALTY["wind"], f"windy: {fmt_speed(wind)}"))
    if gust is not None and gust >= th.max_gust_mps:
        rules.append(f"gusts {fmt_speed(gust)} (limit {fmt_speed(th.max_gust_mps)})")
    elif gust is not None and gust >= th.caution_gust_mps:
        cautions.append(("gust", PENALTY["gust"], f"gusty: {fmt_speed(gust)}"))
    if wave is not None and wave >= th.max_wave_m:
        rules.append(f"waves {fmt_height(wave)} (limit {fmt_height(th.max_wave_m)})")
    elif wave is not None and wave >= th.caution_wave_m:
        cautions.append(("wave", PENALTY["wave"], f"rough: waves {fmt_height(wave)}"))
    if code is not None and int(code) >= THUNDER_CODE:
        rules.append(f"{(wx.get('weather_condition') or 'thunderstorm').lower()} forecast")
    rain = wx.get("precipitation_mm")
    if rain is not None and rain >= RAIN_CAUTION_MM:
        cautions.append(("rain", PENALTY["rain"], f"rain: {rain:.0f} mm in the window"))
    return rules, cautions


# ---------------------------------------------------------------------------
# History and tips
# ---------------------------------------------------------------------------

def base_rates(trips: list) -> tuple[float, float]:
    """(share of trips with fish, mean rate score) over the whole log."""
    if not trips:
        return 0.5, 0.5
    caught = sum(1 for _, o in trips if not o.skunk) / len(trips)
    rated = [min(1.0, o.fish_per_hour / RATE_GOOD) for _, o in trips
             if o.fish_per_hour is not None]
    return caught, (sum(rated) / len(rated) if rated else caught)


def match_weight(m) -> float:
    """A match's vote: its similarity, scaled down for trips at other spots
    (``SPOT_FLOOR`` for a spot far away, 1 for the same spot)."""
    spot_sim = (getattr(m, "features", None) or {}).get("spot", {}).get("similarity", 0.5)
    return m.score * (SPOT_FLOOR + (1 - SPOT_FLOOR) * spot_sim)


def history(matches: list, spot_id: Optional[int], base: tuple[float, float]) -> dict:
    """Weighted outcome of the similar trips, shrunk towards the base rates."""
    used = [m for m in matches if m.score >= MIN_SIMILARITY]
    wt = {id(m): match_weight(m) for m in used}
    w = sum(wt.values())
    caught_w = sum(wt[id(m)] for m in used if not m.outcome.skunk)
    p = (caught_w + PRIOR_TRIPS * base[0]) / (w + PRIOR_TRIPS)
    rated = [m for m in used if m.outcome.fish_per_hour is not None]
    rw = sum(wt[id(m)] for m in rated)
    rate = (sum(wt[id(m)] * min(1.0, m.outcome.fish_per_hour / RATE_GOOD) for m in rated)
            + PRIOR_TRIPS * base[1]) / (rw + PRIOR_TRIPS)
    fish, hours = sum(m.outcome.qty for m in used), sum(m.outcome.hours or 0 for m in rated)
    same = sum(1 for m in used if spot_id in m.conditions.spot_ids)
    if w >= 3 and same >= 3:
        confidence = "high"
    elif w >= 1.5 and same >= 1:
        confidence = "medium"
    else:
        confidence = "low"
    return {
        "matches": len(used),
        "same_spot": same,
        "weight": round(w, 2),
        "caught": sum(1 for m in used if not m.outcome.skunk),
        "skunks": sum(1 for m in used if m.outcome.skunk),
        "fish": fish,
        "fish_per_hour": round(fish / hours, 2) if hours else None,
        "catch_share": round(p, 3),
        "rate_score": round(rate, 3),
        "confidence": confidence,
        "used": used,
    }


def _catch_text(o: similar.Outcome) -> str:
    if o.skunk:
        text = "skunk"
    else:
        text = ", ".join(f"{s['qty']} {s['species']}" for s in o.species) or f"{o.qty} fish"
    if o.hours:
        text += f" in {o.hours:g} h"
    return text


def trip_reason(m) -> dict:
    c = m.conditions
    day = c.day.isoformat() if c.day else "?"
    spot = c.spot_names[0] if c.spot_names else "unknown spot"
    why = "; ".join(m.reasons[:2])
    text = f"{day}, {spot} (#{c.trip_id}): {_catch_text(m.outcome)}"
    if why:
        text += f" ({why})"
    return compact({"kind": "trip", "trip_id": c.trip_id, "date": day, "spot": spot,
                    "fish": m.outcome.qty, "skunk": m.outcome.skunk,
                    "similarity": round(m.score, 2), "text": text})


def _supports(tip: dict, keys: tuple) -> bool:
    """Does the tip match the window's conditions (not just spot or season)?"""
    return any(w.startswith("mentions ") or w.split(" ")[0] in keys for w in tip.get("why", ()))


def default_tips_fn(db_path: Optional[Path]) -> TipsFn:
    def lookup(spot: Spot, season: str, conds: dict) -> list:
        return tips_tool.find_tips(spot=spot.name, season=season, conditions=conds,
                                   limit=CITE_TIPS + 2, db_path=db_path)["tips"]
    return lookup


# ---------------------------------------------------------------------------
# Candidate spots
# ---------------------------------------------------------------------------

def candidate_spots(conn, spot: Optional[str], region: Optional[str]
                    ) -> tuple[list[Spot], list[dict]]:
    """(spots to score, skipped spots with why). Default: spots with trips."""
    skipped = []
    if spot:
        s = resolve_spot(conn, spot)
        if s.lat is None or s.lon is None:
            raise ToolError(f"Spot {s.name!r} has no coordinates, so there is no forecast "
                            "for it. Add lat/lon to spots.json and run `fishing-log spots load`.")
        return [s], skipped
    rows = conn.execute(
        """SELECT s.*, (SELECT COUNT(*) FROM trip_spots ts WHERE ts.spot_id = s.id) AS trips
           FROM spots s ORDER BY trips DESC, s.name""").fetchall()
    out = []
    for r in rows:
        if region and region.lower() not in (r["region"] or "").lower():
            continue
        if r["trips"] == 0:
            continue
        if r["lat"] is None or r["lon"] is None:
            skipped.append({"spot": r["name"], "why": "no coordinates"})
            continue
        out.append(db._spot_from_row(conn, r))
    if len(out) > MAX_SPOTS:
        skipped += [{"spot": s.name, "why": f"fewer trips (only the top {MAX_SPOTS} spots "
                     "are scored)"} for s in out[MAX_SPOTS:]]
        out = out[:MAX_SPOTS]
    if not out:
        where = f" in region {region!r}" if region else ""
        raise ToolError(f"No spots{where} with trips and coordinates to recommend from. "
                        "Name a spot, or use list_spots.")
    return out, skipped


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def _verdict(score: float, rules: list, confidence: str, has_weather: bool) -> str:
    if rules or score < MAYBE_SCORE:
        return "no-go"
    if score >= GO_SCORE and confidence != "low" and has_weather:
        return "go"
    return "maybe"


def _sort_key(c: dict):
    return (_RANK[c["verdict"]], -c["score"], c["window"]["start_utc"])


def score_window(spot: Spot, tz: str, s: datetime, e: datetime, fc: dict, th: Thresholds,
                 similar_fn: SimilarFn, tips_fn: TipsFn, base: tuple[float, float],
                 caches: dict) -> dict:
    wx = window_conditions(fc, s, e)
    target = target_conditions(spot, tz, s, e, wx, fc.get("tide_events") or [],
                               caches.setdefault(("sun", spot.id), {}))
    rules, cautions = safety(wx, th)
    hist = history(similar_fn(target), spot.id, base)

    conds = compact({"tide_stage": target.tide_stage, "sun_phase": target.sun_phase,
                     "wind_dir": wx.get("wind_cardinal")})
    key = ("tips", spot.id, target.season, tuple(sorted(conds.items())))
    if key not in caches:
        caches[key] = tips_fn(spot, target.season, conds)
    found = caches[key]
    supporting = [t for t in found if _supports(t, tuple(conds))]
    tip_points = min(TIP_MAX, TIP_POINTS * len(supporting))

    has_weather = "wind_speed_mps" in wx
    base_score = 100 * (W_CATCH * hist["catch_share"] + W_RATE * hist["rate_score"])
    penalty = sum(p for _, p, _ in cautions)
    score = round(max(0.0, min(100.0, base_score - penalty + tip_points)), 1)
    verdict = _verdict(score, rules, hist["confidence"], has_weather)

    # Reasons: what the history says, the trips and tips behind it, the weather.
    reasons: list[dict] = []
    for r in rules:
        reasons.append({"kind": "safety", "text": f"No-go: {r}"})
    n = hist["matches"]
    if n:
        text = f"{hist['caught']} of {n} similar trips caught fish"
        if hist["fish_per_hour"] is not None:
            text += f" ({hist['fish_per_hour']:g} fish/h)"
        if hist["same_spot"] < n:
            text += f"; {hist['same_spot']} at {spot.name}"
    else:
        text = (f"No logged trip in conditions like this (none above "
                f"{MIN_SIMILARITY:.0%} similar): odds are my overall average")
    reasons.append({"kind": "history", "text": text})
    cited = sorted(hist["used"], key=lambda m: -m.score)[:CITE_TRIPS]
    reasons += [trip_reason(m) for m in cited]
    cite_tips = (supporting + [t for t in found if t not in supporting])[:CITE_TIPS]
    for t in cite_tips:
        reasons.append(compact({
            "kind": "tip", "tip_id": t["tip_id"], "supports": t in supporting,
            "text": f"tip #{t['tip_id']}: {clip(t['text'], 160)}"}))
    reasons += [{"kind": "caution", "text": text} for _, _, text in cautions]
    if not has_weather:
        reasons.append({"kind": "caution", "text": "No weather forecast for this window, so "
                        "wind and storms are unknown"})

    local = ZoneInfo(tz)
    return {
        "spot": spot.name,
        "spot_id": spot.id,
        "region": spot.region,
        "window": {
            "start": s.astimezone(local).strftime("%Y-%m-%d %H:%M"),
            "end": e.astimezone(local).strftime("%Y-%m-%d %H:%M"),
            "start_utc": s.astimezone(timezone.utc).isoformat(timespec="minutes"),
            "end_utc": e.astimezone(timezone.utc).isoformat(timespec="minutes"),
            "tz": tz,
            "hours": round((e - s).total_seconds() / 3600, 2),
        },
        "verdict": verdict,
        "score": score,
        "confidence": hist["confidence"],
        "no_go": rules,
        "sample": {k: hist[k] for k in ("matches", "same_spot", "weight", "caught", "skunks",
                                        "fish", "fish_per_hour")},
        "components": {"catch_share": hist["catch_share"], "rate_score": hist["rate_score"],
                       "penalty": penalty, "tip_points": tip_points},
        "conditions": compact({
            **{k: wx.get(k) for k in ("wind_speed_mps", "max_wind_mps", "wind_gust_mps",
                                      "wind_cardinal", "wave_height_m", "precipitation_mm",
                                      "weather_condition", "air_temp_c", "water_temp_c",
                                      "pressure_trend")},
            "tide_stage": target.tide_stage,
            "tide_stages": list(target.tide_stages),
            "hours_from_high": target.hours_from_high,
            "sun_phase": target.sun_phase,
            "moon_illumination_pct": target.moon_pct,
            "season": target.season,
        }),
        "reasons": reasons,
        "trip_ids": [m.conditions.trip_id for m in cited],
        "tip_ids": [t["tip_id"] for t in cite_tips],
    }


def _pick(scored: list[dict], per_spot: int) -> list[dict]:
    """The best non-overlapping windows of one spot."""
    kept: list[dict] = []
    for c in sorted(scored, key=_sort_key):
        w = c["window"]
        if all(w["end_utc"] <= k["window"]["start_utc"] or w["start_utc"] >= k["window"]["end_utc"]
               for k in kept):
            kept.append(c)
        if len(kept) >= per_spot:
            break
    return kept


def headline(best: Optional[dict], verdict: str) -> str:
    if best is None:
        return "No-go: nothing to recommend."
    when = _short_window(best["window"])
    if verdict == "go":
        return f"Go: {best['spot']}, {when}"
    if verdict == "maybe":
        return f"Maybe: {best['spot']}, {when}"
    if best["no_go"]:
        return f"No-go: {best['no_go'][0]} at {best['spot']}, {when}"
    return f"No-go: poor odds everywhere (best {best['spot']}, {when})"


def _short_window(w: dict) -> str:
    s = datetime.strptime(w["start"], "%Y-%m-%d %H:%M")
    e = datetime.strptime(w["end"], "%Y-%m-%d %H:%M")
    return f"{s:%a %H:%M}-{e:%H:%M}"


def prediction_record(result: dict) -> Optional[dict]:
    """A flat record of the call for storing a pre-trip prediction (#87)."""
    best = result.get("best")
    if best is None:
        return None
    return {
        "made_at": result["generated_at"],
        "version": VERSION,
        "verdict": result["verdict"],
        "rating": best["score"],
        "confidence": best["confidence"],
        "spot_id": best["spot_id"],
        "spot": best["spot"],
        "window_start_utc": best["window"]["start_utc"],
        "window_end_utc": best["window"]["end_utc"],
        "trip_ids": best["trip_ids"],
        "tip_ids": best["tip_ids"],
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def recommend(when: Optional[str] = None, start: Optional[str] = None,
              end: Optional[str] = None, spot: Optional[str] = None,
              region: Optional[str] = None, hours: Optional[float] = None,
              limit: Optional[int] = None, db_path: Optional[Path] = None,
              now: Optional[datetime] = None, *, tz: Optional[str] = None,
              thresholds: Optional[Thresholds] = None,
              forecast_fn: Optional[ForecastFn] = None,
              similar_fn: Optional[SimilarFn] = None,
              tips_fn: Optional[TipsFn] = None) -> dict:
    """Ranked go/no-go candidates (see the module docstring).

    ``when`` is a phrase (``WHEN_HELP``) in ``tz`` (default ``config.DEFAULT_TZ``);
    ``start``/``end`` (local ISO) override it. ``hours``: window length
    (default 3). ``limit``: candidates returned (default 3)."""
    now = now or datetime.now(timezone.utc)
    now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now
    tz = tz or config.DEFAULT_TZ
    window_hours = float(hours) if hours is not None else DEFAULT_WINDOW_HOURS
    if not 0 < window_hours <= MAX_WINDOW_HOURS:
        raise ToolError(f"hours must be between 0 and {MAX_WINDOW_HOURS:g}.")
    n = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    th = thresholds or Thresholds.from_config()
    try:
        r_start, r_end, label = time_range(when, start, end, window_hours, now, tz)
    except ValueError as exc:
        if isinstance(exc, ToolError):
            raise
        raise ToolError(f"start/end must be local times like 2026-06-12T18:00 ({exc}).") \
            from None

    with db.connect_readonly(db_path) as conn:
        spots, skipped = candidate_spots(conn, spot, region)
        trips = similar.load_trips(conn=conn)
    if similar_fn is None:
        weights = similar.load_weights()

        def similar_fn(target):
            return similar.rank(target, trips, SIMILAR_N, weights)
    forecast_fn = forecast_fn or fetch_forecast
    tips_fn = tips_fn or default_tips_fn(db_path)
    base = base_rates(trips)

    start_utc, end_utc = r_start.astimezone(timezone.utc), r_end.astimezone(timezone.utc)
    notes: list[str] = []
    candidates: list[dict] = []
    caches: dict = {}
    for s in spots:
        tz_spot = resolve_tz(s.lat, s.lon)
        try:
            fc = forecast_fn(s, start_utc, end_utc, now) or {}
        except Exception as exc:  # noqa: BLE001 - one spot's lookup must not sink the rest
            fc = {"notes": [f"forecast failed ({type(exc).__name__})"]}
        notes += [f"{s.name}: {x}" for x in fc.get("notes") or ()]
        scored = [score_window(s, tz_spot, ws, we, fc, th, similar_fn, tips_fn, base, caches)
                  for ws, we in windows(start_utc, end_utc, window_hours)]
        candidates += _pick(scored, PER_SPOT)
    candidates.sort(key=_sort_key)
    for i, c in enumerate(candidates, 1):
        c["rank"] = i
    best = candidates[0] if candidates else None
    verdict = best["verdict"] if best else "no-go"
    if len(trips) < 10:
        notes.append(f"Only {len(trips)} trips in the log: the odds lean on anecdotes.")

    result = {
        "version": VERSION,
        "generated_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "request": compact({
            "when": label, "start": r_start.strftime("%Y-%m-%d %H:%M"),
            "end": r_end.strftime("%Y-%m-%d %H:%M"), "tz": tz, "window_hours": window_hours,
            "spot": spot, "region": region}),
        "verdict": verdict,
        "headline": headline(best, verdict),
        "best": best,
        "candidates": candidates[:n],
        "spots_considered": [s.name for s in spots],
        "skipped": skipped,
        "thresholds": asdict(th),
        "notes": notes,
    }
    result["prediction"] = prediction_record(result)
    return compact(result)


# ---------------------------------------------------------------------------
# Phone / terminal text
# ---------------------------------------------------------------------------

def _conditions_line(c: dict) -> str:
    k = c.get("conditions", {})
    parts = []
    if k.get("tide_stage"):
        parts.append(f"{k['tide_stage']} tide")
    if k.get("sun_phase"):
        parts.append(k["sun_phase"])
    if k.get("wind_speed_mps") is not None:
        wind = f"wind {k.get('wind_cardinal', '')} {fmt_speed(k['wind_speed_mps'])}".replace(
            "  ", " ")
        if k.get("wind_gust_mps") is not None:
            wind += f" (gusts {fmt_speed(k['wind_gust_mps'])})"
        parts.append(wind)
    if k.get("wave_height_m") is not None:
        parts.append(f"waves {fmt_height(k['wave_height_m'])}")
    if k.get("water_temp_c") is not None:
        parts.append(f"water {fmt_temp(k['water_temp_c'])}")
    if k.get("weather_condition"):
        parts.append(k["weather_condition"].lower())
    return ", ".join(parts)


def format_text(result: dict, alternatives: int = 2) -> str:
    """A short plain-text answer (Telegram /go, `fishing-log recommend`)."""
    best = result.get("best")
    lines = [result["headline"]]
    if best is None:
        return lines[0]
    lines[0] += f" (score {best['score']:.0f}, {best['confidence']} confidence)"
    cond = _conditions_line(best)
    if cond:
        lines.append(cond[0].upper() + cond[1:])
    for r in best["reasons"]:
        if r["kind"] in ("history",):
            lines.append(r["text"] + ".")
        elif r["kind"] in ("trip", "tip", "caution"):
            lines.append(f"- {r['text']}")
    others = [c for c in result.get("candidates", []) if c is not best][:alternatives]
    if others:
        lines.append("Also: " + "; ".join(
            f"{c['spot']} {_short_window(c['window'])} ({c['verdict']}, {c['score']:.0f})"
            for c in others))
    if result.get("notes"):
        lines.append("(" + " ".join(n if n.endswith(".") else n + "." for n in
                                    result["notes"][:3]) + ")")
    return "\n".join(lines)


_ARG_SPLIT = re.compile(r"\s+")


def is_when(text: str) -> bool:
    try:
        parse_when(text, datetime(2026, 1, 1, tzinfo=timezone.utc), "UTC")
    except ToolError:
        return False
    return bool(text.strip())


def split_args(text: str) -> tuple[Optional[str], Optional[str]]:
    """'/go tonight ej' -> ("tonight", "ej"); also 'ej tomorrow morning'."""
    words = [w for w in _ARG_SPLIT.split((text or "").strip()) if w]
    for k in range(min(3, len(words)), 0, -1):
        head, tail = " ".join(words[:k]), " ".join(words[k:])
        if is_when(head):
            return head, tail or None
        head, tail = " ".join(words[-k:]), " ".join(words[:-k])
        if is_when(head):
            return head, tail or None
    return None, " ".join(words) or None


__all__ = ["Thresholds", "recommend", "format_text", "prediction_record", "parse_when",
           "split_args", "fetch_forecast", "VERSION", "VERDICTS"]
