"""
Pure functions for deriving environmental metrics.
No I/O — all inputs are plain Python values.
"""

import math
from datetime import date, datetime, timedelta, timezone
from typing import NamedTuple, Optional
from zoneinfo import ZoneInfo


def _utc(dt: datetime) -> datetime:
    """Naive datetimes are taken as UTC; aware ones are converted to UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def pressure_trend(pressure_now: float, pressure_3h_before: float) -> str:
    """Return 'rising', 'falling', or 'stable' based on hPa delta."""
    delta = pressure_now - pressure_3h_before
    if delta > 1.0:
        return "rising"
    if delta < -1.0:
        return "falling"
    return "stable"


def weather_category(max_cloudcover_pct: float, total_precip_mm: float) -> str:
    if total_precip_mm > 0.5:
        return "rain"
    if max_cloudcover_pct >= 80:
        return "overcast"
    if max_cloudcover_pct >= 40:
        return "partly_cloudy"
    return "sunny"


def tide_phase(
    high_low_events: list[dict],
    trip_midpoint: datetime,
) -> tuple[str, Optional[int], Optional[int]]:
    """
    Determine tide phase and time to next events.

    Parameters
    ----------
    high_low_events : list of {"time": datetime (UTC), "type": "H"|"L", "height_m": float}
    trip_midpoint   : UTC datetime

    Returns
    -------
    (phase, mins_to_next_high, mins_to_next_low)
    phase is "rising" | "falling"
    """
    if not high_low_events:
        return ("rising", None, None)

    trip_midpoint = _utc(trip_midpoint)
    # Normalise to UTC *before* sorting: naive and aware datetimes don't compare.
    events = _sorted_events(high_low_events)

    # Last event before midpoint
    past = [e for e in events if e["time"] <= trip_midpoint]
    future = [e for e in events if e["time"] > trip_midpoint]

    phase = "rising"
    if past:
        last = past[-1]
        phase = "rising" if last["type"] == "L" else "falling"

    next_high = next((e for e in future if e["type"] == "H"), None)
    next_low = next((e for e in future if e["type"] == "L"), None)

    mins_high = int((next_high["time"] - trip_midpoint).total_seconds() / 60) if next_high else None
    mins_low = int((next_low["time"] - trip_midpoint).total_seconds() / 60) if next_low else None

    return (phase, mins_high, mins_low)


def tide_type(trip_date: datetime) -> str:
    """
    Return 'spring' or 'neap' based on lunar phase.
    Spring = within 2 days of new or full moon.
    Requires 'ephem' package.
    """
    try:
        import ephem  # type: ignore
        d = ephem.Date(trip_date.strftime("%Y/%m/%d"))
        prev_new = ephem.previous_new_moon(d)
        next_new = ephem.next_new_moon(d)
        prev_full = ephem.previous_full_moon(d)
        next_full = ephem.next_full_moon(d)

        def days_from(moon_date: ephem.Date) -> float:
            return abs(float(d) - float(moon_date))

        nearest = min(
            days_from(prev_new),
            days_from(next_new),
            days_from(prev_full),
            days_from(next_full),
        )
        return "spring" if nearest <= 2 else "neap"
    except ImportError:
        return "neap"  # safe default if ephem not installed


def sun_phase(
    sunrise: datetime,
    sunset: datetime,
    solar_noon: datetime,
    trip_midpoint: datetime,
) -> str:
    """Return sun phase label for the trip midpoint.

    pre-dawn | dawn (sunrise +/- 30 min) | morning (until solar noon) |
    afternoon | dusk (sunset - 2 h to sunset + 30 min) | night
    """
    sr = _utc(sunrise)
    ss = _utc(sunset)
    sn = _utc(solar_noon)
    mp = _utc(trip_midpoint)

    if mp < sr - timedelta(minutes=30):
        return "pre-dawn"
    if mp < sr + timedelta(minutes=30):
        return "dawn"
    if mp < sn:
        return "morning"
    if mp < ss - timedelta(hours=2):
        return "afternoon"
    if mp < ss + timedelta(minutes=30):
        return "dusk"
    return "night"


def wind_cardinal(degrees: float) -> str:
    """Convert wind direction degrees to 8-point cardinal string."""
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    # Round half up (sector boundaries go clockwise); round() would use
    # banker's rounding and send 22.5 to N but 67.5 to E.
    idx = math.floor(degrees / 45 + 0.5) % 8
    return dirs[idx]


def circular_mean_deg(degrees: list) -> Optional[float]:
    """Mean direction in [0, 360) via unit vectors (350 and 10 average to 0,
    not 180). None if there are no values or they cancel out."""
    vals = [math.radians(d) for d in degrees if d is not None]
    if not vals:
        return None
    x = sum(math.cos(v) for v in vals)
    y = sum(math.sin(v) for v in vals)
    if math.hypot(x, y) < 1e-9 * len(vals):
        return None
    return math.degrees(math.atan2(y, x)) % 360


def get_timezone(lat: float, lon: float) -> str:
    """Return IANA timezone string for GPS coordinates. Requires timezonefinder."""
    try:
        from timezonefinder import TimezoneFinder  # type: ignore
        tf = TimezoneFinder()
        tz = tf.timezone_at(lat=lat, lng=lon)
        return tz or "UTC"
    except ImportError:
        return "UTC"


# ---------------------------------------------------------------------------
# Tide stage (incoming / slack high / outgoing / slack low)
# ---------------------------------------------------------------------------

# Within this long of a predicted high or low the tide counts as slack.
SLACK_WINDOW = timedelta(minutes=30)

TIDE_STAGES = ("incoming", "slack high", "outgoing", "slack low")


class TideStage(NamedTuple):
    stage: Optional[str]                # one of TIDE_STAGES, or None
    hours_from_high: Optional[float]    # signed: negative before the high, positive after


def _sorted_events(events: list[dict]) -> list[dict]:
    return sorted(({**e, "time": _utc(e["time"])} for e in events), key=lambda e: e["time"])


def nearest_event(events: list[dict], at: datetime, kind: Optional[str] = None
                  ) -> Optional[dict]:
    """The H/L event (optionally only kind "H" or "L") closest in time to ``at``."""
    at = _utc(at)
    pool = [e for e in _sorted_events(events) if kind is None or e["type"] == kind]
    return min(pool, key=lambda e: abs(e["time"] - at), default=None)


def tide_stage(events: list[dict], at: datetime,
               slack_window: timedelta = SLACK_WINDOW) -> TideStage:
    """Tide stage at ``at`` from NOAA high/low predictions.

    - within ``slack_window`` (inclusive) of a high/low: "slack high"/"slack low"
    - after a low (or before a high when no earlier event is known): "incoming"
    - after a high (or before a low): "outgoing"

    ``hours_from_high`` is ``at`` minus the nearest high in hours (negative
    before it, positive after), rounded to 0.01 h. Both are None without data.
    """
    if not events:
        return TideStage(None, None)
    at = _utc(at)
    evs = _sorted_events(events)

    nearest = nearest_event(evs, at)
    if abs(nearest["time"] - at) <= slack_window:
        stage = "slack high" if nearest["type"] == "H" else "slack low"
    else:
        past = [e for e in evs if e["time"] <= at]
        if past:
            stage = "incoming" if past[-1]["type"] == "L" else "outgoing"
        else:
            stage = "incoming" if evs[0]["type"] == "H" else "outgoing"

    high = nearest_event(evs, at, "H")
    hours = round((at - high["time"]).total_seconds() / 3600, 2) if high else None
    return TideStage(stage, hours)


# ---------------------------------------------------------------------------
# Weather condition from WMO weather codes (Open-Meteo `weather_code`)
# ---------------------------------------------------------------------------

WMO_CONDITIONS: dict[int, str] = {
    0: "Clear",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Freezing fog",
    51: "Light drizzle",
    53: "Drizzle",
    55: "Heavy drizzle",
    56: "Light freezing drizzle",
    57: "Freezing drizzle",
    61: "Light rain",
    63: "Rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Freezing rain",
    71: "Light snow",
    73: "Snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Light showers",
    81: "Showers",
    82: "Heavy showers",
    85: "Light snow showers",
    86: "Snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with hail",
    99: "Thunderstorm with heavy hail",
}


def weather_condition(code: Optional[float]) -> Optional[str]:
    """Readable condition for a WMO weather code (None if unknown)."""
    if code is None:
        return None
    return WMO_CONDITIONS.get(int(code))


def dominant_weather_code(codes: list) -> Optional[int]:
    """The trip's representative code: the most severe one seen (WMO codes
    increase with severity; Open-Meteo's daily code uses the same rule)."""
    vals = [int(c) for c in codes if c is not None]
    return max(vals) if vals else None


