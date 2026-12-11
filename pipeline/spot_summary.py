"""Per-spot window summaries: how each spot went by tide stage, water
temperature, moon and other enriched conditions.

Every outing counts, skunks included. Each bucket reports raw counts
(outings, skunks, fish, hours, fish per hour) rather than a ranking alone, so
a "best" window backed by two outings reads as what it is. Buckets below
``min_outings`` are flagged ``small_sample`` and never picked as ``best``;
``best`` is only named when at least two buckets have enough outings.

Trip conditions and outcomes come from ``pipeline.similar.load_trips``, so the
"observed wins" rule is the same as there: an ``obs_*`` value beats the
measured value, which beats the model. A trip linked to several spots counts
at each of them. A trip without linked spots is grouped under its legacy
``location_name``.

Trip-level conditions are used: the tide stage is the one at the trip
midpoint (observed stages win), water temperature the trip mean, and so on.
"""

import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

from pipeline import db, derive_metrics
from pipeline.similar import SEASON_RING, SUN_RING, TIDE_RING, Conditions, Outcome, load_trips

MIN_OUTINGS = 3          # buckets with fewer outings are flagged small_sample
WATER_TEMP_BIN_F = 5     # water temperature bucket width
MOON_PCT_BANDS = ((0, 25), (25, 50), (50, 75), (75, 101))
CARDINALS_8 = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
PRESSURE_ORDER = ("falling", "stable", "rising")
TIDE_TYPE_ORDER = ("spring", "neap")


# ---------------------------------------------------------------------------
# Bucketing: Conditions (+ a few extra env columns) -> bucket label
# ---------------------------------------------------------------------------

def _water_temp(c: Conditions, extra: dict) -> Optional[str]:
    if c.water_temp_f is None:
        return None
    lo = int(math.floor(c.water_temp_f / WATER_TEMP_BIN_F) * WATER_TEMP_BIN_F)
    return f"{lo}-{lo + WATER_TEMP_BIN_F}F"


def _moon_phase(c: Conditions, extra: dict) -> Optional[str]:
    name = extra.get("moon_phase")
    if not name:
        return None
    for phase in derive_metrics.MOON_PHASES:
        if phase.lower() == str(name).strip().lower():
            return phase
    return None


def _moon_illumination(c: Conditions, extra: dict) -> Optional[str]:
    if c.moon_pct is None:
        return None
    for lo, hi in MOON_PCT_BANDS:
        if lo <= c.moon_pct < hi:
            return f"{lo}-{min(hi, 100)}%"
    return None


def _wind_direction(c: Conditions, extra: dict) -> Optional[str]:
    if c.wind_dir_deg is None:
        return None
    return CARDINALS_8[int((c.wind_dir_deg % 360) / 45 + 0.5) % 8]


def _season(c: Conditions, extra: dict) -> Optional[str]:
    return c.season.capitalize() if c.season else None


def _attr(name: str) -> Callable[[Conditions, dict], Optional[str]]:
    return lambda c, extra: getattr(c, name) or None


def _extra(name: str) -> Callable[[Conditions, dict], Optional[str]]:
    return lambda c, extra: extra.get(name) or None


def _temp_order(label: str) -> int:
    return int(re.match(r"-?\d+", label).group())


@dataclass(frozen=True)
class Dimension:
    name: str
    label: str
    bucket: Callable[[Conditions, dict], Optional[str]]
    order: Optional[tuple] = None                 # fixed order of known labels
    sort_key: Optional[Callable[[str], object]] = None


# The issue's three first (tide, water temp, moon), then the other enriched
# dimensions that are cheap to bucket.
DIMENSIONS: tuple[Dimension, ...] = (
    Dimension("tide_stage", "Tide stage", _attr("tide_stage"), TIDE_RING),
    Dimension("water_temp", "Water temp", _water_temp, sort_key=_temp_order),
    Dimension("moon_phase", "Moon phase", _moon_phase, derive_metrics.MOON_PHASES),
    Dimension("moon_illumination", "Moon illumination", _moon_illumination,
              tuple(f"{lo}-{min(hi, 100)}%" for lo, hi in MOON_PCT_BANDS)),
    Dimension("tide_type", "Spring/neap", _extra("tide_type"), TIDE_TYPE_ORDER),
    Dimension("sun_phase", "Light", _attr("sun_phase"), SUN_RING),
    Dimension("season", "Season", _season, SEASON_RING),
    Dimension("pressure_trend", "Pressure", _attr("pressure_trend"), PRESSURE_ORDER),
    Dimension("wind_direction", "Wind from", _wind_direction, CARDINALS_8),
)
DIMENSION_NAMES = tuple(d.name for d in DIMENSIONS)


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------

