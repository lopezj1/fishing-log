"""`fishing-log add`, `reparse` and `bot` commands (offline, stubbed parser)."""

import sys

import pytest

import cli
from capture_stubs import StubParser, report, seed_spots
from pipeline import capture, db


def run(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["fishing-log", *argv])
    cli.main()


@pytest.fixture
def parser(db_path, monkeypatch):
    seed_spots(db_path)
    stub = StubParser()
    monkeypatch.setattr(capture, "default_parse_fn", stub)
    return stub


def test_add_with_correction_then_save(monkeypatch, capsys, parser):
    parser.responses["it was 4"] = {"my_catches": [{"species": "Striped Bass", "qty": 4}]}
    answers = iter(["it was 4", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    run(monkeypatch, "add", "ej 7-930 3 stripers", "--sent-at", "2026-06-06T21:45",
        "--no-enrich")
    out = capsys.readouterr().out
    assert "Did you start at 7pm?" in out and "Saved trip 1." in out
    assert parser.calls[0]["sent_at"] == "2026-06-07T01:45:00+00:00"
    assert parser.calls[1]["previous"] == "ej 7-930 3 stripers\n\n[Asked: Did you start at 7pm?]"
    assert db.get_trip(1)["source"] == "manual"
    assert db.get_observations(1, "me")[0].qty == 4


def test_add_declined_saves_nothing(monkeypatch, capsys, parser):
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    run(monkeypatch, "add", "ej 7-930")
    assert "Not saved." in capsys.readouterr().out
    assert db.get_trip(1) is None


def test_add_refuses_duplicate_and_merges_follow_up(monkeypatch, capsys, parser):
    run(monkeypatch, "add", "ej 7-930", "--yes", "--no-enrich")
    with pytest.raises(SystemExit):
        run(monkeypatch, "add", "ej 7-930", "--yes", "--no-enrich")
    run(monkeypatch, "add", "also saw bait", "--trip", "1", "--yes", "--no-enrich")
    assert "Updated trip 1." in capsys.readouterr().out
    assert len(capture.load_messages(1)) == 2


def test_reparse_command(monkeypatch, capsys, parser):
    run(monkeypatch, "add", "ej 7-930", "--yes", "--no-enrich")
    run(monkeypatch, "reparse", "--all", "--no-enrich")
    assert "trip 1: unchanged" in capsys.readouterr().out
    parser.default = report(lessons=["Try a lighter jig"])
    run(monkeypatch, "reparse", "--trip", "1", "--dry-run")
    out = capsys.readouterr().out
    assert "trip 1: would change" in out and "Try a lighter jig" in out
    run(monkeypatch, "reparse", "--trip", "1", "--no-enrich")
    assert [t.text for t in db.query_tips()] == ["Try a lighter jig"]


def test_bot_without_credentials_prints_clear_error(monkeypatch, capsys, db_path):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_ID", raising=False)
    with pytest.raises(SystemExit) as e:
        run(monkeypatch, "bot")
    assert e.value.code == 1
    err = capsys.readouterr().err
    assert "TELEGRAM_BOT_TOKEN" in err and "@BotFather" in err
