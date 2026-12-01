"""Unit tests for the trip parser. The Anthropic client is stubbed: no network."""

import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from pipeline.parser import client as parser_client
from pipeline.parser import context, evaluation, prompt, schema
from pipeline.parser.schema import ParsedTrip

# Synthetic message (fictional spot); real trip messages never go in the repo.
MSG = "Overcast, glassy water. Had 4 stripers 10-11:30 at test bridge, all on the outgoing, black needlefish."


# ---------------------------------------------------------------------------
# Stub client
# ---------------------------------------------------------------------------

class StubMessages:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


class StubClient:
    def __init__(self, response):
        self.beta = SimpleNamespace(messages=StubMessages(response))

    @property
    def calls(self):
        return self.beta.messages.calls


def ok_response(parsed):
    return SimpleNamespace(stop_reason="end_turn", stop_details=None, parsed_output=parsed)


SAMPLE = ParsedTrip.model_validate(
    {
        "trip": {"date": "2025-09-14", "start_time": "22:00", "end_time": "23:30", "spot_name": "Test Bridge"},
        "my_catches": [
            {"species": "Striped Bass", "qty": 4, "lure": "Needlefish",
             "lure_color": "black", "tide_stage": "outgoing"}
        ],
        "observed_conditions": {"sea_state": "calm", "sky": "overcast"},
        "technique": {"retrieve": "dead slow"},
    }
)


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path, monkeypatch):
    """Never read the user's private data dir (spots, glossary, eval cases) in unit tests."""
    import config

    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", d)
    return d


@pytest.fixture
def spots_file(tmp_path):
    p = tmp_path / "spots.json"
    p.write_text(json.dumps([
        {"name": "Example Jetty", "aliases": ["ex jetty", "the example rocks"], "lat": 0.0},
        {"aliases": ["no name - skipped"]},
    ]))
    return p


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def test_exported_schema_is_current():
    assert schema.SCHEMA_PATH.read_text() == schema.schema_json_text(), (
        "Regenerate with: uv run python -m pipeline.parser.export_schema"
    )


def test_schema_has_required_sections():
    props = schema.json_schema()["properties"]
    for section in ["trip", "my_catches", "observed_conditions", "bait", "others",
                    "lessons", "technique", "uncertainties", "schema_version"]:
        assert section in props
    assert schema.json_schema()["x-schema-version"] == schema.SCHEMA_VERSION


def test_schema_is_accepted_by_sdk_transform():
    from anthropic.lib._parse._transform import to_json_output_format

    fmt = to_json_output_format(ParsedTrip)
    assert fmt["type"] == "json_schema"
    trip = fmt["schema"]["$defs"]["Trip"]
    assert trip["additionalProperties"] is False


def test_valid_parse_roundtrip():
    dumped = SAMPLE.model_dump(mode="json")
    assert dumped["trip"]["date"] == "2025-09-14"
    assert ParsedTrip.model_validate(dumped) == SAMPLE
    assert dumped["schema_version"] == schema.SCHEMA_VERSION


@pytest.mark.parametrize("bad", [
    {"trip": {"start_time": "9:00"}},           # not HH:MM
    {"trip": {"start_time": "25:00"}},
    {"trip": {"trip_type": "pier"}},            # not an allowed type
    {"my_catches": [{"species": "Striped Bass"}]},  # qty required
    {"my_catches": [{"species": "Striped Bass", "qty": 1, "tide_stage": "rising"}]},
    {"observed_conditions": {"wind_direction": "South"}},
    {"unexpected_section": 1},                  # extra fields forbidden
])
def test_schema_rejects_invalid(bad):
    with pytest.raises(ValidationError):
        ParsedTrip.model_validate(bad)


# ---------------------------------------------------------------------------
# Context loading
# ---------------------------------------------------------------------------

def test_load_spots(spots_file):
    spots = context.load_spots(spots_file)
    assert spots == (context.Spot("Example Jetty", ("ex jetty", "the example rocks")),)


def test_load_spots_missing_or_malformed(tmp_path):
    assert context.load_spots(tmp_path / "nope.json") == ()
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert context.load_spots(bad) == ()


