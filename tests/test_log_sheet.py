from pipeline import analysis, db
from pipeline.models import EnvironmentalData, Observation, Spot, Tip, Trip


def _make_trip(db_path):
    example_jetty = db.upsert_spot(Spot(name="Example Jetty", aliases=["ex-jetty"], type="surf",
                             lat=10.5, lon=-20.5,
                             noaa_tide_station="0000001",
                             noaa_tide_station_name="Example Harbor"), db_path)
    sample_bay = db.upsert_spot(Spot(name="Sample Bay", aliases=["sb"]), db_path)
    trip_id = db.insert_trip(
        Trip(
            trip_date="2024-10-12",
            start_local="2024-10-12T06:15",         # naive local; tz added on insert
            end_local="2024-10-12T09:45",
            tz="America/New_York",
            trip_type="surf",
            bait_present=True,
            bait_type="Test baitfish",
            water_clarity="Clear",
            notes="synthetic note",
            comments="synthetic comment",
            raw_text="ex-jetty, sb 615-945 2 bass 8lb test plug",
            source="sms",
            obs_wind_dir="NW",
            obs_wind_speed_mph=12,
            obs_tide="Incoming, High",
        ),
        spot_ids=[example_jetty, sample_bay],
        db_path=db_path,
    )
    db.add_trip_lures(trip_id, [("Test Plug", 1.5), ("Test Jig", 1.0)], db_path)
    db.insert_observation(Observation(trip_id=trip_id, species="Fish A", qty=2,
                                      max_weight_lb=8.0, lure="Test Plug", lure_oz=1.5),
                          db_path)
    db.insert_observation(Observation(trip_id=trip_id, species="Fish B", qty=1,
                                      max_weight_lb=3.5), db_path)
    db.insert_observation(Observation(trip_id=trip_id, who="other", species="Fish A",
                                      qty=5, max_weight_lb=20.0), db_path)
    db.upsert_env(EnvironmentalData(
        trip_id=trip_id, wind_speed_mps=4.0, wind_cardinal="SW", wave_height_m=0.6,
        water_temp_c=17.0, air_temp_c=12.0, pressure_msl_hpa=1016.0,
        weather_category="sunny", tide_phase="incoming", tide_station_id="0000001",
        sunrise_utc="2024-10-12T11:09:00+00:00", sunset_utc="2024-10-12T22:28:00+00:00",
        mins_to_next_high=30,
    ), db_path)
    return trip_id


def test_trip_without_gps_and_multi_spot(db_path):
    trip_id = _make_trip(db_path)
    trip = db.get_trip(trip_id, db_path)
    # times filled both ways
    assert trip["start_local"] == "2024-10-12T06:15:00-04:00"
    assert trip["start_time"] == "2024-10-12T10:15:00+00:00"
    # no GPS on the trip itself -> location from the first spot
    assert (trip["lat"], trip["lon"]) == (10.5, -20.5)
    assert trip["noaa_station_id"] == "0000001"
    assert [s.name for s in db.get_trip_spots(trip_id, db_path)] == ["Example Jetty",
                                                                   "Sample Bay"]
    assert [t["id"] for t in db.get_trips_missing_env(db_path)] == []


def test_log_sheet_columns_and_values(db_path):
    _make_trip(db_path)
    with db.connect(db_path) as conn:
        cur = conn.execute("SELECT * FROM log_sheet")
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
    assert cols == db.LOG_SHEET_COLUMNS
    assert len(cols) == 31
    assert len(rows) == 1
    row = dict(rows[0])
    assert row == {
        "Date": "2024-10-12",
        "Season": "Fall",
        "Start Time": "06:15",
        "End Time": "09:45",
        "Sunrise": "07:09",
        "Sunset": "18:28",
        "Condition": "sunny",
        "Wind Direction": "NW",          # observed wins over API 'SW'
        "Wind Speed (Avg)": 12.0,        # observed mph
        "Wind Gust": None,
        "Wave Height": 2.0,              # 0.6 m -> ft
        "Moon Phase (%)": None,
        "Tide": "Incoming, High",
        "High Tide Time": "08:30",       # midpoint 08:00 local + 30 min
        "High Tide Location": "Example Harbor",
        "Barometer": 30.0,
        "Water Temp": 62.6,
        "Ambient Temp": 53.6,
        "Bait Present": "Yes",
        "Bait Type": "Test baitfish",
        "Spot": "Example Jetty, Sample Bay",
        "Fish Caught": "Yes",
        "Lures": "Test Plug, Test Jig",
        "Weight": "1.5, 1",
        "Notes": "synthetic note",
        "Type": "Surf",
        "Comments": "synthetic comment",
        "Species": "Fish A, Fish B",   # only who='me'
        "Qty": 3,
        "Max Weight": 8.0,
        "Water Clarity": "Clear",
    }


def test_log_sheet_empty_trip(db_path):
    db.insert_trip(Trip(trip_date="2025-01-05", location_name="Somewhere"), db_path=db_path)
    row = db.log_sheet(db_path)[0]
    assert row["Season"] == "Winter"
    assert row["Spot"] == "Somewhere"
    assert row["Fish Caught"] == "No" and row["Qty"] == 0
    assert row["Start Time"] is None and row["Sunrise"] is None


def test_effective_conditions_observed_wins(db_path):
    trip_id = _make_trip(db_path)
    eff = db.effective_conditions(trip_id, db_path)
    assert eff["wind_direction"] == ("NW", "observed")
    assert eff["wind_speed_mph"] == (12.0, "observed")
    assert eff["wave_height_ft"] == (2.0, "api")
    assert eff["water_temp_f"] == (62.6, "api")
    assert eff["wind_gust_mph"] == (None, None)
    assert eff["water_clarity"] == ("Clear", "observed")
    # helper and SQL view agree
    with db.connect(db_path) as conn:
        view = dict(conn.execute("SELECT * FROM trip_conditions WHERE trip_id=?",
                                 (trip_id,)).fetchone())
    assert {k: v.value for k, v in eff.items()} == {k: view[k] for k in eff}
    assert db.effective_value("", "x") == ("x", "api")


def test_analysis_counts_my_fish(db_path):
    trip_id = _make_trip(db_path)
    rows = analysis.catch_rate_by_trip(db_path)
    assert rows[0]["catch_count"] == 3
    assert rows[0]["location_name"] == "Example Jetty, Sample Bay"
    summary = analysis.pattern_summary("wind_cardinal", db_path)
    assert summary == [{"condition": "NW", "trips": 1, "total_hours": None,
                        "total_catches": 3, "catch_rate": None}]
    assert db.get_observations(trip_id, who="other", db_path=db_path)[0].qty == 5


def test_tips(db_path):
    example_jetty = db.upsert_spot(Spot(name="Example Jetty"), db_path)
    db.insert_tip(Tip(text="Fish the example jetty on the outgoing", spot_id=example_jetty,
                      season="Fall", conditions={"tide": "outgoing"}, source="notes"),
                  db_path)
    db.insert_tip(Tip(text="NW wind is calm here", conditions={"wind": "NW"}), db_path)
    db.insert_tip(Tip(text="Spring note for the bay", season="Spring"), db_path)

    fall_sh = db.query_tips(spot_id=example_jetty, season="fall", db_path=db_path)
    assert [t.text[:4] for t in fall_sh] == ["Fish", "NW w"]
    assert fall_sh[0].conditions == {"tide": "outgoing"}
    strict = db.query_tips(conditions={"tide": "outgoing"}, include_general=False,
                           db_path=db_path)
    assert len(strict) == 1
