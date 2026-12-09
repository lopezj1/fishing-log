"""Observed marine data (#42, #43), rain in the previous 72 h (#48), daily
conditions (#47) and USGS discharge (#49). Offline only.

Spots, stations, buoys and gauges here are fictional placeholders (the ids
follow seed/spots.example.json); every HTTP response is synthetic.
"""

import argparse
import gzip
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest
import requests

from pipeline import daily, db, fetch_env, httpcache, observed
from pipeline.models import DailyConditions, EnvironmentalData, Spot, Trip

UTC = timezone.utc
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Fake HTTP
# ---------------------------------------------------------------------------

class Resp:
    def __init__(self, payload=None, status_code=200, content=None):
        self._payload = payload
        self.status_code = status_code
        self.content = content if content is not None else json.dumps(payload).encode()

    def json(self):
        return self._payload if self._payload is not None else json.loads(self.content)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


@pytest.fixture
def http(monkeypatch):
    """Route requests by a function ``handler(url, params) -> Resp``.
    Returns the list of (url, params) calls."""
    calls = []

    def install(handler):
        def fake_get(url, params=None, timeout=None, headers=None):
            calls.append((url, dict(params or {})))
            resp = handler(url, params or {})
            if resp is None:
                pytest.fail(f"Unexpected HTTP request in offline test: {url} {params}")
            if isinstance(resp, Exception):
                raise resp
            return resp
        monkeypatch.setattr(requests, "get", fake_get)
        return calls
    return install


NDBC_HEADER = (
    "#YY  MM DD hh mm WDIR WSPD GST  WVHT   DPD   APD MWD   PRES  ATMP  WTMP  DEWP  VIS  TIDE\n"
    "#yr  mo dy hr mn degT m/s  m/s     m   sec   sec degT   hPa  degC  degC  degC   mi    ft\n")
NDBC_HIST = NDBC_HEADER + (
    "2024 06 15 09 00 350  4.0  6.0  1.00  8.00  5.00 100 1015.0  20.0  22.0  15.0 99.0 99.00\n"
    "2024 06 15 10 50 999 99.0 99.0  1.20  9.00  5.00 100 9999.0 999.0 999.0 999.0 99.0 99.00\n"
    "2024 06 15 11 00  10  6.0  8.0 99.00 99.00 99.00 999 1015.0  20.0  23.0  15.0 99.0 99.00\n"
    "2024 06 16 11 00  10  6.0  8.0  3.00 12.00 99.00 999 1015.0  20.0  30.0  15.0 99.0 99.00\n")
NDBC_REALTIME = (
    "#YY  MM DD hh mm WDIR WSPD GST  WVHT   DPD   APD MWD   PRES  ATMP  WTMP  DEWP  VIS PTDY  TIDE\n"
    "#yr  mo dy hr mn degT m/s  m/s     m   sec   sec degT   hPa  degC  degC  degC  nmi  hPa    ft\n"
    "2025 12 30 12 50  MM   MM   MM   0.8     7   5.9  73     MM    MM  9.5    MM   MM   MM    MM\n"
    "2025 12 30 12 40 180  5.0  7.0    MM    MM    MM  MM 1020.0   4.0  9.3    MM   MM   MM    MM\n")


# ---------------------------------------------------------------------------
# httpcache
# ---------------------------------------------------------------------------

def test_get_retries_server_errors_then_succeeds(http):
    answers = [Resp({}, 503), Resp({}, 500), Resp({"ok": 1})]
    calls = http(lambda u, p: answers.pop(0))
    assert httpcache.get("https://example.test/a").json() == {"ok": 1}
    assert len(calls) == 3


def test_get_retries_a_read_timeout_only_once(http):
    calls = http(lambda u, p: requests.ReadTimeout("slow"))
    with pytest.raises(requests.Timeout):
        httpcache.get("https://example.test/a", retries=5)
    assert len(calls) == 2


def test_get_does_not_retry_client_errors(http):
    calls = http(lambda u, p: Resp({}, 400))
    assert httpcache.get_json("https://example.test/a") is None
    assert len(calls) == 1


