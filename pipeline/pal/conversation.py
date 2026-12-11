"""The fishing pal's conversation loop (#78): Claude plus the pal tools.

``Pal.ask(chat_id, question)`` answers one question:

1. The last few question/answer turns of the chat (``pal_turns``, expiring
   after ``memory_ttl``) are replayed as plain text, so follow-ups such as
   "and in the fall?" work.
2. A manual tool-use loop over the Messages API: the tools are
   ``registry.definitions()``, every ``tool_use`` block is answered with
   ``registry.tool_result()`` (read-only, errors come back as ``is_error``),
   and the loop stops after ``max_iterations`` requests; the last one is sent
   with ``tool_choice: none`` so the model answers with what it has.
3. The answer text is stored with the question and returned as a
   ``PalAnswer`` (text, tool calls, cited trip and tip ids, usage).

Prompt caching: the tool definitions and the system prompt are fixed for a
``Pal`` instance (nothing volatile in them; today's date goes in the user
message) and carry a cache breakpoint; the conversation gets automatic
caching, so each tool-loop iteration reuses the previous prefix.

Within a question the assistant turns are replayed verbatim (thinking blocks
included). Earlier turns are replayed as text only, so no thinking block is
ever replayed after an edited prefix and the memory window can slide freely.

The Anthropic client is injected (``client=``) so tests drive the loop with a
scripted fake; by default one is created on first use.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import config
from pipeline import db
from pipeline.pal import registry

log = logging.getLogger(__name__)

MODEL = os.environ.get("FISHING_LOG_PAL_MODEL", "claude-opus-5-5")
# Chat answers over a few tool calls: medium is the model's default; raise it
# with FISHING_LOG_PAL_EFFORT=high for deeper analysis.
EFFORT = os.environ.get("FISHING_LOG_PAL_EFFORT", "medium")
MAX_TOKENS = 16000
MAX_ITERATIONS = 8          # Messages API requests per question (tool rounds + answer)
MEMORY_TURNS = 6            # question/answer pairs kept per chat
MEMORY_TTL = timedelta(hours=2)
# On a safety-classifier refusal the API re-runs the request on a fallback
# model chosen by refusal category, within the same call (as in the parser).
FALLBACK_BETA = "server-side-fallback-2026-07-01"

BUDGET_NOTE = ("(Tool budget for this question is used up: answer now with what you have, "
               "and say what you could not check.)")

_SPEED_NAMES = {"mps": "m/s", "mph": "mph", "knots": "knots"}


class PalError(RuntimeError):
    """The pal could not produce an answer (no credentials, API failure)."""


def system_prompt(temp_unit: str = config.DISPLAY_TEMP_UNIT,
                  speed_unit: str = config.DISPLAY_SPEED_UNIT,
                  length_unit: str = config.DISPLAY_LENGTH_UNIT,
                  weight_unit: str = config.DISPLAY_WEIGHT_UNIT) -> str:
    """The pal's instructions. Deterministic for given units (prompt caching)."""
    speed = _SPEED_NAMES.get(speed_unit, speed_unit)
    return f"""\
You are the user's fishing pal: a friend who knows their saltwater fishing log inside \
out, chatting with them in Telegram on their phone. The log is theirs: trips, catches \
(fish, species, sizes, lures), conditions, spots, and their own tips and lessons.

Answer from the log
- Use the tools to look things up; never guess what the log can answer. Several \
tool calls are fine; make independent ones in parallel.
- Cite the evidence you used. Every trip as "date, spot (#trip_id)", e.g. \
"2025-05-10, Example Jetty (#12)"; every tip as "tip #tip_id". A few specific trips \
beat a vague summary.
- Say plainly when the data is thin: no matching trips, only a handful of trips \
(an anecdote, not a pattern), missing conditions. Do not dress up guesses as patterns.
- General fishing knowledge is welcome when it helps, but label it as general and \
never present it as coming from their log.
- For "should I go / where / when" questions, call recommend_trip (pass "when" \
and any spot as the user said them). Its verdict (go / maybe / no-go) is the call: \
lead with it and never upgrade or overturn it. Explain it with its reasons and cite \
its trips and tips; forecast_conditions, similar_trips and find_tips can add detail.
- The tools are read-only. To add or fix a trip, the user sends a trip report as a \
normal message (or /log <report>).

Units and dates
- Tools return SI units (m/s, degC, hPa, mm, m); catch weights are in lb and lengths \
in in. Convert everything for the user: temperatures in degrees {temp_unit}, wind in \
{speed}, lengths in {length_unit}, weights in {weight_unit}.
- The user's message starts with the current local date and time. Resolve "today", \
"this weekend", "last fall" from it. Trip dates are the spot's local dates.

Style
- Short, for a phone screen: the answer first, then a few short lines of evidence. \
Usually under 120 words.
- Plain text. Telegram shows Markdown literally, so no **bold**, headings or tables; \
simple "- " bullets are fine.
- If the message is a trip report rather than a question, say you did not log it and \
ask them to send it with /log in front."""


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def user_message(question: str, now: datetime, tz: str = config.DEFAULT_TZ) -> str:
    """The question with the current local time in front (volatile content
    belongs in the messages, not the cached system prompt)."""
    local = now.astimezone(ZoneInfo(tz))
    return f"[Now: {local:%a %Y-%m-%d %H:%M} {tz}]\n{question.strip()}"


