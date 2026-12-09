"""Tests for the .xlsx importer (pipeline/import_xlsx.py).

Every workbook here is synthetic: fictional spots and made-up values that only
reproduce the *formats* found in real logs (Excel-mangled ranges, missing
am/pm, multi-value cells, free-text moon phases, ...).
"""

import json
import sqlite3
import sys
from datetime import datetime, time

import openpyxl
import pytest

from pipeline import db
from pipeline import import_xlsx as ix

HEADERS = [
    "Date", "Season", "Start Time", "End Time", "Sunrise", "Sunset", "Condition",
    "Wind Direction", "Wind Speed (Avg)", "Wind Gust", "Wave Height", "Moon Phase (%)",
    "Tide", "High Tide Time", "High Tide Location", "Barometer", "Water Temp",
    "Ambient Temp", "Bait Present", "Bait Type", "Spot", "Fish Caught", "Lures",
    "Weight", "Notes", "Type", "Comments", "Species", "Qty", "Max Weight",
    "Water Clarity", " ", " ",
]

SEED = [
    {"name": "Example Jetty", "aliases": ["ex-jetty"], "lat": 10.5, "lon": -20.5,
     "type": "surf", "noaa_tide_station_name": "Example Harbor"},
    {"name": "Sample Bay", "aliases": ["sb"], "lat": 11.5, "lon": -21.5, "type": "boat"},
]


def row(**kw):
    """A Log row from header-name keyword arguments (spaces -> underscores)."""
    by_name = {h.replace(" ", "_").replace("(", "").replace(")", "").replace("%", "pct")
               .replace("__", "_").strip("_"): i for i, h in enumerate(HEADERS) if h.strip()}
    out = [None] * len(HEADERS)
    for k, v in kw.items():
        out[by_name[k]] = v
    return out


FULL_ROW = row(
    Date=datetime(2024, 5, 4), Season=" spring ", Start_Time=time(6, 0),
    End_Time=time(9, 30), Sunrise=time(5, 50), Sunset=time(19, 55),
    Condition="Partly  Cloudy", Wind_Direction="sw", Wind_Speed_Avg=8.0, Wind_Gust=14.0,
    Wave_Height=datetime(2024, 2, 3),            # "2-3" mangled into Feb 3
    Moon_Phase_pct="57% Waxing Gibbous", Tide="incoming,slack high, Outgoing",
    High_Tide_Time=time(7, 15), High_Tide_Location="Example Harbor", Barometer=30.05,
    Water_Temp="60+", Ambient_Temp=62.0, Bait_Present=" Yes", Bait_Type="Mullet,sand eels",
    Spot="Example Jetty,  sample bay ", Fish_Caught="Yes", Lures="Bucktail",
    Weight=datetime(2024, 1, 2),                 # "1-2" oz mangled into Jan 2
    Notes="lots of weed in the wash", Type="Surf", Comments="windy at the end",
    Species="striped bass", Qty=3.0, Max_Weight="12lbs", Water_Clarity="Clear",
)


def make_workbook(path, log_rows, notes=None, fl_notes=None):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Notes"
    for r in notes or []:
        ws.append(r)
    log = wb.create_sheet("Log")
    log.append(HEADERS)
    for r in log_rows:
        log.append(r)
    fl = wb.create_sheet("FL Notes")
    for r in fl_notes or []:
        fl.append(r)
    wb.create_sheet("Pivot Example").append(["ignored", 1])
    wb.save(path)
    return path


@pytest.fixture
def seeded(tmp_db, tmp_path):
    import config

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    (config.DATA_DIR / "spots.json").write_text(json.dumps(SEED))
    return tmp_db


