"""Dataclasses representing core domain objects (schema v2)."""

from dataclasses import dataclass, field
from typing import Optional

TRIP_TYPES = ("surf", "boat")
TRIP_SOURCES = ("sms", "telegram", "xlsx", "garmin", "manual")
SPOT_TYPES = ("surf", "boat", "both")
CONFIDENCE_LEVELS = ("high", "medium", "low")
OBSERVERS = ("me", "other", "report")


@dataclass
class Spot:
    name: str
    aliases: list[str] = field(default_factory=list)
    lat: Optional[float] = None
    lon: Optional[float] = None
    type: Optional[str] = None                  # surf | boat | both
    region: Optional[str] = None
    noaa_tide_station: Optional[str] = None
    noaa_tide_station_name: Optional[str] = None
    ndbc_buoy: Optional[str] = None
    usgs_gauge: Optional[str] = None
    confidence: Optional[str] = None            # high | medium | low
    notes: Optional[str] = None
    id: Optional[int] = None


@dataclass
class Trip:
    trip_date: str                              # "YYYY-MM-DD" (local)
    start_time: Optional[str] = None            # ISO 8601 UTC
    end_time: Optional[str] = None              # ISO 8601 UTC
    lat: Optional[float] = None                 # GPS optional in v2
    lon: Optional[float] = None
    start_local: Optional[str] = None           # ISO 8601 local (offset added on insert)
    end_local: Optional[str] = None
    tz: Optional[str] = None                    # IANA timezone name
    duration_hours: Optional[float] = None
    location_name: Optional[str] = None
    trip_type: Optional[str] = None             # surf | boat
    season: Optional[str] = None                # override; log_sheet derives otherwise
    water_body: str = "saltwater"
    bait_present: Optional[bool] = None
    bait_type: Optional[str] = None
    water_clarity: Optional[str] = None
    notes: Optional[str] = None
    comments: Optional[str] = None
    raw_text: Optional[str] = None
    source: Optional[str] = None                # sms | telegram | xlsx | garmin | manual
    fit_file_path: Optional[str] = None
    noaa_station_id: Optional[str] = None
    # Observed conditions (sheet units); observed wins over API values.
    obs_condition: Optional[str] = None
    obs_wind_dir: Optional[str] = None
    obs_wind_speed_mph: Optional[float] = None
    obs_wind_gust_mph: Optional[float] = None
    obs_wave_height_ft: Optional[float] = None
    obs_sea_state: Optional[str] = None
    obs_tide: Optional[str] = None
    obs_high_tide_time: Optional[str] = None
    obs_high_tide_location: Optional[str] = None
    obs_barometer_inhg: Optional[float] = None
    obs_water_temp_f: Optional[float] = None
    obs_air_temp_f: Optional[float] = None
    obs_moon_illumination_pct: Optional[float] = None   # migration 0005
    obs_moon_phase: Optional[str] = None                # e.g. 'waxing gibbous'
    # Importer bookkeeping (migration 0005)
    source_key: Optional[str] = None            # stable source-row identity
    import_flags: Optional[str] = None          # JSON list of repairs/ambiguities
    # FIT matching (migration 0009)
    fit_activity_key: Optional[str] = None      # FIT activity identity (path-independent)
    fit_filled: Optional[str] = None            # JSON list of fields a FIT filled on an existing trip
    id: Optional[int] = None


@dataclass
class Observation:
    """A catch (mine or someone else's) or a fishing report."""
    trip_id: Optional[int] = None
    who: str = "me"                             # me | other | report
    species: Optional[str] = None
    qty: int = 1
    max_weight_lb: Optional[float] = None
    max_length_in: Optional[float] = None
    lure: Optional[str] = None
    lure_oz: Optional[float] = None             # lure weight in oz, as in the sheet
    kept: Optional[int] = None
    observed_at: Optional[str] = None           # ISO 8601 UTC; None = time unknown
    tide_stage: Optional[str] = None
    spot_id: Optional[int] = None
    notes: Optional[str] = None
    id: Optional[int] = None


@dataclass
class Tip:
    text: str
    spot_id: Optional[int] = None
    season: Optional[str] = None
    conditions: Optional[dict] = None           # stored as JSON
    source: Optional[str] = None
    id: Optional[int] = None


