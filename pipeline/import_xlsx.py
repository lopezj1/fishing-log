"""Import the "Fishing Log" workbook (.xlsx) into schema v2.

``fishing-log import-xlsx [path] [--dry-run]`` reads:

- the **Log** sheet: one trip per row (trips, trip_spots, trip_lures,
  observations);
- the **Notes** and **FL Notes** sheets: free-text rules of thumb, one tip per
  note (FL Notes tips get ``conditions = {"region": "Florida"}``).

Other sheets (sources, pivot tables) are ignored.

The import is idempotent. Each trip stores a ``source_key`` (hash of sheet
name, date, start time, the normalized Spot cell and the occurrence number of
that combination), each tip a hash of its sheet and normalized text. Rows
whose key already exists are skipped; when the row content changed since it
was imported, the report says so (the stored trip is not updated).

Log column mapping (sheet units are kept; see docs/schema.md):

======================  =====================================================
Date                    trips.trip_date
Season                  trips.season (title case)
Start Time / End Time   trips.start_local / end_local (+ UTC, tz, duration)
Sunrise / Sunset        not stored (enrichment computes them); used only to
                        decide how to repair an end time earlier than start
Condition               trips.obs_condition (lowercase)
Wind Direction          trips.obs_wind_dir (uppercase)
Wind Speed (Avg)        trips.obs_wind_speed_mph
Wind Gust               trips.obs_wind_gust_mph
Wave Height             trips.obs_wave_height_ft (ranges: midpoint) and
                        trips.obs_sea_state (the range text, e.g. "1-2 ft")
Moon Phase (%)          trips.obs_moon_illumination_pct / obs_moon_phase
Tide                    trips.obs_tide (comma-separated, lowercase)
High Tide Time          trips.obs_high_tide_time (HH:MM)
High Tide Location      trips.obs_high_tide_location
Barometer               trips.obs_barometer_inhg
Water Temp              trips.obs_water_temp_f ("NN+" stores NN, flagged)
Ambient Temp            trips.obs_air_temp_f
Bait Present            trips.bait_present (Yes/No)
Bait Type               trips.bait_type (comma-separated, lowercase)
Spot                    trip_spots (each value via the spot alias lookup);
                        the cell text also goes to trips.location_name
Fish Caught             derived: Yes without a Species/Qty creates one
                        observation with qty 1 (flagged); No creates none
Lures                   trip_lures, one row per comma-separated lure
Weight                  trip_lures.lure_oz (lure weight in oz)
Notes                   trips.notes
Type                    trips.trip_type (surf/boat)
Comments                trips.comments
Species / Qty /         observations (who='me'): species, qty, max_weight_lb
Max Weight
Water Clarity           trips.water_clarity (lowercase)
======================  =====================================================

Data repairs (each one is recorded in trips.import_flags and counted in the
report):

- Ranges typed into numeric columns ("1-2") that Excel turned into dates
  come back as month-day ranges: midpoint stored, range text kept.
- An end time earlier than the start time is either an overnight trip or an
  end time typed without pm. The shorter of the two readings wins; it is
  flagged as ambiguous when it is still long (> 10 h) or is an overnight
  trip that started in daylight and ran over 8 h.
- Rows holding nothing but a date, season and times are placeholders: they
  are skipped with an ``incomplete_row`` warning, so they do not show up as
  fishless trips. Fill them in the sheet and re-run to import them.
- Spot names not found in the gazetteer become placeholder spots (no
  coordinates, confidence 'low', a note saying so) so the trip keeps its
  links; add them to spots.json under the same name (or as an alias of an
  existing spot) to fill in coordinates.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import sqlite3
import tempfile
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

import config
from pipeline import db
from pipeline.localtime import resolve_tz
from pipeline.models import Spot, Trip

DEFAULT_FILENAME = "Fishing Log.xlsx"
PLACEHOLDER_SPOT_NOTE = "Placeholder created by import-xlsx; add coordinates."

# Normalized header text -> field name.
LOG_COLUMNS: dict[str, str] = {
    "date": "date",
    "season": "season",
    "start time": "start",
    "end time": "end",
    "sunrise": "sunrise",
    "sunset": "sunset",
    "condition": "condition",
    "wind direction": "wind_dir",
    "wind speed (avg)": "wind_speed",
    "wind speed": "wind_speed",
    "wind gust": "wind_gust",
    "wave height": "wave_height",
    "moon phase (%)": "moon",
    "moon phase": "moon",
    "tide": "tide",
    "high tide time": "high_tide_time",
    "high tide location": "high_tide_location",
    "barometer": "barometer",
    "water temp": "water_temp",
    "ambient temp": "air_temp",
    "bait present": "bait_present",
    "bait type": "bait_type",
    "spot": "spot",
    "fish caught": "fish_caught",
    "lures": "lures",
    "weight": "weight",
    "notes": "notes",
    "type": "type",
    "comments": "comments",
    "species": "species",
    "qty": "qty",
    "max weight": "max_weight",
    "water clarity": "water_clarity",
}

# Fields that make a row more than a date/season/time placeholder.
CONTENT_FIELDS = (
    "condition", "wind_dir", "wind_speed", "wind_gust", "wave_height", "moon", "tide",
    "high_tide_time", "high_tide_location", "barometer", "water_temp", "air_temp",
    "bait_present", "bait_type", "spot", "fish_caught", "lures", "weight", "notes",
    "type", "comments", "species", "qty", "max_weight", "water_clarity",
)

MAX_PLAUSIBLE_HOURS = 10.0
LONG_DAYLIGHT_OVERNIGHT_HOURS = 8.0


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class ImportReport:
    path: str = ""
    dry_run: bool = False
    rows_read: int = 0
    imported: int = 0
    skipped: Counter = dataclasses.field(default_factory=Counter)
    warnings: Counter = dataclasses.field(default_factory=Counter)
    details: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    created_spots: list[str] = dataclasses.field(default_factory=list)
    spots_loaded: int = 0
    tips_imported: Counter = dataclasses.field(default_factory=Counter)
    tips_existing: Counter = dataclasses.field(default_factory=Counter)

    def warn(self, where: str, category: str, message: str) -> None:
        self.warnings[category] += 1
        self.details.append((where, category, message))

    def skip(self, reason: str, where: str = "", message: str = "") -> None:
        self.skipped[reason] += 1
        if message:
            self.details.append((where, f"skipped:{reason}", message))


def format_report(report: ImportReport, verbose: bool = False) -> str:
    lines = [f"{'DRY RUN (nothing written): ' if report.dry_run else ''}"
             f"import-xlsx {report.path}"]
    if report.spots_loaded:
        lines.append(f"  loaded {report.spots_loaded} spot(s) from spots.json first")
    lines.append(f"Log sheet: {report.rows_read} row(s) read")
    lines.append(f"  imported:                 {report.imported}")
    for reason, n in sorted(report.skipped.items()):
        lines.append(f"  skipped ({reason}):{' ' * max(1, 17 - len(reason))}{n}")
    if report.created_spots:
        lines.append(f"  placeholder spots created: {len(report.created_spots)} "
                     f"({', '.join(report.created_spots)})")
    tips_new = sum(report.tips_imported.values())
    tips_old = sum(report.tips_existing.values())
    lines.append(f"Tips: {tips_new} imported, {tips_old} already present")
    for sheet in sorted(set(report.tips_imported) | set(report.tips_existing)):
        lines.append(f"  {sheet}: {report.tips_imported[sheet]} imported, "
                     f"{report.tips_existing[sheet]} already present")
    if report.warnings:
        lines.append(f"Warnings: {sum(report.warnings.values())}")
        for cat, n in sorted(report.warnings.items()):
            lines.append(f"  {cat}: {n}")
    else:
        lines.append("Warnings: none")
    if verbose and report.details:
        lines.append("Details:")
        for where, cat, msg in report.details:
            lines.append(f"  {where}: [{cat}] {msg}")
    elif report.details:
        lines.append("(run with --verbose for per-row details)")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Value parsers (pure functions)
# ---------------------------------------------------------------------------

def clean_text(value: Any) -> Optional[str]:
    """Strip and collapse whitespace; None for blank cells."""
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


def split_multi(value: Any, lower: bool = False) -> list[str]:
    """Split a comma-separated cell into cleaned values (deduped, ordered)."""
    text = clean_text(value)
    if not text:
        return []
    out, seen = [], set()
    for part in text.split(","):
        part = clean_text(part)
        if not part:
            continue
        if lower:
            part = part.lower()
        if part.lower() not in seen:
            seen.add(part.lower())
            out.append(part)
    return out


def _fmt_num(x: float) -> str:
    return f"{x:g}"


@dataclasses.dataclass
class ParsedNumber:
    value: Optional[float]
    text: Optional[str] = None      # original/normalized text worth keeping
    flag: Optional[str] = None      # warning category, if any


_RANGE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:-|–|to)\s*(\d+(?:\.\d+)?)$")
_FRACTION_RE = re.compile(r"^(?:(\d+)\s+)?(\d+)\s*/\s*(\d+)$")


def parse_number(value: Any, units: Iterable[str] = ()) -> ParsedNumber:
    """Parse a numeric cell.

    Handles plain numbers, Excel-mangled ranges (a date whose month and day
    were the range ends), "a-b" range text, open-ended "NN+", fractions
    ("1/2", "1 1/2") and trailing units (e.g. "NNlbs", "NN oz").
    """
    if value is None:
        return ParsedNumber(None)
    if isinstance(value, bool):
        return ParsedNumber(None, str(value), "unparsed_value")
    if isinstance(value, (int, float)):
        return ParsedNumber(float(value))
    if isinstance(value, (datetime, date)):
        lo, hi = value.month, value.day
        text = f"{lo}-{hi}"
        return ParsedNumber((lo + hi) / 2, text, "excel_date_range")
    text = clean_text(value)
    if not text:
        return ParsedNumber(None)
    core = text.lower()
    for unit in sorted(units, key=len, reverse=True):
        core = re.sub(rf"\s*{re.escape(unit)}\.?$", "", core)
    core = core.strip()
    try:
        return ParsedNumber(float(core))
    except ValueError:
        pass
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*\+", core)
    if m:
        return ParsedNumber(float(m.group(1)), text, "open_ended_value")
    m = _RANGE_RE.match(core)
    if m:
        lo, hi = float(m.group(1)), float(m.group(2))
        return ParsedNumber((lo + hi) / 2, f"{_fmt_num(lo)}-{_fmt_num(hi)}", "range_value")
    m = _FRACTION_RE.match(core)
    if m and int(m.group(3)):
        whole = int(m.group(1) or 0)
        return ParsedNumber(whole + int(m.group(2)) / int(m.group(3)))
    return ParsedNumber(None, text, "unparsed_value")


def parse_weight_lb(value: Any) -> ParsedNumber:
    """Fish weight in lb: "NNlbs", "NN lb", "NN lb N oz", plain numbers."""
    text = clean_text(value) if isinstance(value, str) else None
    if text:
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:lbs?|#)\.?\s*(?:(\d+(?:\.\d+)?)\s*oz\.?)?",
                         text.lower())
        if m:
            lb = float(m.group(1)) + (float(m.group(2)) / 16 if m.group(2) else 0.0)
            return ParsedNumber(round(lb, 2))
    return parse_number(value, units=("lbs", "lb", "pounds"))


MOON_PHASES = {
    "new moon": 0.0, "new": 0.0,
    "waxing crescent": None, "first quarter": 50.0, "waxing gibbous": None,
    "full moon": 100.0, "full": 100.0,
    "waning gibbous": None, "last quarter": 50.0, "third quarter": 50.0,
    "waning crescent": None,
}


def parse_moon(value: Any) -> tuple[Optional[float], Optional[str], Optional[str]]:
    """Moon cell -> (illumination %, phase name, warning category).

    Accepts "NN% Waxing Gibbous", "NN% (Last Quarter)", "New moon",
    "Full Moon", "First Quarter" and plain numbers (percent; values below 1
    with a fraction are read as a 0-1 fraction).
    """
    if value is None:
        return None, None, None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        pct = float(value)
        if 0 < pct < 1:
            pct *= 100
        return (round(pct, 1), None, None) if 0 <= pct <= 100 else (None, None, "unparsed_value")
    text = clean_text(value)
    if not text:
        return None, None, None
    low = text.lower()
    pct = None
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", low)
    if m:
        pct = float(m.group(1))
        low = (low[:m.start()] + low[m.end():])
    elif re.fullmatch(r"\d+(?:\.\d+)?", low):
        return parse_moon(float(low))
    name = re.sub(r"[()]", " ", low)
    name = re.sub(r"\s+", " ", name).strip()
    if name in ("new", "full"):
        name += " moon"
    if name == "third quarter":
        name = "last quarter"
    if name and name not in MOON_PHASES:
        return pct, None, "unparsed_value"
    if pct is None and name:
        pct = MOON_PHASES[name]
    return pct, name or None, None


def parse_yes_no(value: Any) -> Optional[bool]:
    text = (clean_text(value) or "").lower()
    if text in ("yes", "y", "true", "1"):
        return True
    if text in ("no", "n", "false", "0"):
        return False
    return None


_TIME_RE = re.compile(r"^(\d{1,2})(?::?(\d{2}))?\s*(am|pm|a|p)?\.?$")


def parse_time(value: Any) -> Optional[time]:
    """Cell -> time of day. Accepts time/datetime values, Excel day fractions
    and text like "6:30", "0630", "6:30 pm", "6pm"."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.time().replace(second=0, microsecond=0)
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 0 <= value < 1:
            minutes = round(value * 24 * 60) % (24 * 60)
            return time(minutes // 60, minutes % 60)
        return None
    text = (clean_text(value) or "").lower().replace(" ", "")
    m = _TIME_RE.match(text)
    if not m:
        return None
    hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm.startswith("p") else 0)
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