def trips(db_path):
    with db.connect(db_path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM trips ORDER BY id")]


def flags(trip):
    return [f["category"] for f in json.loads(trip["import_flags"] or "[]")]


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value, expected, text, flag", [
    (2.0, 2.0, None, None),
    (datetime(2024, 1, 2), 1.5, "1-2", "excel_date_range"),
    (datetime(2024, 6, 9), 7.5, "6-9", "excel_date_range"),
    ("2-3", 2.5, "2-3", "range_value"),
    ("58+", 58.0, "58+", "open_ended_value"),
    (" 1/2 ", 0.5, None, None),
    ("1 1/2", 1.5, None, None),
    ("calm", None, "calm", "unparsed_value"),
    (None, None, None, None),
])
def test_parse_number(value, expected, text, flag):
    p = ix.parse_number(value)
    assert (p.value, p.text, p.flag) == (expected, text, flag)


def test_parse_number_units():
    assert ix.parse_number("3 oz", ("oz",)).value == 3.0
    assert ix.parse_number("4ft", ("ft",)).value == 4.0


@pytest.mark.parametrize("value, expected", [
    ("15lbs", 15.0), ("7 lb", 7.0), ("8 lbs 8 oz", 8.5), (12.0, 12.0), ("20 LBS", 20.0),
])
def test_parse_weight_lb(value, expected):
    assert ix.parse_weight_lb(value).value == expected


@pytest.mark.parametrize("value, pct, phase", [
    ("57% Waxing Gibbous", 57.0, "waxing gibbous"),
    ("12% waning crescent", 12.0, "waning crescent"),
    ("50% (Last Quarter)", 50.0, "last quarter"),
    ("New moon", 0.0, "new moon"),
    ("Full Moon", 100.0, "full moon"),
    ("First Quarter", 50.0, "first quarter"),
    ("Third Quarter", 50.0, "last quarter"),
    (29.0, 29.0, None),
    (0.4, 40.0, None),
    ("45", 45.0, None),
    ("  waxing  CRESCENT ", None, "waxing crescent"),
])
def test_parse_moon(value, pct, phase):
    assert ix.parse_moon(value) == (pct, phase, None)


def test_parse_moon_unknown_text_is_flagged():
    assert ix.parse_moon("blue-ish")[2] == "unparsed_value"


@pytest.mark.parametrize("value, expected", [
    ("Yes", True), (" no ", False), ("YES", True), ("maybe", None), (None, None),
])
def test_parse_yes_no(value, expected):
    assert ix.parse_yes_no(value) is expected


@pytest.mark.parametrize("value, expected", [
    (time(6, 30, 12), time(6, 30)),
    (datetime(2024, 1, 1, 18, 5), time(18, 5)),
    (0.75, time(18, 0)),
    ("6:30", time(6, 30)),
    ("6:30 PM", time(18, 30)),
    ("12am", time(0, 0)),
    ("0715", time(7, 15)),
    ("later", None),
])
def test_parse_time(value, expected):
    assert ix.parse_time(value) == expected


def test_split_multi_normalizes_case_and_whitespace():
    assert ix.split_multi(" incoming,slack  high, Outgoing ,", lower=True) == [
        "incoming", "slack high", "outgoing"]
    assert ix.split_multi("Popper, popper ,Bucktail") == ["Popper", "Bucktail"]
    assert ix.split_multi(None) == []


def test_resolve_end_time_missing_pm():
    fix = ix.resolve_end_time(time(10, 30), time(4, 0))
    assert (fix.kind, fix.end_minutes, fix.ambiguous) == ("missing_pm", 16 * 60, False)


def test_resolve_end_time_overnight():
    fix = ix.resolve_end_time(time(22, 30), time(1, 30), sunset=time(19, 30))
    assert (fix.kind, fix.end_minutes, fix.ambiguous) == ("overnight", 25 * 60 + 30, False)


def test_resolve_end_time_long_pick_is_ambiguous():
    fix = ix.resolve_end_time(time(6, 0), time(5, 0))   # 11 h either way at best
    assert fix.kind == "missing_pm" and fix.ambiguous


