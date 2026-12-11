"""Debrief follow-ups (issue #82): which manual-only fields to ask about.

After a trip is saved the bot asks for what the angler did not mention and no
API can supply, at most ``MAX_PER_TRIP`` questions per trip, most useful
first:

1. ``outcome``  - no catches and no "skunked": did you catch anything?
2. ``lure``     - a catch group without a lure/bait.
3. ``clarity``  - no water clarity or color.
4. ``bait``     - nothing said about baitfish.
5. ``lure_oz``  - a lure without its weight in ounces.

A field the parser already raised as an uncertainty was asked in the draft,
so it is not asked again. Pure functions over ``ParsedTrip``; no database.

An answer is re-parsed with the trip's messages (the questions go along as
``[Asked: ...]`` context) and applied directly when the parse only changes
the fields that were asked about (``in_scope``); anything wider goes back to
the normal draft confirmation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Iterable, Optional, Sequence

from pipeline.capture import _catch_line
from pipeline.parser.schema import ParsedTrip

MAX_PER_TRIP = 2

# Parser output paths an answer may always touch (bookkeeping, free text).
_ALWAYS = (r"^schema_version$", r"^message_kind$", r"^uncertainties", r"^notes")


@dataclass(frozen=True)
class FollowUp:
    key: str
    missing: Callable[[ParsedTrip], bool]
    question: Callable[[ParsedTrip], str]
    fields: tuple[str, ...]                 # regexes over flattened ParsedTrip paths
    describe: Callable[[ParsedTrip], list[str]]


def _catches(p: ParsedTrip) -> list[str]:
    if p.my_catches:
        return ["Catch: " + _catch_line(c) for c in p.my_catches]
    return ["Catch: skunked"] if p.trip.skunked else []


def _lure_question(p: ParsedTrip) -> str:
    species = {c.species for c in p.my_catches if not c.lure and c.species != "Unknown"}
    what = f"the {species.pop()}" if len(species) == 1 else "they"
    return f"What did {what} hit: which lure or bait?"


def _oz_question(p: ParsedTrip) -> str:
    lures = list(dict.fromkeys(c.lure for c in p.my_catches if c.lure and not c.lure_oz))
    if len(lures) == 1:
        return f"What weight was the {lures[0]}, in oz?"
    return f"What weights were the lures ({', '.join(lures)}), in oz?"


def _water(p: ParsedTrip) -> list[str]:
    oc = p.observed_conditions
    parts = [oc.water_clarity and oc.water_clarity.replace("_", " "), oc.water_color]
    text = ", ".join(x for x in parts if x)
    return [f"Water: {text}"] if text else []


def _bait(p: ParsedTrip) -> list[str]:
    b = p.bait
    if b.present is None and not b.type:
        return []
    text = ", ".join(x for x in (b.type, b.behavior, b.location_detail) if x)
    return [f"Bait: {text or ('yes' if b.present else 'none seen')}"]


FOLLOW_UPS: tuple[FollowUp, ...] = (
    FollowUp(
        key="outcome",
        missing=lambda p: not p.my_catches and p.trip.skunked is None,
        question=lambda p: "Did you catch anything? If so, what and how many?",
        fields=(r"^my_catches", r"^trip\.skunked$"),
        describe=_catches,
    ),
    FollowUp(
        key="lure",
        missing=lambda p: any(not c.lure for c in p.my_catches),
        question=_lure_question,
        fields=(r"^my_catches\[\d+\]\.(lure|lure_color|lure_oz)$", r"^technique\."),
        describe=_catches,
    ),
    FollowUp(
        key="clarity",
        missing=lambda p: (p.observed_conditions.water_clarity is None
                           and not p.observed_conditions.water_color),
        question=lambda p: "How was the water: clear, slightly stained, stained or dirty?",
        fields=(r"^observed_conditions\.(water_clarity|water_color)$",),
        describe=_water,
    ),
    FollowUp(
        key="bait",
        missing=lambda p: p.bait.present is None and not p.bait.type,
        question=lambda p: "Did you see any bait? If so, what kind?",
        fields=(r"^bait\.",),
        describe=_bait,
    ),
    FollowUp(
        key="lure_oz",
        missing=lambda p: any(c.lure and not c.lure_oz for c in p.my_catches),
        question=_oz_question,
        fields=(r"^my_catches\[\d+\]\.lure_oz$",),
        describe=_catches,
    ),
)
BY_KEY = {f.key: f for f in FOLLOW_UPS}


def _matches(path: str, patterns: Iterable[str]) -> bool:
    return any(re.search(p, path) for p in patterns)


def pick(parsed: Optional[ParsedTrip], already_asked: Iterable[str] = (),
         limit: int = MAX_PER_TRIP) -> list[FollowUp]:
    """The follow-ups to ask for a saved trip, most useful first.

    Skips keys asked before (``already_asked``) and fields the parser listed
    as uncertain (those questions were already shown with the draft).
    """
    if parsed is None or parsed.message_kind == "other" or limit <= 0:
        return []
    asked = set(already_asked)
    uncertain = [u.field for u in parsed.uncertainties]
    out = []
    for f in FOLLOW_UPS:
        if f.key in asked or not f.missing(parsed):
            continue
        if any(_matches(u, f.fields) for u in uncertain):
            continue
        out.append(f)
    return out[:limit]


def in_scope(changed: Iterable[str], keys: Sequence[str]) -> bool:
    """True when every changed ParsedTrip path belongs to an asked follow-up."""
    allowed = list(_ALWAYS) + [p for k in keys if k in BY_KEY for p in BY_KEY[k].fields]
    return all(_matches(path, allowed) for path in changed)


def relevant(changed: Iterable[str]) -> list[str]:
    """Changed paths other than bookkeeping and free-text notes."""
    return [path for path in changed if not _matches(path, _ALWAYS)]


def describe(keys: Sequence[str], parsed: ParsedTrip) -> list[str]:
    """Summary lines for the fields behind `keys` (deduplicated, in order)."""
    lines: list[str] = []
    for k in keys:
        if k in BY_KEY:
            lines += BY_KEY[k].describe(parsed)
    return list(dict.fromkeys(lines))
