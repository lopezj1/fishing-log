"""Tests for the .xlsx exporter (pipeline/export_xlsx.py).

Synthetic data only. The round-trip tests import a workbook built with the
import tests' helpers, export it, import the export into a fresh database and
check that both databases show the same log_sheet rows.
"""

import sys
from datetime import date, datetime, time

import openpyxl
import pytest

from pipeline import db
from pipeline import export_xlsx as ex
from pipeline import import_xlsx as ix
from pipeline.models import Observation, Trip
from test_import_xlsx import FULL_ROW, SEED, make_workbook, row

ROUND_TRIP_ROWS = [
    FULL_ROW,
    # several species: per-species Qty / Max Weight must survive
    row(Date=datetime(2024, 5, 3), Spot="sb", Start_Time=time(17, 0), End_Time=time(20, 0),
        Fish_Caught="yes", Species="Striped Bass, Bluefish", Qty="2, 1",
        Max_Weight="10lbs, 3lbs", Lures="popper, bucktail", Weight="2, 1/2",
        Tide="Outgoing", Type="Boat", Bait_Present="No"),
    # overnight trip, sea-state text, fish caught without species
    row(Date=datetime(2024, 4, 2), Spot="Example Jetty", Start_Time=time(22, 0),
        End_Time=time(1, 0), Wave_Height="calm", Fish_Caught="Yes",
        Moon_Phase_pct="Full Moon", Water_Clarity="Murky"),
    # unknown spot -> placeholder; nothing caught
    row(Date=datetime(2024, 7, 1), Spot="Example Jetty, Mystery Cove", Fish_Caught="No",
        Notes="multi\nline note", Comments="nothing doing"),
]


def _cells(path):
    wb = openpyxl.load_workbook(path, data_only=True)
    try:
        ws = wb["Log"]
        return [list(r) for r in ws.iter_rows(values_only=True)]
    finally:
        wb.close()


@pytest.fixture
def seeded(tmp_db):
    import json

    import config

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    (config.DATA_DIR / "spots.json").write_text(json.dumps(SEED))
    return tmp_db


def test_every_view_column_maps_to_an_import_field():
    fields = ex.column_fields()
    assert [h for h, _ in fields] == db.LOG_SHEET_COLUMNS
    assert len({f for _, f in fields}) == len(fields)


def test_round_trip_import_export_import(seeded, tmp_path):
    ix.import_workbook(make_workbook(tmp_path / "orig.xlsx", ROUND_TRIP_ROWS))
    first = db.log_sheet(seeded)
    assert len(first) == len(ROUND_TRIP_ROWS)

    out = tmp_path / "export.xlsx"
    result = ex.export_workbook(out)
    assert result.rows == len(first) and result.path == out

    # Headers and layout: what import-xlsx reads, with no unknown columns.
    cells = _cells(out)
    assert cells[0] == db.LOG_SHEET_COLUMNS
    wb = openpyxl.load_workbook(out, read_only=True, data_only=True)
    report = ix.ImportReport()
    read = ix.read_log_rows(wb["Log"], report)
    wb.close()
    assert not report.warnings and len(read) == len(first)

    db2 = tmp_path / "second.db"
    report2 = ix.import_workbook(out, db_path=db2)
    assert report2.imported == len(first)
    assert db.log_sheet(db2) == first

    # Exporting the second database gives the same cells.
    out2 = tmp_path / "export2.xlsx"
    ex.export_workbook(out2, db_path=db2)
    assert _cells(out2) == cells


def test_round_trip_keeps_per_species_catches(seeded, tmp_path):
    ix.import_workbook(make_workbook(tmp_path / "orig.xlsx", ROUND_TRIP_ROWS[1:2]))
    out = ex.export_workbook(tmp_path / "export.xlsx").path
    header, values = _cells(out)
    rec = dict(zip(header, values))
    assert rec["Species"] == "Striped Bass, Bluefish"
    assert rec["Qty"] == "2, 1" and rec["Max Weight"] == "10, 3"
    assert rec["Weight"] == "2, 0.5"

    db2 = tmp_path / "second.db"
    ix.import_workbook(out, db_path=db2)
    obs = db.get_observations(1, db_path=db2)
    assert [(o.species, o.qty, o.max_weight_lb) for o in obs] == [
        ("Striped Bass", 2, 10.0), ("Bluefish", 1, 3.0)]