def test_resolve_end_time_daylight_overnight_is_ambiguous():
    fix = ix.resolve_end_time(time(15, 0), time(0, 30), sunrise=time(6, 0),
                              sunset=time(19, 0))
    assert fix.kind == "overnight" and fix.ambiguous
    # Same trip starting after sunset is a normal night session.
    assert not ix.resolve_end_time(time(20, 0), time(2, 0), sunset=time(19, 0)).ambiguous


def test_resolve_end_time_normal_order_untouched():
    fix = ix.resolve_end_time(time(6, 0), time(9, 0))
    assert fix.kind is None and fix.end_minutes == 9 * 60


@pytest.mark.parametrize("texts, season", [
    (("spring",), "Spring"),
    (("Late Fall",), "Fall"),
    (("last week september/first week october",), "Fall"),
    (("3/15/25 Example Jetty - slow",), "Spring"),
    (("fish may be anywhere",), None),
    (("spring and fall both good",), None),
    (("nothing here",), None),
])
def test_detect_season(texts, season):
    assert ix.detect_season(*texts) == season


# ---------------------------------------------------------------------------
# Log import
# ---------------------------------------------------------------------------

def test_full_row_mapping(seeded, tmp_path):
    path = make_workbook(tmp_path / "log.xlsx", [FULL_ROW])
    report = ix.import_workbook(path)
    assert report.imported == 1 and report.spots_loaded == 2
    (t,) = trips(seeded)
    assert t["trip_date"] == "2024-05-04"
    assert t["season"] == "Spring"
    assert t["start_local"].startswith("2024-05-04T06:00")
    assert t["end_local"].startswith("2024-05-04T09:30")
    assert t["duration_hours"] == 3.5
    assert t["source"] == "xlsx" and t["source_key"].startswith("xlsx:")
    assert t["obs_condition"] == "partly cloudy"
    assert t["obs_wind_dir"] == "SW"
    assert (t["obs_wind_speed_mph"], t["obs_wind_gust_mph"]) == (8.0, 14.0)
    assert t["obs_wave_height_ft"] == 2.5 and t["obs_sea_state"] == "2-3 ft"
    assert (t["obs_moon_illumination_pct"], t["obs_moon_phase"]) == (57.0, "waxing gibbous")
    assert t["obs_tide"] == "incoming, slack high, outgoing"
    assert t["obs_high_tide_time"] == "07:15"
    assert t["obs_high_tide_location"] == "Example Harbor"
    assert t["obs_barometer_inhg"] == 30.05
    assert t["obs_water_temp_f"] == 60.0 and t["obs_air_temp_f"] == 62.0
    assert t["bait_present"] == 1 and t["bait_type"] == "mullet, sand eels"
    assert t["trip_type"] == "surf" and t["water_clarity"] == "clear"
    assert t["notes"] == "lots of weed in the wash" and t["comments"] == "windy at the end"
    assert set(flags(t)) == {"excel_date_range", "open_ended_value"}
    originals = {f.get("column"): f.get("original") for f in json.loads(t["import_flags"])}
    assert originals == {"Wave Height": "2-3", "Weight": "1-2", "Water Temp": "60+"}

    assert [s.name for s in db.get_trip_spots(t["id"])] == ["Example Jetty", "Sample Bay"]
    with db.connect(seeded) as conn:
        lures = conn.execute("SELECT lure, lure_oz FROM trip_lures").fetchall()
    assert [tuple(r) for r in lures] == [("bucktail", 1.5)]
    (obs,) = db.get_observations(t["id"])
    assert (obs.species, obs.qty, obs.max_weight_lb, obs.who) == ("Striped Bass", 3, 12.0, "me")

    (sheet,) = db.log_sheet()
    assert sheet["Spot"] == "Example Jetty, Sample Bay"
    assert sheet["Fish Caught"] == "Yes" and sheet["Qty"] == 3
    assert sheet["Weight"] == "1.5" and sheet["Wave Height"] == 2.5