# ---------------------------------------------------------------------------
# Local astronomy (ephem): sun times, moon, season
# ---------------------------------------------------------------------------

# Standard sunrise/sunset definition (upper limb at -0:34 with refraction
# folded in), which is what NOAA and sunrise-sunset.org report.
_SUN_HORIZON = "-0:34"


def sun_times(lat: float, lon: float, local_date: date, tz: str) -> dict:
    """Sunrise, solar noon and sunset (UTC datetimes) for a local calendar day.

    Keys: sunrise, solar_noon, sunset. A value is None when the sun doesn't
    rise or set that day (polar day/night).
    """
    import ephem  # type: ignore

    midnight = datetime.combine(local_date, datetime.min.time(), ZoneInfo(tz))
    obs = ephem.Observer()
    obs.lat, obs.lon = str(lat), str(lon)
    obs.pressure = 0
    obs.horizon = _SUN_HORIZON
    obs.date = ephem.Date(midnight.astimezone(timezone.utc).replace(tzinfo=None))
    sun = ephem.Sun()

    def _event(fn) -> Optional[datetime]:
        try:
            return fn(sun).datetime().replace(tzinfo=timezone.utc, microsecond=0)
        except (ephem.AlwaysUpError, ephem.NeverUpError):
            return None

    return {
        "sunrise": _event(obs.next_rising),
        "solar_noon": _event(obs.next_transit),
        "sunset": _event(obs.next_setting),
    }


