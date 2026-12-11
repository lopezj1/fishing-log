"""Fishing pal tools (pipeline/pal): query, conditions, tips and the registry.

All data is synthetic: fictional spots at made-up coordinates and invented
trips and tips. Never put real trips, spots, catches or lures here. No test
touches the network: HTTP goes through ``mock_requests_get``.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from pipeline import db, fetch_env
from pipeline.models import EnvironmentalData, Observation, Spot, Tip, Trip
from pipeline.pal import conditions, query, registry, similar_trips, tips
from pipeline.pal.common import ToolError

JETTY = Spot(name="Example Jetty", aliases=["ej"], lat=10.5, lon=-20.5, type="surf",
             region="Example Coast", noaa_tide_station="0000001",
             noaa_tide_station_name="Example Harbor")
COVE = Spot(name="Sample Cove", lat=10.52, lon=-20.52, type="surf", region="Example Coast")
FAR = Spot(name="Far Point", lat=30.0, lon=-40.0, type="boat", region="Other Shore")
NOWHERE = Spot(name="Placeholder Flat")          # no coordinates
TZ = "America/New_York"

ENV = dict(tide_stage="outgoing", tide_stage_start="slack high", tide_stage_end="outgoing",
           hours_from_high=2.0, moon_illumination_pct=50.0, moon_phase_name="First Quarter",
           trip_sun_phase="dusk", wind_direction_deg=225, wind_cardinal="SW",
           wind_speed_mps=4.5, pressure_trend="falling", water_temp_c=15.0, air_temp_c=18.0,
           season="Spring", sunrise_utc="2025-05-10T10:00:00+00:00",
           sunset_utc="2025-05-10T23:50:00+00:00",
           high_tides_utc=json.dumps(["2025-05-10T21:00:00+00:00"]))


def _trip(spot_ids, day, start="19:00", end="21:00", env=None, catches=(), **kw):
    trip_id = db.insert_trip(
        Trip(trip_date=day, start_local=f"{day}T{start}", end_local=f"{day}T{end}", tz=TZ,
             source="manual", **kw), spot_ids)
    if env is not None:
        db.upsert_env(EnvironmentalData(trip_id=trip_id, **env))
    for species, qty, weight in catches:
        db.insert_observation(Observation(trip_id=trip_id, who="me", species=species,
                                          qty=qty, max_weight_lb=weight))
    return trip_id


@pytest.fixture
def log(db_path):
    """Synthetic log: trips at the jetty (good, skunk, best), the cove and far away."""
    ids = {s.name: db.upsert_spot(s) for s in (JETTY, COVE, FAR, NOWHERE)}
    t = {"spots": ids}
    t["old_good"] = _trip([ids["Example Jetty"]], "2024-05-14", env=ENV,
                          catches=[("Striped Bass", 3, 9.0), ("Bluefish", 1, None)])
    t["recent_good"] = _trip([ids["Example Jetty"]], "2025-05-10", env=ENV,
                             catches=[("Striped Bass", 2, 6.5)],
                             obs_water_temp_f=68.0, notes="Fish on the outgoing at dusk.")
    t["newest_skunk"] = _trip([ids["Example Jetty"]], "2025-06-01", env={**ENV,
                              "tide_stage": "incoming", "season": "Summer"})
    t["cove"] = _trip([ids["Sample Cove"]], "2024-08-20", start="06:00", end="10:00",
                      env={**ENV, "season": "Summer", "trip_sun_phase": "morning"},
                      catches=[("Bluefish", 6, 3.0)])
    t["far"] = _trip([ids["Far Point"]], "2023-11-30", trip_type="boat",
                     env={**ENV, "season": "Fall"}, catches=[("Fluke", 1, 4.0)])
    db.insert_observation(Observation(trip_id=t["recent_good"], who="other",
                                      species="Striped Bass", qty=1, max_weight_lb=20.0,
                                      lure="bucktail", observed_at="2025-05-10T23:30:00+00:00"))
    db.add_trip_lures(t["recent_good"], [("SP Minnow", 0.75)])
    return t


# ---------------------------------------------------------------------------
# Read-only access
# ---------------------------------------------------------------------------

def test_readonly_connection_rejects_writes(log, db_path):
    with db.connect_readonly(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 5
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM trips")


def test_readonly_connection_needs_existing_db(tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        with db.connect_readonly(tmp_path / "missing.db"):
            pass
    assert not (tmp_path / "missing.db").exists()


# ---------------------------------------------------------------------------
# query (#75)
# ---------------------------------------------------------------------------

def test_when_did_i_last_do_well(log):
    """'When did I last do well at the jetty?' skips the newer skunk."""
    out = query.find_trips(spot="ej", outcome="caught", sort="newest", limit=1)
    assert out["filters"]["spot"] == "Example Jetty"
    assert out["totals"] == {"trips": 2, "with_fish": 2, "skunks": 0, "fish": 6}
    [trip] = out["trips"]
    assert trip["trip_id"] == log["recent_good"] and trip["date"] == "2025-05-10"
    assert trip["catch"]["fish"] == 2 and trip["catch"]["skunk"] is False
    assert trip["spots"] == ["Example Jetty"] and trip["start"] == "19:00"
    assert trip["lures"] == ["SP Minnow 0.75 oz"]
    cond = trip["conditions"]
    # Observed 68 degF wins over the 15 degC model value; SI out.
    assert cond["water_temp_c"] == 20.0
    assert cond["tide_stage"] == "outgoing" and cond["sun_phase"] == "dusk"
    assert cond["wind_dir"] == "SW" and cond["wind_speed_mps"] == 4.5
    json.dumps(out)


def test_find_trips_min_fish_species_and_sorts(log):
    out = query.find_trips(spot="Example Jetty", min_fish=3)
    assert [t["trip_id"] for t in out["trips"]] == [log["old_good"]]
    out = query.find_trips(species="blue", outcome="caught", sort="most_fish")
    assert [t["trip_id"] for t in out["trips"]] == [log["cove"], log["old_good"]]
    out = query.find_trips(spot="ej", outcome="skunk")
    assert [t["trip_id"] for t in out["trips"]] == [log["newest_skunk"]]
    out = query.find_trips(sort="best_rate", limit=2)
    assert out["trips"][0]["catch"]["fish_per_hour"] == 2.0      # 4 fish in 2 h
    out = query.find_trips(start_date="2024-01-01", end_date="2024-12-31", sort="oldest")
    assert [t["date"] for t in out["trips"]] == ["2024-05-14", "2024-08-20"]


def test_find_trips_season_tide_and_type(log):
    assert [t["trip_id"] for t in query.find_trips(season="fall")["trips"]] == [log["far"]]
    assert [t["trip_id"] for t in query.find_trips(trip_type="boat")["trips"]] == [log["far"]]
    ids = [t["trip_id"] for t in query.find_trips(tide_stage="incoming")["trips"]]
    assert ids == [log["newest_skunk"]]


def test_find_trips_bad_input(log):
    with pytest.raises(ToolError, match="Known spots: Example Jetty"):
        query.find_trips(spot="Atlantis Reef")
    with pytest.raises(ToolError, match="date"):
        query.find_trips(start_date="last spring")
    with pytest.raises(ToolError, match="outcome"):
        query.find_trips(outcome="great")


def test_catch_stats(log):
    out = query.catch_stats(group_by="spot")
    rows = {r["group"]: r for r in out["groups"]}
    jetty = rows["Example Jetty"]
    assert (jetty["trips"], jetty["with_fish"], jetty["fish"]) == (3, 2, 6)
    assert jetty["best_trip_id"] == log["old_good"] and jetty["last_date"] == "2025-06-01"
    assert out["groups"][0]["group"] == "Example Jetty"      # most fish first
    species = {r["group"]: r for r in query.catch_stats(group_by="species")["groups"]}
    assert species["Bluefish"]["fish"] == 7 and species["Striped Bass"]["max_weight_lb"] == 9.0
    months = [r["group"] for r in query.catch_stats(group_by="month")["groups"]]
    assert months == ["05 May", "06 Jun", "08 Aug", "11 Nov"]
    bass = {r["group"]: r for r in query.catch_stats(group_by="season", species="bass")["groups"]}
    assert bass["Spring"]["fish"] == 5 and bass["Summer"]["fish"] == 0


def test_find_observations(log):
    out = query.find_observations(who="other", spot="ej")
    [o] = out["observations"]
    assert o["species"] == "Striped Bass" and o["lure"] == "bucktail"
    assert o["time"] == "19:30" and o["spot"] == "Example Jetty"
    biggest = query.find_observations(species="bass", sort="biggest", limit=1)
    assert biggest["observations"][0]["max_weight_lb"] == 20.0
    assert query.find_observations(season="Fall")["observations"][0]["species"] == "Fluke"


def test_get_trip_and_list_spots(log):
    db.insert_tip(Tip(text="Lesson from this trip", spot_id=log["spots"]["Example Jetty"]))
    with db.connect() as conn:
        conn.execute("UPDATE tips SET trip_id=?", (log["recent_good"],))
    out = query.get_trip(log["recent_good"])
    assert out["notes"] == "Fish on the outgoing at dusk."
    assert {o["who"] for o in out["observations"]} == {"me", "other"}
    assert out["sun"] == {"sunrise": "06:00", "sunset": "19:50"}
    assert out["tide"]["high_tides"] == ["17:00"]
    assert out["tips"][0]["text"] == "Lesson from this trip"
    with pytest.raises(ToolError, match="not found"):
        query.get_trip(999)
    spots = {s["name"]: s for s in query.list_spots()["spots"]}
    assert spots["Example Jetty"]["trips"] == 3 and spots["Example Jetty"]["fish"] == 6
    assert spots["Example Jetty"]["has_tides"] is True
    assert spots["Placeholder Flat"]["has_coordinates"] is False
    assert [s["name"] for s in query.list_spots(region="other")["spots"]] == ["Far Point"]


# ---------------------------------------------------------------------------
# tips (#77)
# ---------------------------------------------------------------------------

@pytest.fixture
def tip_ids(log):
    ids = log["spots"]
    return {
        "jetty_spring": db.insert_tip(Tip(text="Swim a bucktail on the ebb along the rocks.",
                                          spot_id=ids["Example Jetty"], season="Spring")),
        "jetty_fall": db.insert_tip(Tip(text="Fall blitzes come at first light.",
                                        spot_id=ids["Example Jetty"], season="Fall")),
        "cove": db.insert_tip(Tip(text="Cove fishes best on the incoming.",
                                  spot_id=ids["Sample Cove"])),
        "far": db.insert_tip(Tip(text="Far Point needs a calm day.", spot_id=ids["Far Point"])),
        "general": db.insert_tip(Tip(text="Slow down the retrieve when the water is cold.")),
        "region": db.insert_tip(Tip(text="Sand eels show up in May.",
                                    conditions={"region": "Example Coast"})),
        "other_region": db.insert_tip(Tip(text="Snook on the outgoing.",
                                          conditions={"region": "Elsewhere"})),
    }


def test_tips_for_spot_season_and_conditions(tip_ids):
    out = tips.find_tips(spot="ej", season="Spring", conditions={"tide_stage": "outgoing"})
    got = [t["tip_id"] for t in out["tips"]]
    assert got[0] == tip_ids["jetty_spring"]
    first = out["tips"][0]
    assert "same spot" in first["why"] and "mentions outgoing" in first["why"]
    assert first["spot"] == "Example Jetty" and first["season"] == "Spring"
    # Same region (spot or region condition) and general tips follow; other
    # spots, other regions and other seasons are left out.
    assert set(got) == {tip_ids["jetty_spring"], tip_ids["cove"], tip_ids["region"],
                        tip_ids["general"]}


def test_tips_query_date_and_no_general(tip_ids):
    out = tips.find_tips(query="bucktail rocks")
    assert [t["tip_id"] for t in out["tips"]] == [tip_ids["jetty_spring"]]
    out = tips.find_tips(spot="Example Jetty", on_date="2025-10-02", include_general=False)
    assert out["filters"]["season"] == "Fall"
    assert [t["tip_id"] for t in out["tips"]] == [tip_ids["jetty_fall"], tip_ids["cove"],
                                                  tip_ids["region"]]
    out = tips.find_tips(conditions={"sun_phase": "dawn"})
    assert out["tips"][0]["tip_id"] == tip_ids["jetty_fall"]      # "first light"


# ---------------------------------------------------------------------------
# conditions (#76)
# ---------------------------------------------------------------------------

NOW = datetime(2026, 5, 10, 12, 0, tzinfo=timezone.utc)


def _hourly(start: datetime, hours: int) -> dict:
    times = [start + timedelta(hours=i) for i in range(hours)]
    return {"hourly": {
        "time": [t.strftime("%Y-%m-%dT%H:%M") for t in times],
        "wind_speed_10m": [5.0] * hours,
        "wind_direction_10m": [225] * hours,
        "wind_gusts_10m": [8.0] * hours,
        "temperature_2m": [18.0] * hours,
        "pressure_msl": [1020.0 - 0.5 * i for i in range(hours)],
        "cloudcover": [40] * hours,
        "precipitation": [0.0] * hours,
        "weather_code": [3] * hours,
    }}


def _hilo(start: datetime, n: int = 60) -> dict:
    return {"predictions": [
        {"t": (start + timedelta(hours=i * 6.2)).strftime("%Y-%m-%d %H:%M"),
         "v": "1.2" if i % 2 else "0.1", "type": "H" if i % 2 else "L"} for i in range(n)]}


@pytest.fixture
def apis(mock_requests_get, monkeypatch):
    start = NOW - timedelta(days=5)
    marine = {"hourly": {"time": _hourly(start, 300)["hourly"]["time"],
                         "sea_surface_temperature": [16.0] * 300,
                         "wave_height": [0.8] * 300}}
    monkeypatch.setattr(fetch_env, "measured_water_temp",
                        lambda *a, **k: (17.25, "coops:0000001"))
    return mock_requests_get({
        "tidesandcurrents.noaa.gov": _hilo(start),
        "marine-api.open-meteo.com": marine,
        "api.open-meteo.com/v1/forecast": _hourly(start, 300),
    })


def test_forecast_conditions_returns_enrichment_fields(log, apis):
    out = conditions.forecast_conditions("ej", start="2026-05-11T18:00", hours=3,
                                         include_hourly=True, now=NOW)
    assert out["spot"] == "Example Jetty" and out["tz"]  # tz of the (fictional) point
    assert out["window"] == {"start": "2026-05-11 18:00", "end": "2026-05-11 21:00",
                             "hours": 3.0}
    c = out["conditions"]
    # Same field names as environmental_data.
    env_fields = {f for f in EnvironmentalData.__dataclass_fields__}
    assert {k for k in c if not k.endswith("_local")} <= env_fields
    assert c["wind_speed_mps"] == 5.0 and c["wind_cardinal"] == "SW"
    assert c["wind_gust_mps"] == 8.0 and c["pressure_trend"] == "falling"
    assert c["weather_condition"] and c["rain_72h_mm"] == 0.0
    assert c["water_temp_c"] == 16.0 and c["wave_height_m"] == 0.8
    assert c["observed_water_temp_c"] == 17.25 and c["water_temp_source"] == "coops:0000001"
    assert c["tide_stage"] in ("incoming", "slack high", "outgoing", "slack low")
    assert c["hours_from_high"] is not None and c["tide_station_name"] == "Example Harbor"
    assert c["high_tide_local"].startswith("2026-05-11")
    assert c["moon_phase_name"] and 0 <= c["moon_illumination_pct"] <= 100
    assert c["season"] == "Spring" and c["sunrise_local"].startswith("2026-05-11")
    assert out["tide_events"] and {e["type"] for e in out["tide_events"]} <= {"high", "low"}
    assert len(out["hourly"]) == 4 and out["hourly"][0]["time"] == "2026-05-11 18:00"
    assert out["hourly"][0]["tide_stage"]
    assert any("api.open-meteo.com/v1/forecast" in url for url, _ in apis)
    json.dumps(out)


def test_forecast_beyond_horizon_keeps_tides_and_moon(log, mock_requests_get, monkeypatch):
    calls = mock_requests_get({"tidesandcurrents.noaa.gov": _hilo(NOW + timedelta(days=39))})
    monkeypatch.setattr(fetch_env, "measured_water_temp",
                        lambda *a, **k: pytest.fail("no measured temp for far windows"))
    out = conditions.forecast_conditions("Example Jetty", start="2026-06-20", now=NOW)
    assert out["window"]["hours"] == 24.0
    c = out["conditions"]
    assert "wind_speed_mps" not in c and c["tide_stage"] and c["season"] == "Summer"
    assert any("more than 16 days" in n for n in out["notes"])
    assert all("open-meteo" not in url for url, _ in calls)


def test_forecast_window_errors(log):
    with pytest.raises(ToolError, match="72 hours"):
        conditions.forecast_conditions("ej", start="2026-05-11", end="2026-05-15", now=NOW)
    with pytest.raises(ToolError, match="after start"):
        conditions.forecast_conditions("ej", start="2026-05-11T18:00",
                                       end="2026-05-11T17:00", now=NOW)
    with pytest.raises(ToolError, match="no coordinates"):
        conditions.forecast_conditions("Placeholder Flat", now=NOW)
    with pytest.raises(ToolError, match="ISO"):
        conditions.forecast_conditions("ej", start="tomorrow night", now=NOW)


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------

def test_definitions_shape():
    defs = registry.definitions()
    names = [d["name"] for d in defs]
    assert names == ["find_trips", "get_trip", "catch_stats", "find_observations",
                     "list_spots", "forecast_conditions", "find_tips", "similar_trips",
                     "recommend_trip"]
    for d in defs:
        assert set(d) == {"name", "description", "input_schema"}
        schema = d["input_schema"]
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert set(schema["required"]) <= set(schema["properties"])
        tool = registry.get(d["name"])
        params = set(__import__("inspect").signature(tool.func).parameters)
        assert set(schema["properties"]) <= params         # every argument reaches the callable
    json.dumps(defs)


def test_call_and_tool_result(log, db_path):
    out = registry.call("find_trips", {"spot": "ej", "outcome": "caught", "limit": 1},
                        db_path=db_path)
    assert out["trips"][0]["trip_id"] == log["recent_good"]
    # Enum values are matched case-insensitively; whole floats pass as integers.
    assert registry.call("find_trips", {"season": "fall", "limit": 5.0})["trips"]
    block = {"type": "tool_use", "id": "toolu_1", "name": "get_trip",
             "input": {"trip_id": log["far"]}}
    result = registry.tool_result(block)
    assert result["tool_use_id"] == "toolu_1" and "is_error" not in result
    assert json.loads(result["content"])["spots"] == ["Far Point"]


@pytest.mark.parametrize("name,args,message", [
    ("find_trips", {"sql": "DROP TABLE trips"}, "Unknown argument"),
    ("get_trip", {}, "Missing required"),
    ("get_trip", {"trip_id": "one"}, "must be of type integer"),
    ("find_trips", {"outcome": "great"}, "must be one of"),
    ("find_trips", {"limit": 500}, "at most"),
    ("find_trips", {"spot": "Atlantis Reef"}, "No spot matches"),
    ("drop_tables", {}, "Unknown tool"),
])
def test_run_reports_errors(log, name, args, message):
    text, is_error = registry.run(name, args)
    assert is_error and message in json.loads(text)["error"]


def test_tool_result_error_block(log):
    class Block:                    # SDK-style object with attributes
        id, name, input = "toolu_2", "get_trip", {"trip_id": 999}
    result = registry.tool_result(Block())
    assert result["is_error"] is True and "not found" in result["content"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_pal(log, monkeypatch, capsys):
    import sys

    import cli

    monkeypatch.setattr(sys, "argv", ["fishing-log", "pal"])
    cli.main()
    assert "find_trips: spot" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["fishing-log", "pal", "find_trips",
                                      '{"spot": "ej", "outcome": "caught", "limit": 1}'])
    cli.main()
    assert json.loads(capsys.readouterr().out)["trips"][0]["trip_id"] == log["recent_good"]
    monkeypatch.setattr(sys, "argv", ["fishing-log", "pal", "get_trip", '{"trip_id": 999}'])
    with pytest.raises(SystemExit):
        cli.main()
    assert "not found" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# similar_trips (#78)
# ---------------------------------------------------------------------------

def test_similar_trips_to_a_trip(log, db_path):
    out = similar_trips.similar_trips(trip_id=log["recent_good"], n=3, db_path=db_path)
    assert out["target"]["trip_id"] == log["recent_good"]
    ids = [m["trip_id"] for m in out["matches"]]
    assert log["recent_good"] not in ids and ids[0] == log["old_good"]  # same spot, conditions
    best = out["matches"][0]
    assert best["outcome"]["fish"] == 4 and best["spots"] == ["Example Jetty"]
    assert best["why_similar"]
    # SI units like the other pal tools (similar works in mph / degF internally).
    assert best["conditions"]["wind_speed_mps"] == pytest.approx(4.5, abs=0.1)
    assert best["conditions"]["water_temp_c"] == pytest.approx(15.0, abs=0.1)
    assert "of 3 similar trips caught fish" in out["summary"]
    assert "anecdotes" in out["note"]                # only 5 trips in the log


def test_similar_trips_to_a_spot_offline(log, db_path):
    out = similar_trips.similar_trips(spot="ej", at="2026-05-10T19:30",
                                      fetch_conditions=False, db_path=db_path)
    assert out["target"]["spots"] == ["Example Jetty"]
    assert out["target"]["conditions"]["season"] == "Spring"
    assert out["matches"][0]["spots"] == ["Example Jetty"]


@pytest.mark.parametrize("args,message", [
    ({}, "either trip_id"),
    ({"trip_id": 1, "spot": "ej"}, "either trip_id"),
    ({"trip_id": 999}, "No trip with id 999"),
    ({"spot": "Atlantis Reef", "fetch_conditions": False}, "No spot matches"),
    ({"spot": "ej", "at": "tomorrow", "fetch_conditions": False}, "local time"),
])
def test_similar_trips_errors(log, args, message):
    text, is_error = registry.run("similar_trips", args)
    assert is_error and message in json.loads(text)["error"]


def test_similar_trips_opens_the_database_read_only(log, db_path, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda *a, **k: pytest.fail("read-write connection"))
    out = registry.call("similar_trips", {"trip_id": log["far"], "n": 2}, db_path=db_path)
    assert len(out["matches"]) == 2
