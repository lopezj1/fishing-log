"""Observed (measured) marine and river data from public networks.

- NOAA CO-OPS ``water_temperature`` (hourly) for a tide station, with a
  fallback to the nearest stations that have a water temperature sensor
  (CO-OPS metadata API, ``type=watertemp``).
- NDBC buoy standard meteorological data: yearly ``historical/stdmet`` files
  for finished years, monthly files for the current year and ``realtime2``
  (last 45 days) for recent dates. Wave height, dominant period, water temp,
  wind, gust, pressure, air temp.
- USGS daily mean discharge (parameter 00060, statistic 00003) from the Water
  Data OGC API (``api.waterdata.usgs.gov/ogcapi/v1``), which replaces the
  legacy Water Services ``/nwis/dv`` endpoint; the legacy endpoint is used
  only as a fallback while it still answers.

All downloads go through ``pipeline.httpcache`` (retry + on-disk cache).
Times are UTC unless stated otherwise. Source tags: ``coops:<id>``,
``ndbc:<id>``, ``usgs:<id>``.
"""

import gzip
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional

import config
from pipeline import httpcache
from pipeline.stations import haversine_km

UTC = timezone.utc

# ---------------------------------------------------------------------------
# NOAA CO-OPS water temperature
# ---------------------------------------------------------------------------

COOPS_DATAGETTER_URL = "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter"
COOPS_STATIONS_URL = "https://api.tidesandcurrents.noaa.gov/mdapi/prod/webapi/stations.json"
# Hourly data may be requested a year at a time (6-minute data: a month).
COOPS_MAX_DAYS = 365
# How many nearby water-temperature stations to try after the trip's own.
COOPS_FALLBACK_STATIONS = 3


def coops_tag(station: str) -> str:
    return f"coops:{station}"


def ndbc_tag(buoy: str) -> str:
    return f"ndbc:{buoy}"


def fetch_coops_water_temp(station: str, begin: date, end: date,
                           local_time: bool = False,
                           today: Optional[date] = None) -> Optional[list[tuple[datetime, float]]]:
    """Hourly water temperature (deg C) for ``begin``..``end`` (inclusive).

    Times are UTC, or the station's local standard/daylight time (naive) with
    ``local_time``. Returns [] when the station has no data (CO-OPS answers
    with an error body) and None when the request failed.
    """
    today = today or datetime.now(UTC).date()
    out: list[tuple[datetime, float]] = []
    chunk_start = begin
    while chunk_start <= end:
        chunk_end = min(end, chunk_start + timedelta(days=COOPS_MAX_DAYS - 1))
        params = {
            "station": station, "product": "water_temperature", "units": "metric",
            "time_zone": "lst_ldt" if local_time else "gmt", "interval": "h",
            "format": "json", "application": "fishing-log",
            "begin_date": chunk_start.strftime("%Y%m%d"),
            "end_date": chunk_end.strftime("%Y%m%d"),
        }
        data = httpcache.cached_json(COOPS_DATAGETTER_URL, params, source="coops",
                                     ttl=httpcache.ttl_for_range(chunk_end, today))
        if data is None:
            return None
        out.extend(parse_coops_series(data, utc=not local_time))
        chunk_start = chunk_end + timedelta(days=1)
    return out


def parse_coops_series(data: dict, utc: bool = True) -> list[tuple[datetime, float]]:
    """(time, value) pairs from a CO-OPS datagetter response; [] on an error
    body. Blank values are skipped."""
    rows = []
    for item in data.get("data") or []:
        try:
            t = datetime.strptime(item["t"], "%Y-%m-%d %H:%M")
            v = float(item["v"])
        except (KeyError, TypeError, ValueError):
            continue
        rows.append((t.replace(tzinfo=UTC) if utc else t, v))
    return rows


@dataclass(frozen=True)
class Station:
    id: str
    name: str
    lat: float
    lon: float