_TIP_RE = re.compile(r"\btips?\s*#\s*(\d+)", re.IGNORECASE)
_ID_RE = re.compile(r"#\s*(\d+)")


def cited_ids(text: str) -> tuple[list[int], list[int]]:
    """(trip ids, tip ids) cited in an answer: "tip #N" is a tip, any other
    "#N" a trip. Ordered, without duplicates."""
    tips = list(dict.fromkeys(int(m) for m in _TIP_RE.findall(text)))
    tip_spans = {m.start(1) for m in _TIP_RE.finditer(text)}
    trips = list(dict.fromkeys(int(m.group(1)) for m in _ID_RE.finditer(text)
                               if m.start(1) not in tip_spans))
    return trips, tips


@dataclass
class PalAnswer:
    text: str
    tool_calls: list[dict] = field(default_factory=list)   # {"name", "input", "is_error"}
    trip_ids: list[int] = field(default_factory=list)      # cited in the text
    tip_ids: list[int] = field(default_factory=list)
    iterations: int = 0
    stop_reason: Optional[str] = None
    usage: dict = field(default_factory=dict)


def _get(block: Any, key: str, default=None):
    if isinstance(block, dict):
        return block.get(key, default)
    return getattr(block, key, default)


def _text(content: list) -> str:
    return "\n\n".join(t.strip() for b in content if _get(b, "type") == "text"
                       and (t := _get(b, "text") or "").strip())


def _add_usage(total: dict, usage: Any) -> None:
    for key in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                "cache_creation_input_tokens"):
        value = _get(usage, key) if usage is not None else None
        if isinstance(value, int):
            total[key] = total.get(key, 0) + value


def run_tool_loop(client: Any, messages: list, *, system: list, tools: list,
                  model: str = MODEL, effort: str = EFFORT,
                  max_iterations: int = MAX_ITERATIONS, **tool_context) -> PalAnswer:
    """Manual tool-use loop. ``messages`` ends with the user's question and is
    extended in place with the assistant/tool turns. ``tool_context``
    (``db_path``, ``now``) is passed to the tools."""
    max_iterations = max(2, max_iterations)
    answer = PalAnswer(text="")
    for i in range(max_iterations):
        extra: dict = {}
        if i == max_iterations - 1 and i > 0:
            # Last request: no more tools, answer from what was gathered.
            messages[-1]["content"].append({"type": "text", "text": BUDGET_NOTE})
            extra["tool_choice"] = {"type": "none"}
        response = client.beta.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            system=system,
            tools=tools,
            messages=messages,
            output_config={"effort": effort},
            cache_control={"type": "ephemeral"},
            betas=[FALLBACK_BETA],
            fallbacks="default",
            **extra,
        )
        answer.iterations = i + 1
        answer.stop_reason = response.stop_reason
        _add_usage(answer.usage, getattr(response, "usage", None))
        content = list(response.content)
        # Replay the assistant turn verbatim (thinking and fallback blocks included).
        messages.append({"role": "assistant", "content": content})
        uses = [b for b in content if _get(b, "type") == "tool_use"]
        if response.stop_reason == "tool_use" and uses:
            results = [registry.tool_result(b, **tool_context) for b in uses]
            for b, r in zip(uses, results):
                answer.tool_calls.append({"name": _get(b, "name"), "input": _get(b, "input"),
                                          "is_error": bool(r.get("is_error"))})
            messages.append({"role": "user", "content": results})
            continue
        text = _text(content)
        if response.stop_reason == "refusal":
            text = text or "Sorry, I can't help with that one."
        elif response.stop_reason == "max_tokens":
            text = (text + "\n\n(cut off)") if text else "That answer got too long; ask " \
                                                         "something narrower?"
        answer.text = text or "I don't have an answer for that."
        break
    else:  # only if the last request still asked for tools
        answer.text = "I ran out of steps looking that up; try a narrower question."
    answer.trip_ids, answer.tip_ids = cited_ids(answer.text)
    return answer


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------

