"""
Central configuration for the fishing log pipeline.

Settings come from environment variables, optionally set in ``<repo>/.env``
(gitignored; see ``.env.example``). This module is the single typed access
point: code reads ``config.X`` and never ``os.environ`` directly.

Personal data (spots, NOAA stations, aliases) does not belong here: it lives in
``$FISHING_LOG_DATA_DIR/spots.json`` and is loaded with ``fishing-log spots load``.
"""

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Mapping, Optional

from dotenv import load_dotenv

BASE_DIR = Path(__file__).parent

# Load secrets and settings from <repo>/.env (gitignored). Variables already set
# in the real environment win, so tests and one-off overrides still work.
load_dotenv(BASE_DIR / ".env", override=False)

TEMP_UNITS = ("C", "F")
SPEED_UNITS = ("mps", "mph", "knots")
LENGTH_UNITS = ("cm", "in")
WEIGHT_UNITS = ("kg", "lb")


def _get(env: Mapping[str, str], name: str) -> Optional[str]:
    """Value of ``name`` with surrounding whitespace removed; blank means unset."""
    value = (env.get(name) or "").strip()
    return value or None


def _choice(env: Mapping[str, str], name: str, default: str,
            allowed: tuple[str, ...]) -> str:
    value = _get(env, name)
    if value is None:
        return default
    for option in allowed:
        if value.lower() == option.lower():
            return option
    raise ValueError(f"{name}={value!r}: expected one of {', '.join(allowed)}")


def _positive_float(env: Mapping[str, str], name: str, default: float) -> float:
    value = _get(env, name)
    if value is None:
        return default
    try:
        number = float(value)
    except ValueError:
        raise ValueError(f"{name}={value!r}: expected a number") from None
    if number < 0:
        raise ValueError(f"{name}={value!r}: must not be negative")
    return number


def _iso_date(env: Mapping[str, str], name: str, default: str) -> str:
    value = _get(env, name)
    if value is None:
        return default
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ValueError(f"{name}={value!r}: expected a date YYYY-MM-DD") from None


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    # IANA timezone for trips without GPS or spot coordinates.
    default_tz: str
    # NOAA CO-OPS station used when neither the trip's spots nor a nearby spot
    # provide one. None skips tide enrichment for such trips.
    default_noaa_station: Optional[str]
    # A GPS trip is attached to the nearest spot within this distance.
    spot_match_radius_km: float
    # Display units for analysis output only; the database stores SI.
    display_temp_unit: str
    display_speed_unit: str
    display_length_unit: str
    display_weight_unit: str
    # Fall back to CO-OPS water temperature stations within this distance of
    # a trip/area when its own tide station has no water temperature sensor.
    water_temp_radius_km: float = 40.0
    # First day `fishing-log daily --backfill` fetches (YYYY-MM-DD).
    daily_since: str = "2018-01-01"
    # Optional api.data.gov key for the USGS Water Data API (higher rate limit).
    usgs_api_key: Optional[str] = None
    # A FIT activity is attached to an existing trip whose time window,
    # widened by this many minutes on each side, overlaps the activity.
    fit_match_tolerance_min: float = 60.0

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Settings":
        env = os.environ if env is None else env
        data_dir = _get(env, "FISHING_LOG_DATA_DIR")
        return cls(
            data_dir=Path(data_dir).expanduser() if data_dir else BASE_DIR / "data",
            # FISHING_LOG_TZ is the older name used by the trip parser.
            default_tz=(_get(env, "DEFAULT_TZ") or _get(env, "FISHING_LOG_TZ")
                        or "America/New_York"),
            default_noaa_station=_get(env, "DEFAULT_NOAA_STATION"),
            spot_match_radius_km=_positive_float(env, "SPOT_MATCH_RADIUS_KM", 10.0),
            display_temp_unit=_choice(env, "DISPLAY_TEMP_UNIT", "F", TEMP_UNITS),
            display_speed_unit=_choice(env, "DISPLAY_SPEED_UNIT", "mph", SPEED_UNITS),
            display_length_unit=_choice(env, "DISPLAY_LENGTH_UNIT", "in", LENGTH_UNITS),
            display_weight_unit=_choice(env, "DISPLAY_WEIGHT_UNIT", "lb", WEIGHT_UNITS),
            water_temp_radius_km=_positive_float(env, "WATER_TEMP_RADIUS_KM", 40.0),
            daily_since=_iso_date(env, "DAILY_SINCE", "2018-01-01"),
            usgs_api_key=_get(env, "USGS_API_KEY"),
            fit_match_tolerance_min=_positive_float(env, "FIT_MATCH_TOLERANCE_MIN", 60.0),
        )


settings = Settings.from_env()

# Module-level names kept for existing ``config.X`` callers.
DATA_DIR = settings.data_dir
FITS_DIR = DATA_DIR / "fits"
DB_PATH = DATA_DIR / "fishing_log.db"
REPORTS_DIR = BASE_DIR / "reports"

DEFAULT_TZ = settings.default_tz
DEFAULT_NOAA_STATION = settings.default_noaa_station
SPOT_MATCH_RADIUS_KM = settings.spot_match_radius_km

DISPLAY_TEMP_UNIT = settings.display_temp_unit
DISPLAY_SPEED_UNIT = settings.display_speed_unit
DISPLAY_LENGTH_UNIT = settings.display_length_unit
DISPLAY_WEIGHT_UNIT = settings.display_weight_unit

WATER_TEMP_RADIUS_KM = settings.water_temp_radius_km
DAILY_SINCE = settings.daily_since
USGS_API_KEY = settings.usgs_api_key
FIT_MATCH_TOLERANCE_MIN = settings.fit_match_tolerance_min
