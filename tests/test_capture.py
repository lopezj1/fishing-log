"""Trip capture: ParsedTrip -> schema v2 mapping, spots, merge, reparse, enrichment.

Offline: the parser is a stub (tests/capture_stubs.py). Synthetic data only.
"""

import json

import pytest

from capture_stubs import TZ, StubParser, report, seed_spots
from pipeline import capture, db
from pipeline.capture import RawMessage
from pipeline.models import Observation

SENT = "2026-06-07T01:45:00+00:00"  # 21:45 local on 2026-06-06


def msg(text, sent_at=SENT, **kw):
    return RawMessage(text=text, sent_at=sent_at, **kw)


def rows(db_path, sql, *params):
    with db.connect(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params)]


@pytest.fixture
def spots(db_path):
    return seed_spots(db_path)


def test_migration_0006_adds_capture_tables(db_path):
    assert db.schema_version(db_path) >= 6
    tables = {r["name"] for r in rows(db_path, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"trip_messages", "trip_photos", "bot_drafts", "bot_seen_messages"} <= tables
    cols = {r["name"] for r in rows(db_path, "PRAGMA table_info(trips)")}
    assert {"parsed_json", "parser_schema_version"} <= cols


def test_save_new_trip_maps_parsed_trip_to_schema_v2(db_path, spots):
    parsed = report()
    trip_id = capture.save_new_trip([msg("ej 7-930 3 stripers")], parsed, "telegram",
                                    tz=TZ, db_path=db_path)
    t = rows(db_path, "SELECT * FROM trips WHERE id=?", trip_id)[0]
    assert t["trip_date"] == "2026-06-06"
    assert t["start_local"] == "2026-06-06T19:00:00-04:00"
    assert t["end_local"] == "2026-06-06T21:30:00-04:00"
    assert t["start_time"].startswith("2026-06-06T23:00:00")
    assert t["tz"] == TZ and t["duration_hours"] == 2.5
    assert t["trip_type"] == "surf" and t["source"] == "telegram"
    assert t["bait_present"] == 1 and t["bait_type"] == "peanut bunker"
    assert t["water_clarity"] == "clear"
    assert (t["obs_wind_dir"], t["obs_wind_speed_mph"]) == ("NE", 10)
    assert t["obs_sea_state"] == "light chop" and t["obs_condition"] == "overcast"
    assert t["obs_tide"] == "Outgoing"
    assert t["raw_text"] == "ej 7-930 3 stripers"
    assert "Technique: casting" in t["notes"] and "getting pushed" in t["notes"]
    assert t["parser_schema_version"] == parsed.schema_version
    assert json.loads(t["parsed_json"]) == parsed.model_dump(mode="json")

    assert [s.name for s in db.get_trip_spots(trip_id, db_path)] == ["Example Jetty"]

    mine = db.get_observations(trip_id, "me", db_path)
    assert len(mine) == 1
    m = mine[0]
    assert (m.species, m.qty, m.max_weight_lb, m.lure, m.lure_oz, m.kept) == (
        "Striped Bass", 3, 8.5, "Bucktail", 1.0, 0)
    assert m.observed_at.startswith("2026-06-07T00:15:00")  # 20:15 EDT
    assert m.spot_id == spots["Example Jetty"] and "color: white" in m.notes
    other = db.get_observations(trip_id, "other", db_path)
    assert [(o.species, o.qty) for o in other] == [("Striped Bass", 2)]
    assert "caught two on bait" in other[0].notes

    tips = db.query_tips(spot_id=spots["Example Jetty"], db_path=db_path)
    assert [(tp.text, tp.season) for tp in tips] == [("Fish the north end on the outgoing", "Summer")]

    sheet = db.log_sheet(db_path)[0]
    assert (sheet["Spot"], sheet["Species"], sheet["Qty"], sheet["Fish Caught"]) == (
        "Example Jetty", "Striped Bass", 3, "Yes")

    msgs = capture.load_messages(trip_id, db_path)
    assert [(m.text, m.source) for m in msgs] == [("ej 7-930 3 stripers", "telegram")]


def test_overnight_kayak_and_skunk(db_path, spots):
    parsed = report(trip={"start_time": "23:00", "end_time": "02:00", "ends_next_day": True,
                          "trip_type": "kayak", "skunked": True},
                    my_catches=[], others=[], lessons=[])
    trip_id = capture.save_new_trip([msg("x")], parsed, "manual", tz=TZ, db_path=db_path)
    t = db.get_trip(trip_id, db_path)
    assert t["end_local"] == "2026-06-07T02:00:00-04:00" and t["duration_hours"] == 3.0
    assert t["trip_type"] == "boat" and "Kayak" in t["notes"]
    assert db.log_sheet(db_path)[0]["Fish Caught"] == "No"


def test_unknown_spot_becomes_placeholder_without_coordinates(db_path, spots):
    parsed = report(trip={"spot_raw": "Fictional Point", "spot_name": None})
    trip_id = capture.save_new_trip([msg("x")], parsed, "manual", tz=TZ, db_path=db_path)
    [spot] = db.get_trip_spots(trip_id, db_path)
    assert spot.name == "Fictional Point" and spot.lat is None
    flag = rows(db_path, "SELECT needs_review FROM spots WHERE id=?", spot.id)[0]
    assert flag["needs_review"] == 1
    # the same name next time reuses the placeholder
    t2 = capture.save_new_trip([msg("y")], parsed, "manual", tz=TZ, db_path=db_path)
    assert db.get_trip_spots(t2, db_path)[0].id == spot.id


def test_nearest_spot_respects_radius(db_path, spots):
    near, d = capture.nearest_spot(10.501, -20.5, 500, db_path=db_path)
    assert near["name"] == "Example Jetty" and 100 < d < 120
    assert capture.nearest_spot(10.6, -20.5, 500, db_path=db_path) == (None, None)


@pytest.mark.parametrize("spot_raw, expected_name", [
    (None, "Pin 10.6000,-20.5000"),             # no spot in text: pin placeholder
    ("Fictional Point", "Fictional Point"),      # unknown text spot gets the pin's coords
])
def test_pin_far_from_known_spots_creates_spot_with_coordinates(db_path, spots, spot_raw,
                                                                expected_name):
    parsed = report(trip={"spot_raw": spot_raw, "spot_name": None})
    pin = RawMessage(kind="location", lat=10.6, lon=-20.5, sent_at=SENT)
    trip_id = capture.save_new_trip([msg("x"), pin], parsed, "telegram", tz=TZ,
                                    db_path=db_path, radius_m=500)
    [spot] = db.get_trip_spots(trip_id, db_path)
    assert (spot.name, spot.lat, spot.lon) == (expected_name, 10.6, -20.5)
    t = db.get_trip(trip_id, db_path)
    assert (t["lat"], t["lon"]) == (10.6, -20.5)
    stored_pin = [m for m in capture.load_messages(trip_id, db_path) if m.kind == "location"][0]
    assert stored_pin.spot_id == spot.id


def test_pin_near_known_spot_links_it(db_path, spots):
    parsed = report(trip={"spot_raw": None, "spot_name": None})
    pin = RawMessage(kind="location", lat=10.5005, lon=-20.5, sent_at=SENT)
    trip_id = capture.save_new_trip([pin, msg("x")], parsed, "telegram", tz=TZ, db_path=db_path)
    assert [s.name for s in db.get_trip_spots(trip_id, db_path)] == ["Example Jetty"]


def test_parse_messages_passes_earlier_messages_and_questions_as_previous():
    stub = StubParser()
    capture.parse_messages([msg("first report"), msg("correction one", asked=["Q1?"]),
                            msg("answer", asked=["Q2?"])], stub, TZ)
    call = stub.calls[-1]
    assert call["text"] == "answer" and call["tz"] == TZ
    assert call["previous"] == "first report\n\n[Asked: Q1?]\n\ncorrection one\n\n[Asked: Q2?]"
    capture.parse_messages([msg("only")], stub, TZ)
    assert stub.calls[-1]["previous"] is None


def test_merge_into_trip_appends_messages_and_rebuilds(db_path, spots):
    trip_id = capture.save_new_trip([msg("report")], report(), "telegram", tz=TZ, db_path=db_path)
    merged = report(my_catches=[{"species": "Bluefish", "qty": 1}], lessons=[])
    capture.merge_into_trip(trip_id, [msg("also a blue", sent_at="2026-06-07T02:30:00+00:00")],
                            merged, db_path=db_path)
    t = db.get_trip(trip_id, db_path)
    assert t["raw_text"] == "report\n\nalso a blue"
    assert [o.species for o in db.get_observations(trip_id, "me", db_path)] == ["Bluefish"]
    assert db.query_tips(db_path=db_path) == []
    assert len(capture.load_messages(trip_id, db_path)) == 2


def test_merge_refuses_trips_not_created_from_messages(db_path):
    from pipeline.models import Trip
    trip_id = db.insert_trip(Trip(trip_date="2026-01-01", source="garmin"), db_path=db_path)
    with pytest.raises(capture.NotACapturedTrip):
        capture.merge_into_trip(trip_id, [msg("x")], report(), db_path=db_path)


def test_reparse_rebuilds_and_is_idempotent(db_path, spots):
    pin = RawMessage(kind="location", lat=10.6, lon=-20.5, sent_at=SENT)
    trip_id = capture.save_new_trip([msg("report"), pin], report(), "telegram", tz=TZ,
                                    db_path=db_path)
    # a hand-entered catch on the same trip must survive re-parsing
    db.insert_observation(Observation(trip_id=trip_id, species="Hand Entered"), db_path)
    spots_before = [s.id for s in db.get_trip_spots(trip_id, db_path)]

    improved = StubParser(default=report(my_catches=[{"species": "Striped Bass", "qty": 4}]))
    dry = capture.reparse_trip(trip_id, improved, dry_run=True, db_path=db_path)
    assert any("my_catches[0].qty: 3 -> 4" in c for c in dry.changes) and not dry.written
    assert db.get_observations(trip_id, "me", db_path)[0].qty == 3

    res = capture.reparse_trip(trip_id, improved, db_path=db_path)
    assert res.written and improved.calls[-1]["text"] == "report"
    mine = db.get_observations(trip_id, "me", db_path)
    assert sorted((o.species, o.qty) for o in mine) == [("Hand Entered", 1), ("Striped Bass", 4)]
    assert [s.id for s in db.get_trip_spots(trip_id, db_path)] == spots_before

    counts = lambda: [rows(db_path, f"SELECT COUNT(*) AS n FROM {t}")[0]["n"]  # noqa: E731
                      for t in ("observations", "tips", "trip_spots", "spots", "trip_messages")]
    before = counts()
    again = capture.reparse_trip(trip_id, improved, db_path=db_path)
    assert again.changes == [] and not again.written
    assert counts() == before


def test_reparse_skips_trips_without_messages(db_path):
    from pipeline.models import Trip
    trip_id = db.insert_trip(Trip(trip_date="2026-01-01"), db_path=db_path)
    assert capture.reparse_trip(trip_id, StubParser(), db_path=db_path).skipped
    assert capture.captured_trip_ids(db_path) == []


def test_enrich_best_effort_never_raises(db_path, spots):
    trip_id = capture.save_new_trip([msg("x")], report(), "telegram", tz=TZ, db_path=db_path)

    def boom(_):
        raise RuntimeError("network down")

    ok, why = capture.enrich_best_effort(trip_id, boom, db_path)
    assert not ok and "RuntimeError" in why
    assert db.get_trip(trip_id, db_path) is not None

    called = []
    assert capture.enrich_best_effort(trip_id, lambda i: called.append(i) or True, db_path)[0]
    assert called == [trip_id]

    placeholder = report(trip={"spot_raw": "Fictional Point", "spot_name": None})
    t2 = capture.save_new_trip([msg("y")], placeholder, "telegram", tz=TZ, db_path=db_path)
    ok, why = capture.enrich_best_effort(t2, boom, db_path)
    assert not ok and "coordinates" in why


def test_format_summary_is_compact_and_complete():
    text = capture.format_summary(report(), "Example Jetty")
    assert text.splitlines()[0] == "Sat 2026-06-06 19:00-21:30, Example Jetty (surf)"
    assert "Catch: 3x Striped Bass on white Bucktail 1oz (biggest 8.5 lb" in text
    assert "Others: a guy on the rocks, caught two on bait" in text
    assert "Tip: Fish the north end on the outgoing" in text
    assert capture.questions(report()) == ["Did you start at 7pm?"]