def test_open_meteo_timeouts_are_retried_once(http):
    answers = [requests.ReadTimeout("60 s"), Resp({"hourly": {}})]
    calls = http(lambda u, p: answers.pop(0))
    assert fetch_env._get_json(fetch_env.ARCHIVE_URL, {}, fetch_env.OPEN_METEO_TIMEOUT) == {
        "hourly": {}}
    assert len(calls) == 2


def test_cache_hit_404_marker_and_stale_copy(http, tmp_path):
    calls = http(lambda u, p: Resp(content=b"abc"))
    assert httpcache.cached_bytes("https://example.test/f", source="t", name="f") == b"abc"
    assert httpcache.cached_bytes("https://example.test/f", source="t", name="f") == b"abc"
    assert len(calls) == 1
    assert (httpcache.cache_dir() / "t" / "f").read_bytes() == b"abc"

    calls.clear()
    http(lambda u, p: Resp({}, 404))
    for _ in range(2):
        with pytest.raises(httpcache.NotFound):
            httpcache.cached_bytes("https://example.test/g", source="t", name="g")
    assert len(calls) == 1                                  # 404 remembered

    # Expired entry + failing server: the stale copy is used.
    http(lambda u, p: requests.ConnectionError("down"))
    assert httpcache.cached_bytes("https://example.test/f", source="t", name="f",
                                  ttl=timedelta(seconds=0)) == b"abc"


def test_ttl_for_range():
    today = date(2026, 1, 1)
    assert httpcache.ttl_for_range(date(2025, 6, 1), today) is None
    assert httpcache.ttl_for_range(date(2025, 12, 30), today) == timedelta(hours=6)


# ---------------------------------------------------------------------------
# NDBC (#43)
# ---------------------------------------------------------------------------

def test_parse_ndbc_historical_sentinels_and_realtime_mm():
    recs = observed.parse_ndbc_stdmet(NDBC_HIST)
    assert len(recs) == 4 and recs[0]["ts"] == utc(2024, 6, 15, 9, 0)
    assert recs[0]["wave_height_m"] == 1.0 and recs[0]["wind_direction_deg"] == 350
    gap = recs[1]
    assert gap["wind_direction_deg"] is None and gap["wind_speed_mps"] is None
    assert gap["pressure_hpa"] is None and gap["water_temp_c"] is None
    assert gap["wave_height_m"] == 1.2
    assert recs[2]["wave_height_m"] is None and recs[2]["dominant_period_s"] is None

    rt = observed.parse_ndbc_stdmet(NDBC_REALTIME)
    assert rt[0]["wave_height_m"] == 0.8 and rt[0]["wind_speed_mps"] is None
    assert rt[1]["wind_direction_deg"] == 180 and rt[1]["water_temp_c"] == 9.3


def test_fetch_ndbc_past_year_uses_cached_yearly_file(http):
    def handler(url, params):
        if url.endswith("/historical/stdmet/00003h2024.txt.gz"):
            return Resp(content=gzip.compress(NDBC_HIST.encode()))
    calls = http(handler)
    recs = observed.fetch_ndbc("00003", utc(2024, 6, 15, 8), utc(2024, 6, 15, 12), now=NOW)
    assert [r["ts"].hour for r in recs] == [9, 10, 11]
    observed._YEAR_RECORDS.clear()
    observed.fetch_ndbc("00003", utc(2024, 6, 16, 8), utc(2024, 6, 16, 12), now=NOW)
    assert len(calls) == 1                                  # second read from disk cache


def test_fetch_ndbc_current_year_monthly_and_realtime(http):
    now = utc(2025, 12, 31, 12)

    def handler(url, params):
        if "/stdmet/Dec/00003c2025.txt.gz" in url:
            return Resp({}, 404)                            # month not finalized yet
        if url.endswith("/stdmet/Dec/00003.txt"):
            return Resp(content=(NDBC_HEADER + "2025 12 30 12 00 200  3.0  4.0  0.50  6.00"
                                 "  4.00 100 1018.0   5.0   9.0   1.0 99.0 99.00\n").encode())
        if url.endswith("/realtime2/00003.txt"):
            return Resp(content=NDBC_REALTIME.encode())
    calls = http(handler)
    recs = observed.fetch_ndbc("00003", utc(2025, 12, 30, 11), utc(2025, 12, 30, 14), now=now)
    assert [r["ts"].minute for r in recs] == [0, 40, 50]
    assert not any("historical" in u for u, _ in calls)