def load_history(chat_id: int, now: datetime, db_path: Optional[Path] = None,
                 turns: int = MEMORY_TURNS, ttl: timedelta = MEMORY_TTL) -> list[dict]:
    """The chat's recent question/answer pairs (oldest first) as text messages."""
    if turns <= 0:
        return []
    with db.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT role, content FROM pal_turns WHERE chat_id = ? AND created_at >= ? "
            "ORDER BY id DESC LIMIT ?", (chat_id, _ts(now - ttl), turns * 2)).fetchall()
    msgs = [{"role": r["role"], "content": [{"type": "text", "text": r["content"]}]}
            for r in reversed(rows)]
    while msgs and msgs[0]["role"] != "user":      # start on a question
        msgs.pop(0)
    while msgs and msgs[-1]["role"] != "assistant":  # end on an answer
        msgs.pop()
    return msgs


def save_turn(chat_id: int, question: str, answer: str, now: datetime,
              db_path: Optional[Path] = None, turns: int = MEMORY_TURNS,
              ttl: timedelta = MEMORY_TTL) -> None:
    """Store a question/answer pair and prune what is out of the window."""
    ts = _ts(now)
    with db.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO pal_turns (chat_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            [(chat_id, "user", question, ts), (chat_id, "assistant", answer, ts)])
        conn.execute("DELETE FROM pal_turns WHERE chat_id = ? AND (created_at < ? OR id NOT IN "
                     "(SELECT id FROM pal_turns WHERE chat_id = ? ORDER BY id DESC LIMIT ?))",
                     (chat_id, _ts(now - ttl), chat_id, max(turns, 0) * 2))


def forget(chat_id: int, db_path: Optional[Path] = None) -> int:
    """Clear the chat's memory; returns the number of turns removed."""
    with db.connect(db_path) as conn:
        return conn.execute("DELETE FROM pal_turns WHERE chat_id = ?", (chat_id,)).rowcount // 2


# ---------------------------------------------------------------------------
# The pal
# ---------------------------------------------------------------------------

def make_client():
    import anthropic

    # Resolves ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN / `ant auth login` profile.
    return anthropic.Anthropic()


class Pal:
    """Answers questions about the log. One instance serves every chat; state
    (memory) lives in the database."""

    def __init__(self, client: Any = None, model: str = MODEL, effort: str = EFFORT,
                 db_path: Optional[Path] = None, max_iterations: int = MAX_ITERATIONS,
                 memory_turns: int = MEMORY_TURNS, memory_ttl: timedelta = MEMORY_TTL,
                 tz: Optional[str] = None):
        self._client = client
        self.model = model
        self.effort = effort
        self.db_path = db_path
        self.max_iterations = max_iterations
        self.memory_turns = memory_turns
        self.memory_ttl = memory_ttl
        self.tz = tz or config.DEFAULT_TZ
        # Fixed for the instance: tools first, then system, both behind one
        # cache breakpoint (render order is tools -> system -> messages).
        self.tools = registry.definitions()
        self.system = [{"type": "text", "text": system_prompt(),
                        "cache_control": {"type": "ephemeral"}}]

    @property
    def client(self):
        if self._client is None:
            self._client = make_client()
        return self._client

    def ask(self, chat_id: int, question: str, now: Optional[datetime] = None) -> PalAnswer:
        """Answer ``question`` in the context of the chat's recent turns and
        remember the exchange. Raises ``PalError`` when the API fails."""
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        prompt = user_message(question, now, self.tz)
        messages = load_history(chat_id, now, self.db_path, self.memory_turns, self.memory_ttl)
        messages.append({"role": "user", "content": [{"type": "text", "text": prompt}]})
        try:
            answer = run_tool_loop(self.client, messages, system=self.system, tools=self.tools,
                                   model=self.model, effort=self.effort,
                                   max_iterations=self.max_iterations,
                                   db_path=self.db_path, now=now)
        except TypeError as e:  # raised by the SDK when no credentials resolve
            if "authentication" in str(e):
                raise PalError("no Anthropic credentials: set ANTHROPIC_API_KEY or run "
                               "`ant auth login`") from e
            raise
        log.info("Pal answered chat %s in %d request(s), tools %s, usage %s", chat_id,
                 answer.iterations, [c["name"] for c in answer.tool_calls], answer.usage)
        if answer.stop_reason != "refusal":
            save_turn(chat_id, prompt, answer.text, now, self.db_path, self.memory_turns,
                      self.memory_ttl)
        return answer

    def remember(self, chat_id: int, question: str, answer: str,
                 now: Optional[datetime] = None) -> None:
        """Store an exchange answered without the model (e.g. /go) so that
        follow-up questions ("why not the cove?") have it as context."""
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        save_turn(chat_id, user_message(question, now, self.tz), answer, now, self.db_path,
                  self.memory_turns, self.memory_ttl)

    def forget(self, chat_id: int) -> int:
        return forget(chat_id, self.db_path)