def test_load_spots_tolerates_wrapped_object(tmp_path):
    p = tmp_path / "spots.json"
    p.write_text(json.dumps({"spots": [{"name": "Demo Beach", "aliases": ["demo"]}]}))
    assert context.load_spots(p)[0].name == "Demo Beach"


def test_example_glossary_loads_and_has_key_aliases():
    assert context.EXAMPLE_GLOSSARY.name == "glossary.example.json"
    g = context.load_glossary()
    species = {e.name: e.aliases for e in g.species}
    lures = {e.name: e.aliases for e in g.lures}
    assert {"striper", "bass"} <= set(species["Striped Bass"])
    assert "kmaster" in lures["Kastmaster"]
    assert g.terms


def test_glossary_missing(tmp_path):
    assert context.load_glossary(tmp_path / "missing.json") == context.Glossary()


def test_private_glossary_merges_over_example(isolated_data_dir):
    (isolated_data_dir / "glossary.json").write_text(json.dumps({
        "species": [{"name": "Striped Bass", "aliases": ["linesider"]}],
        "lures": [{"name": "My Custom Plug", "aliases": ["mcp"], "description": "homemade"}],
        "terms": {"skunk": "zero fish", "the wall": "local name for a seawall"},
    }))
    g = context.load_glossary()
    species = {e.name: e.aliases for e in g.species}
    lures = {e.name: e for e in g.lures}
    assert species["Striped Bass"] == ("linesider",)           # replaced by private entry
    assert "Bluefish" in species                                # example entries kept
    assert lures["My Custom Plug"].aliases == ("mcp",)          # private entry added
    assert "Kastmaster" in lures
    assert dict(g.terms)["skunk"] == "zero fish"
    assert dict(g.terms)["the wall"] == "local name for a seawall"
    # and it reaches the prompt
    text = prompt.build_system(context.build_context(sent_at="2025-01-01T08:00"))[-1]["text"]
    assert "- My Custom Plug: mcp (homemade)" in text


def test_spots_load_from_private_data_dir(isolated_data_dir, spots_file):
    assert context.spots_path() == isolated_data_dir / "spots.json"
    assert context.load_spots() == ()                           # missing -> empty
    (isolated_data_dir / "spots.json").write_text(spots_file.read_text())
    assert context.load_spots()[0].name == "Example Jetty"


@pytest.mark.parametrize("value,expected", [
    ("2025-11-14T17:52:00-05:00", datetime(2025, 11, 14, 17, 52)),
    ("2025-11-14T22:52:00Z", datetime(2025, 11, 14, 17, 52)),   # converted to local
    ("2025-11-14T17:52", datetime(2025, 11, 14, 17, 52)),        # naive = local
])
def test_resolve_sent_at(value, expected):
    got = context.resolve_sent_at(value, "America/New_York")
    assert got.replace(tzinfo=None) == expected
    assert got.tzinfo is not None


def test_resolve_sent_at_default_now():
    got = context.resolve_sent_at(None)
    assert abs((datetime.now(ZoneInfo("America/New_York")) - got).total_seconds()) < 5


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------

def _ctx(spots_file=None, **kw):
    return context.build_context(
        sent_at="2025-11-14T17:52:00-05:00", spots_file=spots_file, **kw
    )


def test_user_message_has_sent_at_and_message(spots_file):
    ctx = _ctx(spots_file)
    msg = prompt.build_user_message("fished 6-7:30 at the example rocks", ctx)
    assert "Friday 2025-11-14 17:52" in msg
    assert "America/New_York" in msg and "UTC-05:00" in msg
    assert "<message>\nfished 6-7:30 at the example rocks\n</message>" in msg
    assert "previous_message" not in msg


def test_user_message_includes_previous_message():
    ctx = _ctx(previous_message="Demo beach 6-8. 2 bass")
    msg = prompt.build_user_message("Correction - 3 bass", ctx)
    assert "<previous_message>\nDemo beach 6-8. 2 bass\n</previous_message>" in msg
    assert msg.index("previous_message") < msg.index("<message>")


