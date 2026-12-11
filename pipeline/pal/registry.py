"""Pal tools as Anthropic Messages API tool definitions plus Python callables.

Usage in a manual tool-use loop::

    from pipeline.pal import registry

    resp = client.messages.create(..., tools=registry.definitions(), messages=msgs)
    results = [registry.tool_result(b) for b in resp.content if b.type == "tool_use"]
    msgs += [{"role": "assistant", "content": resp.content},
             {"role": "user", "content": results}]

``definitions()`` gives ``{"name", "description", "input_schema"}`` dicts;
``call(name, args)`` validates the arguments against the schema and returns
the tool's dict (raising ``ToolError`` on bad input); ``run`` / ``tool_result``
never raise: errors come back as ``{"error": ...}`` with ``is_error`` so the
model can correct itself. ``db_path`` and ``now`` are passed through to the
tools (tests, a non-default database) but are not part of the schemas.
"""

import inspect
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from pipeline.pal import conditions, query, recommend, similar_trips, tips
from pipeline.pal.common import ToolError

UNITS_NOTE = ("Units: SI (m/s, degC, hPa, mm, m); catch weights in lb and lengths in in. "
              "Convert for the user as needed.")


@dataclass(frozen=True)
class PalTool:
    name: str
    description: str
    input_schema: dict
    func: Callable[..., dict]

    def definition(self) -> dict:
        return {"name": self.name, "description": self.description,
                "input_schema": self.input_schema}