def parse_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return (datetime(1899, 12, 30) + timedelta(days=float(value))).date()
    text = clean_text(value)
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _minutes(t: time) -> int:
    return t.hour * 60 + t.minute


@dataclasses.dataclass
class TimeFix:
    end_minutes: int                 # minutes after start-day midnight (may exceed 1440)
    kind: Optional[str] = None       # None | "overnight" | "missing_pm"
    ambiguous: bool = False
    reason: str = ""


def resolve_end_time(start: time, end: time, sunrise: Optional[time] = None,
                     sunset: Optional[time] = None) -> TimeFix:
    """Make the end time come after the start time.

    When end < start the trip either ran past midnight or the end was typed
    without pm. Both readings are tried and the shorter trip wins. The pick is
    flagged as ambiguous when it is still implausibly long, or when it is an
    overnight trip that started in daylight (before sunset) and lasted more
    than a typical session.
    """
    s, e = _minutes(start), _minutes(end)
    if e >= s:
        return TimeFix(e)
    candidates = []
    if e < 12 * 60 and e + 12 * 60 > s:
        candidates.append(("missing_pm", e + 12 * 60))
    candidates.append(("overnight", e + 24 * 60))
    kind, end_min = min(candidates, key=lambda c: c[1])
    hours = (end_min - s) / 60
    fix = TimeFix(end_min, kind)
    if hours > MAX_PLAUSIBLE_HOURS:
        fix.ambiguous = True
        fix.reason = f"{kind} reading still gives a {hours:g} h trip"
    elif kind == "overnight" and hours > LONG_DAYLIGHT_OVERNIGHT_HOURS:
        daylight_start = (sunset is not None and s < _minutes(sunset)
                          and (sunrise is None or s >= _minutes(sunrise)))
        if daylight_start:
            fix.ambiguous = True
            fix.reason = f"overnight trip of {hours:g} h starting before sunset"
    return fix