def test_fetch_ndbc_failure_returns_none(http):
    http(lambda u, p: requests.ConnectionError("down"))
    assert observed.fetch_ndbc("00003", utc(2024, 6, 15, 8), utc(2024, 6, 15, 12),
                               now=NOW) is None


def test_summarize_buoy():
    recs = observed.parse_ndbc_stdmet(NDBC_HIST)
    out = fetch_env.summarize_buoy(recs, utc(2024, 6, 15, 9, 20), utc(2024, 6, 15, 11))
    assert out["buoy_wave_height_m"] == 1.1                 # 1.0 and 1.2; 99 dropped
    assert out["buoy_dominant_period_s"] == 8.5
    assert out["buoy_water_temp_c"] == 22.5
    assert out["buoy_wind_gust_mps"] == 8.0
    assert out["buoy_wind_direction_deg"] in (0, 359, 1)    # 350 and 10 average to north


# ---------------------------------------------------------------------------
# CO-OPS water temperature (#42)
# ---------------------------------------------------------------------------

def _coops_temps(day="2024-06-15", value=24.0, hours=range(24)):
    return {"metadata": {"id": "x"},
            "data": [{"t": f"{day} {h:02d}:00", "v": f"{value + h * 0.1:.1f}", "f": "0,0,0"}
                     for h in hours]}


NO_DATA = {"error": {"message": "No data was found. This product may not be offered "
                                "at this station at the requested time."}}
WATERTEMP_STATIONS = {"stations": [
    {"id": "0000009", "name": "Far", "lat": 38.0, "lng": -76.3},
    {"id": "0000007", "name": "Near", "lat": 37.05, "lng": -76.3},
    {"id": "0000008", "name": "Nearer", "lat": 37.02, "lng": -76.3},
]}


def test_parse_coops_series_and_error_body():
    rows = observed.parse_coops_series(_coops_temps(hours=[0, 1]))
    assert rows == [(utc(2024, 6, 15, 0), 24.0), (utc(2024, 6, 15, 1), 24.1)]
    assert observed.parse_coops_series(NO_DATA) == []
    bad = {"data": [{"t": "2024-06-15 00:00", "v": ""}]}
    assert observed.parse_coops_series(bad) == []


def test_fetch_coops_water_temp_chunks_long_ranges(http):
    calls = http(lambda u, p: Resp(_coops_temps(hours=[0])))
    observed.fetch_coops_water_temp("0000001", date(2023, 1, 1), date(2024, 6, 30),
                                    local_time=True, today=date(2026, 1, 1))
    ranges = [(p["begin_date"], p["end_date"]) for _, p in calls]
    assert ranges == [("20230101", "20231231"), ("20240101", "20240630")]
    assert {p["time_zone"] for _, p in calls} == {"lst_ldt"}
    assert {p["product"] for _, p in calls} == {"water_temperature"}


def test_nearest_water_temp_stations(http):
    http(lambda u, p: Resp(WATERTEMP_STATIONS) if u.endswith("stations.json") else None)
    near = observed.nearest_water_temp_stations(37.0, -76.3, radius_km=20)
    assert [s.id for s in near] == ["0000008", "0000007"]
    assert [s.id for s in observed.nearest_water_temp_stations(
        37.0, -76.3, exclude=["0000008"], radius_km=200)] == ["0000007", "0000009"]


def test_measured_water_temp_falls_back_to_nearest_sensor(http):
    def handler(url, params):
        if url.endswith("stations.json"):
            return Resp(WATERTEMP_STATIONS)
        if params.get("product") == "water_temperature":
            return Resp(_coops_temps() if params["station"] == "0000007" else NO_DATA)
    calls = http(handler)
    start, end = utc(2024, 6, 15, 10), utc(2024, 6, 15, 12)
    value, source = fetch_env.measured_water_temp("0000001", 37.0, -76.3, start, end,
                                                  date(2026, 1, 1))
    assert source == "coops:0000007"
    assert value == pytest.approx(25.1)                     # 10:00-12:00 (+30 min pad)
    tried = [p["station"] for _, p in calls if p.get("product")]
    assert tried == ["0000001", "0000008", "0000007"]


# ---------------------------------------------------------------------------
# enrich_trip: measured values preferred (#42, #43) and rain_72h (#48)
# ---------------------------------------------------------------------------

