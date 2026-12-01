"""
Parsed-trip schema (issue #52).

The Pydantic models below are the contract between the natural-language parser
and the rest of the pipeline. They are sent to Claude as a structured-output
JSON schema, so every field description doubles as an instruction to the model.

Versioning: bump SCHEMA_VERSION on any change to field names, types or meaning,
then regenerate the exported JSON schema:

    uv run python -m pipeline.parser.export_schema

which rewrites pipeline/parser/parsed_trip.schema.json (checked into git; a unit
test fails if it is stale).
"""

from __future__ import annotations

import json
import re
import datetime as dt
from pathlib import Path
from typing import Annotated, Literal, Optional

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

SCHEMA_VERSION = "1.0.0"
SCHEMA_PATH = Path(__file__).with_name("parsed_trip.schema.json")

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

TideStage = Literal[
    "incoming",
    "outgoing",
    "high",
    "low",
    "slack_high",
    "slack_low",
]
TripType = Literal["surf", "boat", "kayak"]
Cardinal = Literal["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
                   "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW", "variable"]
SeaState = Literal["calm", "light_chop", "choppy", "rough"]
WaterClarity = Literal["clear", "slightly_stained", "stained", "dirty"]
MessageKind = Literal["trip_report", "correction", "other"]


def _check_hhmm(v: str) -> str:
    if not _HHMM.match(v):
        raise ValueError(f"time must be 24-hour HH:MM, got {v!r}")
    return v


