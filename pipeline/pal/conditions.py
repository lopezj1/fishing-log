"""Pal tool: forecast weather, tides, sun and moon for a spot and window (#76).

Returns the fields ``fishing-log enrich`` stores in ``environmental_data`` for
a trip, computed the same way, for a window that is usually in the future:

- weather: ``forecast.fetch_hourly_weather`` (Open-Meteo forecast; archive for
  old windows) summarized by ``fetch_env.summarize_weather`` (means over the
  window, pressure trend, most severe WMO code, rain over the 72 h before);
- water temperature / waves: Open-Meteo Marine via ``fetch_env.fetch_marine`` /
  ``summarize_marine``; for windows starting within ``MEASURED_AHEAD`` the
  latest measured CO-OPS reading (past 24 h) is added as
  ``observed_water_temp_c``, as enrichment prefers measured values;
- tides: NOAA predictions (``fetch_env.fetch_tides_noaa`` / ``tide_fields``),
  plus the high/low events around the window in local time;
- sun, moon, season, spring/neap: computed locally (``astronomy_fields``).

Weather is only available up to ``forecast.FORECAST_AHEAD_DAYS`` ahead; tides
and astronomy work for any date. Nothing is written to the database.
"""

import json
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import config
from pipeline import db, derive_metrics, fetch_env, forecast
from pipeline.localtime import resolve_tz
from pipeline.pal.common import ToolError, compact, local_hm, resolve_spot

DEFAULT_HOURS = 3
MAX_WINDOW_HOURS = 72
MAX_HOURLY_ROWS = 72
# Add the latest measured water temperature when the window starts this soon.
MEASURED_AHEAD = timedelta(days=3)
MEASURED_LOOKBACK = timedelta(hours=24)
# Tide events listed this far either side of the window.
EVENT_PAD = timedelta(hours=6)


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _parse_local(value: str, zone: ZoneInfo, label: str) -> tuple[datetime, bool]:
    """ISO date or datetime -> aware local datetime; True if date-only."""
    text = str(value).strip()
    try:
        if len(text) == 10:
            return datetime.combine(date.fromisoformat(text), time.min, zone), True
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise ToolError(f"{label} must be an ISO date or local time like 2026-05-12 or "
                        f"2026-05-12T18:30, got {value!r}.") from None
    return (dt.replace(tzinfo=zone) if dt.tzinfo is None else dt.astimezone(zone)), False


def window(start: Optional[str], end: Optional[str], hours: Optional[float],
           zone: ZoneInfo, now: datetime) -> tuple[datetime, datetime]:
    """Local (aware) start and end of the requested window.

    No start = now. A date-only start with no end/hours = that whole day. A
    date-only end = the end of that day. Otherwise ``hours`` (default 3).
    """
    if start:
        s, s_day = _parse_local(start, zone, "start")
    else:
        s, s_day = now.astimezone(zone).replace(second=0, microsecond=0), False
    if end:
        e, e_day = _parse_local(end, zone, "end")
        if e_day:
            e += timedelta(days=1)
    elif hours is not None:
        if float(hours) <= 0:
            raise ToolError("hours must be positive.")
        e = s + timedelta(hours=float(hours))
    elif s_day:
        e = s + timedelta(days=1)
    else:
        e = s + timedelta(hours=DEFAULT_HOURS)
    if e <= s:
        raise ToolError("end must be after start.")
    if e - s > timedelta(hours=MAX_WINDOW_HOURS):
        raise ToolError(f"The window is limited to {MAX_WINDOW_HOURS} hours; ask for one "
                        "day (or a few hours) at a time.")
    return s, e


def _tide_events(events: list[dict], start: datetime, end: datetime, tz: str) -> list[dict]:
    return [{"time": local_hm(e["time"], tz), "type": "high" if e["type"] == "H" else "low",
             "height_m": round(e["height_m"], 2)}
            for e in sorted(events, key=lambda e: e["time"])
            if start - EVENT_PAD <= e["time"] <= end + EVENT_PAD]


def _hourly(weather: Optional[dict], marine: Optional[dict], events: list[dict],
            start: datetime, end: datetime, tz: str) -> list[dict]:
    w = fetch_env._by_hour(weather, fetch_env._SNAPSHOT_WEATHER_KEYS)
    m = fetch_env._by_hour(marine, fetch_env._SNAPSHOT_MARINE_KEYS)
    rows = []
    hour = start.replace(minute=0, second=0, microsecond=0)
    while hour <= end and len(rows) < MAX_HOURLY_ROWS:
        vals = {**m.get(hour, {}), **w.get(hour, {})}
        stage = derive_metrics.tide_stage(events, hour) if events else None
        row = {
            "time": local_hm(hour, tz),
            "wind_speed_mps": vals.get("wind_speed_mps"),
            "wind_gust_mps": vals.get("wind_gust_mps"),
            "wind_cardinal": (derive_metrics.wind_cardinal(vals["wind_direction_deg"])
                              if vals.get("wind_direction_deg") is not None else None),
            "air_temp_c": vals.get("air_temp_c"),
            "precipitation_mm": vals.get("precipitation_mm"),
            "cloudcover_pct": vals.get("cloudcover_pct"),
            "condition": derive_metrics.weather_condition(vals.get("weather_code")),
            "wave_height_m": vals.get("wave_height_m"),
            "tide_stage": stage.stage if stage else None,
        }
        if len(compact(row)) > 1:
            rows.append(compact(row))
        hour += timedelta(hours=1)
    return rows


