"""Similar-trip search: which past trips had conditions most like these?

Each trip (or an ad-hoc moment at a spot) becomes a ``Conditions`` feature
vector. Two vectors are compared feature by feature; each comparison gives a
similarity in [0, 1] and a plain-words reason. The score is the weighted mean
over the features **both** sides have, so a missing value never counts as a
match or a mismatch: its weight is simply left out (renormalized).

Weights live in ``DEFAULT_WEIGHTS``; ``$FISHING_LOG_DATA_DIR/similar_weights.json``
can override any of them (``{"spot": 4, "air_temp": 0}``). A weight of 0
turns a feature off.

Values follow the "observed wins" rule of ``db.effective_conditions``: an
``obs_*`` column beats the API value. Units are the sheet's (mph, degF).
"""

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import config
from pipeline import db, derive_metrics
from pipeline.localtime import resolve_tz

# ---------------------------------------------------------------------------
# Weights
# ---------------------------------------------------------------------------

DEFAULT_WEIGHTS: dict[str, float] = {
    "spot": 3.0,            # same spot > nearby spot > same region > distance
    "day_of_year": 2.0,     # circular, so late December is close to early January
    "season": 1.0,          # circular: Winter-Spring-Summer-Fall
    "tide_stage": 2.0,      # incoming / slack high / outgoing / slack low
    "hours_from_high": 1.5,  # signed hours from the nearest high, circular over a tide cycle
    "moon": 1.0,            # illumination %
    "sun_phase": 1.5,       # pre-dawn / dawn / morning / afternoon / dusk / night
    "wind_direction": 1.0,  # circular degrees; skipped when the wind is calm
    "wind_speed": 1.0,
    "pressure_trend": 0.75,  # falling / stable / rising
    "water_temp": 1.5,      # observed preferred
    "air_temp": 0.5,
    "rain_72h": 0.75,       # rain in the 72 h before (when that data exists)
}

WEIGHTS_FILE = "similar_weights.json"

# A comparison counts as a reason only at or above this similarity.
REASON_MIN_SIM = 0.7
MAX_REASONS = 3

# Scales: the difference at which a feature's similarity reaches 0.
DOY_SCALE_DAYS = 60
TIDE_CYCLE_HOURS = 12.42
HFH_SCALE_HOURS = 3.0
MOON_SCALE_PCT = 50.0
WIND_DIR_SCALE_DEG = 90.0
WIND_SPEED_SCALE_MPH = 12.0
CALM_MPH = 3.0
WATER_TEMP_SCALE_F = 8.0
AIR_TEMP_SCALE_F = 15.0
RAIN_SCALE_MM = 20.0
DRY_MM = 1.0
SPOT_NEAR_KM = 40.0
SPOT_NEAR_MAX = 0.8     # a different spot right next door
SPOT_REGION_SIM = 0.6   # a different spot in the same region

MPS_TO_MPH = 2.23694


def weights_path() -> Path:
    return Path(config.DATA_DIR) / WEIGHTS_FILE


def load_weights(path: Optional[Path] = None) -> dict[str, float]:
    """Defaults, overridden by the JSON file if it exists."""
    weights = dict(DEFAULT_WEIGHTS)
    path = Path(path) if path is not None else weights_path()
    if not path.exists():
        return weights
    try:
        overrides = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path}: not valid JSON ({exc})") from None
    if not isinstance(overrides, dict):
        raise ValueError(f"{path}: expected an object of feature -> weight")
    for name, value in overrides.items():
        if name not in DEFAULT_WEIGHTS:
            raise ValueError(f"{path}: unknown feature {name!r} "
                             f"(known: {', '.join(DEFAULT_WEIGHTS)})")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"{path}: weight for {name!r} must be a number >= 0")
        weights[name] = float(value)
    return weights


# ---------------------------------------------------------------------------
# Feature vector
# ---------------------------------------------------------------------------

