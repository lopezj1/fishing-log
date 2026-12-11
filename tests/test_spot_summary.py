"""Per-spot window summaries (pipeline/spot_summary.py, `fishing-log spot-summary`).

All data is synthetic: fictional spots at made-up coordinates and invented
trips. Never put real trips, spots, catches or lures here.
"""

import json
import sys

import pytest

import cli
from pipeline import db, spot_summary
from pipeline.models import EnvironmentalData, Observation, Spot, Trip

JETTY = Spot(name="Example Jetty", aliases=["ej"], lat=10.5, lon=-20.5, type="surf",
             region="Example Coast")
COVE = Spot(name="Sample Cove", lat=10.52, lon=-20.52, type="surf", region="Example Coast")
TZ = "America/New_York"


def _add_trip(spot_ids, day, start="19:00", end="21:00", env=None, catches=(), **trip_kw):
    trip_id = db.insert_trip(
        Trip(trip_date=day, start_local=f"{day}T{start}", end_local=f"{day}T{end}", tz=TZ,
             source="manual", **trip_kw),
        spot_ids)
    if env is not None:
        db.upsert_env(EnvironmentalData(trip_id=trip_id, **env))
    for qty in catches:
        db.insert_observation(Observation(trip_id=trip_id, who="me", species="Striped Bass",
                                          qty=qty))
    return trip_id


OUT = dict(tide_stage="outgoing", water_temp_c=15.0, moon_illumination_pct=50.0,
           moon_phase_name="First Quarter", tide_type="neap", trip_sun_phase="dusk",
           pressure_trend="falling", wind_direction_deg=225, season="Spring")
INC = {**OUT, "tide_stage": "incoming", "water_temp_c": 20.0,
       "moon_illumination_pct": 98.0, "moon_phase_name": "Full Moon", "tide_type": "spring"}


@pytest.fixture
def trips(db_path):
    """Example Jetty: 3 outgoing trips (one skunk), 2 incoming (both skunks),
    1 with no conditions. Sample Cove: one trip, also linked to the jetty."""
    jetty = db.upsert_spot(JETTY)
    cove = db.upsert_spot(COVE)
    ids = {
        "out1": _add_trip([jetty], "2025-05-01", env=OUT, catches=[2]),
        "out2": _add_trip([jetty], "2025-05-08", env=OUT, catches=[3, 1]),
        "out_skunk": _add_trip([jetty], "2025-05-15", env=OUT),
        "inc1": _add_trip([jetty], "2025-06-01", env=INC),
        "inc2": _add_trip([jetty], "2025-06-08", env=INC),
        "bare": _add_trip([jetty], "2025-07-01", catches=[1]),
        "both": _add_trip([cove, jetty], "2025-07-04", env=OUT, catches=[4],
                          obs_tide="incoming", obs_water_temp_f=71.0),
    }
    return {"jetty": jetty, "cove": cove, **ids}


def _bucket(summary, dim, value):
    return next(b for b in summary.dimensions[dim] if b.value == value)


def test_counts_include_skunks(trips):
    [jetty] = spot_summary.spot_summaries("Example Jetty")
    assert jetty.spot == "Example Jetty"
    t = jetty.total
    assert (t.outings, t.skunks, t.fish) == (7, 3, 11)
    assert t.hours == 14
    assert t.fish_per_hour == round(11 / 14, 2)

    out = _bucket(jetty, "tide_stage", "outgoing")
    assert (out.outings, out.skunks, out.fish, out.hours) == (3, 1, 6, 6)
    assert out.fish_per_hour == 1.0
    assert out.small_sample is False
    assert sorted(out.trip_ids) == sorted([trips["out1"], trips["out2"], trips["out_skunk"]])

    # The multi-spot trip's observed tide wins over its API stage.
    inc = _bucket(jetty, "tide_stage", "incoming")
    assert (inc.outings, inc.skunks, inc.fish) == (3, 2, 4)


def test_order_unknown_last_and_small_samples(trips):
    [jetty] = spot_summary.spot_summaries("ej")      # alias works
    assert [b.value for b in jetty.dimensions["tide_stage"]] == ["incoming", "outgoing", None]
    unknown = jetty.dimensions["tide_stage"][-1]
    assert unknown.outings == 1 and unknown.small_sample

    temps = jetty.dimensions["water_temp"]
    # 15 C = 59 F, 20 C = 68 F, observed 71 F.
    assert [b.value for b in temps] == ["55-60F", "65-70F", "70-75F", None]
    assert [b.outings for b in temps] == [3, 2, 1, 1]
    assert temps[2].small_sample

    phases = [b.value for b in jetty.dimensions["moon_phase"]]
    assert phases == ["First Quarter", "Full Moon", None]