def forecast_conditions(spot: str, start: Optional[str] = None, end: Optional[str] = None,
                        hours: Optional[float] = None, include_hourly: bool = False,
                        db_path: Optional[Path] = None, now: Optional[datetime] = None) -> dict:
    """Conditions at ``spot`` over a window (local times; see ``window``).

    ``conditions`` uses ``environmental_data`` names and SI units, plus local
    ``*_local`` versions of the UTC times. ``tide_events`` lists the highs and
    lows around the window; ``hourly`` (opt-in) has one row per hour.
    """
    now = _utc(now or datetime.now(timezone.utc))
    with db.connect_readonly(db_path) as conn:
        s = resolve_spot(conn, spot)
    if s.lat is None or s.lon is None:
        raise ToolError(f"Spot {s.name!r} has no coordinates, so conditions cannot be "
                        "looked up. Add lat/lon to spots.json and run `fishing-log spots load`.")
    lat, lon = s.lat, s.lon
    tz = resolve_tz(lat, lon)
    start_local, end_local = window(start, end, hours, ZoneInfo(tz), now)
    start_utc, end_utc = start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)
    local_date = start_local.date()
    env: dict = {}
    notes: list[str] = []

    # --- Weather and marine (forecast horizon) ----------------------------------
    horizon = now + timedelta(days=forecast.FORECAST_AHEAD_DAYS)
    weather = marine = None
    if end_utc <= horizon:
        weather = forecast.fetch_hourly_weather(
            lat, lon, start_utc - fetch_env.RAIN_LOOKBACK, end_utc, now=now)
        marine = fetch_env.fetch_marine(lat, lon, start_utc, end_utc)
    else:
        notes.append(f"No weather or marine forecast: the window is more than "
                     f"{forecast.FORECAST_AHEAD_DAYS} days ahead. Tides, sun and moon are "
                     "still exact.")
    if weather and "hourly" in weather:
        env.update(fetch_env.summarize_weather(weather, start_utc, end_utc))
    elif end_utc <= horizon:
        weather = None
        notes.append("Weather forecast request failed.")
    if marine and "hourly" in marine:
        env.update(fetch_env.summarize_marine(marine, start_utc, end_utc))
    else:
        marine = None

    # --- Latest measured water temperature ----------------------------------------
    station = s.noaa_tide_station or config.DEFAULT_NOAA_STATION
    if start_utc - now <= MEASURED_AHEAD and end_utc >= now - MEASURED_LOOKBACK:
        temp, source = fetch_env.measured_water_temp(
            station, lat, lon, now - MEASURED_LOOKBACK, now, today=now.date())
        if temp is not None:
            env["observed_water_temp_c"], env["water_temp_source"] = round(temp, 2), source
            notes.append("observed_water_temp_c is the latest measured reading (past 24 h), "
                         "not a forecast.")
    if env.get("water_temp_source") is None and env.get("water_temp_c") is not None:
        env["water_temp_source"] = "open-meteo"
    if env.get("wave_height_m") is not None:
        env["wave_height_source"] = "open-meteo"

    # --- Tides ----------------------------------------------------------------
    events: list[dict] = []
    if station:
        day_start = datetime.combine(local_date, time.min, ZoneInfo(tz)).astimezone(timezone.utc)
        events = fetch_env.fetch_tides_noaa(station, min(start_utc, day_start),
                                            max(end_utc, day_start + timedelta(days=1)))
        if events:
            env.update(fetch_env.tide_fields(events, start_utc, end_utc, local_date, tz))
            env["tide_station_id"] = station
            if station == s.noaa_tide_station:
                env["tide_station_name"] = s.noaa_tide_station_name
        else:
            notes.append(f"Tide predictions for station {station} are unavailable.")
    else:
        notes.append("The spot has no NOAA tide station, so tides are unknown.")

    # --- Sun, moon, season (local) ----------------------------------------------
    env.update(fetch_env.astronomy_fields(lat, lon, local_date, tz, start_utc, end_utc))

    # Local versions of the UTC times.
    for key in ("sunrise_utc", "sunset_utc", "solar_noon_utc", "high_tide_utc"):
        if env.get(key):
            env[key.replace("_utc", "_local")] = local_hm(env[key], tz)
    if env.get("high_tides_utc"):
        highs = json.loads(env["high_tides_utc"])
        env["high_tides_utc"] = highs
        env["high_tides_local"] = [local_hm(h, tz) for h in highs]

    out = {
        "spot": s.name,
        "region": s.region,
        "tz": tz,
        "window": {"start": start_local.strftime("%Y-%m-%d %H:%M"),
                   "end": end_local.strftime("%Y-%m-%d %H:%M"),
                   "hours": round((end_utc - start_utc).total_seconds() / 3600, 2)},
        "conditions": compact(env),
        "tide_events": _tide_events(events, start_utc, end_utc, tz),
        "notes": notes,
    }
    if include_hourly:
        out["hourly"] = _hourly(weather, marine, events, start_utc, end_utc, tz)
    return compact(out)