def test_system_prompt_contains_rules_glossary_and_spots(spots_file):
    system = prompt.build_system(_ctx(spots_file))
    text = "\n".join(b["text"] for b in system)
    assert system[-1]["cache_control"] == {"type": "ephemeral"}
    # key rules from issue #53
    assert "dusk" in text and "am/pm" in text
    assert "others" in text and "lessons" in text
    # glossary + spots
    assert "- Striped Bass: striper" in text
    assert "- Kastmaster: kastmaster, kmaster (casting spoon)" in text
    assert "- Example Jetty: ex jetty, the example rocks" in text


def test_system_prompt_without_spots(tmp_path):
    system = prompt.build_system(_ctx(tmp_path / "missing.json"))
    assert "no known spots loaded" in system[-1]["text"]


def test_system_prompt_is_stable_across_messages(spots_file):
    """Volatile data stays out of the system prompt so it can be cached."""
    a = context.build_context(sent_at="2025-01-01T08:00", spots_file=spots_file)
    b = context.build_context(sent_at="2025-07-04T21:00", spots_file=spots_file)
    assert prompt.build_system(a) == prompt.build_system(b)


# ---------------------------------------------------------------------------
# Client call
# ---------------------------------------------------------------------------

def test_parse_message_request_shape(spots_file):
    stub = StubClient(ok_response(SAMPLE))
    result = parser_client.parse_message(
        MSG, sent_at="2025-09-14T23:55:00-04:00", client=stub, spots_file=spots_file
    )
    assert result is SAMPLE
    (call,) = stub.calls
    assert call["model"] == "claude-opus-5-5"
    assert call["output_format"] is ParsedTrip
    assert call["output_config"] == {"effort": "high"}
    assert call["fallbacks"] == "default"
    assert call["betas"] == [parser_client.FALLBACK_BETA]
    assert "thinking" not in call and "temperature" not in call
    assert call["messages"][0]["role"] == "user"
    assert MSG in call["messages"][0]["content"]
    assert "Sunday 2025-09-14 23:55" in call["messages"][0]["content"]


def test_parse_message_refusal():
    resp = SimpleNamespace(
        stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"), parsed_output=None
    )
    with pytest.raises(parser_client.ParserRefusal, match="cyber"):
        parser_client.parse_message("x", client=StubClient(resp))


@pytest.mark.parametrize("stop_reason", ["max_tokens", "end_turn"])
def test_parse_message_no_output(stop_reason):
    resp = SimpleNamespace(stop_reason=stop_reason, stop_details=None, parsed_output=None)
    with pytest.raises(parser_client.ParserError):
        parser_client.parse_message("x", client=StubClient(resp))


def test_parse_message_missing_credentials():
    class NoCreds:
        beta = SimpleNamespace(messages=SimpleNamespace(parse=lambda **kw: (_ for _ in ()).throw(
            TypeError('"Could not resolve authentication method."'))))

    with pytest.raises(parser_client.ParserError, match="credentials"):
        parser_client.parse_message("1 bass", client=NoCreds())


def test_parse_message_empty_text_skips_api():
    stub = StubClient(ok_response(SAMPLE))
    with pytest.raises(parser_client.ParserError):
        parser_client.parse_message("   ", client=stub)
    assert stub.calls == []


def test_cli_parse_prints_json(monkeypatch, capsys):
    import cli

    seen = {}

    def fake_parse(text, **kw):
        seen.update(kw, text=text)
        return SAMPLE

    monkeypatch.setattr("pipeline.parser.parse_message", fake_parse)
    monkeypatch.setattr("sys.argv", ["fishing-log", "parse", MSG, "--sent-at", "2025-09-14T23:55"])
    cli.main()
    out = json.loads(capsys.readouterr().out)
    assert out["my_catches"][0]["qty"] == 4
    assert seen["text"] == MSG and seen["sent_at"] == "2025-09-14T23:55"


# ---------------------------------------------------------------------------
# Eval scoring + fixtures
# ---------------------------------------------------------------------------