@dataclass
class EnvironmentalData:
    trip_id: int
    # Open-Meteo Weather
    wind_speed_mps: Optional[float] = None
    wind_direction_deg: Optional[int] = None
    wind_cardinal: Optional[str] = None
    air_temp_c: Optional[float] = None
    cloudcover_pct: Optional[int] = None
    precipitation_mm: Optional[float] = None
    pressure_msl_hpa: Optional[float] = None
    pressure_3h_before: Optional[float] = None
    pressure_trend: Optional[str] = None
    # Open-Meteo Marine
    water_temp_c: Optional[float] = None
    wave_height_m: Optional[float] = None
    # NOAA CO-OPS Tides
    tide_station_id: Optional[str] = None
    tide_phase: Optional[str] = None
    mins_to_next_high: Optional[int] = None
    mins_to_next_low: Optional[int] = None
    tide_type: Optional[str] = None
    # Local astronomy (ephem)
    sunrise_utc: Optional[str] = None
    sunset_utc: Optional[str] = None
    solar_noon_utc: Optional[str] = None
    trip_sun_phase: Optional[str] = None
    # Composite
    weather_category: Optional[str] = None
    # v2 additions
    wind_gust_mps: Optional[float] = None       # max gust over the trip window
    moon_illumination_pct: Optional[float] = None
    high_tide_utc: Optional[str] = None         # high nearest the trip midpoint
    # v4 additions (migrations/0004_enrichment.sql)
    weather_code: Optional[int] = None          # most severe WMO code in the window
    weather_condition: Optional[str] = None     # readable label for weather_code
    tide_stage: Optional[str] = None            # incoming | slack high | outgoing | slack low (midpoint)
    tide_stage_start: Optional[str] = None
    tide_stage_end: Optional[str] = None
    hours_from_high: Optional[float] = None     # signed hours from nearest high (midpoint)
    hours_from_high_start: Optional[float] = None
    hours_from_high_end: Optional[float] = None
    high_tides_utc: Optional[str] = None        # JSON list: highs on the trip's local date
    tide_station_name: Optional[str] = None
    moon_phase_name: Optional[str] = None
    season: Optional[str] = None
    # v7 additions (migrations/0007_observed_daily.sql): measured values next
    # to the model values above; *_source says which one is preferred.
    observed_water_temp_c: Optional[float] = None    # CO-OPS station or NDBC buoy
    water_temp_source: Optional[str] = None     # coops:<id> | ndbc:<id> | open-meteo
    buoy_source: Optional[str] = None           # ndbc:<id>
    buoy_wave_height_m: Optional[float] = None
    buoy_dominant_period_s: Optional[float] = None
    buoy_water_temp_c: Optional[float] = None
    buoy_wind_speed_mps: Optional[float] = None
    buoy_wind_gust_mps: Optional[float] = None
    buoy_wind_direction_deg: Optional[int] = None
    wave_height_source: Optional[str] = None    # ndbc:<id> | open-meteo
    rain_72h_mm: Optional[float] = None         # precipitation in the 72 h before start
    id: Optional[int] = None


@dataclass
class DailyConditions:
    """One day of conditions for an area (spots sharing a tide station)."""
    area_key: str                               # station:<id> | spot:<id>
    date: str                                   # YYYY-MM-DD, local
    lat: Optional[float] = None
    lon: Optional[float] = None
    water_temp_c: Optional[float] = None
    water_temp_source: Optional[str] = None
    air_temp_c: Optional[float] = None
    air_temp_min_c: Optional[float] = None
    air_temp_max_c: Optional[float] = None
    wind_speed_mps: Optional[float] = None
    wind_gust_max_mps: Optional[float] = None
    wind_direction_deg: Optional[int] = None
    pressure_msl_hpa: Optional[float] = None
    precipitation_mm: Optional[float] = None
    rain_72h_mm: Optional[float] = None


@dataclass
class ConditionSnapshot:
    """One hour of weather/marine conditions during a trip (SI units, UTC)."""
    trip_id: int
    ts: str                                     # ISO 8601 UTC, on the hour
    wind_speed_mps: Optional[float] = None
    wind_direction_deg: Optional[int] = None
    wind_gust_mps: Optional[float] = None
    air_temp_c: Optional[float] = None
    pressure_msl_hpa: Optional[float] = None
    cloudcover_pct: Optional[int] = None
    precipitation_mm: Optional[float] = None
    weather_code: Optional[int] = None
    wave_height_m: Optional[float] = None
    water_temp_c: Optional[float] = None
    id: Optional[int] = None