def _schema(properties: dict, required: tuple = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


def _str(description: str, enum: Optional[tuple] = None) -> dict:
    d = {"type": "string", "description": description}
    if enum:
        d["enum"] = list(enum)
    return d


def _int(description: str, minimum: int = 0, maximum: Optional[int] = None) -> dict:
    d = {"type": "integer", "description": description, "minimum": minimum}
    if maximum is not None:
        d["maximum"] = maximum
    return d


SPOT = _str("Spot name or alias (fuzzy matched). Use list_spots to see the known spots.")
START_DATE = _str("Earliest trip date, inclusive (YYYY-MM-DD).")
END_DATE = _str("Latest trip date, inclusive (YYYY-MM-DD).")
SPECIES = _str("Species name or part of it, case-insensitive ('bass' matches 'Striped Bass').")
SEASON = _str("Meteorological season.", ("Winter", "Spring", "Summer", "Fall"))
TRIP_TYPE = _str("Trip type.", ("surf", "boat"))
TIDE_STAGE = _str("Tide stage seen during the trip.", query.TIDE_STAGES)


TOOLS: tuple[PalTool, ...] = (
    PalTool(
        name="find_trips",
        description=(
            "Search my fishing log for trips by spot, date range, species, outcome, season, "
            "trip type or tide stage. Each trip has its id, date, times, spots, my catch "
            "(fish, species, max weight, fish per hour, skunk) and conditions (tide stage, "
            "hours from high, sun phase, moon, wind, temps, pressure trend). 'totals' count "
            "every matching trip. For 'when did I last do well at X' use spot=X, "
            "outcome='caught' (or min_fish), sort='newest', limit=1. Cite trips by trip_id "
            "and date. " + UNITS_NOTE),
        input_schema=_schema({
            "spot": SPOT,
            "start_date": START_DATE,
            "end_date": END_DATE,
            "species": SPECIES,
            "outcome": _str("caught = I caught fish (of `species` if given), skunk = none.",
                            query.OUTCOMES),
            "min_fish": _int("Only trips where I caught at least this many fish "
                             "(of `species` if given)."),
            "season": SEASON,
            "trip_type": TRIP_TYPE,
            "tide_stage": TIDE_STAGE,
            "sort": _str("Order of the returned trips (default newest).", query.SORTS),
            "limit": _int("How many trips to return (default 10, max 50).", 1, query.MAX_LIMIT),
        }),
        func=query.find_trips,
    ),
    PalTool(
        name="get_trip",
        description=(
            "Everything about one trip by id: catch and conditions, every observation (mine, "
            "other anglers', reports) with lure, size, time and tide stage, sunrise/sunset, "
            "high tides, bait, notes, comments and tips recorded on the trip. " + UNITS_NOTE),
        input_schema=_schema({"trip_id": _int("Trip id from find_trips.", 1)}, ("trip_id",)),
        func=query.get_trip,
    ),
    PalTool(
        name="catch_stats",
        description=(
            "My catch statistics grouped by spot, species, season, month, year, tide_stage, "
            "sun_phase or trip_type: trips, trips with fish, fish, fish per trip and per "
            "hour, biggest fish (lb), last trip date and best trip id. Use for 'where/when "
            "do I do best' questions. Small groups (a few trips) are anecdotes, not patterns: "
            "say so."),
        input_schema=_schema({
            "group_by": _str("Grouping (default spot).", query.GROUP_BY),
            "spot": SPOT,
            "start_date": START_DATE,
            "end_date": END_DATE,
            "species": SPECIES,
            "season": SEASON,
            "trip_type": TRIP_TYPE,
            "tide_stage": TIDE_STAGE,
        }),
        func=query.catch_stats,
    ),
    PalTool(
        name="find_observations",
        description=(
            "Individual catches and sightings: mine (who=me), other anglers' (other) and "
            "reports, with species, qty, weight (lb), length (in), lure, time, tide stage "
            "and spot. Use for 'what were people catching at X' or 'my biggest fluke'."),
        input_schema=_schema({
            "species": SPECIES,
            "who": _str("Whose observations (default all).", query.WHO),
            "spot": SPOT,
            "start_date": START_DATE,
            "end_date": END_DATE,
            "season": SEASON,
            "min_weight_lb": {"type": "number", "minimum": 0,
                              "description": "Only fish at least this heavy (lb)."},
            "sort": _str("Order (default newest).", ("newest", "oldest", "biggest")),
            "limit": _int("How many to return (default 20, max 50).", 1, query.MAX_LIMIT),
        }),
        func=query.find_observations,
    ),
    PalTool(
        name="list_spots",
        description=("Known fishing spots with aliases, region, type, number of trips, my "
                     "fish and last trip date, and whether tides/coordinates are known."),
        input_schema=_schema({"region": _str("Only spots whose region contains this text.")}),
        func=query.list_spots,
    ),
    PalTool(
        name="forecast_conditions",
        description=(
            "Forecast conditions at a spot for a time window: weather (wind speed/direction/"
            "gust, air temp, clouds, rain, pressure and trend, condition), sea temperature "
            "and waves, latest measured water temperature, tide stage at start/middle/end "
            "with hours from high and the highs/lows around the window, sunrise/sunset, "
            "sun phase, moon illumination/phase, season and spring/neap. Same fields as "
            "trip enrichment. Times are the spot's local time. Weather goes 16 days ahead; "
            "tides and moon work for any date. " + UNITS_NOTE),
        input_schema=_schema({
            "spot": SPOT,
            "start": _str("Window start, local time: 'YYYY-MM-DDTHH:MM', or 'YYYY-MM-DD' "
                          "for the whole day. Default now."),
            "end": _str("Window end, local time (or a date: end of that day). Max 72 h "
                        "after start."),
            "hours": {"type": "number", "exclusiveMinimum": 0, "maximum": conditions.MAX_WINDOW_HOURS,
                      "description": "Window length in hours when no end is given "
                                     "(default 3, or the whole day for a date)."},
            "include_hourly": {"type": "boolean",
                               "description": "Also return one row per hour (wind, temp, "
                                              "rain, condition, waves, tide stage), e.g. to "
                                              "pick the best hours."},
        }, ("spot",)),
        func=conditions.forecast_conditions,
    ),
    PalTool(
        name="find_tips",
        description=(
            "My own fishing tips and lessons, most relevant first, for a spot, season and "
            "conditions. Returns tip_id, text, spot, season, source and why it matched. "
            "Quote or paraphrase them and cite as 'tip #<tip_id>'."),
        input_schema=_schema({
            "spot": SPOT,
            "season": SEASON,
            "on_date": _str("Date (YYYY-MM-DD) to take the season from when season is "
                            "not given."),
            "conditions": {
                "type": "object",
                "description": ("Conditions to match, e.g. {\"tide_stage\": \"outgoing\", "
                                "\"wind_dir\": \"NE\", \"sun_phase\": \"dusk\", \"species\": "
                                "\"striped bass\"}."),
                "additionalProperties": {"type": ["string", "number"]},
            },
            "query": _str("Keywords to look for in the tip text, e.g. 'bucktail jetty'."),
            "include_general": {"type": "boolean",
                                "description": "Include tips without a spot (default true)."},
            "limit": _int("How many tips (default 8, max 30).", 1, tips.MAX_LIMIT),
        }),
        func=tips.find_tips,
    ),
    PalTool(
        name="similar_trips",
        description=(
            "Past trips whose conditions were most like a given trip (trip_id) or like a "
            "spot at a moment (spot, at; default now, forecast or past). Compares spot, "
            "date of year, season, tide stage and hours from high, moon, sun phase, wind, "
            "pressure trend, water/air temp and recent rain. Each match has trip_id, date, "
            "spots, a 0-1 score, why it is similar and how I did (fish, species, rate). "
            "Use for 'how do I usually do in conditions like this' and pre-trip advice; "
            "cite matches by trip_id and date. " + UNITS_NOTE),
        input_schema=_schema({
            "trip_id": _int("Find trips like this stored trip.", 1),
            "spot": SPOT,
            "at": _str("Local time at the spot, 'YYYY-MM-DDTHH:MM' (with spot only; "
                       "default now)."),
            "fetch_conditions": {"type": "boolean",
                                 "description": "Look up tides and weather for the spot "
                                                "target (default true). False matches on "
                                                "spot, date, season, sun and moon only."},
            "n": _int("How many matches (default 5, max 15).", 1, similar_trips.MAX_N),
        }),
        func=similar_trips.similar_trips,
    ),
    PalTool(
        name="recommend_trip",
        description=(
            "Go/no-go call for fishing: scores my spots (or one spot / region) over a time "
            "range in windows of a few hours, from the forecast (hard no-go on dangerous "
            "wind, gusts, waves or thunderstorms), how my most similar past trips went, and "
            "my matching tips. Returns the overall verdict (go / maybe / no-go), a headline, "
            "and ranked candidates with spot, local window, score 0-100, confidence (from "
            "how many similar trips there are), safety rule hits, conditions and reasons "
            "citing trip_ids and tip_ids. Use it first for 'should I go tonight', 'where "
            "should I fish tomorrow', 'best window this weekend'. The verdict is the "
            "decision: report it as given. " + UNITS_NOTE),
        input_schema=_schema({
            "when": _str("When, as the user said it: now, today, tonight, this morning, "
                         "tomorrow, tomorrow morning/afternoon/evening/night, this weekend, a "
                         "weekday (saturday), a date (YYYY-MM-DD) or a local start time "
                         "(YYYY-MM-DDTHH:MM). Default: the next 48 hours."),
            "start": _str("Explicit range start, local 'YYYY-MM-DDTHH:MM' (instead of when)."),
            "end": _str("Explicit range end, local time (max 72 h after start)."),
            "spot": _str("Only this spot (name or alias). Default: every spot I have fished "
                         "that has coordinates."),
            "region": _str("Only spots whose region contains this text."),
            "hours": {"type": "number", "exclusiveMinimum": 0,
                      "maximum": recommend.MAX_WINDOW_HOURS,
                      "description": "How long I would fish, in hours (default 3)."},
            "limit": _int("How many ranked candidates (default 3, max 10).", 1,
                          recommend.MAX_LIMIT),
        }),
        func=recommend.recommend,
    ),
)

_BY_NAME = {t.name: t for t in TOOLS}


def definitions() -> list[dict]:
    """Tool definitions for ``messages.create(tools=...)``, in a fixed order
    (stable for prompt caching)."""
    return [t.definition() for t in TOOLS]


def get(name: str) -> PalTool:
    try:
        return _BY_NAME[name]
    except KeyError:
        raise ToolError(f"Unknown tool {name!r}. Tools: {', '.join(_BY_NAME)}.") from None


_JSON_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
               "object": dict}