def _weather_payload(days=("2024-06-12", "2024-06-13", "2024-06-14", "2024-06-15")):
    times = [f"{d}T{h:02d}:00" for d in days for h in range(24)]
    n = len(times)
    return {"hourly": {
        "time": times, "wind_speed_10m": [3.0] * n, "wind_direction_10m": [180] * n,
        "wind_gusts_10m": [6.0] * n, "temperature_2m": [20.0] * n,
        "pressure_msl": [1015.0] * n, "cloudcover": [50] * n,
        "precipitation": [0.5] * n, "weather_code": [2] * n}}


def _marine_payload(day="2024-06-15"):
    times = [f"{day}T{h:02d}:00" for h in range(24)]
    return {"hourly": {"time": times, "sea_surface_temperature": [20.0] * 24,
                       "wave_height": [0.3] * 24}}


def _trip(db_path, buoy="00003", station="0000001"):
    spot = db.upsert_spot(Spot(name="Example Jetty", lat=37.0, lon=-76.3, type="surf",
                               noaa_tide_station=station, noaa_tide_station_name="Example Harbor",
                               ndbc_buoy=buoy), db_path)
    return db.insert_trip(Trip(trip_date="2024-06-15", start_local="2024-06-15T06:00",
                               end_local="2024-06-15T08:00", tz="America/New_York"),
                          spot_ids=[spot], db_path=db_path)


def _handler(coops=None, ndbc=NDBC_HIST, stations=WATERTEMP_STATIONS):
    def handler(url, params):
        if "marine-api" in url:
            return Resp(_marine_payload())
        if "open-meteo" in url:
            return Resp(_weather_payload())
        if "ndbc.noaa.gov" in url:
            if ndbc is None:
                return Resp({}, 404)
            return Resp(content=gzip.compress(ndbc.encode()))
        if url.endswith("stations.json"):
            return Resp(stations)
        if params.get("product") == "water_temperature":
            return Resp(coops(params["station"]) if coops else NO_DATA)
        if params.get("product") == "predictions":
            return Resp({"predictions": []})
    return handler


def test_enrich_prefers_coops_water_temp_and_buoy_waves(db_path, http):
    tid = _trip(db_path)
    http(_handler(coops=lambda st: _coops_temps() if st == "0000001" else NO_DATA))
    assert fetch_env.enrich_trip(tid, db_path, now=NOW)
    env = db.get_env(tid, db_path)
    assert env["water_temp_c"] == 20.0                      # model value kept
    assert env["observed_water_temp_c"] == pytest.approx(25.1)
    assert env["water_temp_source"] == "coops:0000001"
    assert env["buoy_source"] == "ndbc:00003"
    # Buoy records 10:50 and 11:00 UTC fall in the window (06:00-08:00 EDT +/- 30 min).
    assert env["wave_height_m"] == 0.3 and env["buoy_wave_height_m"] == 1.2
    assert env["buoy_dominant_period_s"] == 9.0 and env["buoy_water_temp_c"] == 23.0
    assert env["wave_height_source"] == "ndbc:00003"
    assert env["rain_72h_mm"] == 36.0                       # 72 h x 0.5 mm

    row = db.log_sheet(db_path)[0]
    assert row["Water Temp"] == pytest.approx(77.2)         # 25.1 C, not the model's 20 C
    assert row["Wave Height"] == pytest.approx(3.9)         # 1.2 m from the buoy
    eff = db.effective_conditions(tid, db_path)
    assert eff["wave_period_s"].value == 9.0
    assert eff["rain_72h_in"].value == pytest.approx(1.42)
    with db.connect(db_path) as conn:
        view = dict(conn.execute("SELECT * FROM trip_conditions WHERE trip_id=?",
                                 (tid,)).fetchone())
    assert {k: v.value for k, v in eff.items()} == {k: view[k] for k in eff}
    assert (view["water_temp_source"], view["wave_height_source"]) == (
        "coops:0000001", "ndbc:00003")