HHMM = Annotated[str, AfterValidator(_check_hhmm)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Trip(_Model):
    date: Optional[dt.date] = Field(
        None,
        description="Local calendar date the trip STARTED (YYYY-MM-DD). Resolve relative "
        "to the message's sent-at time; usually the same day, or the previous day if the "
        "message was sent after midnight about a night session.",
    )
    start_time: Optional[HHMM] = Field(
        None, description="Local start time, 24-hour HH:MM. Resolve missing am/pm."
    )
    end_time: Optional[HHMM] = Field(
        None, description="Local end time, 24-hour HH:MM. Resolve missing am/pm."
    )
    ends_next_day: bool = Field(
        False, description="True when end_time is on the calendar day after `date` (overnight trip)."
    )
    spot_raw: Optional[str] = Field(
        None, description="Spot/location exactly as written in the message, e.g. 'example jetty'."
    )
    spot_name: Optional[str] = Field(
        None,
        description="Canonical name from the KNOWN SPOTS list when spot_raw matches a name "
        "or alias; null when there is no confident match.",
    )
    trip_type: Optional[TripType] = Field(
        None,
        description="'surf' = any shore-based fishing (beach, jetty, bulkhead, bridge, pier); "
        "'boat' or 'kayak' only when stated or clearly implied (trolling, drifting, captain). "
        "Null if not inferable.",
    )
    skunked: Optional[bool] = Field(
        None, description="True if the angler explicitly caught nothing; false if they caught fish."
    )


class Catch(_Model):
    species: str = Field(
        description="Canonical species name using the SPECIES ALIASES (e.g. 'striper' -> "
        "'Striped Bass'). Use 'Unknown' if the species is not stated or inferable."
    )
    species_raw: Optional[str] = Field(None, description="Species word(s) as written.")
    qty: int = Field(
        description="Number of fish in this group. Sum split counts ('3 early, 2 later' = 5 "
        "if same species/lure/context)."
    )
    max_weight_lb: Optional[float] = Field(
        None, description="Weight of the largest fish in this group, pounds ('biggest 12lb' -> 12)."
    )
    max_length_in: Optional[float] = Field(
        None, description="Length of the largest fish in this group, inches."
    )
    kept: Optional[bool] = Field(None, description="True if kept, false if released, null if unstated.")
    lure: Optional[str] = Field(
        None,
        description="Lure or bait used, canonical name from the LURE GLOSSARY when it matches "
        "(e.g. 'kmaster' -> 'Kastmaster'), else as written, without the color.",
    )
    lure_color: Optional[str] = Field(None, description="Lure color, e.g. 'white'.")
    lure_oz: Optional[float] = Field(None, description="Lure weight in ounces if stated.")
    tide_stage: Optional[TideStage] = Field(
        None, description="Tide stage when these fish were caught, only if stated or clearly tied to the catch."
    )
    time: Optional[HHMM] = Field(
        None, description="Local catch time (24-hour HH:MM) or start of the catch window if stated."
    )
    location_detail: Optional[str] = Field(
        None,
        description="Micro-location within the spot, e.g. 'east end', 'near the rocks', "
        "'past the sandbar'.",
    )
    notes: Optional[str] = Field(None, description="Anything else specific to these fish.")


class ObservedConditions(_Model):
    """What the angler personally observed (separate from API weather/tide data)."""

    wind_direction: Optional[Cardinal] = Field(
        None, description="Direction the wind blows FROM, as a compass point ('NE wind' -> 'NE')."
    )
    wind_speed_mph: Optional[float] = Field(None, description="Wind speed in mph if a number is given.")
    wind_description: Optional[str] = Field(
        None, description="Wind words as observed, e.g. 'dead calm', 'crosswind'."
    )
    sea_state: Optional[SeaState] = Field(
        None, description="'calm' (flat), 'light_chop', 'choppy', 'rough' (heavy surf)."
    )
    surf_description: Optional[str] = Field(
        None, description="Free-text water movement, e.g. 'rolling swell', 'whitewater along the rocks'."
    )
    water_clarity: Optional[WaterClarity] = Field(None, description="Water clarity if described.")
    water_color: Optional[str] = Field(None, description="Water color/foam, e.g. 'green', 'brown with weed'.")
    fog: Optional[bool] = Field(None, description="True if foggy; null if not mentioned.")
    rain: Optional[bool] = Field(None, description="True if raining; null if not mentioned.")
    sky: Optional[str] = Field(None, description="Sky/light words, e.g. 'overcast', 'clear', 'dusk'.")
    moon: Optional[str] = Field(None, description="Moon observation, e.g. 'full moon', 'no moon'.")
    air_temp_f: Optional[float] = Field(None, description="Air temperature, Fahrenheit, if stated.")
    water_temp_f: Optional[float] = Field(None, description="Water temperature, Fahrenheit, if stated.")
    other: list[str] = Field(default_factory=list, description="Other observed conditions.")


class BaitObservation(_Model):
    present: Optional[bool] = Field(
        None, description="True if baitfish were seen, false if the angler says none, null if not mentioned."
    )
    type: Optional[str] = Field(None, description="Baitfish species, e.g. 'bunker', 'sand eels', 'peanuts'.")
    behavior: Optional[str] = Field(
        None, description="What the bait was doing, e.g. 'getting pushed', 'balled up near the rocks'."
    )
    location_detail: Optional[str] = Field(None, description="Where, e.g. 'in the wash'.")
    tide_stage: Optional[TideStage] = Field(None, description="Tide stage when observed.")


class OtherAnglerReport(_Model):
    """Catches/activity by OTHER people. Never the user's own fish."""

    who: Optional[str] = Field(None, description="Who, as written: 'other anglers', 'a boat'.")
    activity: str = Field(description="What they were doing/catching, e.g. 'caught a few on bait'.")
    species: Optional[str] = Field(None, description="Canonical species if stated or clearly implied.")
    qty: Optional[int] = Field(None, description="Number of fish if stated.")
    location_detail: Optional[str] = Field(None, description="Where they were, e.g. 'down the beach'.")
    timing: Optional[str] = Field(None, description="When, e.g. 'earlier in the day'.")


class Technique(_Model):
    methods: list[str] = Field(
        default_factory=list,
        description="Fishing methods, e.g. 'casting', 'trolling', 'drifting', 'bottom fishing', 'jigging'.",
    )
    retrieve: Optional[str] = Field(None, description="Retrieve style, e.g. 'fast erratic', 'dead drift'.")
    notes: list[str] = Field(
        default_factory=list,
        description="Technique observations, e.g. 'short strikes on the tail'.",
    )


class Uncertainty(_Model):
    field: str = Field(description="Dotted path of the uncertain field, e.g. 'trip.date', 'my_catches[0].species'.")
    issue: str = Field(description="Why it is uncertain or what assumption was made.")
    question: str = Field(description="Short follow-up question to ask the angler.")


class ParsedTrip(_Model):
    schema_version: str = Field(
        SCHEMA_VERSION, description=f"Always '{SCHEMA_VERSION}'."
    )
    message_kind: MessageKind = Field(
        "trip_report",
        description="'trip_report' for a normal report, 'correction' when the message fixes a "
        "previous report, 'other' when it is not about a trip.",
    )
    trip: Trip = Field(default_factory=Trip)
    my_catches: list[Catch] = Field(
        default_factory=list,
        description="Fish the ANGLER (message author) caught, one entry per species/lure/context "
        "group. Empty on a skunk. Never include other people's fish.",
    )
    observed_conditions: ObservedConditions = Field(default_factory=ObservedConditions)
    bait: BaitObservation = Field(default_factory=BaitObservation)
    others: list[OtherAnglerReport] = Field(
        default_factory=list, description="Reports about OTHER anglers' catches or activity."
    )
    lessons: list[str] = Field(
        default_factory=list,
        description="Tips, advice and takeaways for next time ('bring lighter jigs next time', "
        "'go earlier on the outgoing'), phrased concisely.",
    )
    technique: Technique = Field(default_factory=Technique)
    notes: list[str] = Field(
        default_factory=list, description="Anything worth keeping that fits nowhere else."
    )
    uncertainties: list[Uncertainty] = Field(
        default_factory=list,
        description="Fields you guessed or could not determine and that matter for the log "
        "(date, times, spot, counts, species). Empty when everything is clear.",
    )


def json_schema() -> dict:
    """The JSON schema of ParsedTrip with a version marker."""
    schema = ParsedTrip.model_json_schema()
    schema["$id"] = f"fishing-log/parsed_trip/{SCHEMA_VERSION}"
    schema["x-schema-version"] = SCHEMA_VERSION
    return schema


def schema_json_text() -> str:
    return json.dumps(json_schema(), indent=2, sort_keys=True) + "\n"


def export_schema(path: Path = SCHEMA_PATH) -> Path:
    path.write_text(schema_json_text())
    return path