def test_cell_types_and_formats(seeded, tmp_path):
    ix.import_workbook(make_workbook(tmp_path / "orig.xlsx", [FULL_ROW]))
    out = ex.export_workbook(tmp_path / "export.xlsx").path
    wb = openpyxl.load_workbook(out)
    ws = wb["Log"]
    header = [c.value for c in ws[1]]
    cell = {h: ws.cell(row=2, column=i + 1) for i, h in enumerate(header)}
    assert cell["Date"].value == datetime(2024, 5, 4)
    assert cell["Date"].number_format == ex.DATE_FORMAT
    assert cell["Start Time"].value == time(6, 0)
    assert cell["End Time"].value == time(9, 30)
    assert cell["High Tide Time"].value == time(7, 15)
    assert cell["Start Time"].number_format == ex.TIME_FORMAT
    assert cell["Sunrise"].value is None              # not enriched
    assert cell["Weight"].value == 1.5                # single weight -> number
    assert cell["Wave Height"].value == 2.5
    assert cell["Qty"].value == 3 and cell["Max Weight"].value == 12.0
    assert cell["Spot"].value == "Example Jetty, Sample Bay"
    assert ws[1][0].font.bold and ws.freeze_panes == "A2"
    wb.close()


def test_date_range(db_path, tmp_path):
    for d in ("2024-01-05", "2024-03-10", "2024-06-20"):
        db.insert_trip(Trip(trip_date=d, location_name="Somewhere"), db_path=db_path)
    res = ex.export_workbook(tmp_path / "r.xlsx", db_path=db_path,
                             since="2024-02-01", until="2024-06-20")
    assert res.rows == 2
    dates = [r[0] for r in _cells(res.path)[1:]]
    assert dates == [datetime(2024, 3, 10), datetime(2024, 6, 20)]
    with pytest.raises(ValueError, match="--since"):
        ex.export_workbook(tmp_path / "x.xlsx", db_path=db_path, since="March")


def test_species_split_only_when_totals_match(db_path):
    trip_id = db.insert_trip(Trip(trip_date="2024-09-01", location_name="Somewhere"),
                             db_path=db_path)
    for sp, qty, w in (("Fish A", 2, 5.0), ("Fish B", 1, None), (None, 1, None)):
        db.insert_observation(Observation(trip_id=trip_id, species=sp, qty=qty,
                                          max_weight_lb=w), db_path)
    (r,) = ex.fetch_rows(db_path)
    # a catch without species: the species list cannot carry every fish
    assert (r["Qty"], r["Max Weight"]) == (4, 5.0)


def test_species_split_keeps_overall_max_when_a_weight_is_missing(db_path):
    trip_id = db.insert_trip(Trip(trip_date="2024-09-01", location_name="Somewhere"),
                             db_path=db_path)
    for sp, qty, w in (("Fish A", 2, 5.0), ("Fish B", 1, None), ("Fish A", 1, 6.0)):
        db.insert_observation(Observation(trip_id=trip_id, species=sp, qty=qty,
                                          max_weight_lb=w), db_path)
    (r,) = ex.fetch_rows(db_path)
    assert (r["Species"], r["Qty"], r["Max Weight"]) == ("Fish A, Fish B", "3, 1", 6.0)


def test_refuses_to_overwrite(db_path, tmp_path):
    out = tmp_path / "e.xlsx"
    out.write_bytes(b"x")
    with pytest.raises(FileExistsError):
        ex.export_workbook(out, db_path=db_path)
    assert ex.export_workbook(out, db_path=db_path, force=True).rows == 0
    assert _cells(out) == [db.LOG_SHEET_COLUMNS]
    with pytest.raises(ValueError, match=".xlsx"):
        ex.export_workbook(tmp_path / "e.csv", db_path=db_path)


def test_default_output_path(tmp_db):
    import config

    assert ex.default_output_path(date(2026, 1, 2)) == (
        config.DATA_DIR / "exports" / "Fishing Log 2026-01-02.xlsx")


def test_cli_export_xlsx(seeded, tmp_path, monkeypatch, capsys):
    import cli

    ix.import_workbook(make_workbook(tmp_path / "orig.xlsx", ROUND_TRIP_ROWS))
    monkeypatch.setattr(sys, "argv", ["fishing-log", "export-xlsx"])
    cli.main()
    out = capsys.readouterr().out
    path = ex.default_output_path()
    assert path.exists() and f"Wrote {len(ROUND_TRIP_ROWS)} trip(s)" in out

    monkeypatch.setattr(sys, "argv", ["fishing-log", "export-xlsx", "-o", str(path)])
    with pytest.raises(SystemExit):
        cli.main()
    assert "--force" in capsys.readouterr().err

    one = tmp_path / "one.xlsx"
    monkeypatch.setattr(sys, "argv", ["fishing-log", "export-xlsx", "-o", str(one),
                                      "--since", "2024-07-01"])
    cli.main()
    assert len(_cells(one)) == 2