def test_enrich_falls_back_to_buoy_then_model(db_path, http):
    tid = _trip(db_path)
    http(_handler())                                        # no CO-OPS data anywhere
    assert fetch_env.enrich_trip(tid, db_path, now=NOW)
    env = db.get_env(tid, db_path)
    assert (env["observed_water_temp_c"], env["water_temp_source"]) == (23.0, "ndbc:00003")

    tid2 = _trip(db_path, buoy=None, station="0000002")
    # Same spot name: the spot is updated in place, so use a new trip on it.
    http(_handler(ndbc=None))
    assert fetch_env.enrich_trip(tid2, db_path, now=NOW)
    env = db.get_env(tid2, db_path)
    assert env["observed_water_temp_c"] is None
    assert (env["water_temp_source"], env["wave_height_source"]) == ("open-meteo", "open-meteo")
    assert env["buoy_source"] is None


def test_manual_values_still_win_and_report_manual(db_path, http):
    tid = _trip(db_path)
    http(_handler(coops=lambda st: _coops_temps()))
    fetch_env.enrich_trip(tid, db_path, now=NOW)
    with db.connect(db_path) as conn:
        conn.execute("UPDATE trips SET obs_water_temp_f=70, obs_wave_height_ft=2 WHERE id=?",
                     (tid,))
        view = conn.execute("SELECT * FROM trip_conditions WHERE trip_id=?", (tid,)).fetchone()
    assert (view["water_temp_f"], view["water_temp_source"]) == (70, "manual")
    assert (view["wave_height_ft"], view["wave_height_source"]) == (2, "manual")


def test_refresh_keeps_measured_values_when_sources_fail(db_path, http):
    tid = _trip(db_path)
    http(_handler(coops=lambda st: _coops_temps()))
    fetch_env.enrich_trip(tid, db_path, now=NOW)
    observed._YEAR_RECORDS.clear()
    httpcache.CACHE_DIR_OVERRIDE = httpcache.cache_dir().parent / "empty-cache"
    http(lambda u, p: requests.ConnectionError("offline"))
    assert fetch_env.enrich_trip(tid, db_path, now=NOW)
    env = db.get_env(tid, db_path)
    assert env["water_temp_source"] == "coops:0000001"
    assert env["buoy_wave_height_m"] == 1.2 and env["wave_height_source"] == "ndbc:00003"
    assert env["rain_72h_mm"] == 36.0


def test_rain_before_needs_most_hours():
    data = _weather_payload()
    start = utc(2024, 6, 15, 10)
    assert fetch_env.rain_before(data, start) == 36.0
    data["hourly"]["precipitation"][60:70] = [None] * 10   # 10 missing hours in the window
    assert fetch_env.rain_before(data, start) is None
    assert fetch_env.rain_before({"hourly": {}}, start) is None


def test_trip_buoy_uses_nearest_spot_for_gps_trips(db_path):
    db.upsert_spot(Spot(name="Buoy Spot", lat=37.0, lon=-76.3, ndbc_buoy="00003"), db_path)
    tid = db.insert_trip(Trip(trip_date="2024-06-15", lat=37.01, lon=-76.3), db_path=db_path)
    assert fetch_env.trip_buoy(tid, 37.01, -76.3, db_path) == "00003"
    assert fetch_env.trip_buoy(tid, 40.0, -70.0, db_path) is None


# ---------------------------------------------------------------------------
# USGS discharge (#49)
# ---------------------------------------------------------------------------

def _ogc_page(items, next_href=None):
    links = [{"rel": "self", "href": "x"}]
    if next_href:
        links.append({"rel": "next", "href": next_href})
    return {"type": "FeatureCollection", "links": links, "features": [
        {"properties": {"time": d, "value": str(v), "approval_status": "Approved"}}
        for d, v in items]}


def test_usgs_ogc_with_pagination(http):
    def handler(url, params):
        if url == observed.USGS_OGC_DAILY_URL:
            assert params["monitoring_location_id"] == "USGS-00000004"
            assert (params["parameter_code"], params["statistic_id"]) == ("00060", "00003")
            assert params["time"] == "2024-06-01/2024-06-03"
            return Resp(_ogc_page([("2024-06-01", 100), ("2024-06-02", 110)],
                                  "https://api.waterdata.usgs.gov/next-page"))
        if url.endswith("next-page"):
            return Resp(_ogc_page([("2024-06-03", 120)]))
    calls = http(handler)
    out = observed.fetch_usgs_discharge("USGS-00000004", date(2024, 6, 1), date(2024, 6, 3),
                                        today=date(2026, 1, 1))
    assert out == {"2024-06-01": (100.0, "Approved"), "2024-06-02": (110.0, "Approved"),
                   "2024-06-03": (120.0, "Approved")}
    assert len(calls) == 2


