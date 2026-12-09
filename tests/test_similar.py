"""Similar-trip search (pipeline/similar.py, pipeline/forecast.py, `fishing-log similar`).

All data is synthetic: fictional spots at made-up coordinates and invented
trips. Never put real trips, spots, catches or lures here.
"""

import json
import sys
from datetime import date, datetime, timedelta, timezone

import pytest

import cli
import config
from pipeline import db, forecast, similar
from pipeline.models import EnvironmentalData, Observation, Spot, Trip
from pipeline.similar import Conditions

JETTY = Spot(name="Example Jetty", aliases=["ej"], lat=10.5, lon=-20.5, type="surf",
             region="Example Coast", noaa_tide_station="0000001")
COVE = Spot(name="Sample Cove", lat=10.52, lon=-20.52, type="surf", region="Example Coast")
FAR = Spot(name="Far Point", lat=30.0, lon=-40.0, type="boat", region="Other Shore")
TZ = "America/New_York"


def _add_trip(spot_ids, day, start="19:00", end="21:00", env=None, catches=(), **trip_kw):
    trip_id = db.insert_trip(
        Trip(trip_date=day, start_local=f"{day}T{start}", end_local=f"{day}T{end}", tz=TZ,
             source="manual", **trip_kw),
        spot_ids)
    if env is not None:
        db.upsert_env(EnvironmentalData(trip_id=trip_id, **env))
    for species, qty, weight in catches:
        db.insert_observation(Observation(trip_id=trip_id, who="me", species=species,
                                          qty=qty, max_weight_lb=weight))
    return trip_id


BASE_ENV = dict(tide_stage="outgoing", hours_from_high=2.0, moon_illumination_pct=50.0,
                trip_sun_phase="dusk", wind_direction_deg=225, wind_speed_mps=4.5,
                pressure_trend="falling", water_temp_c=15.0, air_temp_c=18.0, season="Spring")


