"""Telegram capture bot: conversation core and the python-telegram-bot adapter.

Offline: the parser is stubbed and Telegram objects are faked. Synthetic data only.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capture_stubs import StubParser, report, seed_spots
from pipeline import db
from pipeline.bot import telegram_app
from pipeline.bot.core import CaptureBot, classify, intent
from pipeline.capture import Photo
from pipeline.parser import ParserError

CHAT = 4242
T0 = datetime(2026, 6, 7, 1, 45, tzinfo=timezone.utc)


def at(minutes):
    return T0 + timedelta(minutes=minutes)


def count(db_path, table, where="1=1"):
    with db.connect(db_path) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]


@pytest.fixture
def env(db_path):
    seed_spots(db_path)
    parser = StubParser()
    enriched = []
    bot = CaptureBot(parse_fn=parser, enrich_fn=lambda t: enriched.append(t) or True,
                     merge_window=timedelta(hours=3), radius_m=500, db_path=db_path)
    return SimpleNamespace(bot=bot, parser=parser, enriched=enriched, db_path=db_path)


@pytest.mark.parametrize("text, expected", [
    ("ok", "confirm"), ("OK!", "confirm"), ("\U0001F44D", "confirm"),
    ("\U0001F44D\U0001F3FD", "confirm"), ("cancel", "cancel"), ("new", "new"),
    ("3 fish not 4", None),
])
def test_classify(text, expected):
    assert classify(text) == expected


def test_report_confirm_saves_and_enriches(env):
    [summary] = env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    assert summary.startswith("Draft trip:")
    assert "Example Jetty" in summary and "- Did you start at 7pm?" in summary
    assert count(env.db_path, "trips") == 0

    # a restart keeps the draft (state is in the DB)
    restarted = CaptureBot(parse_fn=env.parser, enrich_fn=env.bot.enrich_fn,
                           merge_window=timedelta(hours=3), db_path=env.db_path)
    [reply] = restarted.handle_text(CHAT, 2, "\U0001F44D", at(1))
    assert reply.startswith("Saved trip #1 2026-06-06, Example Jetty")
    assert "conditions fetched" in reply
    assert env.enriched == [1]
    assert count(env.db_path, "bot_drafts", "status='saved' AND trip_id=1") == 1
    assert env.bot.handle_text(CHAT, 3, "ok", at(2)) == ["Nothing to save. Send a trip report first."]


def test_correction_reparses_with_previous_message_and_questions(env):
    env.parser.responses["actually 4 fish, started 7pm"] = {
        "my_catches": [{"species": "Striped Bass", "qty": 4}], "uncertainties": []}
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    [summary] = env.bot.handle_text(CHAT, 2, "actually 4 fish, started 7pm", at(1))
    call = env.parser.calls[-1]
    assert call["text"] == "actually 4 fish, started 7pm"
    assert call["previous"] == "ej 7-930 3 stripers\n\n[Asked: Did you start at 7pm?]"
    assert "4x Striped Bass" in summary and "Questions" not in summary

    env.bot.handle_text(CHAT, 3, "ok", at(2))
    trip = db.get_trip(1, env.db_path)
    assert trip["raw_text"] == "ej 7-930 3 stripers\n\nactually 4 fish, started 7pm"
    assert db.get_observations(1, "me", env.db_path)[0].qty == 4


def test_cancel_and_redelivered_messages(env):
    env.bot.handle_text(CHAT, 1, "ej 7-930", at(0))
    assert env.bot.handle_text(CHAT, 1, "ej 7-930", at(0)) == []  # same message id
    assert len(env.parser.calls) == 1
    assert env.bot.handle_text(CHAT, 2, "cancel", at(1)) == ["Draft discarded."]
    assert env.bot.handle_text(CHAT, 3, "ok", at(2))[0].startswith("Nothing to save")
    assert count(env.db_path, "trips") == 0


def test_follow_up_in_window_merges_into_last_trip(env):
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    env.bot.handle_text(CHAT, 2, "ok", at(1))
    [summary] = env.bot.handle_text(CHAT, 3, "forgot: bait was peanuts", at(60))
    assert summary.startswith("Update to trip #1 2026-06-06, Example Jetty:")
    assert '"new"' in summary
    assert env.parser.calls[-1]["previous"].startswith("ej 7-930 3 stripers")
    [reply] = env.bot.handle_text(CHAT, 4, "ok", at(61))
    assert reply.startswith("Updated trip #1")
    assert count(env.db_path, "trips") == 1
    assert count(env.db_path, "trip_messages", "trip_id=1") == 2


def test_follow_up_new_makes_a_separate_trip(env):
    env.bot.handle_text(CHAT, 1, "ej 7-930", at(0))
    env.bot.handle_text(CHAT, 2, "ok", at(1))
    env.bot.handle_text(CHAT, 3, "sb next morning 2 fish", at(30))
    [summary] = env.bot.handle_text(CHAT, 4, "new", at(31))
    assert summary.startswith("Draft trip:")
    assert env.parser.calls[-1] == {**env.parser.calls[-1], "text": "sb next morning 2 fish",
                                    "previous": None}
    env.bot.handle_text(CHAT, 5, "ok", at(32))
    assert count(env.db_path, "trips") == 2


def test_message_outside_window_starts_a_new_trip(env):
    env.bot.handle_text(CHAT, 1, "ej 7-930", at(0))
    env.bot.handle_text(CHAT, 2, "ok", at(1))
    [summary] = env.bot.handle_text(CHAT, 3, "another session", at(60 * 5))
    assert summary.startswith("Draft trip:")


def test_merge_window_is_configurable(env, monkeypatch):
    monkeypatch.setenv("TELEGRAM_MERGE_WINDOW_HOURS", "0.5")
    bot = CaptureBot(parse_fn=env.parser, enrich_fn=lambda t: True, db_path=env.db_path)
    assert bot.merge_window == timedelta(minutes=30)
    bot.handle_text(CHAT, 1, "ej 7-930", at(0))
    bot.handle_text(CHAT, 2, "ok", at(1))
    assert bot.handle_text(CHAT, 3, "more", at(45))[0].startswith("Draft trip:")


def test_stale_unconfirmed_draft_is_set_aside(env):
    env.bot.handle_text(CHAT, 1, "ej 7-930", at(0))
    replies = env.bot.handle_text(CHAT, 2, "different trip", at(60 * 10))
    assert "Set aside an unconfirmed draft" in replies[0]
    assert count(env.db_path, "bot_drafts", "status='expired'") == 1


def test_location_pin_then_report_links_spot(env):
    env.parser.default = report(trip={"spot_raw": None, "spot_name": None})
    [reply] = env.bot.handle_location(CHAT, 1, 10.5005, -20.5, at(0))
    assert "Example Jetty" in reply and "send the trip report" in reply
    env.bot.handle_text(CHAT, 2, "7-930 3 stripers", at(1))
    env.bot.handle_text(CHAT, 3, "ok", at(2))
    assert [s.name for s in db.get_trip_spots(1, env.db_path)] == ["Example Jetty"]


def test_unknown_location_creates_placeholder_spot(env):
    env.parser.default = report(trip={"spot_raw": None, "spot_name": None})
    env.bot.handle_text(CHAT, 1, "7-930 3 stripers", at(0))
    [reply] = env.bot.handle_location(CHAT, 2, 12.0, -22.0, at(1))
    assert "no known spot within 500 m" in reply
    [saved] = env.bot.handle_text(CHAT, 3, "ok", at(2))
    assert "New spot(s) to review: Pin 12.0000,-22.0000" in saved
    [spot] = db.get_trip_spots(1, env.db_path)
    assert (spot.lat, spot.lon) == (12.0, -22.0)


def test_pin_after_save_is_offered_as_merge(env):
    env.parser.default = report(trip={"spot_raw": None, "spot_name": None})
    env.bot.handle_text(CHAT, 1, "7-930 3 stripers", at(0))
    env.bot.handle_text(CHAT, 2, "ok", at(1))
    assert db.get_trip_spots(1, env.db_path) == []
    [reply] = env.bot.handle_location(CHAT, 3, 10.5005, -20.5, at(5))
    assert "add it to trip #1" in reply
    env.bot.handle_text(CHAT, 4, "ok", at(6))
    assert [s.name for s in db.get_trip_spots(1, env.db_path)] == ["Example Jetty"]


def test_photo_is_linked_to_trip_and_catch(env):
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    [reply] = env.bot.handle_photo(CHAT, 2, Photo(path="photos/2026/06/abc.jpg",
                                                  file_unique_id="abc"), None, at(1))
    assert "Photo attached (1 in this draft)" in reply
    env.bot.handle_text(CHAT, 3, "ok", at(2))
    with db.connect(env.db_path) as conn:
        p = conn.execute("SELECT * FROM trip_photos").fetchone()
        obs_id = conn.execute("SELECT id FROM observations WHERE who='me'").fetchone()[0]
    assert (p["trip_id"], p["path"], p["observation_id"]) == (1, "photos/2026/06/abc.jpg", obs_id)


def test_photo_caption_is_parsed_as_a_message(env):
    replies = env.bot.handle_photo(CHAT, 1, Photo(path="photos/x.jpg"), "ej 3 stripers", at(0))
    assert replies[0] == "Photo attached." and replies[1].startswith("Draft trip:")
    assert env.parser.calls[-1]["text"] == "ej 3 stripers"


def test_parse_failure_keeps_draft_and_retry_recovers(env):
    env.parser.responses["ej 7-930"] = ParserError("model unavailable")
    [reply] = env.bot.handle_text(CHAT, 1, "ej 7-930", at(0))
    assert "couldn't parse" in reply and "/retry" in reply
    assert env.bot.handle_text(CHAT, 2, "ok", at(1))[0].startswith("The draft is not parsed")
    env.parser.responses.clear()
    assert env.bot.cmd_retry(CHAT)[0].startswith("Draft trip:")
    assert env.bot.handle_text(CHAT, 3, "ok", at(2))[0].startswith("Saved trip #1")


def test_non_report_does_not_start_a_draft(env):
    env.parser.responses["hello"] = {"message_kind": "other"}
    [reply] = env.bot.handle_text(CHAT, 1, "hello", at(0))
    assert "doesn't look like a trip report" in reply
    assert env.bot.cmd_status(CHAT)[0].startswith("No open draft")


def test_enrichment_failure_does_not_lose_the_trip(env):
    def boom(_):
        raise RuntimeError("API down")

    env.bot.enrich_fn = boom
    env.bot.handle_text(CHAT, 1, "ej 7-930", at(0))
    [reply] = env.bot.handle_text(CHAT, 2, "ok", at(1))
    assert reply.startswith("Saved trip #1") and "enrichment failed (RuntimeError)" in reply
    assert count(env.db_path, "trips") == 1


# ---------------------------------------------------------------------------
# Routing to the fishing pal (#78)
# ---------------------------------------------------------------------------

class FakePal:
    def __init__(self, error=None):
        self.asked, self.forgotten, self.error = [], [], error

    def ask(self, chat_id, text, now=None):
        if self.error:
            raise self.error
        self.asked.append((chat_id, text, now))
        return SimpleNamespace(text=f"pal: {text}")

    def forget(self, chat_id):
        self.forgotten.append(chat_id)


@pytest.fixture
def pal(env):
    env.bot.pal = FakePal()
    return env.bot.pal


@pytest.mark.parametrize("text, expected", [
    ("When did I last do well at Example Jetty?", "question"),
    ("where should I fish tomorrow", "question"),
    ("did I ever catch a fluke at the cove", "question"),
    ("show me my best fall trips", "question"),
    ("ej 7-930 3 stripers", "report"),
    ("Example Jetty 6-8:30, 3 stripers on a white bucktail, outgoing, NE wind", "report"),
    ("skunked at the cove tonight", "report"),
    ("was out at ej, slow", "report"),
    ("caught 3 stripers, should I go back tomorrow?", None),   # both: unsure
    ("ej tonight, nothing doing", None),
    ("thanks", None),
    ("When I got there the tide was dropping fast and the wind died around dark, "
     "then it turned on at the north end and I stayed until the bite stopped, and "
     "after that I walked the beach for a while without a touch at all", None),
])
def test_intent(text, expected):
    assert intent(text) == expected


def test_question_goes_to_the_pal_without_a_draft(env, pal):
    [reply] = env.bot.handle_text(CHAT, 1, "When did I last do well at EJ?", at(0))
    assert reply == "pal: When did I last do well at EJ?"
    assert pal.asked[0][0] == CHAT and pal.asked[0][2] == at(0)
    assert env.parser.calls == [] and count(env.db_path, "bot_drafts") == 0
    assert env.bot.handle_text(CHAT, 1, "When did I last do well at EJ?", at(0)) == []  # redelivery


def test_report_still_goes_to_the_parser(env, pal):
    [summary] = env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    assert summary.startswith("Draft trip:") and pal.asked == []


def test_unsure_non_report_falls_through_to_the_pal(env, pal):
    env.parser.responses["thanks"] = {"message_kind": "other"}
    assert env.bot.handle_text(CHAT, 1, "thanks", at(0)) == ["pal: thanks"]
    assert len(env.parser.calls) == 1                         # the parser decided first
    assert count(env.db_path, "bot_drafts", "status='discarded'") == 1
    assert env.bot.cmd_status(CHAT)[0].startswith("No open draft")


def test_open_draft_keeps_questions_as_answers(env, pal):
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    replies = env.bot.handle_text(CHAT, 2, "is the start time right?", at(1))
    assert replies[0].startswith("Draft trip:") and "/ask" in replies[-1]
    assert pal.asked == [] and len(env.bot.open_draft(CHAT).messages) == 2


def test_ask_command_bypasses_an_open_draft(env, pal):
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    assert env.bot.cmd_ask(CHAT, 2, "best tide at ej?", at(1)) == ["pal: best tide at ej?"]
    assert len(env.bot.open_draft(CHAT).messages) == 1
    assert env.bot.cmd_ask(CHAT, 3, "  ", at(2))[0].startswith("Ask me something")


def test_log_command_always_captures(env, pal):
    [summary] = env.bot.cmd_log(CHAT, 1, "what a night at ej?", at(0))
    assert summary.startswith("Draft trip:") and pal.asked == []
    env.bot.cmd_cancel(CHAT)
    env.parser.responses["hello?"] = {"message_kind": "other"}
    assert "doesn't look like a trip report" in env.bot.cmd_log(CHAT, 2, "hello?", at(1))[0]


def test_question_right_after_a_saved_trip(env, pal):
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    env.bot.handle_text(CHAT, 2, "ok", at(1))
    # Within the merge window: a clear question and a non-report both go to the pal.
    assert env.bot.handle_text(CHAT, 3, "how did I do last spring?", at(10)) == \
        ["pal: how did I do last spring?"]
    env.parser.responses["cool"] = {"message_kind": "other"}
    assert env.bot.handle_text(CHAT, 4, "cool", at(11)) == ["pal: cool"]
    # ... while additions still merge into the trip.
    [summary] = env.bot.handle_text(CHAT, 5, "forgot: bait was peanuts", at(12))
    assert summary.startswith("Update to trip #1")


def test_pal_failure_and_missing_pal(env):
    env.bot.pal = FakePal(error=RuntimeError("API down"))
    [reply] = env.bot.handle_text(CHAT, 1, "where should I fish?", at(0))
    assert "couldn't answer just now (RuntimeError)" in reply
    env.bot.pal = None   # without a pal everything is captured as before
    assert env.bot.handle_text(CHAT, 2, "where should I fish?", at(1))[0].startswith("Draft")
    assert env.bot.cmd_ask(CHAT, 3, "q?", at(2)) == ["The fishing pal is not set up for this bot."]


def test_forget(env, pal):
    assert env.bot.cmd_forget(CHAT)[0].startswith("OK") and pal.forgotten == [CHAT]


def test_pal_answer_cites_a_captured_trip(env):
    """End to end: capture a trip, then the real pal loop (scripted model) finds
    it with a tool and cites it."""
    from pipeline.pal.conversation import Pal
    from test_pal_conversation import FakeClient, reply, tool_use

    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    env.bot.handle_text(CHAT, 2, "ok", at(1))
    client = FakeClient(
        tool_use(("find_trips", {"spot": "ej", "species": "bass", "sort": "newest"})),
        reply("2026-06-06, Example Jetty (#1): 3 stripers on a white bucktail."),
    )
    env.bot.pal = Pal(client=client, db_path=env.db_path)
    [answer] = env.bot.handle_text(CHAT, 3, "When did I last catch bass at EJ?", at(300))
    assert "(#1)" in answer
    result = client.requests[1]["messages"][-1]["content"][0]
    trips = json.loads(result["content"])["trips"]
    assert [t["trip_id"] for t in trips] == [1] and trips[0]["date"] == "2026-06-06"


# ---------------------------------------------------------------------------
# Telegram adapter
# ---------------------------------------------------------------------------

def test_load_settings_reports_missing_credentials():
    with pytest.raises(telegram_app.ConfigError) as e:
        telegram_app.load_settings({})
    assert "TELEGRAM_BOT_TOKEN" in str(e.value) and "TELEGRAM_ALLOWED_CHAT_ID" in str(e.value)
    with pytest.raises(telegram_app.ConfigError):
        telegram_app.load_settings({"TELEGRAM_BOT_TOKEN": "1:x", "TELEGRAM_ALLOWED_CHAT_ID": "me"})
    assert telegram_app.load_settings(
        {"TELEGRAM_BOT_TOKEN": "1:x", "TELEGRAM_ALLOWED_CHAT_ID": "42"}) == ("1:x", frozenset({42}))


def fake_update(chat_id, text=None, message_id=1, **msg):
    message = SimpleNamespace(text=text, message_id=message_id, date=T0, location=None,
                              photo=(), document=None, caption=None,
                              reply_text=AsyncMock(), **msg)
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id), effective_message=message)


def fake_context():
    return SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock(), get_file=AsyncMock()),
                           error=None)


@pytest.fixture
def handlers(env, tmp_path):
    return telegram_app.TelegramHandlers(env.bot, frozenset({CHAT}), data_dir=tmp_path)


def test_allowlist_guard_stops_other_chats(handlers, caplog):
    from telegram.ext import ApplicationHandlerStop

    asyncio.run(handlers.guard(fake_update(CHAT, "hi"), fake_context()))  # allowed: no stop
    with caplog.at_level(logging.WARNING), pytest.raises(ApplicationHandlerStop):
        asyncio.run(handlers.guard(fake_update(999, "hi"), fake_context()))
    assert "unauthorized chat id 999" in caplog.text


def test_handlers_ignore_other_chats(handlers, env):
    upd = fake_update(999, "ej 7-930")
    asyncio.run(handlers.on_text(upd, fake_context()))
    upd.effective_message.reply_text.assert_not_called()
    assert env.parser.calls == [] and count(env.db_path, "bot_drafts") == 0


def test_text_handler_replies_with_summary(handlers):
    upd = fake_update(CHAT, "ej 7-930 3 stripers")
    asyncio.run(handlers.on_text(upd, fake_context()))
    reply = upd.effective_message.reply_text.call_args.args[0]
    assert reply.startswith("Draft trip:")


def test_photo_handler_downloads_into_data_dir(handlers, tmp_path, env):
    tg_file = SimpleNamespace(download_to_drive=AsyncMock(
        side_effect=lambda p: p.write_bytes(b"jpeg")))
    ctx = fake_context()
    ctx.bot.get_file = AsyncMock(return_value=tg_file)
    small = SimpleNamespace(file_id="f-small", file_unique_id="u-small")
    big = SimpleNamespace(file_id="f-big", file_unique_id="u-big")
    upd = fake_update(CHAT)
    upd.effective_message.photo = (small, big)
    asyncio.run(handlers.on_photo(upd, ctx))
    ctx.bot.get_file.assert_awaited_once_with("f-big")
    assert (tmp_path / "photos/2026/06/u-big.jpg").read_bytes() == b"jpeg"
    draft = env.bot.open_draft(CHAT)
    assert draft.photos[0].path == "photos/2026/06/u-big.jpg"


def test_location_handler(handlers, env):
    upd = fake_update(CHAT)
    upd.effective_message.location = SimpleNamespace(latitude=10.5005, longitude=-20.5)
    asyncio.run(handlers.on_location(upd, fake_context()))
    assert "Example Jetty" in upd.effective_message.reply_text.call_args.args[0]


def test_ask_and_log_command_handlers(handlers, env):
    env.bot.pal = FakePal()
    upd = fake_update(CHAT, "/ask@fishbot when did I last\ndo well?", message_id=7)
    asyncio.run(handlers.on_ask(upd, fake_context()))
    assert env.bot.pal.asked[0][1] == "when did I last\ndo well?"
    assert upd.effective_message.reply_text.call_args.args[0] == "pal: when did I last\ndo well?"
    upd = fake_update(CHAT, "/log ej 7-930 3 stripers", message_id=8)
    asyncio.run(handlers.on_log(upd, fake_context()))
    assert upd.effective_message.reply_text.call_args.args[0].startswith("Draft trip:")
    upd = fake_update(999, "/ask hi")
    asyncio.run(handlers.on_ask(upd, fake_context()))
    upd.effective_message.reply_text.assert_not_called()


def test_build_application_registers_guard_and_handlers(handlers):
    app = telegram_app.build_application("123456:TEST-TOKEN", handlers)
    assert any(h.callback == handlers.guard for h in app.handlers[-1])
    assert len(app.handlers[0]) == 11


def test_token_is_redacted_from_logs():
    record = logging.LogRecord("httpx", logging.INFO, __file__, 1,
                               "POST https://api.telegram.org/bot%s/getUpdates",
                               ("123456:SECRET",), None)
    telegram_app.RedactFilter(["123456:SECRET"]).filter(record)
    assert "SECRET" not in record.getMessage() and "<redacted>" in record.getMessage()