def test_best_needs_enough_outings(trips):
    [jetty] = spot_summary.spot_summaries("Example Jetty")
    # outgoing 1.00/h over 3 outings beats incoming 0.67/h over 3.
    assert jetty.best["tide_stage"] == "outgoing"
    # 70-75F (one 2 fish/h outing) and 65-70F are too small, which leaves
    # 55-60F alone: nothing to compare it with.
    assert jetty.best["water_temp"] is None
    assert jetty.best["pressure_trend"] is None
    [jetty] = spot_summary.spot_summaries("Example Jetty", min_outings=5)
    assert jetty.best["tide_stage"] is None


def test_multi_spot_trip_counts_at_each_spot(trips):
    summaries = spot_summary.spot_summaries()
    assert [s.spot for s in summaries] == ["Example Jetty", "Sample Cove"]
    cove = summaries[1]
    assert cove.total.outings == 1 and cove.total.trip_ids == [trips["both"]]


def test_dimension_subset_and_errors(trips):
    [jetty] = spot_summary.spot_summaries("Example Jetty", dimensions=["moon_phase"])
    assert list(jetty.dimensions) == ["moon_phase"]
    with pytest.raises(ValueError, match="Unknown dimension"):
        spot_summary.spot_summaries(dimensions=["vibes"])
    with pytest.raises(LookupError, match="Unknown spot"):
        spot_summary.spot_summaries("Nowhere Bay")


def test_spot_without_trips(db_path):
    db.upsert_spot(JETTY)
    [jetty] = spot_summary.spot_summaries("Example Jetty")
    assert jetty.total.outings == 0
    assert all(v is None for v in jetty.best.values())
    assert spot_summary.spot_summaries() == []


def test_untimed_trips_do_not_skew_rate(db_path):
    jetty = db.upsert_spot(JETTY)
    _add_trip([jetty], "2025-05-01", env=OUT, catches=[2])
    untimed = db.insert_trip(Trip(trip_date="2025-05-02", source="manual"), [jetty])
    db.insert_observation(Observation(trip_id=untimed, who="me", species="Bluefish", qty=10))
    [s] = spot_summary.spot_summaries("Example Jetty")
    assert (s.total.outings, s.total.fish, s.total.hours, s.total.hours_known) == (2, 12, 2, 1)
    assert s.total.fish_per_hour == 1.0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def run(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["fishing-log", *argv])
    cli.main()


def test_cli_text(trips, monkeypatch, capsys):
    run(monkeypatch, "spot-summary", "--spot", "ej")
    out = capsys.readouterr().out
    assert out.startswith("== Example Jetty: 7 outings, 3 skunks, 11 fish, 0.79 fish/h")
    assert "Tide stage (best: outgoing)" in out
    assert "fewer than 3 outings" in out
    lines = out.splitlines()
    outgoing = next(line for line in lines if line.strip().startswith("outgoing"))
    assert outgoing.split() == ["outgoing", "3", "1", "6", "6", "1.00"]
    unknown = next(line for line in lines if line.strip().startswith("unknown"))
    assert unknown.endswith("*")


def test_cli_json(trips, monkeypatch, capsys):
    run(monkeypatch, "spot-summary", "--json", "--by", "tide_stage", "water_temp")
    data = json.loads(capsys.readouterr().out)
    assert data["min_outings"] == 3
    jetty = data["spots"][0]
    assert jetty["spot"] == "Example Jetty"
    assert set(jetty["dimensions"]) == {"tide_stage", "water_temp"}
    assert jetty["best"]["tide_stage"] == "outgoing"
    first = jetty["dimensions"]["tide_stage"][0]
    assert {"value", "outings", "skunks", "fish", "hours", "fish_per_hour",
            "small_sample", "trip_ids"} <= set(first)


def test_cli_unknown_spot(trips, monkeypatch, capsys):
    with pytest.raises(SystemExit):
        run(monkeypatch, "spot-summary", "--spot", "Nowhere Bay")
    assert "Unknown spot" in capsys.readouterr().err