@pytest.fixture
def trips(db_path, tmp_path, monkeypatch):
    """Four synthetic trips: a target, a near twin at the same spot, a
    different-conditions trip in the same region and a far-away one."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    ids = {s.name: db.upsert_spot(s) for s in (JETTY, COVE, FAR)}
    t = {}
    t["target"] = _add_trip([ids["Example Jetty"]], "2025-05-10", env=BASE_ENV,
                            catches=[("Striped Bass", 2, 6.5)])
    t["twin"] = _add_trip([ids["Example Jetty"]], "2024-05-14",
                          env={**BASE_ENV, "moon_illumination_pct": 56.0, "hours_from_high": 2.4},
                          catches=[("Striped Bass", 3, 9.0), ("Bluefish", 1, None)])
    t["region"] = _add_trip([ids["Sample Cove"]], "2024-08-20",
                            env={**BASE_ENV, "tide_stage": "incoming", "hours_from_high": -3.0,
                                 "trip_sun_phase": "morning", "season": "Summer",
                                 "moon_illumination_pct": 95.0, "pressure_trend": "rising"})
    t["far"] = _add_trip([ids["Far Point"]], "2023-11-30", start="06:00", end="10:00",
                         env={**BASE_ENV, "tide_stage": "slack low", "hours_from_high": 6.0,
                              "trip_sun_phase": "dawn", "season": "Fall",
                              "moon_illumination_pct": 5.0, "wind_direction_deg": 45,
                              "pressure_trend": "rising", "water_temp_c": 8.0})
    return t


# ---------------------------------------------------------------------------
# Circular math and helpers
# ---------------------------------------------------------------------------

def test_circular_diff():
    assert similar.circular_diff(350, 10, 360) == 20
    assert similar.circular_diff(10, 350, 360) == 20
    assert similar.circular_diff(90, 270, 360) == 180
    # -6h and +6h from high are both near low water on a 12.42 h cycle.
    assert similar.circular_diff(-6.0, 6.0, similar.TIDE_CYCLE_HOURS) == pytest.approx(0.42)


def test_day_of_year_wraps_around_new_year():
    a = Conditions(day=date(2024, 12, 29))
    b = Conditions(day=date(2025, 1, 2))
    sim, reason = similar.cmp_day_of_year(a, b)
    assert sim > 0.9 and reason == "same week of the year"
    far = similar.cmp_day_of_year(a, Conditions(day=date(2025, 6, 30)))
    assert far[0] == 0 and far[1].endswith("days apart in the year")


def test_ring_similarities():
    assert similar.ring_sim("Winter", "Fall", similar.SEASON_RING) == 0.5
    assert similar.ring_sim("Winter", "Summer", similar.SEASON_RING) == 0
    assert similar.ring_sim("night", "pre-dawn", similar.SUN_RING) == pytest.approx(2 / 3)
    assert similar.ring_sim("slack low", "incoming", similar.TIDE_RING) == 0.5
    assert similar.ring_sim("bogus", "incoming", similar.TIDE_RING) is None


def test_wind_direction_is_circular_and_ignored_when_calm():
    a = Conditions(wind_dir_deg=350, wind_speed_mph=10)
    b = Conditions(wind_dir_deg=10, wind_speed_mph=12)
    sim, reason = similar.cmp_wind_direction(a, b)
    assert sim == pytest.approx(1 - 20 / 90) and reason == "same wind direction (N)"
    assert similar.cmp_wind_direction(a, Conditions(wind_dir_deg=10, wind_speed_mph=1)) is None


def test_cardinal_to_deg():
    assert similar.cardinal_to_deg("SW") == 225
    assert similar.cardinal_to_deg("wnw") == 292.5
    assert similar.cardinal_to_deg("variable") is None
    assert similar.cardinal_to_deg(None) is None


def test_spot_levels():
    jetty = Conditions(spot_ids=(1,), regions=("Example Coast",), lat=10.5, lon=-20.5)
    multi = Conditions(spot_ids=(2, 1), regions=("Example Coast",))
    cove = Conditions(spot_ids=(2,), regions=("Example Coast",), lat=10.9, lon=-20.9)
    far = Conditions(spot_ids=(3,), regions=("Other Shore",), lat=30.0, lon=-40.0)
    assert similar.cmp_spot(jetty, multi) == (1.0, "same spot")
    assert similar.cmp_spot(jetty, cove) == (similar.SPOT_REGION_SIM, "same region")
    assert similar.cmp_spot(jetty, far)[0] == 0
    near = Conditions(spot_ids=(4,), lat=10.51, lon=-20.5)
    sim, reason = similar.cmp_spot(jetty, near)
    assert sim > similar.SPOT_REGION_SIM and reason == "1 km away"


# ---------------------------------------------------------------------------
# Score, renormalization, reasons, weights
# ---------------------------------------------------------------------------

def test_reasons_text_and_top_three():
    a = Conditions(spot_ids=(1,), tide_stage="outgoing", moon_pct=40, sun_phase="dusk")
    b = Conditions(spot_ids=(1,), tide_stage="outgoing", moon_pct=48, sun_phase="night")
    score, coverage, reasons, features = similar.similarity(a, b)
    assert reasons == ["same spot", "same tide stage (outgoing)", "moon within 10%"]
    assert features["sun_phase"]["reason"] == "dusk vs night"
    assert set(features) == {"spot", "tide_stage", "moon", "sun_phase"}
    assert 0 < score < 1


def test_missing_features_are_renormalized_not_penalized():
    target = Conditions(spot_ids=(1,), tide_stage="outgoing", water_temp_f=60)
    full = Conditions(spot_ids=(1,), tide_stage="outgoing", water_temp_f=60)
    sparse = Conditions(spot_ids=(1,), tide_stage="outgoing")    # no water temp
    s_full, c_full, _, _ = similar.similarity(target, full)
    s_sparse, c_sparse, _, f_sparse = similar.similarity(target, sparse)
    assert s_full == s_sparse == 1.0
    assert c_sparse < c_full
    assert "water_temp" not in f_sparse
    # A missing feature never outweighs a real mismatch either way: only
    # features both sides have count.
    off = Conditions(spot_ids=(1,), tide_stage="incoming", water_temp_f=60)
    assert similar.similarity(target, off)[0] < s_sparse
    # Ties on score go to the candidate with more shared features.
    ranked = similar.rank(target, [(sparse, similar.Outcome()), (full, similar.Outcome())])
    assert ranked[0].conditions is full


def test_nothing_in_common_scores_zero():
    assert similar.similarity(Conditions(moon_pct=50), Conditions(sun_phase="dawn"))[:2] == (0, 0)


def test_rain_72h_used_only_when_present():
    a = Conditions(rain_72h_mm=0.2, moon_pct=50)
    assert "rain_72h" not in similar.similarity(a, Conditions(moon_pct=50))[3]
    f = similar.similarity(a, Conditions(rain_72h_mm=0.0, moon_pct=50))[3]
    assert f["rain_72h"]["reason"] == "dry 72h before both"
    wet = similar.cmp_rain_72h(a, Conditions(rain_72h_mm=10.2))
    assert wet[0] == pytest.approx(1 - 10 / 20)


def test_load_weights_overrides(tmp_path):
    path = tmp_path / "w.json"
    assert similar.load_weights(path) == similar.DEFAULT_WEIGHTS
    path.write_text(json.dumps({"spot": 5, "air_temp": 0}))
    w = similar.load_weights(path)
    assert w["spot"] == 5.0 and w["air_temp"] == 0 and w["moon"] == similar.DEFAULT_WEIGHTS["moon"]
    a = Conditions(spot_ids=(1,), air_temp_f=50)
    assert set(similar.similarity(a, Conditions(spot_ids=(1,), air_temp_f=80), w)[3]) == {"spot"}
    path.write_text(json.dumps({"tidal": 1}))
    with pytest.raises(ValueError, match="unknown feature 'tidal'"):
        similar.load_weights(path)
    path.write_text(json.dumps({"spot": -1}))
    with pytest.raises(ValueError, match=">= 0"):
        similar.load_weights(path)


def test_weights_change_the_ranking():
    target = Conditions(spot_ids=(1,), tide_stage="outgoing")
    same_spot = Conditions(spot_ids=(1,), tide_stage="incoming", trip_id=1)
    same_tide = Conditions(spot_ids=(2,), tide_stage="outgoing", trip_id=2)
    cands = [(same_spot, similar.Outcome()), (same_tide, similar.Outcome())]
    assert similar.rank(target, cands)[0].conditions.trip_id == 1
    heavy_tide = {**similar.DEFAULT_WEIGHTS, "tide_stage": 10}
    assert similar.rank(target, cands, weights=heavy_tide)[0].conditions.trip_id == 2


# ---------------------------------------------------------------------------
# Stored trips
# ---------------------------------------------------------------------------

def test_ranking_over_stored_trips(trips):
    target, matches = similar.similar_to_trip(trips["target"], n=5)
    order = [m.conditions.trip_id for m in matches]
    assert order == [trips["twin"], trips["region"], trips["far"]]   # self excluded
    top = matches[0]
    assert top.reasons[0] == "same spot"
    assert "same tide stage (outgoing)" in top.reasons
    assert matches[0].score > matches[1].score > matches[2].score


def test_outcomes_and_skunks(trips):
    loaded = {c.trip_id: o for c, o in similar.load_trips()}
    twin = loaded[trips["twin"]]
    assert twin.qty == 4 and twin.max_weight_lb == 9.0 and twin.hours == 2.0
    assert twin.fish_per_hour == 2.0
    assert twin.species == [{"species": "Striped Bass", "qty": 3}, {"species": "Bluefish", "qty": 1}]
    assert twin.summary() == "3 Striped Bass, 1 Bluefish (max 9 lb)"
    skunk = loaded[trips["region"]]
    assert skunk.skunk and skunk.summary() == "skunk" and skunk.fish_per_hour == 0


def test_observed_values_win(db_path):
    spot_id = db.upsert_spot(JETTY)
    trip_id = _add_trip([spot_id], "2025-06-01", env=BASE_ENV, obs_wind_dir="NE",
                        obs_water_temp_f=70.0, obs_tide="incoming, slack high, outgoing",
                        obs_moon_illumination_pct=80.0)
    c = next(c for c, _ in similar.load_trips() if c.trip_id == trip_id)
    assert c.wind_dir_deg == 45 and c.water_temp_f == 70.0 and c.water_temp_source == "observed"
    assert c.moon_pct == 80.0
    assert c.tide_stages == ("incoming", "slack high", "outgoing")
    assert c.tide_stage == "outgoing"       # the API midpoint stage, being among the observed
    assert c.wind_speed_mph == pytest.approx(4.5 * similar.MPS_TO_MPH)
    assert c.rain_72h_mm is None


def test_trip_conditions_picks_up_rain_column_when_present():
    trip = {"id": 1, "trip_date": "2025-06-01"}
    c = similar.trip_conditions(trip, {"rain_72h_mm": 12.5}, [])
    assert c.rain_72h_mm == 12.5
    assert c.season == "Summer"


# ---------------------------------------------------------------------------
# Ad-hoc conditions (forecast mocked)
# ---------------------------------------------------------------------------

def _hourly(start: datetime, hours: int, rain_from=None) -> dict:
    times = [start + timedelta(hours=i) for i in range(hours)]
    return {"hourly": {
        "time": [t.strftime("%Y-%m-%dT%H:%M") for t in times],
        "wind_speed_10m": [5.0] * hours,
        "wind_direction_10m": [225] * hours,
        "wind_gusts_10m": [8.0] * hours,
        "temperature_2m": [18.0] * hours,
        # Falling 0.5 hPa per hour: 1.5 hPa over 3 h is "falling".
        "pressure_msl": [1020.0 - 0.5 * i for i in range(hours)],
        "precipitation": [1.0 if rain_from and t >= rain_from else 0.0 for t in times],
        "weather_code": [3] * hours,
    }}


def test_summarize_at_rain_and_pressure():
    start = datetime(2026, 5, 1, tzinfo=timezone.utc)
    at = start + timedelta(hours=100)
    data = _hourly(start, 110, rain_from=at - timedelta(hours=9))
    out = forecast.summarize_at(data, at)
    assert out["rain_72h_mm"] == 10.0          # 10 rainy hours in (at-72h, at]
    assert out["pressure_trend"] == "falling"
    assert out["wind_cardinal"] == "SW" and out["air_temp_c"] == 18.0
    # Not enough history for 72 h: no rain value rather than an undercount.
    assert "rain_72h_mm" not in forecast.summarize_at(_hourly(at - timedelta(hours=10), 12), at)


def test_forecast_beyond_horizon_makes_no_request(monkeypatch):
    import requests

    monkeypatch.setattr(requests, "get", lambda *a, **k: pytest.fail("unexpected request"))
    now = datetime(2026, 5, 1, tzinfo=timezone.utc)
    assert forecast.conditions_at(10.5, -20.5, now + timedelta(days=40), now=now) == {}


def _mock_apis(mock_requests_get, now):
    start = (now - timedelta(days=5)).replace(minute=0, second=0, microsecond=0)
    hilo = {"predictions": [
        {"t": (start + timedelta(hours=h)).strftime("%Y-%m-%d %H:%M"), "v": "1.2" if k else "0.1",
         "type": "H" if k else "L"}
        for k, h in ((i % 2, i * 6.2) for i in range(45))]}
    marine = {"hourly": {"time": _hourly(start, 240)["hourly"]["time"],
                         "sea_surface_temperature": [16.0] * 240}}
    return mock_requests_get({
        "tidesandcurrents.noaa.gov": hilo,
        "marine-api.open-meteo.com": marine,
        "open-meteo.com": _hourly(start, 240),
    })


def test_conditions_for_spot_uses_forecast(trips, mock_requests_get):
    now = datetime.now(timezone.utc)
    calls = _mock_apis(mock_requests_get, now)
    c = similar.conditions_for("ej", datetime.now() + timedelta(days=2))
    assert c.spot_names == ("Example Jetty",) and c.trip_id is None
    assert c.tide_stage in similar.TIDE_RING and c.hours_from_high is not None
    assert c.wind_dir_deg == 225 and c.wind_speed_mph == pytest.approx(5 * similar.MPS_TO_MPH)
    assert c.pressure_trend == "falling" and c.water_temp_f == pytest.approx(60.8)
    assert c.rain_72h_mm == 0.0 and c.moon_pct is not None and c.sun_phase
    assert any("api.open-meteo.com/v1/forecast" in url for url, _ in calls)
    matches = similar.similar_to_conditions(c, n=5)
    same = {m.conditions.trip_id for m in matches if m.reasons[:1] == ["same spot"]}
    assert same == {trips["target"], trips["twin"]}


def test_conditions_for_unknown_spot(trips):
    with pytest.raises(LookupError):
        similar.conditions_for("Nowhere Reef", fetch=False)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def run(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["fishing-log", *argv])
    cli.main()


def test_cli_trip_table(trips, monkeypatch, capsys):
    run(monkeypatch, "similar", "--trip", str(trips["target"]), "-n", "2")
    out = capsys.readouterr().out
    assert out.startswith(f"Trips most like trip {trips['target']} (2025-05-10, Example Jetty)")
    assert "3 Striped Bass, 1 Bluefish (max 9 lb)" in out
    assert "same spot; same tide stage (outgoing)" in out
    assert "skunk" in out
    assert "1 of 2 caught fish; 4 fish in 4 h (1.00/h)." in out


def test_cli_json(trips, monkeypatch, capsys):
    run(monkeypatch, "similar", "--trip", str(trips["target"]), "--json")
    data = json.loads(capsys.readouterr().out)
    assert data["target"]["trip_id"] == trips["target"]
    assert [m["trip_id"] for m in data["matches"]] == [trips["twin"], trips["region"], trips["far"]]
    first = data["matches"][0]
    assert first["outcome"]["qty"] == 4 and first["outcome"]["skunk"] is False
    assert first["reasons"][0] == "same spot" and 0 < first["coverage"] <= 1
    assert data["weights"] == similar.DEFAULT_WEIGHTS


def test_cli_weights_file(trips, tmp_path, monkeypatch, capsys):
    (tmp_path / similar.WEIGHTS_FILE).write_text(json.dumps({"spot": 0}))
    run(monkeypatch, "similar", "--trip", str(trips["target"]), "--json")
    data = json.loads(capsys.readouterr().out)
    assert data["weights"]["spot"] == 0
    assert all("spot" not in m["features"] for m in data["matches"])


def test_cli_spot_at(trips, monkeypatch, capsys, mock_requests_get):
    _mock_apis(mock_requests_get, datetime.now(timezone.utc))
    at = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d 18:00")
    run(monkeypatch, "similar", "--spot", "Example Jetty", "--at", at, "-n", "3")
    out = capsys.readouterr().out
    assert out.startswith(f"Trips most like Example Jetty at {at}")
    assert "wind SW 11 mph" in out and "water 61°F" in out


def test_cli_spot_offline(trips, monkeypatch, capsys):
    run(monkeypatch, "similar", "--spot", "ej", "--at", "2026-05-12 19:30", "--offline")
    out = capsys.readouterr().out
    assert "Trips most like Example Jetty at 2026-05-12 19:30" in out
    assert "Spring" in out


def test_cli_errors(trips, monkeypatch, capsys):
    with pytest.raises(SystemExit):
        run(monkeypatch, "similar", "--trip", "999")
    assert "Trip 999 not found." in capsys.readouterr().err
    with pytest.raises(SystemExit):
        run(monkeypatch, "similar", "--spot", "Nowhere Reef", "--offline")
    with pytest.raises(SystemExit):
        run(monkeypatch, "similar", "--trip", "1", "--at", "2026-05-12 19:30")
    with pytest.raises(SystemExit):
        run(monkeypatch, "similar", "--spot", "ej", "--at", "tonight", "--offline")
    assert "expected 'YYYY-MM-DD HH:MM'" in capsys.readouterr().err