# ---------------------------------------------------------------------------
# Workbook access
# ---------------------------------------------------------------------------

def _norm_header(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def log_field(header: Any) -> Optional[str]:
    """Field name the importer reads a Log column header as (None: ignored).
    The exporter uses it too, so both sides share one column mapping."""
    return LOG_COLUMNS.get(_norm_header(header))


def _find_sheet(wb, name: str):
    for ws_name in wb.sheetnames:
        if _norm_header(ws_name) == name.lower():
            return wb[ws_name]
    return None


def read_log_rows(ws, report: ImportReport) -> list[tuple[int, dict[str, Any]]]:
    """Rows of the Log sheet as (sheet row number, {field: raw value})."""
    rows = ws.iter_rows(values_only=True)
    header = next(rows, None) or ()
    index: dict[str, int] = {}
    for i, h in enumerate(header):
        if not _norm_header(h):
            continue
        field = log_field(h)
        if field is None:
            report.warn("Log header", "unknown_column", f"column '{clean_text(h)}' ignored")
        elif field not in index:
            index[field] = i
    if "date" not in index:
        raise ValueError("Log sheet has no 'Date' column in its first row")
    out = []
    for n, row in enumerate(rows, start=2):
        values = {f: (row[i] if i < len(row) else None) for f, i in index.items()}
        if all(clean_text(v) is None for v in values.values()):
            continue
        out.append((n, values))
    return out


# ---------------------------------------------------------------------------
# Log rows -> trips
# ---------------------------------------------------------------------------

def _raw_text(values: dict[str, Any]) -> str:
    def enc(v: Any) -> Any:
        if isinstance(v, (datetime, date, time)):
            return v.isoformat()
        return v
    return json.dumps({k: enc(v) for k, v in values.items() if clean_text(v) is not None},
                      sort_keys=True, default=str)


def _source_key(trip_date: date, start: Optional[time], spot_cell: Optional[str],
                occurrence: int) -> str:
    ident = "|".join([
        "Log", trip_date.isoformat(),
        start.strftime("%H:%M") if start else "",
        (spot_cell or "").lower(), str(occurrence),
    ])
    return "xlsx:" + hashlib.sha256(ident.encode()).hexdigest()[:24]


def _spot_matched_exactly(spot: Spot, query: str) -> bool:
    """True unless find_spot needed its fuzzy (difflib) fallback."""
    q = db._norm(query)
    return q == db._norm(spot.name) or q in {db._norm(a) for a in spot.aliases}


@dataclasses.dataclass
class PreparedRow:
    trip: Trip
    spot_ids: list[int]
    lures: list[tuple[str, Optional[float]]]
    observations: list[dict]


class _RowContext:
    """Collects warnings for one row: report entries plus trip.import_flags."""

    def __init__(self, report: ImportReport, row_num: int):
        self.report = report
        self.where = f"Log row {row_num}"
        self.flags: list[dict] = []

    def warn(self, category: str, message: str, **extra: Any) -> None:
        self.report.warn(self.where, category, message)
        self.flags.append({"category": category, "message": message, **extra})


def _num(ctx: _RowContext, label: str, value: Any, units: Iterable[str] = (),
         text_category: Optional[str] = None) -> ParsedNumber:
    """parse_number() plus a row warning for anything it had to repair.
    With ``text_category``, non-numeric text is expected (kept by the caller)."""
    p = parse_number(value, units)
    if p.flag == "unparsed_value" and text_category:
        ctx.warn(text_category, f"{label}: text '{p.text}' kept as text",
                 column=label, original=p.text)
    elif p.flag == "excel_date_range":
        ctx.warn(p.flag, f"{label}: date cell read back as range {p.text} "
                 f"(stored midpoint {_fmt_num(p.value)}; Excel turns a typed fraction "
                 "into a date too, so check the sheet if it was one)",
                 column=label, original=p.text, stored=p.value)
    elif p.flag == "range_value":
        ctx.warn(p.flag, f"{label}: range {p.text} stored as midpoint {_fmt_num(p.value)}",
                 column=label, original=p.text, stored=p.value)
    elif p.flag == "open_ended_value":
        ctx.warn(p.flag, f"{label}: open-ended '{p.text}' stored as {_fmt_num(p.value)}",
                 column=label, original=p.text, stored=p.value)
    elif p.flag == "unparsed_value":
        ctx.warn(p.flag, f"{label}: could not read '{p.text}' as a number",
                 column=label, original=p.text)
    return p


def _resolve_spot_cell(cell: Any, ctx: _RowContext, db_path: Path) -> list[Spot]:
    spots: list[Spot] = []
    for part in split_multi(cell):
        spot = db.find_spot(part, db_path)
        if spot is not None and not _spot_matched_exactly(spot, part):
            ctx.warn("spot_fuzzy_match", f"Spot '{part}' matched '{spot.name}'")
        if spot is None:
            ctx.warn("unknown_spot", f"Spot '{part}' not in the gazetteer; "
                     "created a placeholder spot without coordinates")
            spot_id = db.upsert_spot(Spot(name=part, confidence="low",
                                          notes=PLACEHOLDER_SPOT_NOTE), db_path)
            spot = db.get_spot(spot_id, db_path)
            ctx.report.created_spots.append(part)
        if spot.id not in {s.id for s in spots}:
            spots.append(spot)
    return spots


def _is_placeholder(values: dict[str, Any]) -> bool:
    return all(clean_text(values.get(f)) is None for f in CONTENT_FIELDS)


def prepare_row(row_num: int, values: dict[str, Any], trip_date: date,
                source_key: str, report: ImportReport, db_path: Path) -> PreparedRow:
    ctx = _RowContext(report, row_num)

    # --- spots
    spot_cell = ", ".join(split_multi(values.get("spot"))) or None
    spots = _resolve_spot_cell(values.get("spot"), ctx, db_path)
    first = spots[0] if spots else None
    tz = resolve_tz(first.lat, first.lon) if first else config.DEFAULT_TZ

    # --- times
    start = parse_time(values.get("start"))
    end = parse_time(values.get("end"))
    for label, raw, parsed in (("Start Time", values.get("start"), start),
                               ("End Time", values.get("end"), end)):
        if parsed is None and clean_text(raw) is not None:
            ctx.warn("unparsed_value", f"{label}: could not read '{clean_text(raw)}' as a time",
                     column=label, original=clean_text(raw))
    start_local = end_local = None
    duration = None
    if start is not None:
        start_dt = datetime.combine(trip_date, start)
        start_local = start_dt.isoformat()
        if end is not None:
            fix = resolve_end_time(start, end, parse_time(values.get("sunrise")),
                                   parse_time(values.get("sunset")))
            end_dt = datetime.combine(trip_date, time()) + timedelta(minutes=fix.end_minutes)
            end_local = end_dt.isoformat()
            duration = round((end_dt - start_dt).total_seconds() / 3600, 2)
            if fix.kind:
                original = f"{start.strftime('%H:%M')}-{end.strftime('%H:%M')}"
                category = "time_overnight" if fix.kind == "overnight" else "time_missing_pm"
                ctx.warn(category, f"end {end.strftime('%H:%M')} before start "
                         f"{start.strftime('%H:%M')}: read as {end_dt.strftime('%H:%M')}"
                         f"{' next day' if fix.kind == 'overnight' else ''}",
                         original=original, stored=end_local)
                if fix.ambiguous:
                    ctx.warn("time_ambiguous", f"check end time: {fix.reason}",
                             original=original)
    elif end is not None:
        end_local = datetime.combine(trip_date, end).isoformat()
        ctx.warn("time_missing_start", "end time without a start time")

    # --- conditions
    moon_pct, moon_phase, moon_flag = parse_moon(values.get("moon"))
    if moon_flag:
        ctx.warn(moon_flag, f"Moon Phase: could not read '{clean_text(values.get('moon'))}'",
                 column="Moon Phase (%)", original=clean_text(values.get("moon")))
    wave = _num(ctx, "Wave Height", values.get("wave_height"), ("ft", "feet", "'"),
                text_category="sea_state_text")
    sea_state = None
    if wave.text and wave.flag in ("excel_date_range", "range_value"):
        sea_state = f"{wave.text} ft"
    elif wave.flag == "unparsed_value":
        sea_state = wave.text.lower()           # e.g. "calm", "choppy"
    wind_dir = clean_text(values.get("wind_dir"))
    high_tide = parse_time(values.get("high_tide_time"))
    if high_tide is None and clean_text(values.get("high_tide_time")) is not None:
        ctx.warn("unparsed_value", "High Tide Time: could not read "
                 f"'{clean_text(values.get('high_tide_time'))}' as a time")
    bait_present = parse_yes_no(values.get("bait_present"))
    if bait_present is None and clean_text(values.get("bait_present")) is not None:
        ctx.warn("unparsed_value", f"Bait Present: '{clean_text(values.get('bait_present'))}'"
                 " is not Yes/No")
    trip_type = (clean_text(values.get("type")) or "").lower() or None
    if trip_type is not None and trip_type not in ("surf", "boat"):
        ctx.warn("unparsed_value", f"Type: '{clean_text(values.get('type'))}' is not Surf/Boat")
        trip_type = None
    season = clean_text(values.get("season"))
    tide = split_multi(values.get("tide"), lower=True)
    bait = split_multi(values.get("bait_type"), lower=True)
    condition = clean_text(values.get("condition"))
    clarity = clean_text(values.get("water_clarity"))

    trip = Trip(
        trip_date=trip_date.isoformat(),
        start_local=start_local, end_local=end_local, tz=tz,
        duration_hours=duration,
        location_name=spot_cell,
        trip_type=trip_type,
        season=season.title() if season else None,
        bait_present=bait_present,
        bait_type=", ".join(bait) or None,
        water_clarity=clarity.lower() if clarity else None,
        notes=(str(values["notes"]).strip() or None) if values.get("notes") is not None else None,
        comments=(str(values["comments"]).strip() or None)
        if values.get("comments") is not None else None,
        raw_text=_raw_text(values),
        source="xlsx",
        obs_condition=condition.lower() if condition else None,
        obs_wind_dir=wind_dir.upper() if wind_dir else None,
        obs_wind_speed_mph=_num(ctx, "Wind Speed (Avg)", values.get("wind_speed"),
                                ("mph",)).value,
        obs_wind_gust_mph=_num(ctx, "Wind Gust", values.get("wind_gust"), ("mph",)).value,
        obs_wave_height_ft=wave.value,
        obs_sea_state=sea_state,
        obs_tide=", ".join(tide) or None,
        obs_high_tide_time=high_tide.strftime("%H:%M") if high_tide else None,
        obs_high_tide_location=clean_text(values.get("high_tide_location")),
        obs_barometer_inhg=_num(ctx, "Barometer", values.get("barometer"),
                                ("inhg", "in", '"')).value,
        obs_water_temp_f=_num(ctx, "Water Temp", values.get("water_temp"),
                              ("°f", "f", "°", "degrees")).value,
        obs_air_temp_f=_num(ctx, "Ambient Temp", values.get("air_temp"),
                            ("°f", "f", "°", "degrees")).value,
        obs_moon_illumination_pct=moon_pct,
        obs_moon_phase=moon_phase,
        source_key=source_key,
    )

    # --- lures and lure weights (oz)
    lure_names = split_multi(values.get("lures"), lower=True)
    weight_cells = ([values.get("weight")] if not isinstance(values.get("weight"), str)
                    else split_multi(values.get("weight")))
    weights = [_num(ctx, "Weight", w, ("ounces", "ounce", "oz")).value for w in weight_cells]
    weights = [w for w in weights if w is not None]
    lures: list[tuple[str, Optional[float]]] = [(name, None) for name in lure_names]
    if weights:
        if len(weights) == len(lures):
            lures = [(name, w) for (name, _), w in zip(lures, weights)]
        elif lures:
            lures[0] = (lures[0][0], weights[0])
            ctx.warn("weight_lure_mismatch", f"{len(weights)} weight(s) for {len(lures)} "
                     "lure(s); first weight put on the first lure",
                     original=clean_text(values.get("weight")))
        else:
            ctx.warn("weight_lure_mismatch", "Weight without a lure; not stored",
                     original=clean_text(values.get("weight")))

    # --- catches
    observations = _prepare_catches(ctx, values)

    trip.import_flags = json.dumps(ctx.flags) if ctx.flags else None
    return PreparedRow(trip, [s.id for s in spots], lures, observations)


def _prepare_catches(ctx: _RowContext, values: dict[str, Any]) -> list[dict]:
    caught = parse_yes_no(values.get("fish_caught"))
    if caught is None and clean_text(values.get("fish_caught")) is not None:
        ctx.warn("unparsed_value", f"Fish Caught: '{clean_text(values.get('fish_caught'))}'"
                 " is not Yes/No")
    species = [s.title() for s in split_multi(values.get("species"), lower=True)]
    raw_qty = values.get("qty")
    qtys = split_multi(raw_qty) if isinstance(raw_qty, str) else (
        [raw_qty] if raw_qty is not None else [])
    qty_vals = [_num(ctx, "Qty", q).value for q in qtys]
    raw_w = values.get("max_weight")
    w_cells = split_multi(raw_w) if isinstance(raw_w, str) else (
        [raw_w] if raw_w is not None else [])
    w_vals = []
    for w in w_cells:
        p = parse_weight_lb(w)
        if p.flag:
            ctx.warn(p.flag, f"Max Weight: '{clean_text(w)}' stored as {p.value}",
                     column="Max Weight", original=clean_text(w))
        w_vals.append(p.value)

    if not species and not any(q is not None for q in qty_vals) and not w_vals:
        if caught:
            ctx.warn("catch_qty_unknown", "Fish Caught = Yes without species/qty: "
                     "stored one catch of unknown species")
            return [{"species": None, "qty": 1, "max_weight_lb": None,
                     "notes": "Fish Caught = Yes; species and qty not recorded"}]
        return []

    n = max(len(species), 1)
    if len(species) > 1 and (len(qty_vals) not in (0, n) or len(w_vals) not in (0, n)):
        ctx.warn("catch_mismatch", f"{len(species)} species but {len(qty_vals)} qty and "
                 f"{len(w_vals)} weight value(s); extra values go on the first species")
    obs = []
    for i in range(n):
        sp = species[i] if i < len(species) else None
        if len(qty_vals) == n:
            q = qty_vals[i]
        else:
            q = qty_vals[0] if (i == 0 and qty_vals) else None
        if len(w_vals) == n:
            w = w_vals[i]
        else:
            w = max((v for v in w_vals if v is not None), default=None) if i == 0 else None
        note = None
        if q is None:
            q = 1
            note = "qty not recorded"
            ctx.warn("catch_qty_unknown", f"{sp or 'catch'}: qty not recorded, stored 1")
        obs.append({"species": sp, "qty": int(round(q)), "max_weight_lb": w, "notes": note})
    if caught is False and any(o["qty"] > 0 for o in obs):
        ctx.warn("catch_conflict", "Fish Caught = No but species/qty filled; kept the catch")
    return obs


_TRIP_COLS = [f.name for f in dataclasses.fields(Trip) if f.name != "id"]


def _insert_prepared(prepared: PreparedRow, db_path: Path) -> int:
    """Insert trip, spot links, lures and catches in one transaction."""
    values = db._fill_trip_times(prepared.trip)
    cols = ", ".join(_TRIP_COLS)
    marks = ", ".join(f":{k}" for k in _TRIP_COLS)
    with db.connect(db_path) as conn:
        trip_id = conn.execute(f"INSERT INTO trips ({cols}) VALUES ({marks})",
                               values).lastrowid
        db._link_spots(conn, trip_id, prepared.spot_ids)
        conn.executemany(
            "INSERT INTO trip_lures (trip_id, lure, lure_oz, position) VALUES (?,?,?,?)",
            [(trip_id, lure, oz, i) for i, (lure, oz) in enumerate(prepared.lures)],
        )
        for o in prepared.observations:
            conn.execute(
                "INSERT INTO observations (trip_id, who, species, qty, max_weight_lb, notes) "
                "VALUES (?, 'me', ?, ?, ?, ?)",
                (trip_id, o["species"], o["qty"], o["max_weight_lb"], o["notes"]),
            )
    return trip_id


def import_log(ws, report: ImportReport, db_path: Path) -> None:
    rows = read_log_rows(ws, report)
    report.rows_read = len(rows)
    with db.connect(db_path) as conn:
        existing = dict(conn.execute(
            "SELECT source_key, raw_text FROM trips WHERE source_key IS NOT NULL"))
    seen: Counter = Counter()
    for row_num, values in rows:
        where = f"Log row {row_num}"
        trip_date = parse_date(values.get("date"))
        if trip_date is None:
            report.skip("no_date", where=where,
                        message=f"no readable date ('{clean_text(values.get('date'))}')")
            continue
        if _is_placeholder(values):
            report.skip("incomplete_row", where=where,
                        message="only date/season/times filled; not imported")
            report.warnings["incomplete_row"] += 1
            continue
        start = parse_time(values.get("start"))
        spot_cell = ", ".join(split_multi(values.get("spot"), lower=True)) or None
        ident = (trip_date, start, spot_cell)
        seen[ident] += 1
        key = _source_key(trip_date, start, spot_cell, seen[ident])
        if key in existing:
            report.skip("already_imported")
            if existing[key] != _raw_text(values):
                report.warn(where, "changed_since_import",
                            "row changed since it was imported; stored trip not updated")
            continue
        prepared = prepare_row(row_num, values, trip_date, key, report, db_path)
        _insert_prepared(prepared, db_path)
        existing[key] = prepared.trip.raw_text
        report.imported += 1


# ---------------------------------------------------------------------------
# Notes sheets -> tips
# ---------------------------------------------------------------------------

SEASON_WORDS = {"spring": "Spring", "summer": "Summer", "fall": "Fall",
                "autumn": "Fall", "winter": "Winter"}
MONTH_SEASONS = {
    "january": "Winter", "february": "Winter", "march": "Spring", "april": "Spring",
    "may": "Spring", "june": "Summer", "july": "Summer", "august": "Summer",
    "september": "Fall", "october": "Fall", "november": "Fall", "december": "Winter",
}
_MONTH_NUM_SEASON = {1: "Winter", 2: "Winter", 3: "Spring", 4: "Spring", 5: "Spring",
                     6: "Summer", 7: "Summer", 8: "Summer", 9: "Fall", 10: "Fall",
                     11: "Fall", 12: "Winter"}
_SHEET_HEADERS = {"tips", "notes", "fl notes", "note"}


def detect_season(*texts: Optional[str]) -> Optional[str]:
    """Season named in the texts (season words first, then a leading M/D date,
    then month names). None when absent or contradictory."""
    for pass_ in ("season", "date", "month"):
        found = set()
        for text in texts:
            low = (text or "").lower()
            if pass_ == "season":
                found |= {SEASON_WORDS[w] for w in re.findall(
                    r"\b(spring|summer|fall|autumn|winter)\b", low)}
            elif pass_ == "date":
                m = re.match(r"\s*(\d{1,2})/(\d{1,2})(?:/\d{2,4})?\b", low)
                if m and 1 <= int(m.group(1)) <= 12:
                    found.add(_MONTH_NUM_SEASON[int(m.group(1))])
            else:
                for word in re.findall(r"\b(january|february|march|april|june|july|august|"
                                       r"september|october|november|december|"
                                       r"sept|oct|nov|dec|jan|feb|mar|apr|jun|jul|aug)\b",
                                       low):
                    full = next(k for k in MONTH_SEASONS if k.startswith(word))
                    found.add(MONTH_SEASONS[full])
                if re.search(r"\b(?:in|early|late|mid) may\b|\bmay \d", low):
                    found.add("Spring")
        if len(found) == 1:
            return found.pop()
        if len(found) > 1:
            return None
    return None


def _spot_labels(db_path: Path) -> list[tuple[str, int]]:
    with db.connect(db_path) as conn:
        rows = conn.execute("SELECT name, id FROM spots UNION ALL "
                            "SELECT alias, spot_id FROM spot_aliases").fetchall()
    labels = [(str(label).lower(), sid) for label, sid in rows if label and len(label) >= 4]
    return sorted(labels, key=lambda x: -len(x[0]))


def detect_spot(label: Optional[str], text: str, labels: list[tuple[str, int]],
                db_path: Path) -> Optional[int]:
    """Spot of a note: its label cell when that names a spot exactly, else the
    one spot (name or alias, 4+ characters) the text mentions."""
    if label:
        spot = db.find_spot(label, db_path, cutoff=1.0)
        if spot is not None:
            return spot.id
    low = text.lower()
    found = {sid for name, sid in labels
             if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", low)}
    return found.pop() if len(found) == 1 else None


@dataclasses.dataclass
class Note:
    text: str
    label: Optional[str] = None
    heading: Optional[str] = None


def read_notes(ws) -> list[Note]:
    """Notes of a free-text sheet.

    Each non-empty row is one note. A row with several cells is "label: text"
    (the first cell is the label, e.g. a season or a spot). A lone short cell
    (up to 3 words) at the top of a block of rows (blocks are separated by
    blank rows), or a lone year or season phrase anywhere, is a heading for
    the rest of its block rather than a note; it still prefixes those notes.
    A first-row title like "tips" is skipped.
    """
    raw_rows: list[Optional[list[str]]] = []
    for row in ws.iter_rows(values_only=True):
        cells = [clean_text(v) for v in row]
        cells = [c for c in cells if c]
        raw_rows.append(cells or None)
    notes: list[Note] = []
    heading: Optional[str] = None
    block_start = True
    first = True
    for i, cells in enumerate(raw_rows):
        if cells is None:
            heading, block_start = None, True
            continue
        if first:
            first = False
            if len(cells) == 1 and cells[0].lower() in _SHEET_HEADERS:
                continue
        next_nonblank = i + 1 < len(raw_rows) and raw_rows[i + 1] is not None
        if len(cells) == 1:
            cell = cells[0]
            words = cell.split()
            is_year = re.fullmatch(r"(19|20)\d{2}", cell) is not None
            is_season = (detect_season(cell) is not None and len(words) <= 3
                         and re.search(r"\b(spring|summer|fall|autumn|winter)\b", cell.lower()))
            short_top = block_start and len(words) <= 3 and not re.search(r"[.:;!?]", cell)
            if next_nonblank and (is_year or is_season or short_top):
                heading = cell
                block_start = False
                continue
            notes.append(Note(text=cell, heading=heading))
        else:
            notes.append(Note(text=" ".join(cells[1:]), label=cells[0], heading=heading))
        block_start = False
    return notes


def _tip_key(sheet: str, text: str) -> str:
    norm = re.sub(r"\s+", " ", text).strip().lower()
    return "xlsx:" + hashlib.sha256(f"{sheet}|{norm}".encode()).hexdigest()[:24]


def import_tips(wb, report: ImportReport, db_path: Path) -> None:
    labels = _spot_labels(db_path)
    for sheet_name, region in (("Notes", None), ("FL Notes", "Florida")):
        ws = _find_sheet(wb, sheet_name)
        if ws is None:
            continue
        source = f"xlsx:{ws.title}"
        for note in read_notes(ws):
            parts = [p for p in (note.heading, note.label) if p]
            full_text = ": ".join(parts + [note.text])
            key = _tip_key(ws.title, full_text)
            with db.connect(db_path) as conn:
                if conn.execute("SELECT 1 FROM tips WHERE source_key=?", (key,)).fetchone():
                    report.tips_existing[ws.title] += 1
                    continue
            season = detect_season(note.label, note.heading) or detect_season(note.text)
            spot_id = detect_spot(note.label, note.text, labels, db_path)
            if spot_id is None and note.label is None and len(note.text.split()) <= 4:
                spot_id = detect_spot(note.text, "", labels, db_path)
            conditions = {"region": region} if region else None
            with db.connect(db_path) as conn:
                conn.execute(
                    "INSERT INTO tips (text, spot_id, season, conditions, source, source_key) "
                    "VALUES (?,?,?,?,?,?)",
                    (full_text, spot_id, season,
                     json.dumps(conditions) if conditions else None, source, key),
                )
            report.tips_imported[ws.title] += 1


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _ensure_spots_loaded(db_path: Path, report: ImportReport) -> None:
    """Load $FISHING_LOG_DATA_DIR/spots.json when the gazetteer is empty."""
    with db.connect(db_path) as conn:
        if conn.execute("SELECT COUNT(*) FROM spots").fetchone()[0]:
            return
    seed = Path(config.DATA_DIR) / "spots.json"
    if seed.exists():
        report.spots_loaded = db.load_spots(seed, db_path)


def _run(path: Path, db_path: Path, report: ImportReport) -> None:
    import openpyxl

    db.init_db(db_path)
    _ensure_spots_loaded(db_path, report)
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        log_ws = _find_sheet(wb, "Log")
        if log_ws is None:
            raise ValueError(f"{path}: no 'Log' sheet (found: {', '.join(wb.sheetnames)})")
        import_log(log_ws, report, db_path)
        import_tips(wb, report, db_path)
    finally:
        wb.close()


def import_workbook(path: Optional[Path] = None, db_path: Optional[Path] = None,
                    dry_run: bool = False) -> ImportReport:
    """Import a Fishing Log workbook. With ``dry_run``, the import runs
    against a temporary copy of the database, which is then thrown away, so
    the report shows exactly what a real run would do."""
    path = Path(path) if path else Path(config.DATA_DIR) / DEFAULT_FILENAME
    if not path.exists():
        raise FileNotFoundError(f"Workbook not found: {path}")
    db_path = Path(db_path) if db_path else Path(config.DB_PATH)
    report = ImportReport(path=str(path), dry_run=dry_run)
    if not dry_run:
        _run(path, db_path, report)
        return report
    with tempfile.TemporaryDirectory(prefix="fishing-log-dry-run-") as tmp:
        tmp_db = Path(tmp) / "dry_run.db"
        if db_path.exists():
            src = sqlite3.connect(db_path)
            dst = sqlite3.connect(tmp_db)
            try:
                src.backup(dst)
            finally:
                src.close()
                dst.close()
        _run(path, tmp_db, report)
    return report