def test_fixtures_are_well_formed():
    fixtures = evaluation.load_fixtures()
    assert len(fixtures) >= 10
    ids = [f["id"] for f in fixtures]
    assert len(set(ids)) == len(ids)
    fictional = {s["name"] for s in json.loads(evaluation.EVAL_SPOTS_FILE.read_text())}
    for f in fixtures:
        assert f["spots_file"] == str(evaluation.EVAL_SPOTS_FILE)
        spot = f["expected"].get("trip", {}).get("spot_name")
        assert spot is None or spot in fictional, f"{f['id']}: use fictional spots only"
        context.resolve_sent_at(f["sent_at"])
        assert f["expected"]
        # scoring an empty output must not crash and must score every leaf
        assert evaluation.score(f["expected"], {})


def test_score_matchers():
    actual = SAMPLE.model_dump(mode="json")
    actual["others"] = [{"who": "guy next to me", "activity": "had a few before I got there"}]
    actual["lessons"] = ["Get there an hour earlier next time"]
    expected = {
        "_total_catch_qty": 4,
        "trip": {"start_time": "22:00", "skunked": None},
        "my_catches": [{"species": "striped bass", "qty": 4, "lure": {"$contains": "needle"}}],
        "observed_conditions": {"sea_state": {"$any": ["calm", "light_chop"]}},
        "others": {"$len": 1},
        "lessons": {"$some": {"$contains": ["hour", "earlier"]}},
        "bait": {"present": None},
    }
    results = evaluation.score(expected, actual)
    assert all(r.ok for r in results), [r for r in results if not r.ok]
    assert len(results) == 10


def test_score_reports_misses_and_unmatched_list_items():
    actual = SAMPLE.model_dump(mode="json")
    expected = {
        "trip": {"start_time": "09:00"},
        "my_catches": [
            {"species": "Striped Bass", "qty": 4},
            {"species": "Bluefish", "qty": 2},   # no actual item left to pair with
        ],
        "observed_conditions": {"wind_speed_mph": {"$approx": 15, "tol": 2}},
    }
    results = {r.path: r.ok for r in evaluation.score(expected, actual)}
    assert results == {
        "trip.start_time": False,
        "my_catches[0].species": True,
        "my_catches[0].qty": True,
        "my_catches[1].species": False,
        "my_catches[1].qty": False,
        "observed_conditions.wind_speed_mph": False,
    }


def test_private_cases_loading(isolated_data_dir):
    tmp_path = isolated_data_dir
    assert evaluation.private_cases_path() == tmp_path / "eval" / "parser_cases.json"
    assert evaluation.load_private_cases() == []  # missing file -> skipped

    (tmp_path / "eval").mkdir()
    (tmp_path / "eval" / "spots.json").write_text("[]")
    evaluation.private_cases_path().write_text(json.dumps({
        "spots_file": "spots.json",
        "cases": [{"text": "x", "sent_at": "2025-01-01T08:00", "expected": {"my_catches": {"$len": 0}}}],
    }))
    (case,) = evaluation.load_private_cases()
    assert case["id"] == "private_01"
    assert case["spots_file"] == str((tmp_path / "eval" / "spots.json").resolve())


def test_private_cases_dir_is_gitignored():
    import subprocess

    out = subprocess.run(
        ["git", "check-ignore", "-q", "data/eval/parser_cases.json"],
        cwd=evaluation.FIXTURES_DIR.parents[2],
    )
    assert out.returncode == 0, "data/eval/ must stay in .gitignore (private real messages)"


def test_run_eval_with_stub_parse_fn():
    fixtures = evaluation.load_fixtures()[:2]

    def boom(fx):
        if fx is fixtures[1]:
            raise RuntimeError("api down")
        return {}

    results = evaluation.run_eval(fixtures, parse_fn=boom)
    assert results[1].error == "RuntimeError: api down"
    assert results[1].correct == 0
    summary = evaluation.summarize(results)
    assert summary["fixtures"] == 2 and summary["errors"] == 1
    assert "Field accuracy" in evaluation.format_report(results)