def test_multi_value_lures_and_weights(seeded, tmp_path):
    rows = [
        row(Date=datetime(2024, 6, 1), Spot="ex-jetty", Lures="Popper, Bucktail ,popper",
            Weight="2, 1/2", Fish_Caught="No"),
        row(Date=datetime(2024, 6, 2), Spot="sb", Lures="swim shad,popper", Weight=3.0),
    ]
    report = ix.import_workbook(make_workbook(tmp_path / "log.xlsx", rows))
    assert report.imported == 2
    assert report.warnings["weight_lure_mismatch"] == 1
    with db.connect(seeded) as conn:
        lures = [tuple(r) for r in conn.execute(
            "SELECT trip_id, lure, lure_oz FROM trip_lures ORDER BY trip_id, position")]
    assert lures == [(1, "popper", 2.0), (1, "bucktail", 0.5),
                     (2, "swim shad", 3.0), (2, "popper", None)]
    assert db.get_observations(1) == []              # Fish Caught = No


def test_end_time_repairs(seeded, tmp_path):
    rows = [
        row(Date=datetime(2024, 4, 1), Spot="Example Jetty", Start_Time=time(10, 30),
            End_Time=time(4, 0), Sunset=time(19, 30), Fish_Caught="No"),
        row(Date=datetime(2024, 4, 2), Spot="Example Jetty", Start_Time=time(22, 0),
            End_Time=time(1, 0), Fish_Caught="No"),
        row(Date=datetime(2024, 4, 3), Spot="Example Jetty", Start_Time=time(6, 0),
            End_Time=time(5, 0), Fish_Caught="No"),
    ]
    report = ix.import_workbook(make_workbook(tmp_path / "log.xlsx", rows))
    t1, t2, t3 = trips(seeded)
    assert t1["end_local"].startswith("2024-04-01T16:00") and t1["duration_hours"] == 5.5
    assert t2["end_local"].startswith("2024-04-03T01:00") and t2["duration_hours"] == 3.0
    assert t3["end_local"].startswith("2024-04-03T17:00")
    assert flags(t1) == ["time_missing_pm"]
    assert flags(t2) == ["time_overnight"]
    assert flags(t3) == ["time_missing_pm", "time_ambiguous"]
    assert report.warnings["time_ambiguous"] == 1
    for t in (t1, t2, t3):
        assert t["end_time"] > t["start_time"]


def test_placeholder_rows_are_skipped(seeded, tmp_path):
    rows = [
        row(Date=datetime(2024, 10, 1), Season="Fall"),
        row(Date=datetime(2024, 10, 2), Season="Fall", Start_Time=time(7, 0),
            End_Time=time(1, 0)),
        row(Date=datetime(2024, 10, 3), Season="Fall", Spot="Example Jetty",
            Fish_Caught="No"),
    ]
    report = ix.import_workbook(make_workbook(tmp_path / "log.xlsx", rows))
    assert report.imported == 1
    assert report.skipped["incomplete_row"] == 2
    assert report.warnings["incomplete_row"] == 2
    assert [t["trip_date"] for t in trips(seeded)] == ["2024-10-03"]


def test_unknown_spot_creates_placeholder(seeded, tmp_path):
    rows = [row(Date=datetime(2024, 7, 1), Spot="Example Jetty, Mystery Cove",
                Fish_Caught="No")]
    report = ix.import_workbook(make_workbook(tmp_path / "log.xlsx", rows))
    assert report.created_spots == ["Mystery Cove"]
    assert report.warnings["unknown_spot"] == 1
    spot = db.find_spot("mystery cove")
    assert spot.lat is None and spot.confidence == "low"
    assert spot.notes == ix.PLACEHOLDER_SPOT_NOTE
    (t,) = trips(seeded)
    assert [s.name for s in db.get_trip_spots(t["id"])] == ["Example Jetty", "Mystery Cove"]
    # A second workbook naming it again links to the same placeholder.
    rows2 = [row(Date=datetime(2024, 7, 2), Spot="mystery cove", Fish_Caught="No")]
    report2 = ix.import_workbook(make_workbook(tmp_path / "log2.xlsx", rows2))
    assert report2.created_spots == []


