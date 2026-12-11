"""Telegram capture bot: conversation core and the python-telegram-bot adapter.

Offline: the parser is stubbed and Telegram objects are faked. Synthetic data only.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capture_stubs import StubParser, report, seed_spots
from pipeline import db
from pipeline.bot import followups, telegram_app
from pipeline.bot.core import CaptureBot, classify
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
# Debrief follow-ups (#82)
# ---------------------------------------------------------------------------

NO_WATER_NO_BAIT = {"observed_conditions": {"water_clarity": None},
                    "bait": {"present": None, "type": None, "behavior": None}}
ANSWER = {**NO_WATER_NO_BAIT,
          "observed_conditions": {"water_clarity": "stained"},
          "bait": {"present": True, "type": "sand eels", "behavior": None}}
CLARITY_Q = "How was the water: clear, slightly stained, stained or dirty?"
BAIT_Q = "Did you see any bait? If so, what kind?"


def test_pick_follow_ups_by_priority_and_cap():
    bare = report(my_catches=[{"species": "Striped Bass", "qty": 2}], uncertainties=[],
                  **NO_WATER_NO_BAIT)
    assert [f.key for f in followups.pick(bare)] == ["lure", "clarity"]
    assert [f.key for f in followups.pick(bare, limit=5)] == ["lure", "clarity", "bait"]
    assert [f.key for f in followups.pick(bare, already_asked={"lure"})] == ["clarity", "bait"]
    assert followups.pick(bare, limit=0) == []
    assert followups.BY_KEY["lure"].question(bare) == \
        "What did the Striped Bass hit: which lure or bait?"

    unknown_outcome = report(my_catches=[], trip={"skunked": None}, uncertainties=[])
    assert [f.key for f in followups.pick(unknown_outcome)] == ["outcome"]
    assert followups.pick(report(my_catches=[], trip={"skunked": True}, uncertainties=[])) == []

    no_oz = report(my_catches=[{"species": "Bluefish", "qty": 1, "lure": "Kastmaster"}],
                   uncertainties=[])
    [oz] = followups.pick(no_oz)
    assert oz.key == "lure_oz" and oz.question(no_oz) == "What weight was the Kastmaster, in oz?"

    # a field the parser already asked about in the draft is not asked again
    asked = report(uncertainties=[{"field": "observed_conditions.water_clarity",
                                   "issue": "?", "question": "Water?"}], **NO_WATER_NO_BAIT)
    assert [f.key for f in followups.pick(asked)] == ["bait"]
    assert followups.pick(report()) == []  # complete report: nothing to ask


def test_in_scope_only_allows_asked_fields():
    assert followups.in_scope(["observed_conditions.water_clarity", "notes[0]",
                               "uncertainties"], ["clarity"])
    assert followups.in_scope(["my_catches[1].lure_oz"], ["lure_oz"])
    assert not followups.in_scope(["my_catches[0].qty"], ["lure", "lure_oz"])
    assert not followups.in_scope(["bait.type"], ["clarity"])


def test_follow_up_questions_after_save_and_answer_updates_trip(env):
    env.parser.responses["ej 7-930 3 stripers"] = NO_WATER_NO_BAIT
    env.parser.responses["stained, sand eels around"] = ANSWER
    [summary] = env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    assert CLARITY_Q not in summary  # asked after the save, not in the draft
    saved, ask = env.bot.handle_text(CHAT, 2, "ok", at(1))
    assert saved.startswith("Saved trip #1")
    assert ask == f'Two quick questions (just reply, or "skip"):\n- {CLARITY_Q}\n- {BAIT_Q}'
    assert CLARITY_Q in env.bot.cmd_status(CHAT)[0]

    [reply] = env.bot.handle_text(CHAT, 3, "stained, sand eels around", at(5))
    assert reply == ("Thanks, updated trip #1 2026-06-06, Example Jetty:\n"
                     "Water: stained\nBait: sand eels")
    call = env.parser.calls[-1]
    assert call["text"] == "stained, sand eels around"
    assert call["previous"].endswith(f"[Asked: {CLARITY_Q}]\n\n[Asked: {BAIT_Q}]")

    trip = db.get_trip(1, env.db_path)
    assert (trip["water_clarity"], trip["bait_type"], trip["bait_present"]) == \
        ("stained", "sand eels", 1)
    assert trip["raw_text"] == "ej 7-930 3 stripers\n\nstained, sand eels around"
    assert count(env.db_path, "trip_messages", "trip_id=1") == 2
    assert count(env.db_path, "trips") == 1
    assert count(env.db_path, "bot_followups", "status='answered'") == 1
    assert count(env.db_path, "bot_drafts", "status='open'") == 0
    assert env.enriched == [1]  # an answer does not re-run enrichment


def test_skip_follow_ups(env):
    env.parser.responses["ej 7-930 3 stripers"] = NO_WATER_NO_BAIT
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    assert len(env.bot.handle_text(CHAT, 2, "ok", at(1))) == 2
    assert env.bot.handle_text(CHAT, 3, "skip", at(2)) == ["OK, skipped."]
    assert count(env.db_path, "bot_followups", "status='skipped'") == 1
    assert len(env.parser.calls) == 1  # "skip" is not parsed
    # the next message is a normal update draft again
    [summary] = env.bot.handle_text(CHAT, 4, "forgot: biggest was 9lb", at(3))
    assert summary.startswith("Update to trip #1")
    assert env.bot.cmd_skip(CHAT) == ["No follow-up questions to skip."]


def test_skip_command_and_ok_dismiss_follow_ups(env):
    env.parser.responses["ej 7-930 3 stripers"] = NO_WATER_NO_BAIT
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    env.bot.handle_text(CHAT, 2, "ok", at(1))
    assert env.bot.cmd_skip(CHAT) == ["OK, skipped."]

    env.parser.responses["sb 2 fish"] = NO_WATER_NO_BAIT
    env.bot.handle_text(CHAT, 3, "sb 2 fish", at(60 * 5))
    assert len(env.bot.handle_text(CHAT, 4, "ok", at(60 * 5 + 1))) == 2
    assert env.bot.handle_text(CHAT, 5, "ok", at(60 * 5 + 2)) == ["OK, skipped."]
    assert count(env.db_path, "bot_followups", "status='skipped'") == 2


def test_answer_that_changes_more_goes_back_to_a_draft(env):
    env.parser.responses["ej 7-930 3 stripers"] = NO_WATER_NO_BAIT
    env.parser.responses["dirty. and it was 5 fish not 3"] = {
        **NO_WATER_NO_BAIT, "observed_conditions": {"water_clarity": "dirty"},
        "my_catches": [{"species": "Striped Bass", "qty": 5}]}
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    env.bot.handle_text(CHAT, 2, "ok", at(1))
    [reply] = env.bot.handle_text(CHAT, 3, "dirty. and it was 5 fish not 3", at(5))
    assert reply.startswith("That changes more than I asked about")
    assert "Update to trip #1" in reply and "5x Striped Bass" in reply
    assert db.get_trip(1, env.db_path)["water_clarity"] is None  # not applied yet

    [saved] = env.bot.handle_text(CHAT, 4, "ok", at(6))  # both questions used up: none more
    assert saved.startswith("Updated trip #1")
    assert db.get_trip(1, env.db_path)["water_clarity"] == "dirty"
    assert db.get_observations(1, "me", env.db_path)[0].qty == 5


def test_at_most_two_questions_per_trip_across_rounds(env):
    one_missing = {"my_catches": [{"species": "Striped Bass", "qty": 3, "lure": "Bucktail"}]}
    env.parser.responses["ej 7-930 3 stripers"] = one_missing
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    _, ask = env.bot.handle_text(CHAT, 2, "ok", at(1))
    assert ask == ('A quick question (just reply, or "skip"):\n'
                   "- What weight was the Bucktail, in oz?")
    env.bot.handle_text(CHAT, 3, "skip", at(2))

    # a later update leaves more fields empty: one question left, never the same one
    env.parser.responses["here is a pic, water was weird"] = {**one_missing,
                                                              **NO_WATER_NO_BAIT}
    env.bot.handle_text(CHAT, 4, "here is a pic, water was weird", at(30))
    _, ask = env.bot.handle_text(CHAT, 5, "ok", at(31))
    assert ask.endswith(f"- {CLARITY_Q}") and "Bucktail" not in ask and BAIT_Q not in ask

    env.bot.handle_text(CHAT, 6, "skip", at(32))
    env.bot.handle_text(CHAT, 7, "one more thing", at(33))
    assert len(env.bot.handle_text(CHAT, 8, "ok", at(34))) == 1  # budget spent


def test_stale_follow_up_is_not_treated_as_an_answer(env):
    env.parser.responses["ej 7-930 3 stripers"] = NO_WATER_NO_BAIT
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    env.bot.handle_text(CHAT, 2, "ok", at(1))
    [summary] = env.bot.handle_text(CHAT, 3, "sb 2 fish", at(60 * 5))
    assert summary.startswith("Draft trip:")
    assert count(env.db_path, "bot_followups", "status='expired'") == 1


def test_answer_parse_failure_keeps_it_in_a_draft(env):
    env.parser.responses["ej 7-930 3 stripers"] = NO_WATER_NO_BAIT
    env.parser.responses["clear"] = ParserError("model unavailable")
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    env.bot.handle_text(CHAT, 2, "ok", at(1))
    [reply] = env.bot.handle_text(CHAT, 3, "clear", at(2))
    assert "couldn't parse" in reply and "/retry" in reply
    draft = env.bot.open_draft(CHAT)
    assert draft.merge_trip_id == 1 and draft.messages[0].asked == [CLARITY_Q, BAIT_Q]


def test_yes_answers_a_follow_up_instead_of_dismissing_it(env):
    env.parser.responses["ej 7-930 3 stripers"] = {"bait": {"present": None, "type": None,
                                                            "behavior": None}}
    env.parser.responses["Yes!"] = {"bait": {"present": True, "type": None, "behavior": None}}
    env.bot.handle_text(CHAT, 1, "ej 7-930 3 stripers", at(0))
    _, ask = env.bot.handle_text(CHAT, 2, "ok", at(1))
    assert ask.endswith(f"- {BAIT_Q}")
    assert env.bot.handle_text(CHAT, 3, "Yes!", at(2)) == [
        "Thanks, updated trip #1 2026-06-06, Example Jetty:\nBait: yes"]
    assert db.get_trip(1, env.db_path)["bait_present"] == 1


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


def test_build_application_registers_guard_and_handlers(handlers):
    app = telegram_app.build_application("123456:TEST-TOKEN", handlers)
    assert any(h.callback == handlers.guard for h in app.handlers[-1])
    assert len(app.handlers[0]) == 8


def test_token_is_redacted_from_logs():
    record = logging.LogRecord("httpx", logging.INFO, __file__, 1,
                               "POST https://api.telegram.org/bot%s/getUpdates",
                               ("123456:SECRET",), None)
    telegram_app.RedactFilter(["123456:SECRET"]).filter(record)
    assert "SECRET" not in record.getMessage() and "<redacted>" in record.getMessage()
