"""Export the log_sheet view to a "Fishing Log" workbook (.xlsx).

``fishing-log export-xlsx [-o PATH] [--since DATE] [--until DATE] [--force]``
writes one **Log** sheet: the log_sheet view's 31 columns, in order, with the
original sheet's headers and units (mph, ft, inHg, deg F, lb, oz). Each
header is checked against import-xlsx's column mapping
(:func:`pipeline.import_xlsx.log_field`), and cells are written in the form
the importer reads:

- Date is a date cell; Start/End Time, Sunrise, Sunset and High Tide Time are
  time-of-day cells.
- Numeric columns stay numbers; a single lure Weight is a number, several are
  ``"a, b"`` text like the other multi-valued cells.
- With several species on a trip, Qty and Max Weight list one value per
  species (``"2, 1"``) instead of the view's total / overall max, so
  importing the file again stores the same catches.

Importing an export into an empty database gives the same log_sheet rows
(see tests/test_export_xlsx.py). The export is not meant to be imported back
into the database it came from: trips whose Spot text differs from the
canonical spot names would get new source keys and be imported twice.
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Optional

import config
from pipeline import db
from pipeline.import_xlsx import log_field

SHEET_NAME = "Log"
EXPORT_DIRNAME = "exports"

DATE_FORMAT = "m/d/yyyy"
TIME_FORMAT = "h:mm AM/PM"

# import-xlsx field names (see LOG_COLUMNS there) by cell kind.
DATE_FIELDS = {"date"}
TIME_FIELDS = {"start", "end", "sunrise", "sunset", "high_tide_time"}

# Column widths (characters) for the wide free-text columns; others get
# max(header length, 10).
WIDE_FIELDS = {"notes": 40, "comments": 40, "spot": 24, "lures": 24, "bait_type": 18,
               "species": 20, "high_tide_location": 20, "tide": 18}


def default_output_path(today: Optional[date] = None) -> Path:
    """``$FISHING_LOG_DATA_DIR/exports/Fishing Log YYYY-MM-DD.xlsx``."""
    stamp = (today or date.today()).isoformat()
    return Path(config.DATA_DIR) / EXPORT_DIRNAME / f"Fishing Log {stamp}.xlsx"


def column_fields() -> list[tuple[str, str]]:
    """(header, import field) for every log_sheet column, in sheet order.
    Fails when the view has a column import-xlsx would not read back."""
    out = []
    for header in db.LOG_SHEET_COLUMNS:
        field = log_field(header)
        if field is None:
            raise ValueError(f"log_sheet column '{header}' has no import-xlsx mapping")
        out.append((header, field))
    return out


@dataclasses.dataclass
class ExportResult:
    path: Path
    rows: int


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

def _where(since: Optional[str], until: Optional[str], col: str) -> tuple[str, list]:
    clauses, params = [], []
    if since:
        clauses.append(f"{col} >= ?")
        params.append(since)
    if until:
        clauses.append(f"{col} <= ?")
        params.append(until)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _species_breakdown(conn, trip_ids: list[int]) -> dict[int, list[tuple]]:
    """{trip_id: [(species, qty, max_weight_lb), ...]} for my catches, in the
    view's Species order (first seen)."""
    if not trip_ids:
        return {}
    out: dict[int, list[tuple]] = {}
    marks = ",".join("?" * len(trip_ids))
    for trip_id, species, qty, weight in conn.execute(
        f"""SELECT trip_id, species, SUM(qty), MAX(max_weight_lb) FROM observations
            WHERE who = 'me' AND species IS NOT NULL AND trip_id IN ({marks})
            GROUP BY trip_id, species ORDER BY trip_id, MIN(id)""", trip_ids):
        out.setdefault(trip_id, []).append((species, qty, weight))
    return out


def fetch_rows(db_path: Optional[Path] = None, since: Optional[str] = None,
               until: Optional[str] = None) -> list[dict]:
    """log_sheet rows (optionally limited to Date in [since, until]), with Qty
    and Max Weight split per species where a trip has several."""
    with db.connect(db_path) as conn:
        where, params = _where(since, until, '"Date"')
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM log_sheet{where}", params)]
        # Same filter and ORDER BY as the view, so ids line up with its rows.
        where, params = _where(since, until, "trip_date")
        ids = [r[0] for r in conn.execute(
            f"SELECT id FROM trips{where} ORDER BY trip_date, start_local, id", params)]
        if len(ids) != len(rows):
            raise RuntimeError("log_sheet rows do not line up with trips")
        breakdown = _species_breakdown(conn, ids)
    for trip_id, row in zip(ids, rows):
        per_species = breakdown.get(trip_id, [])
        if len(per_species) < 2 or sum(q or 0 for _, q, _ in per_species) != row["Qty"]:
            continue    # one species, or catches without a species: keep the totals
        row["Qty"] = ", ".join(f"{q:g}" for _, q, _ in per_species)
        weights = [w for _, _, w in per_species]
        if all(w is not None for w in weights):
            row["Max Weight"] = ", ".join(f"{w:g}" for w in weights)
    return rows


# ---------------------------------------------------------------------------
# Cells
# ---------------------------------------------------------------------------

def _hhmm(text: str) -> time:
    return datetime.strptime(text, "%H:%M").time()


def cell_value(field: str, value: Any) -> Any:
    """log_sheet value -> the cell value import-xlsx reads back the same way."""
    if value is None or value == "":
        return None
    if field in DATE_FIELDS:
        return date.fromisoformat(value)
    if field in TIME_FIELDS:
        return _hhmm(value)
    if field == "weight" and isinstance(value, str) and "," not in value:
        try:
            return float(value)
        except ValueError:
            return value
    return value


def write_workbook(rows: list[dict], path: Path) -> None:
    import openpyxl
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    columns = column_fields()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([h for h, _ in columns])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in rows:
        ws.append([cell_value(field, row.get(header)) for header, field in columns])
    for i, (header, field) in enumerate(columns, start=1):
        letter = get_column_letter(i)
        ws.column_dimensions[letter].width = WIDE_FIELDS.get(field, max(len(header) + 2, 10))
        fmt = (DATE_FORMAT if field in DATE_FIELDS
               else TIME_FORMAT if field in TIME_FIELDS else None)
        if fmt:
            for (cell,) in ws.iter_rows(min_row=2, min_col=i, max_col=i):
                cell.number_format = fmt
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = ws.dimensions
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def export_workbook(path: Optional[Path] = None, db_path: Optional[Path] = None,
                    since: Optional[str] = None, until: Optional[str] = None,
                    force: bool = False) -> ExportResult:
    """Write the log_sheet view to ``path`` (default: :func:`default_output_path`).
    Refuses to overwrite an existing file unless ``force``."""
    for label, value in (("--since", since), ("--until", until)):
        if value:
            try:
                date.fromisoformat(value)
            except ValueError:
                raise ValueError(f"{label}: expected YYYY-MM-DD, got '{value}'") from None
    path = Path(path) if path else default_output_path()
    if path.suffix.lower() != ".xlsx":
        raise ValueError(f"{path}: output must be an .xlsx file")
    if path.exists() and not force:
        raise FileExistsError(f"{path} exists (use --force to overwrite)")
    rows = fetch_rows(db_path, since, until)
    write_workbook(rows, path)
    return ExportResult(path, len(rows))
