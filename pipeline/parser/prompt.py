"""
Prompt construction for the trip parser (issue #53).

The system prompt holds everything that is stable between messages (instructions,
glossary, known spots) so it can be prompt-cached; the per-message parts (sent-at
time, previous message, the text itself) go in the user turn.
"""

from __future__ import annotations

from .context import Glossary, ParseContext, Spot
from .schema import SCHEMA_VERSION

INSTRUCTIONS = f"""\
You turn a saltwater angler's short, informal trip report (texted from their phone \
right after or during a session, usually shore fishing in saltwater) into the structured trip log defined by the output schema (version \
{SCHEMA_VERSION}). Extract only what the message says or clearly implies; leave a \
field null or a list empty rather than inventing data.

How to read these messages:

Times and dates
- Times are local and usually lack am/pm. Resolve them with the message's sent-at \
time and cues in the text: "dusk", "sunset", "dark", "moon" and "night" mean evening \
or night; "dawn", "sunrise", "first light" mean morning. A trip normally ended before \
the message was sent, so pick the most recent interpretation that is consistent with \
the sent-at time and the cues (e.g. "7-8:30 til dusk" sent at 21:05 in June is \
19:00-20:30 that day).
- Output 24-hour HH:MM. If a session crosses midnight (e.g. "11-2am"), set `date` to \
the start day and `ends_next_day` true. A message sent shortly after midnight about a \
night session belongs to the previous date.
- If the date or am/pm is genuinely ambiguous, make your best guess and add an \
uncertainty with a short follow-up question.

The angler's own catches vs. everything else
- `my_catches` is only fish the message author caught. Group by species + lure + \
context. Sum split counts that share a lure and context ("3 early, 2 more later" = \
one group of qty 5) unless they clearly differ. "Biggest 12lb" sets max_weight_lb on \
that group. A skunk ("nothing", "blanked", "0 fish") means \
my_catches is empty and trip.skunked is true.
- Put catches or activity by other people ("guy next to me had two", "the boats were \
into them", "everyone on the rocks was catching") in `others`, never in my_catches.
- Advice and takeaways for the future ("go earlier next time", "check the east end \
first", "bring lighter jigs") go in `lessons`, not in data fields.
- When a tide stage is tied to the catches ("caught them all on the drop"), set the catch's \
tide_stage. A tide phrase that is only an opinion goes in lessons.

Conditions, bait, technique
- `observed_conditions` is what the angler saw (wind direction/speed, chop, water \
color/clarity, fog, rain, sky, moon); it is kept separate from weather/tide data that \
is fetched from APIs later. Wind direction is where it blows FROM.
- Baitfish seen (type, what it was doing, where, tide stage) go in `bait`.
- Retrieve style, method (casting, trolling, drifting, jigging, bottom) and feel \
("short strikes on the tail") go in `technique`.
- Micro-locations within a spot ("east end", "by the rocks", "past the sandbar") go in the catch's location_detail, or in \
notes/bait/others as appropriate.

Names
- Map species words with SPECIES ALIASES (prefer the longest matching alias: "sea \
bass" is Black Sea Bass, plain "bass" or "striper" is Striped Bass) and lure words \
with the LURE GLOSSARY (case-insensitive, tolerate typos and missing spaces/hyphens). \
Keep the lure color in lure_color, not in the lure name.
- Set trip.spot_raw to the place as written and trip.spot_name to the matching KNOWN \
SPOT name when it matches a name or alias; otherwise null.
- Trip type: shore spots (beach, jetty, seawall, bridge, pier) are 'surf'; trolling, \
drifting, a captain or a boat make it 'boat'; a kayak makes it 'kayak'.

Corrections
- If the message corrects an earlier report ("correction: ...", "actually it was ...") \
set message_kind to 'correction'. When the PREVIOUS MESSAGE is provided, output the \
full corrected trip (previous report with the correction applied). Without it, output \
only the corrected fields.
- The PREVIOUS MESSAGE may hold several earlier messages about the same trip, with \
"[Asked: ...]" lines showing questions the angler was asked. A follow-up that adds \
details or answers a question ("forgot to say...", "also...", "started at 6") is \
handled like a correction: output the full combined trip.

Uncertainties
- List only things that matter for the log and that you could not determine or had \
to assume (date, times, spot, species, counts, which fish were the angler's). Write \
each question as a short text the bot could send back to the angler.

Fix obvious typos and texting shorthand in free-text fields ("alot" -> "a lot", \
"teh" -> "the"), but keep them short.
"""


def _fmt_entries(entries, with_description: bool = False) -> str:
    lines = []
    for e in entries:
        line = f"- {e.name}"
        if e.aliases:
            line += f": {', '.join(e.aliases)}"
        if with_description and getattr(e, "description", None):
            line += f" ({e.description})"
        lines.append(line)
    return "\n".join(lines) if lines else "(none)"


def format_spots(spots: tuple[Spot, ...]) -> str:
    if not spots:
        return "(no known spots loaded; leave spot_name null)"
    return _fmt_entries(spots)


def format_glossary(g: Glossary) -> str:
    parts = [
        "SPECIES ALIASES (canonical name: aliases)",
        _fmt_entries(g.species),
        "",
        "LURE GLOSSARY (canonical name: aliases (description))",
        _fmt_entries(g.lures, with_description=True),
    ]
    if g.terms:
        parts += ["", "LOCAL TERMS", "\n".join(f"- {k}: {v}" for k, v in g.terms)]
    return "\n".join(parts)


def build_system(ctx: ParseContext) -> list[dict]:
    """System prompt blocks; the last block carries the cache breakpoint."""
    reference = (
        f"{format_glossary(ctx.glossary)}\n\n"
        f"KNOWN SPOTS (canonical name: aliases)\n{format_spots(ctx.spots)}"
    )
    return [
        {"type": "text", "text": INSTRUCTIONS},
        {"type": "text", "text": reference, "cache_control": {"type": "ephemeral"}},
    ]


def build_user_message(text: str, ctx: ParseContext) -> str:
    sent = ctx.sent_at
    lines = [
        f"Message sent at: {sent.strftime('%A %Y-%m-%d %H:%M')} local time "
        f"({ctx.tz}, UTC{sent.strftime('%z')[:3]}:{sent.strftime('%z')[3:]})",
    ]
    if ctx.previous_message:
        lines += [
            "",
            "PREVIOUS MESSAGE (the report this message may correct):",
            f"<previous_message>\n{ctx.previous_message}\n</previous_message>",
        ]
    lines += ["", f"<message>\n{text}\n</message>"]
    return "\n".join(lines)


def build_request(text: str, ctx: ParseContext) -> dict:
    """The model-independent parts of the Messages request."""
    return {
        "system": build_system(ctx),
        "messages": [{"role": "user", "content": build_user_message(text, ctx)}],
    }
