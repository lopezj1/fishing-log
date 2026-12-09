"""
Fetch environmental data from external APIs and enrich trip records.

APIs used:
  - Open-Meteo Archive / Historical Forecast APIs (weather)
  - Open-Meteo Marine API (sea temp, waves)
  - NOAA CO-OPS Tides API (high/low predictions) and metadata API (station name)

Computed locally (no API): sunrise/sunset/solar noon, moon illumination and
phase name, season, spring/neap (all via ephem, see derive_metrics).

``enrich_trip`` writes one ``environmental_data`` row per trip, replaces the
trip's hourly ``condition_snapshots`` and fills ``observations.tide_stage``
for timed observations that have none.
"""

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from pipeline import db
from pipeline import derive_metrics
from pipeline.localtime import resolve_tz
from pipeline.models import ConditionSnapshot, EnvironmentalData

try:
    import requests  # type: ignore
except ImportError:
    print("ERROR: requests not installed. Run: pip install requests")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mean_nonnull(values: list) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def _max_nonnull(values: list) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return max(vals) if vals else None


def _sum_nonnull(values: list) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return sum(vals) if vals else None


def _parse_iso(s: str) -> datetime:
    """Parse an ISO 8601 string to a UTC datetime (naive input = UTC)."""
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _hourly_indices(times: list[str], start: datetime, end: datetime) -> list[int]:
    """Return indices of hourly timestamps falling within [start, end]."""
    result = []
    for i, t in enumerate(times):
        try:
            dt = _parse_iso(t)
        except (TypeError, ValueError):
            continue
        if start <= dt <= end:
            result.append(i)
    return result


def _hourly_index_at(times: list[str], target: datetime) -> Optional[int]:
    """Return index of hour closest to target."""
    best_i = None
    best_diff = timedelta(hours=999)
    for i, t in enumerate(times):
        try:
            diff = abs(_parse_iso(t) - target)
        except (TypeError, ValueError):
            continue
        if diff < best_diff:
            best_diff = diff
            best_i = i
    return best_i


def _series(hourly: dict, key: str, indices: list[int]) -> list:
    vals = hourly.get(key) or []
    return [vals[i] for i in indices if i < len(vals)]


def _value_at(hourly: dict, key: str, index: Optional[int]):
    vals = hourly.get(key) or []
    return vals[index] if index is not None and index < len(vals) else None


# Seconds. Open-Meteo's historical-forecast API can take 30+ s for a single
# day, so its calls get a longer timeout.
REQUEST_TIMEOUT = 20
OPEN_METEO_TIMEOUT = 60