def water_temp_stations() -> list[Station]:
    """CO-OPS stations with a water temperature sensor (cached for 30 days)."""
    data = httpcache.cached_json(COOPS_STATIONS_URL, {"type": "watertemp"},
                                 source="coops", ttl=timedelta(days=30))
    out = []
    for s in (data or {}).get("stations") or []:
        try:
            out.append(Station(str(s["id"]), s.get("name") or "", float(s["lat"]),
                               float(s["lng"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def nearest_water_temp_stations(lat: float, lon: float, exclude: Iterable[str] = (),
                                radius_km: Optional[float] = None,
                                limit: int = COOPS_FALLBACK_STATIONS) -> list[Station]:
    """Water-temperature stations within ``radius_km`` (default
    ``config.WATER_TEMP_RADIUS_KM``), nearest first."""
    radius = config.WATER_TEMP_RADIUS_KM if radius_km is None else radius_km
    skip = set(exclude)
    ranked = sorted(
        ((haversine_km(lat, lon, s.lat, s.lon), s) for s in water_temp_stations()
         if s.id not in skip),
        key=lambda pair: pair[0])
    return [s for d, s in ranked if d <= radius][:limit]


def coops_candidates(station: Optional[str], lat: Optional[float],
                     lon: Optional[float]) -> list[str]:
    """Stations to try for water temperature: the given one, then the
    nearest stations with a sensor."""
    out = [station] if station else []
    if lat is not None and lon is not None:
        out += [s.id for s in nearest_water_temp_stations(lat, lon, exclude=out)]
    return out


# ---------------------------------------------------------------------------
# NDBC buoys
# ---------------------------------------------------------------------------

NDBC_BASE = "https://www.ndbc.noaa.gov/data"
# NDBC names monthly files with one character per month.
_MONTH_CODES = "123456789abc"
_MONTH_DIRS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct",
               "Nov", "Dec")
REALTIME_DAYS = 45

# Column -> missing-value sentinel (a value at or above it means "no data").
_NDBC_MISSING = {"WDIR": 999, "WSPD": 99, "GST": 99, "WVHT": 99, "DPD": 99, "APD": 99,
                 "MWD": 999, "PRES": 9999, "ATMP": 999, "WTMP": 999, "DEWP": 999}
# NDBC column -> our field name.
NDBC_FIELDS = {"WVHT": "wave_height_m", "DPD": "dominant_period_s",
               "WTMP": "water_temp_c", "WSPD": "wind_speed_mps", "GST": "wind_gust_mps",
               "WDIR": "wind_direction_deg", "PRES": "pressure_hpa", "ATMP": "air_temp_c"}


def parse_ndbc_stdmet(text: str) -> list[dict]:
    """Records from an NDBC standard meteorological text file (historical,
    monthly or realtime2 layout). Each record has ``ts`` (UTC datetime) and
    the ``NDBC_FIELDS`` values (None when missing)."""
    lines = text.splitlines()
    header: Optional[list[str]] = None
    out = []
    for line in lines:
        if not line.strip():
            continue
        if line.startswith("#") or line[:4].strip().isalpha():
            if header is None:
                header = line.lstrip("#").split()
            continue
        if header is None:
            continue
        parts = line.split()
        if len(parts) < len(header):
            continue
        row = dict(zip(header, parts))
        try:
            year = int(row.get("YY") or row.get("YYYY"))
            if year < 100:
                year += 1900
            ts = datetime(year, int(row["MM"]), int(row["DD"]), int(row["hh"]),
                          int(row.get("mm", 0)), tzinfo=UTC)
        except (KeyError, TypeError, ValueError):
            continue
        rec: dict = {"ts": ts}
        for col, field in NDBC_FIELDS.items():
            rec[field] = _ndbc_value(row.get(col), _NDBC_MISSING[col])
        out.append(rec)
    return out


def _ndbc_value(raw: Optional[str], sentinel: float) -> Optional[float]:
    if raw is None or raw == "MM":
        return None
    try:
        v = float(raw)
    except ValueError:
        return None
    return None if v >= sentinel or math.isnan(v) else v


def _text(data: bytes) -> str:
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    return data.decode("ascii", errors="replace")


def _ndbc_file(url: str, name: str, ttl: Optional[timedelta]) -> Optional[list[dict]]:
    """Parsed records of one NDBC file; [] if it does not exist; None if the
    download failed."""
    try:
        return parse_ndbc_stdmet(_text(httpcache.cached_bytes(
            url, source="ndbc", name=name, ttl=ttl, timeout=60)))
    except httpcache.NotFound:
        return []
    except Exception as exc:
        print(f"  WARNING: NDBC download {url} failed: {exc}")
        return None


# Parsed yearly files for this process (a refresh of many trips in one year
# parses the file once). Failed downloads are not remembered.
_YEAR_RECORDS: dict[tuple[str, int], list[dict]] = {}


def _ndbc_year_file(buoy: str, year: int) -> Optional[list[dict]]:
    key = (buoy, year)
    if key not in _YEAR_RECORDS:
        recs = _ndbc_file(f"{NDBC_BASE}/historical/stdmet/{buoy}h{year}.txt.gz",
                          f"{buoy}h{year}.txt.gz", None)
        if recs is None:
            return None
        _YEAR_RECORDS[key] = recs
    return _YEAR_RECORDS[key]


def _ndbc_month(buoy: str, year: int, month: int) -> Optional[list[dict]]:
    mdir = _MONTH_DIRS[month - 1]
    # Finished months: <buoy><m><yyyy>.txt.gz; the latest ones: <buoy>.txt.
    recs = _ndbc_file(f"{NDBC_BASE}/stdmet/{mdir}/{buoy}{_MONTH_CODES[month - 1]}{year}.txt.gz",
                      f"{buoy}{_MONTH_CODES[month - 1]}{year}.txt.gz", None)
    if recs:
        return recs
    plain = _ndbc_file(f"{NDBC_BASE}/stdmet/{mdir}/{buoy}.txt",
                       f"{buoy}_{year}_{month:02d}.txt", timedelta(hours=12))
    if plain is None:
        return None if recs is None else []
    return [r for r in plain if r["ts"].year == year]


def _months(start: date, end: date) -> list[tuple[int, int]]:
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def fetch_ndbc(buoy: str, start: datetime, end: datetime,
               now: Optional[datetime] = None) -> Optional[list[dict]]:
    """NDBC records with ``start <= ts <= end`` (UTC), oldest first, one per
    timestamp. None if every download failed."""
    now = now or datetime.now(UTC)
    by_ts: dict[datetime, dict] = {}
    failures = attempts = 0

    def take(recs):
        nonlocal failures, attempts
        attempts += 1
        if recs is None:
            failures += 1
            return
        for r in recs:
            if start <= r["ts"] <= end:
                by_ts.setdefault(r["ts"], r)

    pending_months: list[tuple[int, int]] = []
    for year in range(start.year, end.year + 1):
        months = [ym for ym in _months(start.date(), end.date()) if ym[0] == year]
        if year < now.year:
            recs = _ndbc_year_file(buoy, year)
            if recs:
                take(recs)
                continue
            if recs is None:
                take(None)
        pending_months += months
    for y, m in pending_months:
        take(_ndbc_month(buoy, y, m))
    if end >= now - timedelta(days=REALTIME_DAYS):
        take(_ndbc_file(f"{NDBC_BASE}/realtime2/{buoy}.txt", f"{buoy}_realtime2.txt",
                        timedelta(hours=1)))
    if not by_ts and attempts and failures == attempts:
        return None
    return [by_ts[t] for t in sorted(by_ts)]


# ---------------------------------------------------------------------------
# USGS daily discharge
# ---------------------------------------------------------------------------

USGS_OGC_DAILY_URL = "https://api.waterdata.usgs.gov/ogcapi/v1/collections/daily/items"
USGS_LEGACY_DV_URL = "https://waterservices.usgs.gov/nwis/dv/"
USGS_DISCHARGE = "00060"
USGS_DAILY_MEAN = "00003"
_USGS_PAGE = 10000


def usgs_site(gauge: str) -> str:
    """Bare USGS site number ("USGS-01234567" and "01234567" both work)."""
    g = gauge.strip()
    return g.split("-", 1)[1] if g.upper().startswith("USGS-") else g


def fetch_usgs_discharge(gauge: str, start: date, end: date,
                         today: Optional[date] = None) -> Optional[dict[str, tuple]]:
    """Daily mean discharge {date: (cfs, approval)} for ``start``..``end``.
    None if both the OGC API and the legacy endpoint failed."""
    today = today or datetime.now(UTC).date()
    site = usgs_site(gauge)
    ttl = httpcache.ttl_for_range(end, today, settled_days=120)
    out = _usgs_ogc(site, start, end, ttl)
    if out is None:
        out = _usgs_legacy(site, start, end, ttl)
    return out


def _usgs_headers() -> Optional[dict]:
    return {"X-Api-Key": config.USGS_API_KEY} if config.USGS_API_KEY else None


def _usgs_ogc(site: str, start: date, end: date, ttl) -> Optional[dict[str, tuple]]:
    params: Optional[dict] = {
        "f": "json", "monitoring_location_id": f"USGS-{site}",
        "parameter_code": USGS_DISCHARGE, "statistic_id": USGS_DAILY_MEAN,
        "time": f"{start.isoformat()}/{end.isoformat()}", "limit": _USGS_PAGE,
        "skipGeometry": "true", "properties": "time,value,approval_status",
    }
    url: Optional[str] = USGS_OGC_DAILY_URL
    out: dict[str, tuple] = {}
    pages = 0
    while url and pages < 50:
        data = httpcache.cached_json(url, params, source="usgs", ttl=ttl,
                                     headers=_usgs_headers())
        if data is None or "features" not in data:
            return None
        for feat in data["features"]:
            props = feat.get("properties") or {}
            try:
                out[props["time"][:10]] = (float(props["value"]), props.get("approval_status"))
            except (KeyError, TypeError, ValueError):
                continue
        url = next((link.get("href") for link in data.get("links") or []
                    if link.get("rel") == "next"), None)
        params = None       # the next link carries its own query string
        pages += 1
    return out


def _usgs_legacy(site: str, start: date, end: date, ttl) -> Optional[dict[str, tuple]]:
    params = {"format": "json", "sites": site, "parameterCd": USGS_DISCHARGE,
              "statCd": USGS_DAILY_MEAN, "startDT": start.isoformat(),
              "endDT": end.isoformat()}
    data = httpcache.cached_json(USGS_LEGACY_DV_URL, params, source="usgs", ttl=ttl)
    try:
        series = data["value"]["timeSeries"]
    except (TypeError, KeyError):
        return None
    out: dict[str, tuple] = {}
    for ts in series:
        for block in ts.get("values") or []:
            for item in block.get("value") or []:
                try:
                    v = float(item["value"])
                except (KeyError, TypeError, ValueError):
                    continue
                if v <= -999999:
                    continue
                quals = item.get("qualifiers") or []
                approval = "Approved" if "A" in quals else ("Provisional" if "P" in quals
                                                             else None)
                out[item["dateTime"][:10]] = (v, approval)
    return out
