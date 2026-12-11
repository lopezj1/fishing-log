"""Read-only weather/marine lookups for an arbitrary moment (no DB writes).

Used by ``fishing-log similar --spot NAME --at ...`` to describe conditions for
a time that is not a stored trip, typically tonight or a day in the coming
week. Recent and future times use the Open-Meteo forecast API; older ones
reuse the enrichment's archive request (``fetch_env.fetch_weather``).
Water temperature comes from the Open-Meteo Marine API, as in enrichment.

Every value is SI (m/s, degC, hPa, mm), like ``environmental_data``.
"""

from datetime import datetime, timedelta, timezone
from typing import Optional

import requests

from pipeline import derive_metrics, fetch_env

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
FORECAST_HOURLY = (
    "wind_speed_10m,wind_direction_10m,wind_gusts_10m,temperature_2m,"
    "pressure_msl,cloudcover,precipitation,weather_code"
)
# The forecast API serves about 3 months of past hours and 16 days ahead.
FORECAST_PAST_DAYS = 80
FORECAST_AHEAD_DAYS = 16
# Rain is summed over this long before the moment.
RAIN_WINDOW = timedelta(hours=72)
REQUEST_TIMEOUT = 30


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _get_json(url: str, params: dict) -> Optional[dict]:
    try:
        resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        print(f"  WARNING: request to {url} failed: {exc}")
        return None


def fetch_hourly_weather(lat: float, lon: float, start: datetime, end: datetime,
                         now: Optional[datetime] = None) -> Optional[dict]:
    """Hourly weather for [start, end] (UTC dates, inclusive). None when the
    window is beyond the forecast horizon or the request fails."""
    now = _utc(now or datetime.now(timezone.utc))
    start, end = _utc(start), _utc(end)
    if end > now + timedelta(days=FORECAST_AHEAD_DAYS):
        return None
    if end < now - timedelta(days=FORECAST_PAST_DAYS):
        # Archive / historical-forecast, exactly as enrichment asks for it.
        return fetch_env.fetch_weather(lat, lon, start, end, now=now)
    return _get_json(FORECAST_URL, {
        "latitude": lat,
        "longitude": lon,
        "start_date": start.strftime("%Y-%m-%d"),
        "end_date": end.strftime("%Y-%m-%d"),
        "hourly": FORECAST_HOURLY,
        "wind_speed_unit": "ms",
        "timezone": "UTC",
    })


def _times(hourly: dict) -> list[Optional[datetime]]:
    out = []
    for t in hourly.get("time") or []:
        try:
            out.append(_utc(datetime.fromisoformat(str(t).replace("Z", "+00:00"))))
        except ValueError:
            out.append(None)
    return out


def _value_at(hourly: dict, times: list, key: str, at: datetime,
              tolerance: timedelta = timedelta(minutes=90)):
    """Value of ``key`` at the hour nearest ``at`` (None if none is close)."""
    vals = hourly.get(key) or []
    best = None
    for i, t in enumerate(times):
        if t is None or i >= len(vals) or vals[i] is None:
            continue
        diff = abs(t - at)
        if diff <= tolerance and (best is None or diff < best[0]):
            best = (diff, vals[i])
    return best[1] if best else None


def summarize_at(weather: Optional[dict], at: datetime) -> dict:
    """Weather fields (environmental_data names) at a moment, plus
    ``rain_72h_mm``: precipitation summed over the 72 hours before it."""
    if not weather or "hourly" not in weather:
        return {}
    at = _utc(at)
    h = weather["hourly"]
    times = _times(h)
    out: dict = {
        "wind_speed_mps": _value_at(h, times, "wind_speed_10m", at),
        "wind_direction_deg": _value_at(h, times, "wind_direction_10m", at),
        "wind_gust_mps": _value_at(h, times, "wind_gusts_10m", at),
        "air_temp_c": _value_at(h, times, "temperature_2m", at),
        "pressure_msl_hpa": _value_at(h, times, "pressure_msl", at),
        "pressure_3h_before": _value_at(h, times, "pressure_msl", at - timedelta(hours=3)),
        "weather_code": _value_at(h, times, "weather_code", at),
    }
    if out["pressure_msl_hpa"] is not None and out["pressure_3h_before"] is not None:
        out["pressure_trend"] = derive_metrics.pressure_trend(
            out["pressure_msl_hpa"], out["pressure_3h_before"])
    if out["wind_direction_deg"] is not None:
        out["wind_cardinal"] = derive_metrics.wind_cardinal(out["wind_direction_deg"])
    precip = h.get("precipitation") or []
    window = [precip[i] for i, t in enumerate(times)
              if t is not None and i < len(precip) and at - RAIN_WINDOW < t <= at]
    # Only trust the sum when the whole window is covered.
    if len(window) >= RAIN_WINDOW // timedelta(hours=1) and all(v is not None for v in window):
        out["rain_72h_mm"] = round(sum(window), 1)
    return {k: v for k, v in out.items() if v is not None}


def water_temp_at(lat: float, lon: float, at: datetime) -> Optional[float]:
    """Sea surface temperature (degC) at the hour nearest ``at``, or None."""
    at = _utc(at)
    data = fetch_env.fetch_marine(lat, lon, at, at)
    if not data or "hourly" not in data:
        return None
    h = data["hourly"]
    return _value_at(h, _times(h), "sea_surface_temperature", at)


def conditions_at(lat: float, lon: float, at: datetime,
                  now: Optional[datetime] = None) -> dict:
    """Forecast (or past) weather and water temperature at a moment."""
    at = _utc(at)
    if at > _utc(now or datetime.now(timezone.utc)) + timedelta(days=FORECAST_AHEAD_DAYS):
        return {}
    weather = fetch_hourly_weather(lat, lon, at - RAIN_WINDOW, at + timedelta(hours=1), now)
    out = summarize_at(weather, at)
    water = water_temp_at(lat, lon, at)
    if water is not None:
        out["water_temp_c"] = water
    return out