def test_usgs_falls_back_to_legacy_endpoint(http):
    legacy = {"value": {"timeSeries": [{"values": [{"value": [
        {"value": "250", "qualifiers": ["P"], "dateTime": "2024-06-01T00:00:00.000"},
        {"value": "-999999", "qualifiers": ["P"], "dateTime": "2024-06-02T00:00:00.000"}]}]}]}}

    def handler(url, params):
        if url == observed.USGS_OGC_DAILY_URL:
            return Resp({}, 503)
        if url == observed.USGS_LEGACY_DV_URL:
            return Resp(legacy)
    http(handler)
    assert observed.fetch_usgs_discharge("00000004", date(2024, 6, 1), date(2024, 6, 2),
                                         today=date(2026, 1, 1)) == {
        "2024-06-01": (250.0, "Provisional")}


# ---------------------------------------------------------------------------
# Daily conditions (#47, #48)
# ---------------------------------------------------------------------------

def _daily_weather(start: date, end: date, precip=2.0):
    days = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
    n = len(days)
    return {"daily": {
        "time": days, "temperature_2m_mean": [15.0] * n, "temperature_2m_min": [10.0] * n,
        "temperature_2m_max": [20.0] * n, "precipitation_sum": [precip] * n,
        "wind_speed_10m_mean": [4.0] * n, "wind_gusts_10m_max": [9.0] * n,
        "wind_direction_10m_dominant": [359.6] * n, "pressure_msl_mean": [1012.0] * n}}


def _spots(db_path):
    db.upsert_spot(Spot(name="Example Jetty", lat=37.0, lon=-76.3, noaa_tide_station="0000001",
                        ndbc_buoy="00003", usgs_gauge="00000004"), db_path)
    db.upsert_spot(Spot(name="Example Inlet", lat=37.2, lon=-76.5,
                        noaa_tide_station="0000001"), db_path)
    db.upsert_spot(Spot(name="Sample Creek", lat=38.0, lon=-77.0), db_path)
    db.upsert_spot(Spot(name="No Coords", usgs_gauge=" 00000004 "), db_path)


def test_areas_group_spots_by_tide_station(db_path):
    _spots(db_path)
    got = {a.key: a for a in daily.areas(db_path)}
    creek = db.find_spot("Sample Creek", db_path)
    assert set(got) == {"station:0000001", f"spot:{creek.id}"}
    a = got["station:0000001"]
    assert (a.lat, a.lon, a.station, a.buoy, a.tz) == (
        37.1, -76.4, "0000001", "00003", "America/New_York")
    assert len(a.spot_ids) == 2
    assert daily.gauges(db_path) == ["00000004"]


def test_rain_72h_daily():
    precip = {"2024-06-01": 1.0, "2024-06-02": 2.0, "2024-06-03": 4.0, "2024-06-04": 50.0}
    assert daily.rain_72h(precip, date(2024, 6, 4)) == 7.0   # the 3 days before, not the day
    assert daily.rain_72h(precip, date(2024, 6, 3)) is None


def test_fetch_daily_weather_splits_archive_and_recent(http):
    today = date(2026, 1, 10)

    def handler(url, params):
        a, b = date.fromisoformat(params["start_date"]), date.fromisoformat(params["end_date"])
        return Resp(_daily_weather(a, b))
    calls = http(handler)
    out = daily.fetch_daily_weather(37.0, -76.3, date(2025, 12, 20), date(2026, 1, 9),
                                    "America/New_York", today)
    assert [(u, p["start_date"], p["end_date"]) for u, p in calls] == [
        (fetch_env.ARCHIVE_URL, "2025-12-20", "2026-01-03"),
        (fetch_env.HISTORICAL_FORECAST_URL, "2026-01-04", "2026-01-09")]
    assert calls[0][1]["timezone"] == "America/New_York"
    assert len(out) == 21 and out["2026-01-09"]["wind_direction_deg"] == 0