def validate(tool: PalTool, arguments: Any) -> dict:
    """Check arguments against the tool's (flat) schema: object, known keys,
    required keys, types, enums and numeric bounds."""
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ToolError("Tool input must be a JSON object.")
    props = tool.input_schema["properties"]
    unknown = sorted(set(arguments) - set(props))
    if unknown:
        raise ToolError(f"Unknown argument(s) for {tool.name}: {', '.join(unknown)}. "
                        f"Allowed: {', '.join(props)}.")
    missing = [k for k in tool.input_schema["required"] if arguments.get(k) in (None, "")]
    if missing:
        raise ToolError(f"Missing required argument(s): {', '.join(missing)}.")
    out = {}
    for key, value in arguments.items():
        if value is None:
            continue
        spec = props[key]
        kind = spec.get("type")
        expected = _JSON_TYPES.get(kind) if isinstance(kind, str) else None
        if kind == "integer" and isinstance(value, float) and value.is_integer():
            value = int(value)
        if expected and (not isinstance(value, expected)
                         or (kind in ("integer", "number") and isinstance(value, bool))):
            raise ToolError(f"{key} must be of type {kind}.")
        if "enum" in spec and value not in spec["enum"]:
            # Be lenient about case ("fall" -> "Fall").
            match = next((e for e in spec["enum"] if str(e).lower() == str(value).lower()), None)
            if match is None:
                raise ToolError(f"{key} must be one of {', '.join(spec['enum'])}.")
            value = match
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in spec and value < spec["minimum"]:
                raise ToolError(f"{key} must be at least {spec['minimum']}.")
            if "maximum" in spec and value > spec["maximum"]:
                raise ToolError(f"{key} must be at most {spec['maximum']}.")
            if "exclusiveMinimum" in spec and value <= spec["exclusiveMinimum"]:
                raise ToolError(f"{key} must be greater than {spec['exclusiveMinimum']}.")
        out[key] = value
    return out