def _get_json(url: str, params: Optional[dict] = None,
              timeout: float = REQUEST_TIMEOUT) -> Optional[dict]:
    try:
        resp = requests.get(url, params=params, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        print(f"  WARNING: request to {url} failed: {exc}")
        return None


def _floor_hour(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def _ceil_hour(dt: datetime) -> datetime:
    floor = _floor_hour(dt)
    return floor if floor == dt else floor + timedelta(hours=1)


# ---------------------------------------------------------------------------
# Weather (Open-Meteo Archive / Historical Forecast)
# ---------------------------------------------------------------------------

ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
HISTORICAL_FORECAST_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
WEATHER_HOURLY = (
    "wind_speed_10m,wind_direction_10m,wind_gusts_10m,temperature_2m,"
    "pressure_msl,cloudcover,precipitation,weather_code"
)

# ERA5 reanalysis, the archive's backbone, lags real time by about 5 days.
# Trips that ended within this many days use the historical-forecast endpoint,
# which is updated continuously and covers today; older trips use the archive.
ARCHIVE_LAG_DAYS = 7


def weather_endpoint(end_dt: datetime, now: Optional[datetime] = None) -> str:
    """Pick the Open-Meteo endpoint for a trip based on how long ago it ended."""
    now = now or datetime.now(timezone.utc)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=timezone.utc)
    if now - end_dt < timedelta(days=ARCHIVE_LAG_DAYS):
        return HISTORICAL_FORECAST_URL
    return ARCHIVE_URL


def weather_params(lat: float, lon: float, start_dt: datetime, end_dt: datetime) -> dict:
    """Query params for 3 hours before start through the hour after end
    (same for both endpoints)."""
    fetch_start = start_dt - timedelta(hours=3)
    fetch_end = _ceil_hour(end_dt)
    return {
        "latitude": lat,
        "longitude": lon,
        "start_date": fetch_start.strftime("%Y-%m-%d"),
        "end_date": fetch_end.strftime("%Y-%m-%d"),
        "hourly": WEATHER_HOURLY,
        "wind_speed_unit": "ms",
        "timezone": "UTC",
    }


def _has_hourly_values(data: Optional[dict], start_dt: datetime, end_dt: datetime) -> bool:
    """True if the response has at least one non-null hourly value in the trip window."""
    if not data or "hourly" not in data:
        return False
    h = data["hourly"]
    idx = _hourly_indices(h.get("time", []), start_dt, end_dt)
    return any(
        i < len(vals) and vals[i] is not None
        for key, vals in h.items() if key != "time"
        for i in idx
    )


def fetch_weather(
    lat: float,
    lon: float,
    start_dt: datetime,
    end_dt: datetime,
    now: Optional[datetime] = None,
) -> Optional[dict]:
    """
    Fetch hourly weather for the trip window + 3 hours before start.

    Older trips use the archive; recent ones (see ARCHIVE_LAG_DAYS) use the
    historical-forecast API. If the archive has no values for the trip window,
    the historical-forecast API is tried as a fallback.
    Returns raw API response dict or None on failure.
    """
    params = weather_params(lat, lon, start_dt, end_dt)
    url = weather_endpoint(end_dt, now)
    data = _get_json(url, params, OPEN_METEO_TIMEOUT)
    if url == ARCHIVE_URL and not _has_hourly_values(data, start_dt, end_dt):
        data = _get_json(HISTORICAL_FORECAST_URL, params, OPEN_METEO_TIMEOUT) or data
    if data is None:
        print("  WARNING: fetch_weather failed")
    return data


def summarize_weather(data: dict, start_dt: datetime, end_dt: datetime) -> dict:
    """Per-trip weather fields (EnvironmentalData names) from an hourly response."""
    h = data.get("hourly") or {}
    times = h.get("time", [])
    idx = _hourly_indices(times, start_dt, end_dt)
    midpoint = start_dt + (end_dt - start_dt) / 2
    out: dict = {}

    out["wind_speed_mps"] = _mean_nonnull(_series(h, "wind_speed_10m", idx))
    out["wind_gust_mps"] = _max_nonnull(_series(h, "wind_gusts_10m", idx))
    out["air_temp_c"] = _mean_nonnull(_series(h, "temperature_2m", idx))
    clouds = _series(h, "cloudcover", idx)
    mean_cloud = _mean_nonnull(clouds)
    out["cloudcover_pct"] = int(round(mean_cloud)) if mean_cloud is not None else None
    precip = _series(h, "precipitation", idx)
    out["precipitation_mm"] = _sum_nonnull(precip)

    mean_dir = derive_metrics.circular_mean_deg(_series(h, "wind_direction_10m", idx))
    if mean_dir is not None:
        out["wind_direction_deg"] = int(round(mean_dir)) % 360
        out["wind_cardinal"] = derive_metrics.wind_cardinal(mean_dir)

    out["pressure_msl_hpa"] = _value_at(h, "pressure_msl", _hourly_index_at(times, midpoint))
    out["pressure_3h_before"] = _value_at(
        h, "pressure_msl", _hourly_index_at(times, start_dt - timedelta(hours=3)))
    if out["pressure_msl_hpa"] is not None and out["pressure_3h_before"] is not None:
        out["pressure_trend"] = derive_metrics.pressure_trend(
            out["pressure_msl_hpa"], out["pressure_3h_before"])

    max_cloud, total_precip = _max_nonnull(clouds), _sum_nonnull(precip)
    if max_cloud is not None and total_precip is not None:
        out["weather_category"] = derive_metrics.weather_category(max_cloud, total_precip)

    code = derive_metrics.dominant_weather_code(_series(h, "weather_code", idx))
    out["weather_code"] = code
    out["weather_condition"] = derive_metrics.weather_condition(code)
    return out


# ---------------------------------------------------------------------------
# Marine (Open-Meteo Marine)
# ---------------------------------------------------------------------------

MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"


def fetch_marine(
    lat: float, lon: float, start_dt: datetime, end_dt: datetime
) -> Optional[dict]:
    """Fetch hourly sea surface temperature and wave height (None on failure,
    e.g. for inland points the Marine API has no grid cell for)."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": start_dt.strftime("%Y-%m-%d"),
        "end_date": _ceil_hour(end_dt).strftime("%Y-%m-%d"),
        "hourly": "sea_surface_temperature,wave_height",
        "timezone": "UTC",
    }
    return _get_json(MARINE_URL, params, OPEN_METEO_TIMEOUT)


def summarize_marine(data: dict, start_dt: datetime, end_dt: datetime) -> dict:
    h = data.get("hourly") or {}
    idx = _hourly_indices(h.get("time", []), start_dt, end_dt)
    return {
        "water_temp_c": _mean_nonnull(_series(h, "sea_surface_temperature", idx)),
        "wave_height_m": _mean_nonnull(_series(h, "wave_height", idx)),
    }


# ---------------------------------------------------------------------------
# Hourly snapshots
# ---------------------------------------------------------------------------

_SNAPSHOT_WEATHER_KEYS = {
    "wind_speed_mps": "wind_speed_10m",
    "wind_direction_deg": "wind_direction_10m",
    "wind_gust_mps": "wind_gusts_10m",
    "air_temp_c": "temperature_2m",
    "pressure_msl_hpa": "pressure_msl",
    "cloudcover_pct": "cloudcover",
    "precipitation_mm": "precipitation",
    "weather_code": "weather_code",
}
_SNAPSHOT_MARINE_KEYS = {
    "wave_height_m": "wave_height",
    "water_temp_c": "sea_surface_temperature",
}
_SNAPSHOT_INT_FIELDS = {"wind_direction_deg", "cloudcover_pct", "weather_code"}


def _by_hour(data: Optional[dict], keys: dict) -> dict[datetime, dict]:
    if not data or "hourly" not in data:
        return {}
    h = data["hourly"]
    out: dict[datetime, dict] = {}
    for i, t in enumerate(h.get("time", [])):
        try:
            ts = _parse_iso(t)
        except (TypeError, ValueError):
            continue
        out[ts] = {field: _value_at(h, key, i) for field, key in keys.items()}
    return out


def build_snapshots(trip_id: int, weather: Optional[dict], marine: Optional[dict],
                    start_dt: datetime, end_dt: datetime,
                    previous: Optional[list[ConditionSnapshot]] = None,
                    ) -> list[ConditionSnapshot]:
    """One snapshot per hour from the hour at/before start to the hour at/after
    end. Hours with no weather or marine values are skipped.

    When ``weather`` or ``marine`` is None (fetch failed), that source's
    fields are carried over from ``previous`` snapshots at the same hour.
    """
    w = _by_hour(weather, _SNAPSHOT_WEATHER_KEYS)
    m = _by_hour(marine, _SNAPSHOT_MARINE_KEYS)
    old = {_parse_iso(p.ts): p for p in previous or []}
    snaps = []
    ts, last = _floor_hour(start_dt), _ceil_hour(end_dt)
    while ts <= last:
        prev = old.get(ts)
        if weather is None and prev is not None:
            w_vals = {k: getattr(prev, k) for k in _SNAPSHOT_WEATHER_KEYS}
        else:
            w_vals = w.get(ts, {})
        if marine is None and prev is not None:
            m_vals = {k: getattr(prev, k) for k in _SNAPSHOT_MARINE_KEYS}
        else:
            m_vals = m.get(ts, {})
        values = {**w_vals, **m_vals}
        if any(v is not None for v in values.values()):
            for k in _SNAPSHOT_INT_FIELDS:
                if values.get(k) is not None:
                    values[k] = int(round(values[k]))
            snaps.append(ConditionSnapshot(trip_id=trip_id, ts=ts.isoformat(), **values))
        ts += timedelta(hours=1)
    return snaps


# ---------------------------------------------------------------------------
# NOAA Tides
# ---------------------------------------------------------------------------

NOAA_DATAGETTER_URL = "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter"
NOAA_STATION_URL = "https://api.tidesandcurrents.noaa.gov/mdapi/prod/webapi/stations/{}.json"

# Fetch predictions this far either side of the requested window so there is
# an event before and after every time in it, even at diurnal stations
# (one high and one low per ~25 h).
TIDE_PAD = timedelta(hours=13)


def fetch_tides_noaa(
    station_id: str,
    start_dt: datetime,
    end_dt: datetime,
    pad: timedelta = TIDE_PAD,
) -> list[dict]:
    """
    Fetch NOAA high/low tide predictions for [start - pad, end + pad].
    Returns list of {"time": datetime (UTC), "height_m": float, "type": "H"|"L"}.
    """
    params = {
        "station": station_id,
        "product": "predictions",
        "datum": "MLLW",
        "time_zone": "GMT",
        "interval": "hilo",
        "units": "metric",
        "format": "json",
        "begin_date": (start_dt - pad).strftime("%Y%m%d %H:%M"),
        "end_date": (end_dt + pad).strftime("%Y%m%d %H:%M"),
    }

    try:
        resp = requests.get(NOAA_DATAGETTER_URL, params=params, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        print(f"  WARNING: fetch_tides_noaa failed for station {station_id}: {exc}")
        return []
    if "error" in data:
        # NOAA reports bad stations / missing data as HTTP 200 with an error body.
        err = data["error"]
        msg = err.get("message", err) if isinstance(err, dict) else err
        print(f"  WARNING: NOAA error for station {station_id}: {str(msg).strip()}")
        return []
    return parse_noaa_hilo(data)


def normalize_tide_type(raw: Optional[str]) -> Optional[str]:
    """Map NOAA hilo type codes (H, L, HH, LL, any case) to "H" or "L"; else None."""
    code = (raw or "").strip().upper()
    if code in ("H", "HH"):
        return "H"
    if code in ("L", "LL"):
        return "L"
    return None


def parse_noaa_hilo(data: dict) -> list[dict]:
    """
    Parse a NOAA CO-OPS hilo predictions response requested with units=metric.

    Heights ("v") are already metres, so no conversion is applied. Types are
    normalised to "H"/"L". Entries with a bad time, height or type are skipped.
    """
    events = []
    for p in data.get("predictions", []):
        tide_t = normalize_tide_type(p.get("type"))
        if tide_t is None:
            continue
        try:
            t = datetime.strptime(p["t"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
            height_m = float(p["v"])
        except (KeyError, TypeError, ValueError):
            continue
        events.append({"time": t, "height_m": height_m, "type": tide_t})
    return events


def fetch_station_name(station_id: str) -> Optional[str]:
    """Station name from the NOAA CO-OPS metadata API (None on failure)."""
    data = _get_json(NOAA_STATION_URL.format(station_id))
    try:
        name = data["stations"][0]["name"]
    except (TypeError, KeyError, IndexError):
        return None
    if not name:
        return None
    state = data["stations"][0].get("state")
    return f"{name}, {state}" if state else name


def tide_fields(events: list[dict], start_dt: datetime, end_dt: datetime,
                local_date: date, tz: str) -> dict:
    """Per-trip tide fields (EnvironmentalData names) from hilo events."""
    if not events:
        return {}
    midpoint = start_dt + (end_dt - start_dt) / 2
    phase, mins_high, mins_low = derive_metrics.tide_phase(events, midpoint)
    out = {"tide_phase": phase, "mins_to_next_high": mins_high, "mins_to_next_low": mins_low}
    for suffix, at in (("_start", start_dt), ("", midpoint), ("_end", end_dt)):
        stage = derive_metrics.tide_stage(events, at)
        out[f"tide_stage{suffix}"] = stage.stage
        out[f"hours_from_high{suffix}"] = stage.hours_from_high

    nearest_high = derive_metrics.nearest_event(events, midpoint, "H")
    if nearest_high:
        out["high_tide_utc"] = nearest_high["time"].isoformat()
    zone = ZoneInfo(tz)
    day_highs = sorted(e["time"] for e in events
                       if e["type"] == "H" and e["time"].astimezone(zone).date() == local_date)
    out["high_tides_utc"] = json.dumps([t.isoformat() for t in day_highs])
    return out


def observation_tide_stages(events: list[dict], observations: list[tuple[int, str]]
                            ) -> dict[int, str]:
    """Tide stage per observation id, for times inside the predictions' range."""
    if not events:
        return {}
    first = min(e["time"] for e in events)
    last = max(e["time"] for e in events)
    stages = {}
    for obs_id, observed_at in observations:
        try:
            at = _parse_iso(observed_at)
        except (TypeError, ValueError):
            continue
        if first <= at <= last:
            stage = derive_metrics.tide_stage(events, at).stage
            if stage:
                stages[obs_id] = stage
    return stages


# ---------------------------------------------------------------------------
# Local astronomy
# ---------------------------------------------------------------------------

def astronomy_fields(lat: float, lon: float, local_date: date, tz: str,
                     start_dt: datetime, end_dt: datetime) -> dict:
    """Sun times, sun phase, moon illumination/phase, season, spring/neap."""
    midpoint = start_dt + (end_dt - start_dt) / 2
    sun = derive_metrics.sun_times(lat, lon, local_date, tz)
    out = {f"{k}_utc": v.isoformat() if v else None for k, v in sun.items()}
    if all(sun.values()):
        out["trip_sun_phase"] = derive_metrics.sun_phase(
            sun["sunrise"], sun["sunset"], sun["solar_noon"], midpoint)
    illum, phase_name = derive_metrics.moon_info(midpoint)
    out["moon_illumination_pct"] = illum
    out["moon_phase_name"] = phase_name
    out["season"] = derive_metrics.season(local_date, lat)
    out["tide_type"] = derive_metrics.tide_type(start_dt)
    return out


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------

# Fields owned by each API source. If a source fails on a refresh, the
# previously stored values for its fields are kept instead of being wiped.
WEATHER_FIELDS = (
    "wind_speed_mps", "wind_direction_deg", "wind_cardinal", "wind_gust_mps", "air_temp_c",
    "cloudcover_pct", "precipitation_mm", "pressure_msl_hpa", "pressure_3h_before",
    "pressure_trend", "weather_category", "weather_code", "weather_condition",
)
MARINE_FIELDS = ("water_temp_c", "wave_height_m")
TIDE_FIELDS = (
    "tide_phase", "mins_to_next_high", "mins_to_next_low", "tide_stage", "tide_stage_start",
    "tide_stage_end", "hours_from_high", "hours_from_high_start", "hours_from_high_end",
    "high_tide_utc", "high_tides_utc", "tide_station_name",
)


def _apply(env: EnvironmentalData, fields: dict) -> None:
    for k, v in fields.items():
        setattr(env, k, v)


def _keep(env: EnvironmentalData, old: Optional[dict], fields: tuple) -> None:
    if old:
        _apply(env, {k: old[k] for k in fields})


def enrich_trip(trip_id: int, db_path: Optional[Path] = None,
                now: Optional[datetime] = None) -> bool:
    """
    Fetch/compute all environmental data for a trip: environmental_data row,
    hourly condition_snapshots and observation tide stages.
    Returns True on success, False if the trip can't be enriched.
    """
    row = db.get_trip(trip_id, db_path)
    if row is None:
        print(f"  ERROR: Trip {trip_id} not found in database.")
        return False
    lat, lon = row["lat"], row["lon"]
    if lat is None or lon is None or not row["start_time"] or not row["end_time"]:
        print(f"  ERROR: Trip {trip_id} needs a location (GPS or spot) and start/end times.")
        return False

    start_dt = _parse_iso(row["start_time"])
    end_dt = _parse_iso(row["end_time"])
    station_id = row["noaa_station_id"]
    tz = row.get("tz") or resolve_tz(lat, lon)
    local_date = date.fromisoformat(row["trip_date"])
    old = db.get_env(trip_id, db_path)

    print(f"  Enriching trip {trip_id} ({row['trip_date']}, lat={lat:.3f}, lon={lon:.3f})...")

    env = EnvironmentalData(trip_id=trip_id, tide_station_id=station_id)

    # --- Weather + marine -------------------------------------------------
    weather = fetch_weather(lat, lon, start_dt, end_dt, now=now)
    if weather and "hourly" in weather:
        _apply(env, summarize_weather(weather, start_dt, end_dt))
    else:
        weather = None
        _keep(env, old, WEATHER_FIELDS)

    marine = fetch_marine(lat, lon, start_dt, end_dt)
    if marine and "hourly" in marine:
        _apply(env, summarize_marine(marine, start_dt, end_dt))
    else:
        marine = None
        _keep(env, old, MARINE_FIELDS)

    if weather or marine:
        previous = db.get_condition_snapshots(trip_id, db_path)
        db.replace_condition_snapshots(
            trip_id,
            build_snapshots(trip_id, weather, marine, start_dt, end_dt, previous),
            db_path)

    # --- Tides --------------------------------------------------------------
    events: list[dict] = []
    if station_id:
        day_start = datetime.combine(local_date, datetime.min.time(), ZoneInfo(tz))
        day_start = day_start.astimezone(timezone.utc)
        events = fetch_tides_noaa(station_id, min(start_dt, day_start),
                                  max(end_dt, day_start + timedelta(days=1)))
    if events:
        _apply(env, tide_fields(events, start_dt, end_dt, local_date, tz))
        env.tide_station_name = (db.tide_station_name(station_id, db_path)
                                 or fetch_station_name(station_id))
        stages = observation_tide_stages(
            events, db.observations_missing_tide_stage(trip_id, db_path))
        db.set_observation_tide_stages(stages, db_path)
    elif station_id:
        _keep(env, old, TIDE_FIELDS)

    # --- Astronomy (local) ----------------------------------------------------
    _apply(env, astronomy_fields(lat, lon, local_date, tz, start_dt, end_dt))

    db.upsert_env(env, db_path)
    print(f"  Done. condition={env.weather_condition or env.weather_category}, "
          f"tide={env.tide_stage or env.tide_phase}, sun={env.trip_sun_phase}, "
          f"moon={env.moon_phase_name}")
    return True