def test_catch_variants(seeded, tmp_path):
    rows = [
        row(Date=datetime(2024, 5, 1), Spot="sb", Fish_Caught="Yes"),
        row(Date=datetime(2024, 5, 2), Spot="sb", Fish_Caught="No", Species="Bluefish",
            Qty=1.0, Max_Weight="4 lbs"),
        row(Date=datetime(2024, 5, 3), Spot="sb", Fish_Caught="yes",
            Species="Striped Bass, Bluefish", Qty="2, 1", Max_Weight="10lbs, 3lbs"),
    ]
    report = ix.import_workbook(make_workbook(tmp_path / "log.xlsx", rows))
    assert report.warnings["catch_qty_unknown"] == 1
    assert report.warnings["catch_conflict"] == 1
    (o1,) = db.get_observations(1)
    assert (o1.species, o1.qty) == (None, 1)
    (o2,) = db.get_observations(2)
    assert (o2.species, o2.qty, o2.max_weight_lb) == ("Bluefish", 1, 4.0)
    o3 = db.get_observations(3)
    assert [(o.species, o.qty, o.max_weight_lb) for o in o3] == [
        ("Striped Bass", 2, 10.0), ("Bluefish", 1, 3.0)]


def test_messy_headers_and_text(seeded, tmp_path):
    path = tmp_path / "messy.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = " log "
    ws.append(["  DATE", "spot ", "Fish  Caught", "Mystery Column", "Type"])
    ws.append([datetime(2024, 8, 1), "  EXAMPLE   jetty ", "No", "x", " BOAT "])
    ws.append(["not a date", "Sample Bay", "No", None, "Kayak"])
    wb.save(path)
    report = ix.import_workbook(path)
    assert report.imported == 1 and report.skipped["no_date"] == 1
    assert report.warnings["unknown_column"] == 1
    (t,) = trips(seeded)
    assert t["trip_type"] == "boat"
    assert t["location_name"] == "EXAMPLE jetty"
    assert [s.name for s in db.get_trip_spots(t["id"])] == ["Example Jetty"]


# ---------------------------------------------------------------------------
# Idempotency and dry run
# ---------------------------------------------------------------------------

NOTES = [
    ["tips"],
    ["spring", "fish the last hour of the falling tide"],
    [None],
    ["Early Fall"],
    ["cast along the north wall at Example Jetty"],
    ["try darker lures on cloudy days"],
    [None],
    ["Sample Bay", "drift the east edge"],
    ["2/10/25 cold snap -> try deeper water"],
]
FL_NOTES = [["12/01/24 9pm-11pm example pier, small snook on jigs"]]


def test_tips_import(seeded, tmp_path):
    path = make_workbook(tmp_path / "log.xlsx", [FULL_ROW], NOTES, FL_NOTES)
    report = ix.import_workbook(path)
    assert report.tips_imported == {"Notes": 5, "FL Notes": 1}
    tips = db.query_tips(include_general=False)
    texts = [t.text for t in tips]
    assert "tips" not in texts and "Early Fall" not in texts
    assert "Early Fall: cast along the north wall at Example Jetty" in texts

    jetty = db.find_spot("Example Jetty").id
    bay = db.find_spot("Sample Bay").id
    spring = db.query_tips(season="Spring", include_general=False)
    assert [t.text for t in spring] == ["spring: fish the last hour of the falling tide"]
    fall = db.query_tips(season="Fall", include_general=False)
    assert len(fall) == 2                                  # both under the heading
    assert [t.text for t in db.query_tips(spot_id=jetty, include_general=False)] == [
        "Early Fall: cast along the north wall at Example Jetty"]
    assert [t.text for t in db.query_tips(spot_id=bay, include_general=False)] == [
        "Sample Bay: drift the east edge"]
    winter = db.query_tips(season="Winter", include_general=False)
    assert [t.text[:7] for t in winter] == ["2/10/25", "12/01/2"]
    (fl,) = db.query_tips(conditions={"region": "Florida"}, include_general=False)
    assert fl.source == "xlsx:FL Notes" and fl.season == "Winter"