def test_daily_run_backfill_then_incremental(db_path, http):
    _spots(db_path)
    now = utc(2024, 6, 11, 12)

    def handler(url, params):
        if "marine-api" in url:
            return Resp({"hourly": {"time": [], "sea_surface_temperature": []}})
        if "open-meteo" in url:
            return Resp(_daily_weather(date.fromisoformat(params["start_date"]),
                                       date.fromisoformat(params["end_date"])))
        if url.endswith("stations.json"):
            return Resp({"stations": []})
        if params.get("product") == "water_temperature":
            if params["station"] != "0000001":
                return Resp(NO_DATA)
            assert params["time_zone"] == "lst_ldt"
            data = _coops_temps("2024-06-08")["data"] + _coops_temps("2024-06-09")["data"]
            return Resp({"data": data})
        if "ndbc.noaa.gov" in url:
            return Resp({}, 404)
        if url == observed.USGS_OGC_DAILY_URL:
            return Resp(_ogc_page([("2024-06-09", 300), ("2024-06-10", 320)]))
    calls = http(handler)

    summary = daily.run(backfill=True, since=date(2024, 6, 8), now=now, db_path=db_path)
    assert summary["areas"]["station:0000001"] == 3          # 06-08 .. 06-10 (yesterday)
    assert summary["gauges"] == {"00000004": 2}
    rows = {r.date: r for r in db.get_daily_conditions("station:0000001", db_path=db_path)}
    assert rows["2024-06-08"].water_temp_c == pytest.approx(25.15)
    assert rows["2024-06-08"].water_temp_source == "coops:0000001"
    assert rows["2024-06-10"].water_temp_c is None           # no reading that day
    assert rows["2024-06-10"].water_temp_source is None
    assert rows["2024-06-10"].rain_72h_mm == 6.0
    assert rows["2024-06-10"].air_temp_c == 15.0
    # Weather for rain_72h starts three days early.
    om = [p for u, p in calls if "open-meteo" in u and "daily" in p]
    assert om[0]["start_date"] == "2024-06-05"

    with db.connect(db_path) as conn:
        view = conn.execute("SELECT spot, date, water_temp_c, discharge_cfs FROM "
                            "spot_daily_conditions WHERE date='2024-06-09' "
                            "AND spot LIKE 'Example%' ORDER BY spot").fetchall()
    assert [tuple(r) for r in view] == [("Example Inlet", "2024-06-09", 25.15, None),
                                        ("Example Jetty", "2024-06-09", 25.15, 300.0)]

    # Incremental: resumes LOOKBACK_DAYS before the last stored day; a failed
    # water-temperature fetch does not wipe stored values.
    calls.clear()
    http(lambda u, p: (Resp(NO_DATA) if p.get("product") else handler(u, p)))
    daily.run(now=now + timedelta(days=1), db_path=db_path)
    om = [p for u, p in calls if "open-meteo" in u and "daily" in p]
    assert om and om[0]["start_date"] == str(date(2024, 6, 10) - timedelta(days=13))
    rows = {r.date: r for r in db.get_daily_conditions("station:0000001", db_path=db_path)}
    assert rows["2024-06-08"].water_temp_source == "coops:0000001"
    assert "2024-06-11" in rows


def test_daily_water_temp_falls_back_to_buoy_and_model(http):
    area = daily.Area(key="station:0000001", lat=37.0, lon=-76.3, tz="UTC",
                      station="0000001", buoy="00003")
    hist = NDBC_HEADER + "".join(
        f"2024 06 15 {h:02d} 00 180  4.0  6.0  1.00  8.00  5.00 100 1015.0  20.0  21.0"
        f"  15.0 99.0 99.00\n" for h in range(24))

    def handler(url, params):
        if url.endswith("stations.json"):
            return Resp({"stations": []})
        if params.get("product") == "water_temperature":
            return Resp(NO_DATA)
        if "historical/stdmet/00003h2024" in url:
            return Resp(content=gzip.compress(hist.encode()))
        if "marine-api" in url:
            times = [f"2024-06-16T{h:02d}:00" for h in range(24)]
            return Resp({"hourly": {"time": times, "sea_surface_temperature": [19.0] * 24}})
    http(handler)
    out = daily.daily_water_temp(area, date(2024, 6, 15), date(2024, 6, 17), date(2026, 1, 1))
    assert out == {"2024-06-15": (21.0, "ndbc:00003"), "2024-06-16": (19.0, "open-meteo")}


