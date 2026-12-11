"""Fishing pal conversation loop (pipeline/pal/conversation.py, #78).

Offline: the Anthropic client is a scripted fake that returns tool_use / text
responses and records every request. The tools run for real against the
synthetic log from ``test_pal``. Synthetic data only.
"""

import copy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from pipeline import db
from pipeline.pal import conversation, registry
from pipeline.pal.conversation import BUDGET_NOTE, Pal, cited_ids, system_prompt
from test_pal import log  # noqa: F401 - fixture

NOW = datetime(2026, 5, 10, 16, 0, tzinfo=timezone.utc)
CHAT = 4242


def usage(inp=100, out=20, read=0):
    return SimpleNamespace(input_tokens=inp, output_tokens=out, cache_read_input_tokens=read,
                           cache_creation_input_tokens=0)


def tool_use(*calls):
    """A response asking for tools: calls are (name, input) pairs."""
    content = [SimpleNamespace(type="thinking", thinking="", signature="sig-1")]
    content += [SimpleNamespace(type="tool_use", id=f"toolu_{i}", name=name, input=args)
                for i, (name, args) in enumerate(calls)]
    return SimpleNamespace(content=content, stop_reason="tool_use", usage=usage())


def reply(text, stop_reason="end_turn"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)],
                           stop_reason=stop_reason, usage=usage(read=80))


class FakeClient:
    """``client.beta.messages.create`` returning scripted responses."""

    def __init__(self, *script):
        self.script = list(script)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        if not self.script:
            pytest.fail("unexpected extra request")
        return self.script.pop(0)


def texts(message):
    content = message["content"]
    if isinstance(content, str):
        return [content]
    return [b["text"] if isinstance(b, dict) else b.text for b in content
            if (b["type"] if isinstance(b, dict) else b.type) == "text"]