def test_rerun_is_a_noop(seeded, tmp_path):
    rows = [FULL_ROW,
            row(Date=datetime(2024, 5, 4), Spot="Example Jetty", Fish_Caught="No"),
            row(Date=datetime(2024, 5, 4), Spot="Example Jetty", Fish_Caught="No")]
    path = make_workbook(tmp_path / "log.xlsx", rows, NOTES, FL_NOTES)
    first = ix.import_workbook(path)
    assert first.imported == 3          # identical rows count as separate trips

    def counts():
        with db.connect(seeded) as conn:
            return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in ("trips", "trip_spots", "trip_lures", "observations",
                              "tips", "spots")}

    before = counts()
    second = ix.import_workbook(path)
    assert second.imported == 0
    assert second.skipped["already_imported"] == 3
    assert sum(second.tips_imported.values()) == 0
    assert sum(second.tips_existing.values()) == 6
    assert not second.warnings
    assert counts() == before


def test_changed_row_is_reported_not_duplicated(seeded, tmp_path):
    base = row(Date=datetime(2024, 9, 9), Start_Time=time(6, 0), Spot="Sample Bay",
               Fish_Caught="No", Notes="first version")
    ix.import_workbook(make_workbook(tmp_path / "a.xlsx", [base]))
    edited = list(base)
    edited[HEADERS.index("Notes")] = "edited later"
    report = ix.import_workbook(make_workbook(tmp_path / "b.xlsx", [edited]))
    assert report.imported == 0 and report.warnings["changed_since_import"] == 1
    assert len(trips(seeded)) == 1


def test_dry_run_writes_nothing(seeded, tmp_path):
    path = make_workbook(tmp_path / "log.xlsx",
                         [FULL_ROW, row(Date=datetime(2024, 7, 1), Spot="New Place",
                                        Fish_Caught="No")], NOTES)
    report = ix.import_workbook(path, dry_run=True)
    assert report.dry_run and report.imported == 2 and report.created_spots == ["New Place"]
    with sqlite3.connect(seeded) as conn:
        assert conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM tips").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM spots").fetchone()[0] == 0
    # The real run afterwards does what the dry run reported.
    real = ix.import_workbook(path)
    assert real.imported == report.imported
    assert real.tips_imported == report.tips_imported


def test_report_formatting(seeded, tmp_path):
    path = make_workbook(tmp_path / "log.xlsx",
                         [FULL_ROW, row(Date=datetime(2024, 1, 1), Season="Winter")])
    report = ix.import_workbook(path, dry_run=True)
    text = ix.format_report(report)
    assert "DRY RUN" in text and "imported:" in text
    assert "skipped (incomplete_row)" in text and "excel_date_range: 2" in text
    assert "Log row 3" in ix.format_report(report, verbose=True)


def test_cli_import_xlsx_default_path(seeded, tmp_path, monkeypatch, capsys):
    import cli
    import config

    make_workbook(config.DATA_DIR / ix.DEFAULT_FILENAME, [FULL_ROW], NOTES)
    monkeypatch.setattr(sys, "argv", ["fishing-log", "import-xlsx", "--dry-run"])
    cli.main()
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "imported:                 1" in out
    assert trips(seeded) == []

    monkeypatch.setattr(sys, "argv", ["fishing-log", "import-xlsx"])
    cli.main()
    assert len(trips(seeded)) == 1


def test_cli_missing_file(tmp_db, monkeypatch, capsys):
    import cli

    monkeypatch.setattr(sys, "argv", ["fishing-log", "import-xlsx", "/nonexistent/x.xlsx"])
    with pytest.raises(SystemExit):
        cli.main()
    assert "not found" in capsys.readouterr().err