def call(name: str, arguments: Optional[dict] = None, *, db_path: Optional[Path] = None,
         now: Optional[datetime] = None) -> dict:
    """Validate and run a tool. Raises ``ToolError`` on bad input."""
    tool = get(name)
    kwargs = validate(tool, arguments)
    params = inspect.signature(tool.func).parameters
    if db_path is not None and "db_path" in params:
        kwargs["db_path"] = db_path
    if now is not None and "now" in params:
        kwargs["now"] = now
    return tool.func(**kwargs)


def run(name: str, arguments: Optional[dict] = None, **context) -> tuple[str, bool]:
    """Run a tool and serialize the result: ``(json_text, is_error)``. Bad
    input, a missing database or a failed lookup become ``{"error": ...}``."""
    try:
        result = call(name, arguments, **context)
    except ToolError as exc:
        return json.dumps({"error": str(exc)}), True
    except Exception as exc:  # the model should see a failure, not crash the loop
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"}), True
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str), False


def tool_result(block: Any, **context) -> dict:
    """``tool_result`` content block for a ``tool_use`` block (SDK object or
    dict with ``id``, ``name``, ``input``)."""
    get_ = block.get if isinstance(block, dict) else lambda k: getattr(block, k)
    text, is_error = run(get_("name"), get_("input"), **context)
    out = {"type": "tool_result", "tool_use_id": get_("id"), "content": text}
    if is_error:
        out["is_error"] = True
    return out