def test_answer_cites_trips_found_with_tools(log, db_path):  # noqa: F811
    client = FakeClient(
        tool_use(("find_trips", {"spot": "ej", "outcome": "caught", "sort": "newest",
                                 "limit": 1})),
        reply(f"Last good night at the jetty: 2025-05-10, Example Jetty (#{log['recent_good']})"
              f", 2 stripers on the outgoing at dusk. Tip #3 says the same."),
    )
    pal = Pal(client=client, db_path=db_path)
    answer = pal.ask(CHAT, "When did I last do well at EJ?", now=NOW)

    assert answer.trip_ids == [log["recent_good"]] and answer.tip_ids == [3]
    assert answer.iterations == 2 and answer.stop_reason == "end_turn"
    assert answer.tool_calls == [{"name": "find_trips", "input": {
        "spot": "ej", "outcome": "caught", "sort": "newest", "limit": 1}, "is_error": False}]
    assert answer.usage == {"input_tokens": 200, "output_tokens": 40,
                            "cache_read_input_tokens": 80, "cache_creation_input_tokens": 0}

    first, second = client.requests
    # Request shape: model/effort config, every pal tool, cached system prompt, fallbacks.
    assert first["model"] == conversation.MODEL
    assert first["output_config"] == {"effort": conversation.EFFORT}
    assert first["tools"] == registry.definitions()
    assert first["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert first["cache_control"] == {"type": "ephemeral"}
    assert first["betas"] == [conversation.FALLBACK_BETA] and first["fallbacks"] == "default"
    assert "tool_choice" not in first
    [question] = first["messages"]
    assert texts(question)[0] == ("[Now: Sun 2026-05-10 12:00 America/New_York]\n"
                                  "When did I last do well at EJ?")
    # The system prompt and tools do not change between requests (prompt cache).
    assert second["system"] == first["system"] and second["tools"] == first["tools"]

    # The assistant turn is replayed verbatim (thinking included), then the results.
    _, assistant, results = second["messages"]
    assert [b.type for b in assistant["content"]] == ["thinking", "tool_use"]
    [result] = results["content"]
    assert result["tool_use_id"] == "toolu_0" and "is_error" not in result
    assert json.loads(result["content"])["trips"][0]["trip_id"] == log["recent_good"]


def test_parallel_tool_calls_and_errors(log, db_path):  # noqa: F811
    client = FakeClient(
        tool_use(("get_trip", {"trip_id": 999}), ("list_spots", {})),
        reply("No trip #999 in your log."),
    )
    answer = Pal(client=client, db_path=db_path).ask(CHAT, "what about trip 999?", now=NOW)
    assert [c["is_error"] for c in answer.tool_calls] == [True, False]
    results = client.requests[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["toolu_0", "toolu_1"]   # one user message
    assert results[0]["is_error"] is True and "not found" in results[0]["content"]


def test_iterations_are_bounded(log, db_path):  # noqa: F811
    client = FakeClient(
        tool_use(("list_spots", {})),
        tool_use(("list_spots", {})),
        reply("Here's what I found so far."),
    )
    answer = Pal(client=client, db_path=db_path, max_iterations=3).ask(CHAT, "q?", now=NOW)
    assert answer.iterations == 3 and answer.text == "Here's what I found so far."
    last = client.requests[-1]
    assert last["tool_choice"] == {"type": "none"}
    assert last["messages"][-1]["content"][-1] == {"type": "text", "text": BUDGET_NOTE}
    assert all("tool_choice" not in r for r in client.requests[:-1])


def test_memory_replays_recent_turns_as_text(log, db_path):  # noqa: F811
    client = FakeClient(
        tool_use(("catch_stats", {"group_by": "season"})),
        reply("Spring is your best season (#2)."),
        reply("Fall: one trip, 2023-11-30, Far Point (#5). Too few to call it."),
        reply("Fresh start."),
    )
    pal = Pal(client=client, db_path=db_path)
    pal.ask(CHAT, "best season?", now=NOW)
    pal.ask(CHAT, "and in the fall?", now=NOW + timedelta(minutes=5))
    follow_up = client.requests[2]["messages"]
    assert [m["role"] for m in follow_up] == ["user", "assistant", "user"]
    assert texts(follow_up[0])[0].endswith("best season?")
    # Only the final answer text is remembered: no thinking or tool blocks replayed.
    assert follow_up[1]["content"] == [{"type": "text", "text": "Spring is your best season (#2)."}]
    assert texts(follow_up[2])[0].endswith("and in the fall?")

    # Turns older than the memory window are not replayed.
    pal.ask(CHAT, "new topic", now=NOW + timedelta(hours=5))
    assert len(client.requests[3]["messages"]) == 1


def test_memory_is_pruned_and_can_be_forgotten(log, db_path):  # noqa: F811
    client = FakeClient(*(reply(f"answer {i}") for i in range(4)))
    pal = Pal(client=client, db_path=db_path, memory_turns=2)
    for i in range(3):
        pal.ask(CHAT, f"q{i}", now=NOW + timedelta(minutes=i))
    with db.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM pal_turns").fetchone()[0] == 4   # 2 pairs
    assert pal.forget(CHAT) == 2
    pal.ask(CHAT, "q3", now=NOW + timedelta(minutes=4))
    assert len(client.requests[-1]["messages"]) == 1


def test_refusal_and_truncation(log, db_path):  # noqa: F811
    client = FakeClient(reply("", stop_reason="refusal"), reply("Long", stop_reason="max_tokens"))
    pal = Pal(client=client, db_path=db_path)
    assert pal.ask(CHAT, "q", now=NOW).text == "Sorry, I can't help with that one."
    with db.connect(db_path) as conn:   # a refusal is not remembered
        assert conn.execute("SELECT COUNT(*) FROM pal_turns").fetchone()[0] == 0
    assert pal.ask(CHAT, "q", now=NOW).text == "Long\n\n(cut off)"


def test_api_errors_propagate(log, db_path):  # noqa: F811
    class Boom:
        beta = SimpleNamespace(messages=SimpleNamespace(
            create=lambda **k: (_ for _ in ()).throw(RuntimeError("API down"))))

    with pytest.raises(RuntimeError, match="API down"):
        Pal(client=Boom(), db_path=db_path).ask(CHAT, "q", now=NOW)


def test_system_prompt_uses_display_units_and_is_stable():
    prompt = system_prompt("C", "knots", "cm", "kg")
    assert "degrees C" in prompt and "wind in knots" in prompt
    assert "lengths in cm" in prompt and "weights in kg" in prompt
    assert "#trip_id" in prompt and "tip #tip_id" in prompt
    assert system_prompt("F", "mps", "in", "lb") == system_prompt("F", "mps", "in", "lb")
    assert "wind in m/s" in system_prompt("F", "mps", "in", "lb")


@pytest.mark.parametrize("text,trips,tips", [
    ("2025-05-10, Example Jetty (#12) and #7; tip #3, tips #4", [12, 7], [3, 4]),
    ("Tip #5 only", [], [5]),
    ("#2, #2 again", [2], []),
    ("nothing cited", [], []),
])
def test_cited_ids(text, trips, tips):
    assert cited_ids(text) == (trips, tips)


def test_cli_ask(log, monkeypatch, capsys):  # noqa: F811
    import sys

    import cli

    client = FakeClient(tool_use(("list_spots", {})), reply("You have 4 spots (#1)."))
    monkeypatch.setattr(conversation, "make_client", lambda: client)
    monkeypatch.setattr(sys, "argv", ["fishing-log", "ask", "-v", "how", "many", "spots?"])
    cli.main()
    out = capsys.readouterr()
    assert out.out.strip() == "You have 4 spots (#1)."
    assert "tool list_spots" in out.err
    assert texts(client.requests[0]["messages"][0])[0].endswith("\nhow many spots?")