@dataclass
class Conditions:
    """What a trip (or an ad-hoc moment) looked like. None = unknown."""
    label: str = ""
    trip_id: Optional[int] = None
    when_local: Optional[str] = None            # ISO local time of the midpoint
    day: Optional[date] = None
    season: Optional[str] = None
    spot_ids: tuple = ()
    spot_names: tuple = ()
    regions: tuple = ()
    lat: Optional[float] = None
    lon: Optional[float] = None
    tide_stage: Optional[str] = None            # the stage at the midpoint
    tide_stages: tuple = ()                     # every stage seen during the trip
    hours_from_high: Optional[float] = None
    moon_pct: Optional[float] = None
    sun_phase: Optional[str] = None
    wind_dir_deg: Optional[float] = None
    wind_speed_mph: Optional[float] = None
    pressure_trend: Optional[str] = None
    water_temp_f: Optional[float] = None
    water_temp_source: Optional[str] = None     # observed | api
    air_temp_f: Optional[float] = None
    rain_72h_mm: Optional[float] = None

    def to_json(self) -> dict:
        d = asdict(self)
        d["day"] = self.day.isoformat() if self.day else None
        for k in ("spot_ids", "spot_names", "regions", "tide_stages"):
            d[k] = list(d[k])
        return d


@dataclass
class Outcome:
    """How a trip went for me."""
    qty: int = 0
    species: list = field(default_factory=list)     # [{"species", "qty"}]
    max_weight_lb: Optional[float] = None
    hours: Optional[float] = None
    fish_per_hour: Optional[float] = None

    @property
    def skunk(self) -> bool:
        return self.qty == 0

    def summary(self) -> str:
        if self.skunk:
            return "skunk"
        parts = ", ".join(f"{s['qty']} {s['species']}" for s in self.species)
        text = parts or f"{self.qty} fish"
        if self.max_weight_lb is not None:
            text += f" (max {self.max_weight_lb:g} lb)"
        return text

    def to_json(self) -> dict:
        return {**asdict(self), "skunk": self.skunk}


@dataclass
class Match:
    conditions: Conditions
    outcome: Outcome
    score: float
    coverage: float                         # share of the total weight both sides had
    reasons: list
    features: dict                          # name -> {"similarity", "weight", "reason"}

    def to_json(self) -> dict:
        c = self.conditions
        return {
            "trip_id": c.trip_id,
            "date": c.day.isoformat() if c.day else None,
            "when_local": c.when_local,
            "spots": list(c.spot_names),
            "score": round(self.score, 3),
            "coverage": round(self.coverage, 3),
            "reasons": self.reasons,
            "outcome": self.outcome.to_json(),
            "features": self.features,
            "conditions": c.to_json(),
        }


# ---------------------------------------------------------------------------
# Small math helpers
# ---------------------------------------------------------------------------

def circular_diff(a: float, b: float, period: float) -> float:
    """Shortest distance between a and b on a circle of length ``period``."""
    d = abs(a - b) % period
    return min(d, period - d)


def linear_sim(diff: float, scale: float) -> float:
    """1 at no difference, falling linearly to 0 at ``scale``."""
    return max(0.0, 1.0 - abs(diff) / scale)