def test_upsert_daily_keeps_values_on_null_refetch(db_path):
    db.upsert_daily_conditions([DailyConditions(area_key="spot:1", date="2024-06-01",
                                                water_temp_c=20.0, water_temp_source="coops:1",
                                                air_temp_c=15.0)], db_path)
    db.upsert_daily_conditions([DailyConditions(area_key="spot:1", date="2024-06-01",
                                                air_temp_c=16.0)], db_path)
    row = db.get_daily_conditions("spot:1", db_path=db_path)[0]
    assert (row.water_temp_c, row.water_temp_source, row.air_temp_c) == (20.0, "coops:1", 16.0)
    assert db.last_daily_date("spot:1", db_path) == "2024-06-01"


def test_cli_daily(db_path, monkeypatch, capsys):
    import cli

    seen = {}
    monkeypatch.setattr(daily, "run", lambda **kw: seen.update(kw) or {
        "areas": {"a": 3}, "gauges": {}})
    cli.cmd_daily(argparse.Namespace(backfill=True, since=None, until=None))
    assert "No spots" in capsys.readouterr().out and not seen
    _spots(db_path)
    cli.cmd_daily(argparse.Namespace(backfill=True, since=date(2024, 1, 1), until=None))
    assert seen == {"backfill": True, "since": date(2024, 1, 1), "until": None}
    assert "3 area-day row(s)" in capsys.readouterr().out
    with pytest.raises(argparse.ArgumentTypeError):
        cli._iso_date_arg("2024-13-01")


# ---------------------------------------------------------------------------
# Migration 0007 and config
# ---------------------------------------------------------------------------

def test_migration_0007_from_v6(tmp_path, monkeypatch):
    path = tmp_path / "v6.db"
    v6_dir = tmp_path / "v6_migrations"
    v6_dir.mkdir()
    for version, p in db.list_migrations():
        if version <= 6:
            (v6_dir / p.name).write_text(p.read_text())
    real_dir = db.MIGRATIONS_DIR
    monkeypatch.setattr(db, "MIGRATIONS_DIR", v6_dir)
    assert db.migrate(path) == (0, 6)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO trips (id, trip_date) VALUES (1, '2024-06-15')")
    conn.execute("INSERT INTO environmental_data (trip_id, water_temp_c, wave_height_m) "
                 "VALUES (1, 20.0, 0.5)")
    conn.commit()
    conn.close()

    monkeypatch.setattr(db, "MIGRATIONS_DIR", real_dir)
    assert db.migrate(path)[0] == 6
    with db.connect(path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(environmental_data)")}
        assert {"observed_water_temp_c", "water_temp_source", "buoy_source",
                "buoy_wave_height_m", "buoy_dominant_period_s", "buoy_water_temp_c",
                "buoy_wind_speed_mps", "buoy_wind_gust_mps", "buoy_wind_direction_deg",
                "wave_height_source", "rain_72h_mm"} <= cols
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        assert {"daily_conditions", "river_discharge", "spot_daily_conditions"} <= tables
    # Old model-only rows still show through the views.
    row = db.log_sheet(path)[0]
    assert row["Water Temp"] == 68.0 and row["Wave Height"] == pytest.approx(1.6)


def test_enrichment_env_model_has_new_columns(db_path):
    tid = db.insert_trip(Trip(trip_date="2024-06-15"), db_path=db_path)
    db.upsert_env(EnvironmentalData(trip_id=tid, observed_water_temp_c=18.0,
                                    water_temp_source="ndbc:00003", rain_72h_mm=3.0), db_path)
    env = db.get_env(tid, db_path)
    assert (env["observed_water_temp_c"], env["rain_72h_mm"]) == (18.0, 3.0)


def test_config_new_settings():
    from config import Settings

    s = Settings.from_env({})
    assert (s.water_temp_radius_km, s.daily_since, s.usgs_api_key) == (40.0, "2018-01-01", None)
    s = Settings.from_env({"WATER_TEMP_RADIUS_KM": "15", "DAILY_SINCE": "2020-03-01",
                           "USGS_API_KEY": "k"})
    assert (s.water_temp_radius_km, s.daily_since, s.usgs_api_key) == (15.0, "2020-03-01", "k")
    with pytest.raises(ValueError):
        Settings.from_env({"DAILY_SINCE": "March"})