MOON_PHASES = (
    "New Moon", "Waxing Crescent", "First Quarter", "Waxing Gibbous",
    "Full Moon", "Waning Gibbous", "Last Quarter", "Waning Crescent",
)


def moon_info(at: datetime) -> tuple[float, str]:
    """(illumination %, phase name) of the moon at ``at``.

    The name comes from the moon-sun ecliptic elongation split into eight
    45-degree sectors centred on 0 (new), 90 (first quarter), 180 (full), ...
    """
    import ephem  # type: ignore

    d = ephem.Date(_utc(at).replace(tzinfo=None))
    moon, sun = ephem.Moon(d), ephem.Sun(d)
    elongation = math.degrees(ephem.Ecliptic(moon).lon - ephem.Ecliptic(sun).lon) % 360
    name = MOON_PHASES[math.floor(elongation / 45 + 0.5) % 8]
    return round(moon.moon_phase * 100, 1), name


_NORTH_SEASONS = {12: "Winter", 1: "Winter", 2: "Winter",
                  3: "Spring", 4: "Spring", 5: "Spring",
                  6: "Summer", 7: "Summer", 8: "Summer",
                  9: "Fall", 10: "Fall", 11: "Fall"}
_FLIP = {"Winter": "Summer", "Summer": "Winter", "Spring": "Fall", "Fall": "Spring"}


def season(d: date, lat: Optional[float] = None) -> str:
    """Meteorological season (Dec-Feb Winter, Mar-May Spring, ...), flipped
    in the southern hemisphere. Matches the log_sheet month fallback."""
    name = _NORTH_SEASONS[d.month]
    return _FLIP[name] if lat is not None and lat < 0 else name
