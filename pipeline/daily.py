"""Daily conditions series (#47, #48) and USGS river discharge (#49).

``fishing-log daily`` keeps one row per area and local day in
``daily_conditions``, and one row per gauge and day in ``river_discharge``.

Grouping: an *area* is the set of spots that share a NOAA tide station
(``station:<id>``); a spot without a station is its own area
(``spot:<id>``). Spots with the same station are close together and share the
water temperature source, so this keeps API calls to one set per station
instead of one per spot. Weather is fetched at the mean position of the
area's spots, in the area's local timezone.

Sources per day:

- weather: Open-Meteo daily aggregates (archive; historical-forecast for the
  last ``fetch_env.ARCHIVE_LAG_DAYS`` days), one request per calendar year;
- water temperature: daily mean of hourly CO-OPS readings at the area's
  station, else the nearest stations with a sensor, else the NDBC buoy of one
  of the area's spots, else Open-Meteo Marine SST (``water_temp_source``
  says which);
- ``rain_72h_mm``: total precipitation of the three previous days (the 72 h
  before local midnight starting the day);
- discharge: USGS daily mean for every distinct ``spots.usgs_gauge``.

``--backfill`` fetches from ``--since`` (default ``config.DAILY_SINCE``) to
yesterday. Without it, each area and gauge resumes ``LOOKBACK_DAYS`` before
its last stored day (refreshing provisional values), so a nightly run makes a
handful of requests. All requests go through ``pipeline.httpcache``.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import config
from pipeline import db, fetch_env, httpcache, observed
from pipeline.localtime import resolve_tz
from pipeline.models import DailyConditions

LOOKBACK_DAYS = 10
# Fewer readings than this in a day give no daily mean water temperature.
MIN_READINGS = 6

DAILY_WEATHER = (
    "temperature_2m_mean,temperature_2m_min,temperature_2m_max,precipitation_sum,"
    "wind_speed_10m_mean,wind_gusts_10m_max,wind_direction_10m_dominant,pressure_msl_mean"
)
_WEATHER_MAP = {
    "air_temp_c": "temperature_2m_mean",
    "air_temp_min_c": "temperature_2m_min",
    "air_temp_max_c": "temperature_2m_max",
    "precipitation_mm": "precipitation_sum",
    "wind_speed_mps": "wind_speed_10m_mean",
    "wind_gust_max_mps": "wind_gusts_10m_max",
    "wind_direction_deg": "wind_direction_10m_dominant",
    "pressure_msl_hpa": "pressure_msl_mean",
}


@dataclass
class Area:
    key: str
    lat: float
    lon: float
    tz: str
    station: Optional[str] = None
    buoy: Optional[str] = None
    spot_ids: list[int] = field(default_factory=list)


def areas(db_path: Optional[Path] = None) -> list[Area]:
    """Areas of the spots that have coordinates (see module docstring)."""
    groups: dict[str, list] = defaultdict(list)
    for spot in db.list_spots(db_path):
        if spot.lat is not None and spot.lon is not None:
            groups[db.area_key(spot)].append(spot)
    out = []
    for key, spots in sorted(groups.items()):
        lat = sum(s.lat for s in spots) / len(spots)
        lon = sum(s.lon for s in spots) / len(spots)
        out.append(Area(
            key=key, lat=round(lat, 4), lon=round(lon, 4), tz=resolve_tz(lat, lon),
            station=spots[0].noaa_tide_station,
            buoy=next((s.ndbc_buoy for s in spots if s.ndbc_buoy), None),
            spot_ids=[s.id for s in spots]))
    return out


def gauges(db_path: Optional[Path] = None) -> list[str]:
    return sorted({s.usgs_gauge.strip() for s in db.list_spots(db_path)
                   if s.usgs_gauge and s.usgs_gauge.strip()})


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _year_chunks(start: date, end: date) -> list[tuple[date, date]]:
    out = []
    while start <= end:
        chunk_end = min(end, date(start.year, 12, 31))
        out.append((start, chunk_end))
        start = chunk_end + timedelta(days=1)
    return out


# ---------------------------------------------------------------------------
# Weather
# ---------------------------------------------------------------------------

def fetch_daily_weather(lat: float, lon: float, start: date, end: date, tz: str,
                        today: date) -> Optional[dict[str, dict]]:
    """{YYYY-MM-DD: DailyConditions field values} from Open-Meteo, or None if
    every request failed."""
    split = today - timedelta(days=fetch_env.ARCHIVE_LAG_DAYS)
    segments = []
    if start <= min(end, split):
        segments.append((fetch_env.ARCHIVE_URL, start, min(end, split)))
    if end > split:
        segments.append((fetch_env.HISTORICAL_FORECAST_URL, max(start, split + timedelta(1)),
                         end))
    out: dict[str, dict] = {}
    ok = False
    for url, a, b in segments:
        params = {"latitude": lat, "longitude": lon, "start_date": a.isoformat(),
                  "end_date": b.isoformat(), "daily": DAILY_WEATHER,
                  "wind_speed_unit": "ms", "timezone": tz}
        data = httpcache.cached_json(url, params, source="open-meteo",
                                     ttl=httpcache.ttl_for_range(b, today),
                                     timeout=fetch_env.OPEN_METEO_TIMEOUT,
                                     retries=fetch_env.OPEN_METEO_RETRIES)
        if not data or "daily" not in data:
            continue
        ok = True
        for d, values in parse_daily_weather(data).items():
            out.setdefault(d, {}).update({k: v for k, v in values.items() if v is not None})
    return out if ok else None


def parse_daily_weather(data: dict) -> dict[str, dict]:
    daily = data.get("daily") or {}
    out = {}
    for i, d in enumerate(daily.get("time") or []):
        row = {}
        for fld, key in _WEATHER_MAP.items():
            vals = daily.get(key) or []
            row[fld] = vals[i] if i < len(vals) else None
        if row["wind_direction_deg"] is not None:
            row["wind_direction_deg"] = int(round(row["wind_direction_deg"])) % 360
        out[d] = row
    return out


def rain_72h(precip: dict[str, Optional[float]], day: date) -> Optional[float]:
    """Total precipitation of the three days before ``day`` (None if any is
    unknown)."""
    vals = [precip.get((day - timedelta(days=k)).isoformat()) for k in (1, 2, 3)]
    if any(v is None for v in vals):
        return None
    return round(sum(vals), 2)


# ---------------------------------------------------------------------------
# Water temperature
# ---------------------------------------------------------------------------

def daily_means(rows, day_of: Callable[[datetime], str]) -> dict[str, float]:
    """Daily mean of (time, value) rows with at least ``MIN_READINGS`` values."""
    acc: dict[str, list[float]] = defaultdict(list)
    for t, v in rows:
        if v is not None:
            acc[day_of(t)].append(v)
    return {d: round(sum(vs) / len(vs), 2) for d, vs in acc.items() if len(vs) >= MIN_READINGS}


def daily_water_temp(area: Area, start: date, end: date,
                     today: date) -> dict[str, tuple[float, str]]:
    """{YYYY-MM-DD: (deg C, source tag)} for the days that have a value."""
    wanted = {d.isoformat() for d in _days(start, end)}
    out: dict[str, tuple[float, str]] = {}

    def fill(means: dict[str, float], tag: str) -> None:
        for d, v in means.items():
            if d in wanted and d not in out:
                out[d] = (v, tag)

    def local_day(t: datetime) -> str:
        return t.strftime("%Y-%m-%d")

    # CO-OPS: the area's station, then the nearest ones with a sensor.
    tried = []
    if area.station:
        tried.append(area.station)
        rows = observed.fetch_coops_water_temp(area.station, start, end, local_time=True,
                                               today=today)
        fill(daily_means(rows or [], local_day), observed.coops_tag(area.station))
    if len(out) < len(wanted):
        for st in observed.nearest_water_temp_stations(area.lat, area.lon, exclude=tried):
            rows = observed.fetch_coops_water_temp(st.id, start, end, local_time=True,
                                                   today=today)
            fill(daily_means(rows or [], local_day), observed.coops_tag(st.id))
            if len(out) == len(wanted):
                break

    # NDBC buoy (UTC records -> local days).
    zone = ZoneInfo(area.tz)
    if len(out) < len(wanted) and area.buoy:
        lo = datetime.combine(start, datetime.min.time(), zone).astimezone(timezone.utc)
        hi = datetime.combine(end + timedelta(days=1), datetime.min.time(),
                              zone).astimezone(timezone.utc)
        now = datetime.combine(today, datetime.min.time(), timezone.utc)
        recs = observed.fetch_ndbc(area.buoy, lo, hi, now=now) or []
        fill(daily_means([(r["ts"], r["water_temp_c"]) for r in recs],
                         lambda t: t.astimezone(zone).strftime("%Y-%m-%d")),
             observed.ndbc_tag(area.buoy))

    # Open-Meteo Marine SST (model), hourly in local time.
    if len(out) < len(wanted):
        params = {"latitude": area.lat, "longitude": area.lon,
                  "start_date": start.isoformat(), "end_date": end.isoformat(),
                  "hourly": "sea_surface_temperature", "timezone": area.tz}
        data = httpcache.cached_json(fetch_env.MARINE_URL, params, source="open-meteo",
                                     ttl=httpcache.ttl_for_range(end, today),
                                     timeout=fetch_env.OPEN_METEO_TIMEOUT,
                                     retries=fetch_env.OPEN_METEO_RETRIES)
        h = (data or {}).get("hourly") or {}
        rows = list(zip(h.get("time") or [], h.get("sea_surface_temperature") or []))
        fill(daily_means(rows, lambda t: t[:10]), "open-meteo")
    return out


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def _start_for(last: Optional[str], backfill: bool, since: Optional[date]) -> date:
    if since is not None:
        return since
    if backfill or not last:
        return date.fromisoformat(config.DAILY_SINCE)
    return date.fromisoformat(last) - timedelta(days=LOOKBACK_DAYS)


def update_area(area: Area, start: date, end: date, today: date,
                db_path: Optional[Path] = None) -> int:
    """Fetch and store ``start``..``end`` for one area. Returns rows written."""
    written = 0
    for a, b in _year_chunks(start, end):
        weather = fetch_daily_weather(area.lat, area.lon, a - timedelta(days=3), b,
                                      area.tz, today) or {}
        temps = daily_water_temp(area, a, b, today)
        precip = {d: w.get("precipitation_mm") for d, w in weather.items()}
        rows = []
        for day in _days(a, b):
            key = day.isoformat()
            w = weather.get(key, {})
            temp, source = temps.get(key, (None, None))
            if not w and temp is None:
                continue
            rows.append(DailyConditions(
                area_key=area.key, date=key, lat=area.lat, lon=area.lon,
                water_temp_c=temp, water_temp_source=source,
                rain_72h_mm=rain_72h(precip, day),
                **{k: w.get(k) for k in _WEATHER_MAP}))
        written += db.upsert_daily_conditions(rows, db_path)
    return written


def run(backfill: bool = False, since: Optional[date] = None, until: Optional[date] = None,
        now: Optional[datetime] = None, db_path: Optional[Path] = None) -> dict:
    """Update every area and gauge. Returns {"areas": {key: rows},
    "gauges": {gauge: rows}}."""
    now = now or datetime.now(timezone.utc)
    summary: dict = {"areas": {}, "gauges": {}}
    for area in areas(db_path):
        today = now.astimezone(ZoneInfo(area.tz)).date()
        end = until or today - timedelta(days=1)
        start = _start_for(db.last_daily_date(area.key, db_path), backfill, since)
        if start > end:
            summary["areas"][area.key] = 0
            continue
        print(f"  {area.key}: {start} .. {end}")
        summary["areas"][area.key] = update_area(area, start, end, today, db_path)

    today = now.astimezone(ZoneInfo(config.DEFAULT_TZ)).date()
    for gauge in gauges(db_path):
        end = until or today - timedelta(days=1)
        start = _start_for(db.last_discharge_date(gauge, db_path), backfill, since)
        if start > end:
            summary["gauges"][gauge] = 0
            continue
        print(f"  gauge {gauge}: {start} .. {end}")
        values = observed.fetch_usgs_discharge(gauge, start, end, today=today)
        summary["gauges"][gauge] = db.upsert_discharge(gauge, values, db_path) if values else 0
    return summary