@dataclass
class Bucket:
    """Outcomes of the outings that fell in one bucket. ``value`` None = unknown."""
    value: Optional[str]
    outings: int = 0
    skunks: int = 0
    fish: int = 0
    hours: float = 0.0              # summed over outings with a known duration
    hours_known: int = 0            # outings with a known duration
    fish_per_hour: Optional[float] = None
    small_sample: bool = True
    trip_ids: list = field(default_factory=list)

    def add(self, trip_id: Optional[int], outcome: Outcome) -> None:
        self.outings += 1
        self.skunks += outcome.skunk
        self.fish += outcome.qty
        if trip_id is not None:
            self.trip_ids.append(trip_id)

    def finish(self, outcomes: list[Outcome], min_outings: int) -> None:
        timed = [o for o in outcomes if o.hours]
        self.hours = round(sum(o.hours for o in timed), 2)
        self.hours_known = len(timed)
        # Rate over the outings whose duration is known, so untimed trips
        # neither inflate nor dilute it.
        fish_timed = sum(o.qty for o in timed)
        self.fish_per_hour = round(fish_timed / self.hours, 2) if self.hours else None
        self.small_sample = self.outings < min_outings

    def to_json(self) -> dict:
        return asdict(self)


@dataclass
class SpotSummary:
    spot: str
    spot_id: Optional[int]
    total: Bucket
    dimensions: dict                 # name -> list[Bucket] (ordered; unknown last)
    best: dict                       # name -> value of the best bucket, or None

    def to_json(self) -> dict:
        return {
            "spot": self.spot,
            "spot_id": self.spot_id,
            "total": self.total.to_json(),
            "best": self.best,
            "dimensions": {k: [b.to_json() for b in v] for k, v in self.dimensions.items()},
        }


# ---------------------------------------------------------------------------
# Summaries
# ---------------------------------------------------------------------------

def _extras(db_path: Optional[Path]) -> dict[int, dict]:
    """Columns load_trips' Conditions lacks: moon phase name, spring/neap."""
    out: dict[int, dict] = {}
    with db.connect(db_path) as conn:
        for r in conn.execute(
                """SELECT t.id, t.obs_moon_phase, e.moon_phase_name, e.tide_type
                   FROM trips t LEFT JOIN environmental_data e ON e.trip_id = t.id"""):
            out[r["id"]] = {"moon_phase": r["obs_moon_phase"] or r["moon_phase_name"],
                            "tide_type": r["tide_type"]}
    return out


def _ordered(dim: Dimension, buckets: dict) -> list[Bucket]:
    known = [v for v in buckets if v is not None]
    if dim.order:
        rank = {v: i for i, v in enumerate(dim.order)}
        known.sort(key=lambda v: (rank.get(v, len(rank)), v))
    elif dim.sort_key:
        known.sort(key=dim.sort_key)
    else:
        known.sort()
    out = [buckets[v] for v in known]
    if None in buckets:
        out.append(buckets[None])
    return out


def _best(buckets: list[Bucket]) -> Optional[str]:
    """Highest fish/hour among known buckets with enough outings; ties go to
    the bucket with more outings. None unless at least two buckets qualify
    (one bucket is not a comparison) and the top one caught something."""
    eligible = [b for b in buckets if b.value is not None and not b.small_sample
                and b.fish_per_hour is not None]
    if len(eligible) < 2:
        return None
    top = max(eligible, key=lambda b: (b.fish_per_hour, b.outings))
    return top.value if top.fish_per_hour > 0 else None


def _summarize(name: str, spot_id: Optional[int], trips: list[tuple[Conditions, Outcome, dict]],
               dimensions: tuple[Dimension, ...], min_outings: int) -> SpotSummary:
    total = Bucket(value=None)
    for c, o, _ in trips:
        total.add(c.trip_id, o)
    total.finish([o for _, o, _ in trips], min_outings)

    dims, best = {}, {}
    for dim in dimensions:
        buckets: dict[Optional[str], Bucket] = {}
        members: dict[Optional[str], list[Outcome]] = {}
        for c, o, extra in trips:
            value = dim.bucket(c, extra)
            buckets.setdefault(value, Bucket(value=value)).add(c.trip_id, o)
            members.setdefault(value, []).append(o)
        for value, b in buckets.items():
            b.finish(members[value], min_outings)
        dims[dim.name] = _ordered(dim, buckets)
        best[dim.name] = _best(dims[dim.name])
    return SpotSummary(spot=name, spot_id=spot_id, total=total, dimensions=dims, best=best)


