"""Go/no-go recommendation (pipeline/pal/recommend.py, #80).

Synthetic data only: the fictional spots, trips and tips of ``test_pal``.
Forecasts are injected (``forecast_fn``) or served by ``mock_requests_get``;
no test touches the network.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pipeline import db
from pipeline.models import Trip
from pipeline.pal import recommend, registry
from pipeline.pal.common import ToolError
from pipeline.pal.conversation import Pal, load_history
from pipeline.pal.recommend import Thresholds
from test_pal import NOW, apis, log, tip_ids  # noqa: F401 - fixtures

TZ = "America/New_York"
CALM = dict(wind=5.0, gust=8.0, wave=0.8)


def fake_forecast(wind=5.0, gust=8.0, wave=0.8, code=3, rain=0.0, by_spot=None,
                  weather=True):
    """A forecast_fn serving flat synthetic hourly data (per spot overrides)."""
    calls = []

    def fn(spot, start, end, now):
        calls.append((spot.name, start, end))
        kw = dict(wind=wind, gust=gust, wave=wave, code=code, rain=rain)
        kw.update((by_spot or {}).get(spot.name, {}))
        t0 = start - timedelta(hours=80)
        n = int((end - t0).total_seconds() // 3600) + 2
        times = [(t0 + timedelta(hours=i)).strftime("%Y-%m-%dT%H:00") for i in range(n)]
        wx = {"hourly": {
            "time": times,
            "wind_speed_10m": [kw["wind"]] * n,
            "wind_direction_10m": [225] * n,
            "wind_gusts_10m": [kw["gust"]] * n,
            "temperature_2m": [18.0] * n,
            "pressure_msl": [1015.0] * n,
            "cloudcover": [40] * n,
            "precipitation": [kw["rain"]] * n,
            "weather_code": [kw["code"]] * n,
        }}
        marine = {"hourly": {"time": times, "wave_height": [kw["wave"]] * n,
                             "sea_surface_temperature": [16.0] * n}}
        events = [{"time": t0 + timedelta(hours=6.2 * i), "type": "H" if i % 2 else "L",
                   "height_m": 1.2 if i % 2 else 0.1} for i in range(30)]
        return {"weather": wx if weather else None, "marine": marine, "tide_events": events,
                "notes": [] if weather else ["no weather forecast"]}

    fn.calls = calls
    return fn


# ---------------------------------------------------------------------------
# Time range
# ---------------------------------------------------------------------------

NOW_NY = datetime(2026, 5, 10, 16, 20, tzinfo=timezone.utc)      # Sun 12:20 in New York


@pytest.mark.parametrize("when, start, end", [
    (None, "2026-05-10 12:00", "2026-05-12 12:00"),
    ("now", "2026-05-10 12:00", "2026-05-10 16:00"),
    ("today", "2026-05-10 12:00", "2026-05-11 00:00"),
    ("tonight", "2026-05-10 16:00", "2026-05-11 02:00"),
    ("This evening", "2026-05-10 16:00", "2026-05-11 02:00"),
    ("tomorrow", "2026-05-11 00:00", "2026-05-12 00:00"),
    ("tomorrow morning", "2026-05-11 04:00", "2026-05-11 12:00"),
    ("saturday", "2026-05-16 00:00", "2026-05-17 00:00"),
    ("Sat evening", "2026-05-16 16:00", "2026-05-17 02:00"),
    ("this weekend", "2026-05-10 12:00", "2026-05-11 00:00"),     # it is Sunday
    ("2026-05-13", "2026-05-13 00:00", "2026-05-14 00:00"),
    ("2026-05-13T18:30", "2026-05-13 18:30", "2026-05-13 21:30"),
])
def test_parse_when(when, start, end):
    s, e, _ = recommend.time_range(when, None, None, 3.0, NOW_NY, TZ)
    assert (s.strftime("%Y-%m-%d %H:%M"), e.strftime("%Y-%m-%d %H:%M")) == (start, end)


def test_time_range_errors_and_explicit_bounds():
    with pytest.raises(ToolError, match="Unknown time"):
        recommend.time_range("next blue moon", None, None, 3.0, NOW_NY, TZ)
    with pytest.raises(ToolError, match="already passed"):
        recommend.time_range("2026-05-09", None, None, 3.0, NOW_NY, TZ)
    s, e, _ = recommend.time_range(None, "2026-05-12T05:00", "2026-05-12T09:00", 3.0,
                                   NOW_NY, TZ)
    assert (s.hour, e.hour) == (5, 9)
    s, e, _ = recommend.time_range(None, "2026-05-12", None, 3.0, NOW_NY, TZ)
    assert e - s == timedelta(days=1)
    s, e, _ = recommend.time_range(None, "2026-05-12", "2026-05-20", 3.0, NOW_NY, TZ)
    assert e - s == timedelta(hours=recommend.MAX_RANGE_HOURS)


def test_windows_step_on_whole_hours():
    s = datetime(2026, 5, 10, 16, tzinfo=timezone.utc)
    ws = recommend.windows(s, s + timedelta(hours=10), 3)
    assert len(ws) == 8 and ws[-1][1] == s + timedelta(hours=10)
    ws = recommend.windows(s, s + timedelta(hours=48), 3)
    assert ws[1][0] - ws[0][0] == timedelta(hours=2)          # coarser step for long ranges
    assert recommend.windows(s, s + timedelta(hours=2), 3) == [(s, s + timedelta(hours=2))]


@pytest.mark.parametrize("text, expected", [
    ("", (None, None)),
    ("tonight", ("tonight", None)),
    ("tomorrow morning ej", ("tomorrow morning", "ej")),
    ("Example Jetty saturday", ("saturday", "Example Jetty")),
    ("Example Jetty", (None, "Example Jetty")),
    ("Sunset Beach tonight", ("tonight", "Sunset Beach")),
    ("thurs Sunset Beach", ("thurs", "Sunset Beach")),
])
def test_split_args(text, expected):
    assert recommend.split_args(text) == expected


# ---------------------------------------------------------------------------
# Recommendation
# ---------------------------------------------------------------------------

def test_reasons_cite_past_trips_and_tips(log, tip_ids, db_path):  # noqa: F811
    fc = fake_forecast()
    out = recommend.recommend(spot="ej", when="tomorrow", now=NOW, db_path=db_path,
                              forecast_fn=fc)
    json.dumps(out)
    assert fc.calls and fc.calls[0][0] == "Example Jetty"      # one fetch for the range
    assert len(fc.calls) == 1
    best = out["best"]
    assert out["verdict"] == best["verdict"] == "go"
    assert out["headline"].startswith("Go: Example Jetty")
    assert best["spot"] == "Example Jetty" and best["window"]["hours"] == 3.0
    assert best["confidence"] in ("medium", "high") and 0 <= best["score"] <= 100
    jetty = {log["old_good"], log["recent_good"], log["newest_skunk"]}
    assert set(best["trip_ids"]) <= jetty | {log["cove"], log["far"]}
    assert set(best["trip_ids"]) & jetty
    trips = [r for r in best["reasons"] if r["kind"] == "trip"]
    assert [r["trip_id"] for r in trips] == best["trip_ids"]
    assert all(f"(#{r['trip_id']})" in r["text"] and r["date"] in r["text"] for r in trips)
    # The spring jetty tip mentions the ebb: it supports an outgoing-tide window.
    assert tip_ids["jetty_spring"] in best["tip_ids"]
    tip = next(r for r in best["reasons"] if r.get("tip_id") == tip_ids["jetty_spring"])
    assert tip["text"].startswith(f"tip #{tip_ids['jetty_spring']}:")
    assert tip["supports"] is True and best["conditions"]["tide_stage"] == "outgoing"
    assert best["components"]["tip_points"] > 0
    assert best["no_go"] == [] and any("anecdotes" in n for n in out["notes"])
    # Non-overlapping windows, ranked.
    assert [c["rank"] for c in out["candidates"]] == list(range(1, len(out["candidates"]) + 1))
    a, b = out["candidates"][:2]
    assert a["window"]["end_utc"] <= b["window"]["start_utc"] or \
        b["window"]["end_utc"] <= a["window"]["start_utc"]
    # The prediction record (#87) mirrors the best candidate.
    p = out["prediction"]
    assert p == {"made_at": "2026-05-10T12:00:00+00:00", "version": recommend.VERSION,
                 "verdict": "go", "rating": best["score"], "confidence": best["confidence"],
                 "spot_id": best["spot_id"], "spot": "Example Jetty",
                 "window_start_utc": best["window"]["start_utc"],
                 "window_end_utc": best["window"]["end_utc"],
                 "trip_ids": best["trip_ids"], "tip_ids": best["tip_ids"]}
    text = recommend.format_text(out)
    assert text.startswith("Go: Example Jetty") and f"tip #{tip_ids['jetty_spring']}" in text
    assert f"(#{best['trip_ids'][0]})" in text


def test_dangerous_gusts_are_a_hard_no_go(log, db_path):  # noqa: F811
    out = recommend.recommend(spot="ej", when="tonight", now=NOW, db_path=db_path,
                              forecast_fn=fake_forecast(wind=9.0, gust=20.0))
    assert out["verdict"] == "no-go"
    assert all(c["verdict"] == "no-go" for c in out["candidates"])
    best = out["best"]
    assert best["no_go"] and best["no_go"][0].startswith("gusts 45 mph (limit 34 mph)")
    assert best["reasons"][0] == {"kind": "safety", "text": "No-go: " + best["no_go"][0]}
    assert any(r["kind"] == "caution" and "windy" in r["text"] for r in best["reasons"])
    assert out["headline"].startswith("No-go: gusts 45 mph")
    # History is still cited, so the user sees what they would miss.
    assert best["trip_ids"]
    assert recommend.format_text(out).startswith("No-go: gusts")


def test_thresholds_are_configurable(log, db_path, monkeypatch):  # noqa: F811
    import config

    monkeypatch.setattr(config, "RECOMMEND_MAX_WAVE_M", 0.5)
    out = recommend.recommend(spot="ej", when="tonight", now=NOW, db_path=db_path,
                              forecast_fn=fake_forecast(**CALM))
    assert out["verdict"] == "no-go" and out["best"]["no_go"][0].startswith("waves 2.6 ft")
    assert out["thresholds"]["max_wave_m"] == 0.5
    out = recommend.recommend(spot="ej", when="tonight", now=NOW, db_path=db_path,
                              forecast_fn=fake_forecast(code=95),
                              thresholds=Thresholds())
    assert out["best"]["no_go"] == ["thunderstorm forecast"]


def test_cautions_cost_points(log, db_path):  # noqa: F811
    args = dict(spot="ej", when="tonight", now=NOW, db_path=db_path)
    calm = recommend.recommend(**args, forecast_fn=fake_forecast(**CALM))["best"]
    rough = recommend.recommend(**args, forecast_fn=fake_forecast(
        wind=8.5, gust=12.0, wave=1.6, rain=1.0))["best"]
    assert rough["components"]["penalty"] == 34.0 and rough["no_go"] == []
    assert rough["score"] < calm["score"]
    assert {r["text"].split(":")[0] for r in rough["reasons"] if r["kind"] == "caution"} == \
        {"windy", "gusty", "rough", "rain"}


def test_default_spots_rank_and_per_spot_forecast(log, db_path):  # noqa: F811
    # A spot with trips but no coordinates is skipped and said so.
    nowhere = log["spots"]["Placeholder Flat"]
    db.insert_trip(Trip(trip_date="2025-05-01", tz=TZ, source="manual"), [nowhere])
    fc = fake_forecast(by_spot={"Far Point": {"gust": 25.0}})
    out = recommend.recommend(when="tomorrow", limit=10, now=NOW, db_path=db_path,
                              forecast_fn=fc)
    assert sorted(out["spots_considered"]) == ["Example Jetty", "Far Point", "Sample Cove"]
    assert out["skipped"] == [{"spot": "Placeholder Flat", "why": "no coordinates"}]
    assert len(fc.calls) == 3
    spots = [c["spot"] for c in out["candidates"]]
    assert all(spots.count(s) <= recommend.PER_SPOT for s in set(spots))
    # The windy spot is a no-go and sorts last; the rest by verdict then score.
    assert [c["spot"] for c in out["candidates"] if c["verdict"] == "no-go"] == \
        ["Far Point"] * spots.count("Far Point")
    assert spots[-1] == "Far Point" and out["best"]["spot"] != "Far Point"
    keys = [(recommend.VERDICTS.index(c["verdict"]), -c["score"]) for c in out["candidates"]]
    assert keys == sorted(keys)
    region = recommend.recommend(region="other", when="tomorrow", now=NOW, db_path=db_path,
                                 forecast_fn=fc)
    assert region["spots_considered"] == ["Far Point"]
    with pytest.raises(ToolError, match="No spots in region"):
        recommend.recommend(region="Atlantis", now=NOW, db_path=db_path, forecast_fn=fc)


def test_thin_data_and_missing_weather_cap_at_maybe(log, db_path):  # noqa: F811
    out = recommend.recommend(spot="ej", when="tonight", now=NOW, db_path=db_path,
                              forecast_fn=fake_forecast(), similar_fn=lambda target: [])
    best = out["best"]
    assert best["confidence"] == "low" and best["verdict"] == "maybe"
    assert best["sample"]["matches"] == 0 and best["trip_ids"] == []
    assert "No logged trip in conditions like this" in best["reasons"][0]["text"]

    out = recommend.recommend(spot="ej", when="tonight", now=NOW, db_path=db_path,
                              forecast_fn=fake_forecast(weather=False))
    best = out["best"]
    assert best["verdict"] == "maybe" and "wind_speed_mps" not in best["conditions"]
    assert any("No weather forecast" in r["text"] for r in best["reasons"])
    assert "Example Jetty: no weather forecast" in out["notes"]


def test_forecast_failure_for_one_spot_is_a_note(log, db_path):  # noqa: F811
    def broken(spot, start, end, now):
        raise RuntimeError("boom")

    out = recommend.recommend(spot="ej", when="tonight", now=NOW, db_path=db_path,
                              forecast_fn=broken)
    assert out["verdict"] == "maybe" and "Example Jetty: forecast failed (RuntimeError)" \
        in out["notes"]


def test_bad_input(log, db_path):  # noqa: F811
    with pytest.raises(ToolError, match="No spot matches"):
        recommend.recommend(spot="Atlantis Reef", now=NOW, db_path=db_path)
    with pytest.raises(ToolError, match="no coordinates"):
        recommend.recommend(spot="Placeholder Flat", now=NOW, db_path=db_path)
    with pytest.raises(ToolError, match="hours"):
        recommend.recommend(spot="ej", hours=30, now=NOW, db_path=db_path)


def test_default_forecast_is_fetched_offline(log, tip_ids, apis, db_path):  # noqa: F811
    """The real providers, served by the mocked HTTP layer."""
    out = recommend.recommend(spot="ej", when="tomorrow evening", now=NOW, db_path=db_path)
    best = out["best"]
    assert best["conditions"]["wind_speed_mps"] == 5.0
    assert best["conditions"]["water_temp_c"] == 17.25           # measured reading wins
    assert best["conditions"]["tide_stage"]
    urls = [u for u, _ in apis]
    assert any("api.open-meteo.com/v1/forecast" in u for u in urls)
    assert any("marine-api" in u for u in urls) and any("noaa" in u for u in urls)


# ---------------------------------------------------------------------------
# Pal tool, CLI, bot
# ---------------------------------------------------------------------------

def test_recommend_trip_tool(log, apis, db_path):  # noqa: F811
    assert "recommend_trip" in [d["name"] for d in registry.definitions()]
    out = registry.call("recommend_trip", {"when": "tonight", "spot": "ej", "limit": 2},
                        db_path=db_path, now=NOW)
    assert out["verdict"] in recommend.VERDICTS and len(out["candidates"]) <= 2
    text, is_error = registry.run("recommend_trip", {"when": "someday"}, now=NOW)
    assert is_error and "Unknown time" in json.loads(text)["error"]
    text, is_error = registry.run("recommend_trip", {"hours": 50})
    assert is_error and "at most" in json.loads(text)["error"]


def test_pal_answers_should_i_go_with_the_tool(log, apis, db_path):  # noqa: F811
    from test_pal_conversation import FakeClient, reply, tool_use

    client = FakeClient(
        tool_use(("recommend_trip", {"when": "tonight"})),
        reply(f"Go: Example Jetty tonight. Like 2025-05-10, Example Jetty "
              f"(#{log['recent_good']})."))
    answer = Pal(client=client, db_path=db_path).ask(7, "should I go tonight?", now=NOW)
    assert answer.tool_calls[0]["name"] == "recommend_trip"
    assert not answer.tool_calls[0]["is_error"]
    result = json.loads(client.requests[1]["messages"][-1]["content"][0]["content"])
    assert result["verdict"] in recommend.VERDICTS and result["candidates"]
    assert answer.trip_ids == [log["recent_good"]]
    assert "recommend_trip" in client.requests[0]["system"][0]["text"]


def test_cli_recommend(log, monkeypatch, capsys):  # noqa: F811
    import sys

    import cli

    monkeypatch.setattr(recommend, "fetch_forecast", fake_forecast())
    monkeypatch.setattr(sys, "argv", ["fishing-log", "recommend", "--when", "tomorrow",
                                      "--spot", "ej", "--json"])
    cli.main()
    out = json.loads(capsys.readouterr().out)
    assert out["best"]["spot"] == "Example Jetty" and out["prediction"]["spot"] == \
        "Example Jetty"
    monkeypatch.setattr(sys, "argv", ["fishing-log", "recommend", "--spot", "ej"])
    cli.main()
    assert capsys.readouterr().out.split(":")[0] in ("Go", "Maybe", "No-go")
    monkeypatch.setattr(sys, "argv", ["fishing-log", "recommend", "--spot", "Atlantis"])
    with pytest.raises(SystemExit):
        cli.main()
    assert "No spot matches" in capsys.readouterr().err


class RememberingPal:
    def __init__(self):
        self.remembered = []

    def remember(self, chat_id, question, answer, now=None):
        self.remembered.append((chat_id, question, answer))


def _bot(db_path, **kw):
    from pipeline.bot.core import CaptureBot

    return CaptureBot(parse_fn=lambda *a, **k: pytest.fail("no parsing"),
                      merge_window=timedelta(hours=3), db_path=db_path, **kw)


def test_go_command(log, db_path):  # noqa: F811
    calls = []

    def fn(**kw):
        calls.append(kw)
        return recommend.recommend(**kw, forecast_fn=fake_forecast())

    pal = RememberingPal()
    bot = _bot(db_path, pal=pal, recommend_fn=fn)
    [text] = bot.cmd_go(1, "tomorrow morning ej", sent_at=NOW)
    assert calls[0]["when"] == "tomorrow morning" and calls[0]["spot"] == "ej"
    assert calls[0]["now"] == NOW
    assert text.split(":")[0] in ("Go", "Maybe") and "Example Jetty" in text
    assert "(#" in text                                    # cites trips
    assert pal.remembered == [(1, "Should I go fishing? /go tomorrow morning ej", text)]
    [err] = bot.cmd_go(1, "Atlantis Reef", sent_at=NOW)
    assert "No spot matches" in err and "Usage: /go" in err

    def boom(**kw):
        raise RuntimeError("down")
    [msg] = _bot(db_path, recommend_fn=boom).cmd_go(1, "", sent_at=NOW)
    assert "couldn't work out a recommendation" in msg


def test_go_is_remembered_by_the_real_pal(log, db_path):  # noqa: F811
    pal = Pal(client=object(), db_path=db_path)
    bot = _bot(db_path, pal=pal, recommend_fn=lambda **kw: recommend.recommend(
        **kw, forecast_fn=fake_forecast()))
    [text] = bot.cmd_go(5, "tonight", sent_at=NOW)
    history = load_history(5, NOW, db_path)
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert history[0]["content"][0]["text"].endswith("\nShould I go fishing? /go tonight")
    assert history[1]["content"][0]["text"] == text


def test_go_telegram_handler(log, db_path):  # noqa: F811
    from pipeline.bot import telegram_app

    seen = []
    bot = _bot(db_path, recommend_fn=lambda **kw: seen.append(kw) or recommend.recommend(
        **kw, forecast_fn=fake_forecast()))
    handlers = telegram_app.TelegramHandlers(bot, frozenset({42}))
    msg = SimpleNamespace(text="/go@fishbot tonight", message_id=3, date=NOW,
                          reply_text=AsyncMock())
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=42), effective_message=msg)
    context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))
    asyncio.run(handlers.on_go(update, context))
    assert seen[0]["when"] == "tonight" and seen[0]["spot"] is None
    assert msg.reply_text.call_args.args[0].split(":")[0] in ("Go", "Maybe", "No-go")
    other = SimpleNamespace(effective_chat=SimpleNamespace(id=9), effective_message=msg)
    msg.reply_text.reset_mock()
    asyncio.run(handlers.on_go(other, context))
    msg.reply_text.assert_not_called()