def ring_sim(a: str, b: str, ring: tuple) -> Optional[float]:
    """Similarity of two labels on a circular scale: 1 same, 0 opposite."""
    if a not in ring or b not in ring:
        return None
    steps = circular_diff(ring.index(a), ring.index(b), len(ring))
    return 1.0 - steps / (len(ring) // 2)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(min(1.0, h)))


_CARDINALS16 = ("N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
                "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW")


def cardinal_to_deg(text: Optional[str]) -> Optional[float]:
    """'SW' -> 225. Takes the first 16-point direction in the text; None if none."""
    if not text:
        return None
    for token in str(text).upper().replace("/", " ").replace("-", " ").replace(",", " ").split():
        if token in _CARDINALS16:
            return _CARDINALS16.index(token) * 22.5
    return None


def _c_to_f(c: Optional[float]) -> Optional[float]:
    return None if c is None else c * 1.8 + 32


def _fmt_hfh(h: float) -> str:
    return f"{h:+.1f}h"


def _within(diff: float, steps: tuple) -> float:
    """Round a difference up to a friendly bucket: 3 -> 5, 7 -> 10."""
    for s in steps:
        if diff <= s:
            return s
    return steps[-1]


# ---------------------------------------------------------------------------
# Feature comparisons: (a, b) -> (similarity, reason) or None if unknown
# ---------------------------------------------------------------------------

TIDE_RING = ("incoming", "slack high", "outgoing", "slack low")
SEASON_RING = ("Winter", "Spring", "Summer", "Fall")
SUN_RING = ("pre-dawn", "dawn", "morning", "afternoon", "dusk", "night")
PRESSURE_ORDER = ("falling", "stable", "rising")

Result = Optional[tuple[float, str]]


def cmp_spot(a: Conditions, b: Conditions) -> Result:
    if a.spot_ids and b.spot_ids and set(a.spot_ids) & set(b.spot_ids):
        return 1.0, "same spot"
    best: Result = None
    if a.lat is not None and a.lon is not None and b.lat is not None and b.lon is not None:
        km = haversine_km(a.lat, a.lon, b.lat, b.lon)
        best = (SPOT_NEAR_MAX * linear_sim(km, SPOT_NEAR_KM), f"{km:.0f} km away")
        if km < 0.5:
            best = (SPOT_NEAR_MAX, "nearby spot")
    shared = {r.lower() for r in a.regions} & {r.lower() for r in b.regions}
    if shared and (best is None or best[0] < SPOT_REGION_SIM):
        best = (SPOT_REGION_SIM, "same region")
    if best is None and a.spot_ids and b.spot_ids:
        best = (0.0, "different spot")
    return best


def cmp_day_of_year(a: Conditions, b: Conditions) -> Result:
    if a.day is None or b.day is None:
        return None
    da, db_ = a.day.timetuple().tm_yday, b.day.timetuple().tm_yday
    diff = circular_diff(da, db_, 365.25)
    days = round(diff)
    reason = "same week of the year" if days <= 7 else f"{days} days apart in the year"
    return linear_sim(diff, DOY_SCALE_DAYS), reason


def cmp_season(a: Conditions, b: Conditions) -> Result:
    if not a.season or not b.season:
        return None
    sim = ring_sim(a.season.capitalize(), b.season.capitalize(), SEASON_RING)
    if sim is None:
        return None
    return sim, f"same season ({a.season.capitalize()})" if sim == 1 else "adjacent season"


def cmp_tide_stage(a: Conditions, b: Conditions) -> Result:
    if not a.tide_stage or not b.tide_stage:
        return None
    sim = ring_sim(a.tide_stage, b.tide_stage, TIDE_RING)
    if sim is None:
        return None
    if sim == 1:
        return 1.0, f"same tide stage ({a.tide_stage})"
    overlap = set(a.tide_stages or (a.tide_stage,)) & set(b.tide_stages or (b.tide_stage,))
    if overlap and sim < 0.75:
        return 0.75, f"overlapping tide ({', '.join(sorted(overlap))})"
    return sim, "next tide stage" if sim >= 0.5 else "opposite tide"


def cmp_hours_from_high(a: Conditions, b: Conditions) -> Result:
    if a.hours_from_high is None or b.hours_from_high is None:
        return None
    diff = circular_diff(a.hours_from_high, b.hours_from_high, TIDE_CYCLE_HOURS)
    reason = (f"same point in the tide ({_fmt_hfh(a.hours_from_high)} vs "
              f"{_fmt_hfh(b.hours_from_high)} from high)" if diff <= 1
              else f"{diff:.1f}h apart in the tide cycle")
    return linear_sim(diff, HFH_SCALE_HOURS), reason


def cmp_moon(a: Conditions, b: Conditions) -> Result:
    if a.moon_pct is None or b.moon_pct is None:
        return None
    diff = abs(a.moon_pct - b.moon_pct)
    bucket = _within(diff, (5, 10, 15, 20, 25, 30, 40, 50, 100))
    return linear_sim(diff, MOON_SCALE_PCT), f"moon within {bucket:g}%"


def cmp_sun_phase(a: Conditions, b: Conditions) -> Result:
    if not a.sun_phase or not b.sun_phase:
        return None
    sim = ring_sim(a.sun_phase, b.sun_phase, SUN_RING)
    if sim is None:
        return None
    if sim == 1:
        return 1.0, f"same light ({a.sun_phase})"
    return sim, f"{a.sun_phase} vs {b.sun_phase}"


def cmp_wind_direction(a: Conditions, b: Conditions) -> Result:
    if a.wind_dir_deg is None or b.wind_dir_deg is None:
        return None
    # A calm wind has no meaningful direction.
    for c in (a, b):
        if c.wind_speed_mph is not None and c.wind_speed_mph < CALM_MPH:
            return None
    diff = circular_diff(a.wind_dir_deg, b.wind_dir_deg, 360)
    name = derive_metrics.wind_cardinal(a.wind_dir_deg)
    reason = (f"same wind direction ({name})" if diff <= 22.5
              else f"wind {name} vs {derive_metrics.wind_cardinal(b.wind_dir_deg)}")
    return linear_sim(diff, WIND_DIR_SCALE_DEG), reason


def cmp_wind_speed(a: Conditions, b: Conditions) -> Result:
    if a.wind_speed_mph is None or b.wind_speed_mph is None:
        return None
    diff = abs(a.wind_speed_mph - b.wind_speed_mph)
    return (linear_sim(diff, WIND_SPEED_SCALE_MPH),
            f"similar wind ({a.wind_speed_mph:.0f} vs {b.wind_speed_mph:.0f} mph)")


def cmp_pressure_trend(a: Conditions, b: Conditions) -> Result:
    if a.pressure_trend not in PRESSURE_ORDER or b.pressure_trend not in PRESSURE_ORDER:
        return None
    steps = abs(PRESSURE_ORDER.index(a.pressure_trend) - PRESSURE_ORDER.index(b.pressure_trend))
    if steps == 0:
        return 1.0, f"pressure {a.pressure_trend} in both"
    return 1.0 - steps / 2, f"pressure {a.pressure_trend} vs {b.pressure_trend}"


def cmp_water_temp(a: Conditions, b: Conditions) -> Result:
    if a.water_temp_f is None or b.water_temp_f is None:
        return None
    diff = abs(a.water_temp_f - b.water_temp_f)
    return (linear_sim(diff, WATER_TEMP_SCALE_F),
            f"water temp within {max(1, math.ceil(diff))}°F")


def cmp_air_temp(a: Conditions, b: Conditions) -> Result:
    if a.air_temp_f is None or b.air_temp_f is None:
        return None
    diff = abs(a.air_temp_f - b.air_temp_f)
    return linear_sim(diff, AIR_TEMP_SCALE_F), f"air temp within {max(1, math.ceil(diff))}°F"


def cmp_rain_72h(a: Conditions, b: Conditions) -> Result:
    if a.rain_72h_mm is None or b.rain_72h_mm is None:
        return None
    if a.rain_72h_mm < DRY_MM and b.rain_72h_mm < DRY_MM:
        return 1.0, "dry 72h before both"
    diff = abs(a.rain_72h_mm - b.rain_72h_mm)
    return (linear_sim(diff, RAIN_SCALE_MM),
            f"similar rain in prior 72h ({a.rain_72h_mm:.0f} vs {b.rain_72h_mm:.0f} mm)")


COMPARATORS: dict[str, Callable[[Conditions, Conditions], Result]] = {
    "spot": cmp_spot,
    "day_of_year": cmp_day_of_year,
    "season": cmp_season,
    "tide_stage": cmp_tide_stage,
    "hours_from_high": cmp_hours_from_high,
    "moon": cmp_moon,
    "sun_phase": cmp_sun_phase,
    "wind_direction": cmp_wind_direction,
    "wind_speed": cmp_wind_speed,
    "pressure_trend": cmp_pressure_trend,
    "water_temp": cmp_water_temp,
    "air_temp": cmp_air_temp,
    "rain_72h": cmp_rain_72h,
}
assert set(COMPARATORS) == set(DEFAULT_WEIGHTS)


def similarity(a: Conditions, b: Conditions, weights: Optional[dict] = None
               ) -> tuple[float, float, list[str], dict]:
    """Compare two condition sets.

    Returns (score, coverage, reasons, features): ``score`` is the weighted
    mean similarity over the features both have (0..1); ``coverage`` is the
    share of the total weight those features carry; ``reasons`` are the plain
    words for the top contributors; ``features`` details every comparison.
    """
    weights = DEFAULT_WEIGHTS if weights is None else weights
    total = sum(w for w in weights.values() if w > 0)
    used = num = 0.0
    features: dict = {}
    ranked: list[tuple[float, float, str]] = []
    for name, fn in COMPARATORS.items():
        w = weights.get(name, 0.0)
        if w <= 0:
            continue
        res = fn(a, b)
        if res is None:
            continue
        sim, reason = res
        used += w
        num += w * sim
        features[name] = {"similarity": round(sim, 3), "weight": w, "reason": reason}
        if sim >= REASON_MIN_SIM:
            ranked.append((w * sim, sim, reason))
    if used == 0:
        return 0.0, 0.0, [], features
    ranked.sort(key=lambda r: (-r[0], -r[1]))
    reasons = [r[2] for r in ranked[:MAX_REASONS]]
    return num / used, used / total if total else 0.0, reasons, features


# ---------------------------------------------------------------------------
# Loading trips
# ---------------------------------------------------------------------------

def _parse_utc(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _first(row: Optional[dict], *keys):
    """First non-NULL value among keys that exist in the row (columns added by
    later migrations, such as rain_72h_mm, may be absent)."""
    if not row:
        return None
    for k in keys:
        if row.get(k) not in (None, ""):
            return row[k]
    return None


def _split_stages(text: Optional[str]) -> tuple:
    if not text:
        return ()
    return tuple(s.strip().lower() for s in str(text).split(",") if s.strip().lower() in TIDE_RING)


def trip_conditions(trip: dict, env: Optional[dict], spots: list[dict]) -> Conditions:
    """Feature vector for a stored trip (observed values win over API ones)."""
    env = env or {}
    day = date.fromisoformat(trip["trip_date"]) if trip.get("trip_date") else None
    lat = trip.get("lat") if trip.get("lat") is not None else (spots[0]["lat"] if spots else None)
    lon = trip.get("lon") if trip.get("lon") is not None else (spots[0]["lon"] if spots else None)

    start, end = _parse_utc(trip.get("start_time")), _parse_utc(trip.get("end_time"))
    when_local = None
    if start and end and trip.get("tz"):
        when_local = (start + (end - start) / 2).astimezone(ZoneInfo(trip["tz"])).isoformat()
    elif trip.get("start_local"):
        when_local = trip["start_local"]

    # Tide: the observed list (in order) wins; the midpoint stage is the API
    # one when it is among them, else the middle observed stage.
    observed = _split_stages(trip.get("obs_tide"))
    api_stages = tuple(dict.fromkeys(
        s for s in (env.get("tide_stage_start"), env.get("tide_stage"), env.get("tide_stage_end"))
        if s))
    stages = observed or api_stages
    mid = env.get("tide_stage")
    if observed and mid not in observed:
        mid = observed[len(observed) // 2]
    if mid is None and stages:
        mid = stages[len(stages) // 2]

    wind_dir = cardinal_to_deg(trip.get("obs_wind_dir"))
    if wind_dir is None:
        wind_dir = env.get("wind_direction_deg")
    wind_speed = trip.get("obs_wind_speed_mph")
    if wind_speed is None and env.get("wind_speed_mps") is not None:
        wind_speed = env["wind_speed_mps"] * MPS_TO_MPH

    water, water_src = trip.get("obs_water_temp_f"), "observed"
    if water is None:
        # Measured (buoy/gauge) water temperature, if a later migration adds it.
        obs_c = _first(env, "obs_water_temp_c", "observed_water_temp_c", "buoy_water_temp_c")
        water = _c_to_f(obs_c)
    if water is None:
        water, water_src = _c_to_f(env.get("water_temp_c")), "api"
    air = trip.get("obs_air_temp_f")
    if air is None:
        air = _c_to_f(env.get("air_temp_c"))

    moon = trip.get("obs_moon_illumination_pct")
    if moon is None:
        moon = env.get("moon_illumination_pct")

    # Rain in the 72 h before the trip: only once a migration provides it.
    rain = _first(trip, "obs_rain_72h_mm")
    if rain is None:
        rain = _first(env, "rain_72h_mm", "rain_72h")

    season = trip.get("season") or env.get("season") or (derive_metrics.season(day, lat) if day else None)

    return Conditions(
        label=f"trip {trip['id']}",
        trip_id=trip["id"],
        when_local=when_local,
        day=day,
        season=season,
        spot_ids=tuple(s["id"] for s in spots),
        spot_names=tuple(s["name"] for s in spots) or ((trip["location_name"],)
                                                         if trip.get("location_name") else ()),
        regions=tuple(dict.fromkeys(s["region"] for s in spots if s.get("region"))),
        lat=lat,
        lon=lon,
        tide_stage=mid,
        tide_stages=stages,
        hours_from_high=env.get("hours_from_high"),
        moon_pct=moon,
        sun_phase=env.get("trip_sun_phase"),
        wind_dir_deg=wind_dir,
        wind_speed_mph=wind_speed,
        pressure_trend=env.get("pressure_trend"),
        water_temp_f=water,
        water_temp_source=water_src if water is not None else None,
        air_temp_f=air,
        rain_72h_mm=rain,
    )


def trip_outcome(trip: dict, catches: list[dict]) -> Outcome:
    qty = sum(int(c["qty"] or 0) for c in catches)
    by_species: dict[str, int] = {}
    for c in catches:
        if (c["qty"] or 0) > 0:
            name = c["species"] or "unknown"
            by_species[name] = by_species.get(name, 0) + int(c["qty"])
    weights = [c["max_weight_lb"] for c in catches if c["max_weight_lb"] is not None]
    hours = trip.get("duration_hours")
    if hours is None:
        start, end = _parse_utc(trip.get("start_time")), _parse_utc(trip.get("end_time"))
        if start and end and end > start:
            hours = round((end - start).total_seconds() / 3600, 2)
    rate = round(qty / hours, 2) if hours else None
    return Outcome(
        qty=qty,
        species=[{"species": s, "qty": n} for s, n in by_species.items()],
        max_weight_lb=max(weights) if weights else None,
        hours=hours,
        fish_per_hour=rate,
    )


def load_trips(db_path: Optional[Path] = None, conn=None) -> list[tuple[Conditions, Outcome]]:
    """Every stored trip as (conditions, outcome). Uses ``conn`` when given
    (e.g. a read-only one from ``db.connect_readonly``), else opens its own."""
    if conn is None:
        with db.connect(db_path) as own:
            return load_trips(conn=own)
    trips = [dict(r) for r in conn.execute("SELECT * FROM trips ORDER BY id")]
    envs = {r["trip_id"]: dict(r) for r in conn.execute("SELECT * FROM environmental_data")}
    spots: dict[int, list[dict]] = {}
    for r in conn.execute(
            """SELECT ts.trip_id, s.* FROM trip_spots ts JOIN spots s ON s.id = ts.spot_id
               ORDER BY ts.trip_id, ts.position"""):
        spots.setdefault(r["trip_id"], []).append(dict(r))
    catches: dict[int, list[dict]] = {}
    for r in conn.execute(
            "SELECT trip_id, species, qty, max_weight_lb FROM observations "
            "WHERE who='me' AND trip_id IS NOT NULL ORDER BY id"):
        catches.setdefault(r["trip_id"], []).append(dict(r))
    return [(trip_conditions(t, envs.get(t["id"]), spots.get(t["id"], [])),
             trip_outcome(t, catches.get(t["id"], []))) for t in trips]


# ---------------------------------------------------------------------------
# Ad-hoc target: a spot at a moment
# ---------------------------------------------------------------------------

def conditions_for(spot_name: str, at_local: Optional[datetime] = None,
                   db_path: Optional[Path] = None, now: Optional[datetime] = None,
                   fetch: bool = True, conn=None) -> Conditions:
    """Conditions at a spot at a moment (naive ``at_local`` = the spot's local
    time; default now). Tides from NOAA predictions, sun/moon/season locally,
    weather and water temperature from Open-Meteo (forecast for future times).
    ``fetch=False`` skips the network (tides and weather stay unknown).
    ``conn`` (e.g. read-only) is used for the spot lookup when given."""
    from pipeline import fetch_env, forecast

    spot = db.find_spot(spot_name, db_path, conn=conn)
    if spot is None:
        raise LookupError(f"No spot matches '{spot_name}'.")
    lat, lon = spot.lat, spot.lon
    tz = resolve_tz(lat, lon)
    now = now or datetime.now(timezone.utc)
    if at_local is None:
        at_local = now.astimezone(ZoneInfo(tz))
    elif at_local.tzinfo is None:
        at_local = at_local.replace(tzinfo=ZoneInfo(tz))
    at = at_local.astimezone(timezone.utc)
    day = at_local.date()

    c = Conditions(
        label=f"{spot.name} at {at_local.strftime('%Y-%m-%d %H:%M')}",
        when_local=at_local.isoformat(),
        day=day,
        season=derive_metrics.season(day, lat),
        spot_ids=(spot.id,),
        spot_names=(spot.name,),
        regions=(spot.region,) if spot.region else (),
        lat=lat,
        lon=lon,
    )
    c.moon_pct = derive_metrics.moon_info(at)[0]
    if lat is not None and lon is not None:
        sun = derive_metrics.sun_times(lat, lon, day, tz)
        if all(sun.values()):
            c.sun_phase = derive_metrics.sun_phase(
                sun["sunrise"], sun["sunset"], sun["solar_noon"], at)
    if not fetch:
        return c

    station = spot.noaa_tide_station or config.DEFAULT_NOAA_STATION
    if station:
        events = fetch_env.fetch_tides_noaa(station, at, at)
        stage = derive_metrics.tide_stage(events, at)
        c.tide_stage, c.hours_from_high = stage.stage, stage.hours_from_high
        c.tide_stages = (stage.stage,) if stage.stage else ()
    if lat is not None and lon is not None:
        w = forecast.conditions_at(lat, lon, at, now=now)
        if w.get("wind_direction_deg") is not None:
            c.wind_dir_deg = float(w["wind_direction_deg"])
        if w.get("wind_speed_mps") is not None:
            c.wind_speed_mph = w["wind_speed_mps"] * MPS_TO_MPH
        c.pressure_trend = w.get("pressure_trend")
        c.air_temp_f = _c_to_f(w.get("air_temp_c"))
        c.water_temp_f = _c_to_f(w.get("water_temp_c"))
        c.water_temp_source = "api" if c.water_temp_f is not None else None
        c.rain_72h_mm = w.get("rain_72h_mm")
    return c


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def rank(target: Conditions, candidates: list[tuple[Conditions, Outcome]],
         n: int = 5, weights: Optional[dict] = None) -> list[Match]:
    """Top-n candidates by score (ties: more shared features first, then newer)."""
    matches = []
    for cond, outcome in candidates:
        if target.trip_id is not None and cond.trip_id == target.trip_id:
            continue
        score, coverage, reasons, features = similarity(target, cond, weights)
        matches.append(Match(cond, outcome, score, coverage, reasons, features))
    matches.sort(key=lambda m: (-round(m.score, 6), -m.coverage,
                                -(m.conditions.day or date.min).toordinal()))
    return matches[:n]


def similar_to_trip(trip_id: int, n: int = 5, db_path: Optional[Path] = None,
                    weights: Optional[dict] = None) -> tuple[Conditions, list[Match]]:
    trips = load_trips(db_path)
    target = next((c for c, _ in trips if c.trip_id == trip_id), None)
    if target is None:
        raise LookupError(f"Trip {trip_id} not found.")
    return target, rank(target, trips, n, weights if weights is not None else load_weights())


def similar_to_conditions(target: Conditions, n: int = 5, db_path: Optional[Path] = None,
                          weights: Optional[dict] = None) -> list[Match]:
    return rank(target, load_trips(db_path), n,
                weights if weights is not None else load_weights())


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def describe(c: Conditions) -> str:
    """One line of the conditions a search is for."""
    parts = []
    if c.season:
        parts.append(c.season.capitalize())
    if c.tide_stage:
        tide = c.tide_stage
        if c.hours_from_high is not None:
            tide += f" {_fmt_hfh(c.hours_from_high)} from high"
        parts.append(f"tide {tide}")
    if c.moon_pct is not None:
        parts.append(f"moon {c.moon_pct:.0f}%")
    if c.sun_phase:
        parts.append(c.sun_phase)
    if c.wind_speed_mph is not None or c.wind_dir_deg is not None:
        d = derive_metrics.wind_cardinal(c.wind_dir_deg) if c.wind_dir_deg is not None else "?"
        s = f" {c.wind_speed_mph:.0f} mph" if c.wind_speed_mph is not None else ""
        parts.append(f"wind {d}{s}")
    if c.pressure_trend:
        parts.append(f"pressure {c.pressure_trend}")
    if c.water_temp_f is not None:
        parts.append(f"water {c.water_temp_f:.0f}°F")
    if c.air_temp_f is not None:
        parts.append(f"air {c.air_temp_f:.0f}°F")
    if c.rain_72h_mm is not None:
        parts.append(f"rain 72h {c.rain_72h_mm:.0f} mm")
    return ", ".join(parts) or "no conditions known"


def _spots_cell(names: tuple, width: int = 28) -> str:
    """First spot (shortened to fit) plus how many more: 'Example Jetty +2'."""
    if not names:
        return "-"
    more = f" +{len(names) - 1}" if len(names) > 1 else ""
    first = names[0]
    if len(first) + len(more) > width:
        first = first[:width - len(more) - 1] + "…"
    return first + more


def format_table(target: Conditions, matches: list[Match]) -> str:
    title = target.label
    if target.trip_id is not None and target.day:
        title += f" ({target.day.isoformat()}, {', '.join(target.spot_names) or 'no spot'})"
    lines = [f"Trips most like {title}", f"  {describe(target)}", ""]
    if not matches:
        lines.append("No other trips to compare with.")
        return "\n".join(lines)
    rows = []
    for i, m in enumerate(matches, 1):
        c, o = m.conditions, m.outcome
        rows.append((
            str(i), f"{m.score:.2f}", str(c.trip_id), c.day.isoformat() if c.day else "?",
            _spots_cell(c.spot_names), o.summary(),
            f"{o.hours:g}" if o.hours is not None else "-",
            f"{o.fish_per_hour:.2f}" if o.fish_per_hour is not None else "-",
        ))
    header = ("#", "score", "trip", "date", "spot", "outcome", "hours", "fish/h")
    widths = [max(len(header[k]), *(len(r[k]) for r in rows)) for k in range(len(header))]
    right = {0, 1, 2, 6, 7}

    def fmt(r):
        return "  ".join(v.rjust(widths[k]) if k in right else v.ljust(widths[k])
                         for k, v in enumerate(r)).rstrip()

    lines.append(fmt(header))
    indent = " " * (widths[0] + 2)
    for r, m in zip(rows, matches):
        lines.append(fmt(r))
        why = "; ".join(m.reasons) or "no close matches on any feature"
        lines.append(f"{indent}{why}  [{m.coverage:.0%} of features compared]")
    caught = [m for m in matches if not m.outcome.skunk]
    fish = sum(m.outcome.qty for m in matches)
    hours = sum(m.outcome.hours or 0 for m in matches)
    lines.append("")
    summary = f"{len(caught)} of {len(matches)} caught fish; {fish} fish"
    if hours:
        summary += f" in {hours:g} h ({fish / hours:.2f}/h)"
    lines.append(summary + ".")
    return "\n".join(lines)


def to_json(target: Conditions, matches: list[Match], weights: dict) -> dict:
    return {
        "target": target.to_json(),
        "weights": weights,
        "matches": [m.to_json() for m in matches],
    }


def parse_at(text: str) -> datetime:
    """'YYYY-MM-DD HH:MM' (or ISO) -> naive local datetime (offset kept if given)."""
    try:
        return datetime.fromisoformat(text.strip().replace(" ", "T", 1))
    except ValueError:
        raise ValueError(f"--at {text!r}: expected 'YYYY-MM-DD HH:MM'") from None


__all__ = [
    "DEFAULT_WEIGHTS", "Conditions", "Outcome", "Match", "load_weights", "similarity",
    "trip_conditions", "trip_outcome", "load_trips", "conditions_for", "rank",
    "similar_to_trip", "similar_to_conditions", "format_table", "to_json", "parse_at",
    "circular_diff", "ring_sim", "cardinal_to_deg",
]