def spot_summaries(spot: Optional[str] = None, *, dimensions: Optional[list[str]] = None,
                   min_outings: int = MIN_OUTINGS, db_path: Optional[Path] = None
                   ) -> list[SpotSummary]:
    """Window summaries per spot, most-fished spot first.

    ``spot`` (name or alias, looked up with ``db.find_spot``) limits the
    result to that spot; LookupError if it is unknown. ``dimensions`` picks a
    subset of ``DIMENSION_NAMES`` (default: all).
    """
    dims = DIMENSIONS
    if dimensions:
        unknown = [d for d in dimensions if d not in DIMENSION_NAMES]
        if unknown:
            raise ValueError(f"Unknown dimension {unknown[0]!r} "
                             f"(choose from: {', '.join(DIMENSION_NAMES)})")
        dims = tuple(d for d in DIMENSIONS if d.name in dimensions)

    target = None
    if spot is not None:
        target = db.find_spot(spot, db_path)
        if target is None:
            raise LookupError(f"Unknown spot {spot!r}. Try `fishing-log spots find`.")

    extras = _extras(db_path)
    groups: dict[tuple, list] = {}
    for c, o in load_trips(db_path):
        entry = (c, o, extras.get(c.trip_id, {}))
        if c.spot_ids:
            for sid, sname in zip(c.spot_ids, c.spot_names):
                groups.setdefault((sid, sname), []).append(entry)
        elif c.spot_names:
            groups.setdefault((None, c.spot_names[0]), []).append(entry)
        else:
            groups.setdefault((None, "(no spot)"), []).append(entry)

    if target is not None:
        key = (target.id, target.name)
        groups = {key: groups.get(key, [])}

    out = [_summarize(name, sid, trips, dims, min_outings)
           for (sid, name), trips in groups.items()]
    out.sort(key=lambda s: (-s.total.outings, s.spot.lower()))
    return out


def to_json(summaries: list[SpotSummary], min_outings: int = MIN_OUTINGS) -> dict:
    return {
        "min_outings": min_outings,
        "water_temp_bin_f": WATER_TEMP_BIN_F,
        "spots": [s.to_json() for s in summaries],
    }


# ---------------------------------------------------------------------------
# Text output
# ---------------------------------------------------------------------------

def _fmt_hours(b: Bucket) -> str:
    if not b.hours_known:
        return "-"
    text = f"{b.hours:g}"
    return text if b.hours_known == b.outings else f"{text} ({b.hours_known})"


def _row(label: str, b: Bucket) -> tuple:
    return (label, str(b.outings), str(b.skunks), str(b.fish), _fmt_hours(b),
            f"{b.fish_per_hour:.2f}" if b.fish_per_hour is not None else "-",
            "*" if b.small_sample else "")


def format_text(summaries: list[SpotSummary], min_outings: int = MIN_OUTINGS) -> str:
    if not summaries:
        return "No trips yet."
    labels = {d.name: d.label for d in DIMENSIONS}
    header = ("", "outings", "skunks", "fish", "hours", "fish/h", "")
    lines: list[str] = []
    for s in summaries:
        t = s.total
        rate = f", {t.fish_per_hour:.2f} fish/h" if t.fish_per_hour is not None else ""
        lines.append(f"== {s.spot}: {t.outings} outing{'s' if t.outings != 1 else ''}, "
                     f"{t.skunks} skunk{'s' if t.skunks != 1 else ''}, {t.fish} fish{rate}")
        if not t.outings:
            lines.append("")
            continue
        rows = [header]
        for name, buckets in s.dimensions.items():
            rows.append((labels[name] + (f" (best: {s.best[name]})" if s.best[name] else ""),
                         "", "", "", "", "", ""))
            rows += [_row("  " + (b.value or "unknown"), b) for b in buckets]
        widths = [max(len(r[i]) for r in rows) for i in range(len(header))]
        for r in rows:
            cells = [r[0].ljust(widths[0])] + [c.rjust(w) for c, w in zip(r[1:-1], widths[1:-1])]
            lines.append(("  ".join(cells) + " " + r[-1]).rstrip())
        lines.append("")
    lines.append(f"* fewer than {min_outings} outings: too few to read much into. "
                 "Hours in parentheses: outings with a known duration; fish/h uses only those.")
    return "\n".join(lines)


__all__ = [
    "MIN_OUTINGS", "DIMENSIONS", "DIMENSION_NAMES", "Bucket", "SpotSummary",
    "spot_summaries", "to_json", "format_text",
]
