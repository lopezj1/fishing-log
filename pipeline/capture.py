"""Trip capture: raw messages -> ParsedTrip -> schema v2 (issues #54, #56, #61).

Raw message text is the source of truth. A trip created here keeps:

- its messages, in order, in ``trip_messages`` (text, and location pins with
  the spot each pin resolved to);
- the full parser output in ``trips.parsed_json`` plus ``parser_schema_version``;
- parser-owned rows: trip columns listed in ``PARSER_TRIP_COLS``, observations
  with ``from_parser = 1``, tips with ``trip_id`` set and ``trip_spots``.

``reparse_trip`` re-runs the parser over the stored messages and rebuilds only
the parser-owned parts, so it is safe to repeat (unchanged output = no writes).

Parsing a trip made of several messages (corrections, follow-ups, answers to
the bot's questions) is one parser call: the last text message is the message,
and everything before it is passed as the parser's "previous message" context.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from pipeline import db
from pipeline.localtime import local_to_utc
from pipeline.models import Trip
from pipeline.parser.schema import ParsedTrip

log = logging.getLogger(__name__)

DEFAULT_SPOT_RADIUS_M = 500.0
PLACEHOLDER_NOTE = ("Placeholder created from a trip message; add coordinates, "
                    "aliases and a tide station, then clear needs_review.")

# (text, sent_at ISO, previous_message, tz) -> ParsedTrip
ParseFn = Callable[[str, str, Optional[str], str], ParsedTrip]


def spot_radius_m() -> float:
    try:
        return float(os.environ.get("FISHING_LOG_SPOT_RADIUS_M", DEFAULT_SPOT_RADIUS_M))
    except ValueError:
        return DEFAULT_SPOT_RADIUS_M


def default_tz() -> str:
    from pipeline.parser.context import DEFAULT_TZ
    return DEFAULT_TZ


def default_parse_fn(text: str, sent_at: str, previous_message: Optional[str],
                     tz: str) -> ParsedTrip:
    """The real parser (calls the Anthropic API)."""
    from pipeline.parser import parse_message
    return parse_message(text, sent_at=sent_at, tz=tz, previous_message=previous_message)


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------

def utc_iso(value: datetime | str | None = None) -> str:
    """ISO 8601 UTC string; naive datetimes are taken as UTC; None = now."""
    if value is None:
        value = datetime.now(timezone.utc)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


@dataclass
class RawMessage:
    kind: str = "text"                      # text | location
    text: Optional[str] = None
    sent_at: Optional[str] = None           # ISO 8601 UTC
    asked: list[str] = field(default_factory=list)  # questions asked before it
    lat: Optional[float] = None
    lon: Optional[float] = None
    spot_id: Optional[int] = None           # pins: the spot it resolved to
    source: Optional[str] = None            # telegram | manual
    chat_id: Optional[int] = None
    message_id: Optional[int] = None

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "RawMessage":
        names = {f.name for f in dataclasses.fields(cls)}
        out = cls(**{k: v for k, v in d.items() if k in names})
        out.asked = list(out.asked or [])
        return out

    @property
    def is_text(self) -> bool:
        return self.kind == "text" and bool(self.text and self.text.strip())

    @property
    def is_pin(self) -> bool:
        return self.kind == "location" and self.lat is not None and self.lon is not None


@dataclass
class Photo:
    path: str                               # relative to config.DATA_DIR
    file_unique_id: Optional[str] = None
    caption: Optional[str] = None
    sent_at: Optional[str] = None
    taken_at: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Photo":
        names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})


def build_previous(messages: Sequence[RawMessage],
                   trailing_asked: Sequence[str] = ()) -> Optional[str]:
    """Earlier text messages (with the questions asked between them) as one
    'previous message' string for the parser. None when there is no text."""
    parts: list[str] = []
    for m in messages:
        if not m.is_text:
            continue
        parts += [f"[Asked: {q}]" for q in m.asked]
        parts.append(m.text.strip())
    if not parts:
        return None
    parts += [f"[Asked: {q}]" for q in trailing_asked]
    return "\n\n".join(parts)


def raw_text(messages: Sequence[RawMessage]) -> Optional[str]:
    texts = [m.text.strip() for m in messages if m.is_text]
    return "\n\n".join(texts) or None


def parse_messages(messages: Sequence[RawMessage], parse_fn: ParseFn,
                   tz: Optional[str] = None) -> ParsedTrip:
    """Parse a trip's messages with one parser call (see module docstring)."""
    texts = [m for m in messages if m.is_text]
    if not texts:
        raise ValueError("no text messages to parse")
    last = texts[-1]
    previous = build_previous(texts[:-1], trailing_asked=last.asked)
    return parse_fn(last.text.strip(), last.sent_at or utc_iso(), previous,
                    tz or default_tz())


# ---------------------------------------------------------------------------
# ParsedTrip -> trip columns, observations, tips
# ---------------------------------------------------------------------------

# Trip columns rebuilt from the parser output on every (re)parse. Everything
# else (lat/lon, comments, season, station, source) is left alone.
PARSER_TRIP_COLS = [
    "trip_date", "start_time", "end_time", "start_local", "end_local", "tz",
    "duration_hours", "trip_type", "bait_present", "bait_type", "water_clarity",
    "notes", "raw_text", "obs_condition", "obs_wind_dir", "obs_wind_speed_mph",
    "obs_sea_state", "obs_tide", "obs_water_temp_f", "obs_air_temp_f",
    "parsed_json", "parser_schema_version", "parsed_at",
]

_SEASONS = {12: "Winter", 1: "Winter", 2: "Winter", 3: "Spring", 4: "Spring",
            5: "Spring", 6: "Summer", 7: "Summer", 8: "Summer", 9: "Fall",
            10: "Fall", 11: "Fall"}


def season_for(trip_date: str) -> str:
    return _SEASONS[date.fromisoformat(trip_date).month]


def _tide_label(stage: str) -> str:
    return stage.replace("_", " ").capitalize()


def _condition(oc) -> Optional[str]:
    """Observed sky/precip -> the same vocabulary as weather_category."""
    if oc.rain:
        return "rain"
    if oc.fog:
        return "fog"
    sky = (oc.sky or "").lower()
    if "partly" in sky:
        return "partly_cloudy"
    if any(w in sky for w in ("overcast", "cloudy", "grey", "gray")):
        return "overcast"
    if any(w in sky for w in ("sunny", "clear", "bluebird")):
        return "sunny"
    return None


def _join(parts, sep: str = "; ") -> Optional[str]:
    parts = [str(p).strip() for p in parts if p is not None and str(p).strip()]
    return sep.join(parts) or None


def _trip_date(parsed: ParsedTrip, sent_at: Optional[str], tz: str) -> date:
    if parsed.trip.date:
        return parsed.trip.date
    sent = datetime.fromisoformat(sent_at) if sent_at else datetime.now(timezone.utc)
    return sent.astimezone(ZoneInfo(tz)).date()


def _local(d: date, hhmm: Optional[str], plus_days: int = 0) -> Optional[str]:
    if not hhmm:
        return None
    return f"{(d + timedelta(days=plus_days)).isoformat()}T{hhmm}:00"


def _end_offset(parsed: ParsedTrip) -> int:
    t = parsed.trip
    if t.ends_next_day:
        return 1
    if t.start_time and t.end_time and t.end_time < t.start_time:
        return 1
    return 0


def trip_values(parsed: ParsedTrip, sent_at: Optional[str], tz: str,
                messages: Sequence[RawMessage]) -> dict[str, Any]:
    """Parser-owned trip column values (see PARSER_TRIP_COLS)."""
    t, oc, bait, tech = parsed.trip, parsed.observed_conditions, parsed.bait, parsed.technique
    d = _trip_date(parsed, sent_at, tz)
    start_local = _local(d, t.start_time)
    end_local = _local(d, t.end_time, _end_offset(parsed))
    duration = None
    if start_local and end_local:
        duration = round((datetime.fromisoformat(end_local)
                          - datetime.fromisoformat(start_local)).total_seconds() / 3600, 2)

    stages = [c.tide_stage for c in parsed.my_catches if c.tide_stage] + (
        [bait.tide_stage] if bait.tide_stage else [])
    obs_tide = _join(dict.fromkeys(_tide_label(s) for s in stages), ", ")

    methods = _join(tech.methods, ", ")
    notes = _join([
        *parsed.notes,
        "Kayak" if t.trip_type == "kayak" else None,
        f"Technique: {_join([methods, tech.retrieve and f'retrieve {tech.retrieve}', *tech.notes], ', ')}"
        if (methods or tech.retrieve or tech.notes) else None,
        f"Bait: {_join([bait.behavior, bait.location_detail], ', ')}"
        if (bait.behavior or bait.location_detail) else None,
        f"Observed: {_join([oc.wind_description, oc.surf_description if oc.sea_state else None, oc.water_color, oc.sky, oc.moon, *oc.other], ', ')}"
        if any([oc.wind_description, oc.sea_state and oc.surf_description, oc.water_color,
                oc.sky, oc.moon, oc.other]) else None,
    ])

    trip = Trip(
        trip_date=d.isoformat(),
        start_local=start_local,
        end_local=end_local,
        tz=tz,
        duration_hours=duration,
        trip_type={"surf": "surf", "boat": "boat", "kayak": "boat"}.get(t.trip_type or ""),
        bait_present=bait.present,
        bait_type=bait.type,
        water_clarity=oc.water_clarity,
        notes=notes,
        raw_text=raw_text(messages),
        obs_condition=_condition(oc),
        obs_wind_dir=oc.wind_direction if oc.wind_direction != "variable" else "Variable",
        obs_wind_speed_mph=oc.wind_speed_mph,
        obs_sea_state=oc.sea_state.replace("_", " ") if oc.sea_state else oc.surf_description,
        obs_tide=obs_tide,
        obs_water_temp_f=oc.water_temp_f,
        obs_air_temp_f=oc.air_temp_f,
    )
    values = db._fill_trip_times(trip)
    values.update(
        parsed_json=parsed.model_dump_json(),
        parser_schema_version=parsed.schema_version,
        parsed_at=utc_iso(),
    )
    return {k: values[k] for k in PARSER_TRIP_COLS}


def observation_rows(parsed: ParsedTrip, trip_values_: dict, spot_id: Optional[int]
                     ) -> list[dict]:
    """observations rows (without trip_id) for my catches and other anglers."""
    tz = trip_values_["tz"]
    d = date.fromisoformat(trip_values_["trip_date"])
    start = parsed.trip.start_time
    rows = []
    for c in parsed.my_catches:
        observed_at = None
        if c.time:
            plus = 1 if (_end_offset(parsed) and start and c.time < start) else 0
            observed_at = local_to_utc(_local(d, c.time, plus), tz)
        rows.append(dict(
            who="me", species=c.species, qty=max(c.qty, 0),
            max_weight_lb=c.max_weight_lb, max_length_in=c.max_length_in,
            lure=c.lure, lure_oz=c.lure_oz,
            kept=None if c.kept is None else int(c.kept),
            observed_at=observed_at, tide_stage=c.tide_stage, spot_id=spot_id,
            notes=_join([c.lure_color and f"color: {c.lure_color}", c.location_detail,
                         c.notes]),
        ))
    for o in parsed.others:
        rows.append(dict(
            who="other", species=o.species, qty=max(o.qty or 0, 0),
            max_weight_lb=None, max_length_in=None, lure=None, lure_oz=None, kept=None,
            observed_at=None, tide_stage=None, spot_id=spot_id,
            notes=_join([o.who and f"{o.who}: {o.activity}" or o.activity,
                         o.location_detail, o.timing]),
        ))
    return rows


# ---------------------------------------------------------------------------
# Spots: alias lookup, location pins, placeholders
# ---------------------------------------------------------------------------

def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def nearest_spot(lat: float, lon: float, radius_m: Optional[float] = None,
                 db_path: Optional[Path] = None,
                 conn: Optional[sqlite3.Connection] = None
                 ) -> tuple[Optional[sqlite3.Row], Optional[float]]:
    """Closest spot with coordinates within radius_m: (row, distance_m) or (None, None)."""
    if conn is None:
        with db.connect(db_path) as c:
            return nearest_spot(lat, lon, radius_m, conn=c)
    radius = spot_radius_m() if radius_m is None else radius_m
    best, best_d = None, None
    for row in conn.execute("SELECT * FROM spots WHERE lat IS NOT NULL AND lon IS NOT NULL"):
        d = haversine_m(lat, lon, row["lat"], row["lon"])
        if d <= radius and (best_d is None or d < best_d):
            best, best_d = row, d
    return best, best_d


def text_spot_names(parsed: ParsedTrip) -> list[str]:
    return [n for n in (parsed.trip.spot_name, parsed.trip.spot_raw) if n and n.strip()]


def find_text_spot(parsed: ParsedTrip, db_path: Optional[Path] = None):
    """The known spot named in the message (name/alias lookup), or None."""
    for name in text_spot_names(parsed):
        spot = db.find_spot(name, db_path)
        if spot is not None:
            return spot
    return None


def create_placeholder_spot(conn: sqlite3.Connection, name: str,
                            lat: Optional[float] = None, lon: Optional[float] = None) -> int:
    """Insert a spot flagged needs_review (no-op if the name exists). Returns its id."""
    name = name.strip()
    conn.execute(
        """INSERT INTO spots (name, lat, lon, confidence, notes, needs_review)
           VALUES (?, ?, ?, 'low', ?, 1) ON CONFLICT(name) DO NOTHING""",
        (name, lat, lon, PLACEHOLDER_NOTE))
    return conn.execute("SELECT id FROM spots WHERE name=?", (name,)).fetchone()[0]


def _pin_name(lat: float, lon: float) -> str:
    return f"Pin {lat:.4f},{lon:.4f}"


def resolve_trip_spots(conn: sqlite3.Connection, parsed: Optional[ParsedTrip],
                       messages: Sequence[RawMessage], text_spot=None,
                       radius_m: Optional[float] = None) -> list[int]:
    """Ordered spot ids for a trip: the spot named in the text first, then pins.

    Pins without a stored spot_id resolve to the nearest spot within the radius;
    otherwise they give coordinates to the message's unknown spot (creating it),
    or become a "Pin lat,lon" placeholder. Sets ``spot_id`` on pin messages.
    An unknown spot named in the text with no pin becomes a placeholder without
    coordinates. Writes only placeholders/coordinates on placeholder spots.
    """
    text_id = text_spot.id if text_spot is not None else None
    text_has_coords = text_spot is not None and text_spot.lat is not None
    unknown_name = None
    if parsed is not None and text_spot is None:
        names = text_spot_names(parsed)
        unknown_name = (parsed.trip.spot_raw or names[0]) if names else None

    pin_ids: list[int] = []
    for m in messages:
        if not m.is_pin:
            continue
        if m.spot_id is not None and conn.execute(
                "SELECT 1 FROM spots WHERE id=?", (m.spot_id,)).fetchone():
            pin_ids.append(m.spot_id)
            continue
        near, _ = nearest_spot(m.lat, m.lon, radius_m, conn=conn)
        if near is not None:
            m.spot_id = near["id"]
        elif text_id is None and unknown_name:
            m.spot_id = text_id = create_placeholder_spot(conn, unknown_name, m.lat, m.lon)
            text_has_coords = True
        elif text_id is not None and not text_has_coords:
            conn.execute("UPDATE spots SET lat=?, lon=?, updated_at=datetime('now') "
                         "WHERE id=? AND lat IS NULL", (m.lat, m.lon, text_id))
            m.spot_id, text_has_coords = text_id, True
        else:
            m.spot_id = create_placeholder_spot(conn, _pin_name(m.lat, m.lon), m.lat, m.lon)
        pin_ids.append(m.spot_id)

    if text_id is None and unknown_name:
        text_id = create_placeholder_spot(conn, unknown_name)
    ordered = ([text_id] if text_id is not None else []) + pin_ids
    return list(dict.fromkeys(ordered))


def describe_spot(parsed: Optional[ParsedTrip], messages: Sequence[RawMessage],
                  db_path: Optional[Path] = None, radius_m: Optional[float] = None) -> str:
    """Human description of how the trip's spot will resolve (no writes)."""
    parts = []
    text_spot = find_text_spot(parsed, db_path) if parsed is not None else None
    if text_spot is not None:
        parts.append(text_spot.name + (" (needs review)" if _needs_review(text_spot.id, db_path)
                                       else ""))
    elif parsed is not None and text_spot_names(parsed):
        parts.append(f"{text_spot_names(parsed)[-1]} (new spot, needs review)")
    for m in messages:
        if not m.is_pin:
            continue
        near, dist = nearest_spot(m.lat, m.lon, radius_m, db_path=db_path)
        if near is not None:
            parts.append(f"pin: {near['name']} ({dist:.0f} m)")
        else:
            parts.append(f"pin {m.lat:.4f},{m.lon:.4f} (no known spot within "
                         f"{radius_m or spot_radius_m():.0f} m)")
    return "; ".join(parts) or "unknown spot"


def _needs_review(spot_id: int, db_path: Optional[Path]) -> bool:
    with db.connect(db_path) as conn:
        row = conn.execute("SELECT needs_review FROM spots WHERE id=?", (spot_id,)).fetchone()
    return bool(row and row[0])


# ---------------------------------------------------------------------------
# Writing trips
# ---------------------------------------------------------------------------

def _store_messages(conn: sqlite3.Connection, trip_id: int,
                    messages: Sequence[RawMessage]) -> None:
    start = conn.execute("SELECT COALESCE(MAX(position) + 1, 0) FROM trip_messages "
                         "WHERE trip_id=?", (trip_id,)).fetchone()[0]
    for i, m in enumerate(messages):
        conn.execute(
            """INSERT INTO trip_messages (trip_id, position, kind, text, sent_at, asked,
                   lat, lon, spot_id, source, chat_id, message_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (trip_id, start + i, m.kind, m.text, m.sent_at,
             json.dumps(m.asked) if m.asked else None, m.lat, m.lon, m.spot_id,
             m.source, m.chat_id, m.message_id))


def load_messages(trip_id: int, db_path: Optional[Path] = None,
                  conn: Optional[sqlite3.Connection] = None) -> list[RawMessage]:
    if conn is None:
        with db.connect(db_path) as c:
            return load_messages(trip_id, conn=c)
    rows = conn.execute("SELECT * FROM trip_messages WHERE trip_id=? ORDER BY position, id",
                        (trip_id,)).fetchall()
    return [RawMessage(kind=r["kind"], text=r["text"], sent_at=r["sent_at"],
                       asked=json.loads(r["asked"]) if r["asked"] else [],
                       lat=r["lat"], lon=r["lon"], spot_id=r["spot_id"], source=r["source"],
                       chat_id=r["chat_id"], message_id=r["message_id"]) for r in rows]


def _store_photos(conn: sqlite3.Connection, trip_id: int, photos: Sequence[Photo]) -> None:
    for p in photos:
        conn.execute(
            """INSERT OR IGNORE INTO trip_photos (trip_id, path, file_unique_id, caption,
                   sent_at, taken_at, lat, lon) VALUES (?,?,?,?,?,?,?,?)""",
            (trip_id, p.path, p.file_unique_id, p.caption, p.sent_at, p.taken_at, p.lat, p.lon))


def _link_photos_to_catch(conn: sqlite3.Connection, trip_id: int) -> None:
    """Link unlinked photos to the trip's catch when there is exactly one catch group."""
    mine = conn.execute("SELECT id FROM observations WHERE trip_id=? AND who='me' "
                        "AND from_parser=1", (trip_id,)).fetchall()
    if len(mine) == 1:
        conn.execute("UPDATE trip_photos SET observation_id=? WHERE trip_id=? "
                     "AND observation_id IS NULL", (mine[0][0], trip_id))


def _apply(conn: sqlite3.Connection, trip_id: int, parsed: ParsedTrip,
           messages: Sequence[RawMessage], spot_ids: list[int], tz: str,
           tip_source: Optional[str]) -> None:
    """Rebuild every parser-owned part of a trip from `parsed`."""
    first_text = next((m for m in messages if m.is_text), None)
    values = trip_values(parsed, first_text.sent_at if first_text else None, tz, messages)
    sets = ", ".join(f"{k}=:{k}" for k in PARSER_TRIP_COLS)
    conn.execute(f"UPDATE trips SET {sets}, updated_at=datetime('now') WHERE id=:id",
                 {**values, "id": trip_id})

    conn.execute("DELETE FROM trip_spots WHERE trip_id=?", (trip_id,))
    for pos, sid in enumerate(spot_ids):
        conn.execute("INSERT OR IGNORE INTO trip_spots (trip_id, spot_id, position) "
                     "VALUES (?,?,?)", (trip_id, sid, pos))
    primary = spot_ids[0] if spot_ids else None

    conn.execute("DELETE FROM observations WHERE trip_id=? AND from_parser=1", (trip_id,))
    for row in observation_rows(parsed, values, primary):
        cols = ", ".join(row)
        marks = ", ".join(f":{k}" for k in row)
        conn.execute(f"INSERT INTO observations (trip_id, from_parser, {cols}) "
                     f"VALUES (:trip_id, 1, {marks})", {**row, "trip_id": trip_id})

    conn.execute("DELETE FROM tips WHERE trip_id=?", (trip_id,))
    season = season_for(values["trip_date"])
    for lesson in parsed.lessons:
        if lesson and lesson.strip():
            conn.execute("INSERT INTO tips (text, spot_id, season, source, trip_id) "
                         "VALUES (?,?,?,?,?)",
                         (lesson.strip(), primary, season, tip_source, trip_id))

    _link_photos_to_catch(conn, trip_id)


def _pin_coords(messages: Sequence[RawMessage]) -> tuple[Optional[float], Optional[float]]:
    pin = next((m for m in messages if m.is_pin), None)
    return (pin.lat, pin.lon) if pin else (None, None)


def _update_pin_spots(conn: sqlite3.Connection, trip_id: int,
                      messages: Sequence[RawMessage]) -> None:
    for m in messages:
        if m.is_pin and m.spot_id is not None:
            conn.execute("UPDATE trip_messages SET spot_id=? WHERE trip_id=? AND kind='location' "
                         "AND lat=? AND lon=? AND spot_id IS NOT ?",
                         (m.spot_id, trip_id, m.lat, m.lon, m.spot_id))


def save_new_trip(messages: Sequence[RawMessage], parsed: ParsedTrip, source: str,
                  photos: Sequence[Photo] = (), tz: Optional[str] = None,
                  db_path: Optional[Path] = None, radius_m: Optional[float] = None,
                  conn: Optional[sqlite3.Connection] = None) -> int:
    """Create a trip from its messages and parser output. Returns the trip id.

    Everything is written in one transaction (pass `conn` to join a caller's).
    """
    tz = tz or default_tz()
    text_spot = find_text_spot(parsed, db_path)  # read before this transaction writes
    if conn is None:
        with db.connect(db_path) as c:
            return _save_new(c, messages, parsed, source, photos, tz, text_spot, radius_m)
    return _save_new(conn, messages, parsed, source, photos, tz, text_spot, radius_m)


def _save_new(conn, messages, parsed, source, photos, tz, text_spot, radius_m) -> int:
    messages = [RawMessage.from_dict(m.to_dict()) for m in messages]
    for m in messages:
        m.source = m.source or source
    lat, lon = _pin_coords(messages)
    first_text = next((m for m in messages if m.is_text), None)
    values = trip_values(parsed, first_text.sent_at if first_text else None, tz, messages)
    trip_id = conn.execute(
        "INSERT INTO trips (trip_date, source, lat, lon) VALUES (?, ?, ?, ?)",
        (values["trip_date"], source, lat, lon)).lastrowid
    spot_ids = resolve_trip_spots(conn, parsed, messages, text_spot, radius_m)
    _store_messages(conn, trip_id, messages)
    _store_photos(conn, trip_id, photos)
    _apply(conn, trip_id, parsed, messages, spot_ids, tz, source)
    return trip_id


def stored_parsed(trip: dict) -> Optional[ParsedTrip]:
    if not trip.get("parsed_json"):
        return None
    return ParsedTrip.model_validate_json(trip["parsed_json"])


def _trip_row(conn: sqlite3.Connection, trip_id: int) -> Optional[dict]:
    row = conn.execute("SELECT * FROM trips WHERE id=?", (trip_id,)).fetchone()
    return dict(row) if row else None


class NotACapturedTrip(ValueError):
    """The trip was not created from messages (e.g. a FIT or xlsx import)."""


def merge_into_trip(trip_id: int, new_messages: Sequence[RawMessage],
                    parsed: Optional[ParsedTrip], photos: Sequence[Photo] = (),
                    source: Optional[str] = None, db_path: Optional[Path] = None,
                    radius_m: Optional[float] = None,
                    conn: Optional[sqlite3.Connection] = None) -> int:
    """Append follow-up messages/pins/photos to a captured trip.

    `parsed` is the parse of all the trip's messages (old + new); None keeps
    the stored parse (e.g. a pin or photo without text).
    """
    if conn is None:
        with db.connect(db_path) as c:
            trip = _trip_row(c, trip_id)
    else:
        trip = _trip_row(conn, trip_id)
    if trip is None:
        raise LookupError(f"trip {trip_id} not found")
    if not trip.get("parsed_json"):
        raise NotACapturedTrip(f"trip {trip_id} was not created from messages")
    parsed = parsed or stored_parsed(trip)
    text_spot = find_text_spot(parsed, db_path)
    if conn is None:
        with db.connect(db_path) as c:
            return _merge(c, trip, new_messages, parsed, photos, source, text_spot, radius_m)
    return _merge(conn, trip, new_messages, parsed, photos, source, text_spot, radius_m)


def _merge(conn, trip, new_messages, parsed, photos, source, text_spot, radius_m) -> int:
    trip_id = trip["id"]
    new = [RawMessage.from_dict(m.to_dict()) for m in new_messages]
    for m in new:
        m.source = m.source or source or trip["source"]
    existing = load_messages(trip_id, conn=conn)
    all_msgs = existing + new
    spot_ids = resolve_trip_spots(conn, parsed, all_msgs, text_spot, radius_m)
    _update_pin_spots(conn, trip_id, existing)
    _store_messages(conn, trip_id, new)
    _store_photos(conn, trip_id, photos)
    if trip["lat"] is None:
        lat, lon = _pin_coords(all_msgs)
        if lat is not None:
            conn.execute("UPDATE trips SET lat=?, lon=? WHERE id=?", (lat, lon, trip_id))
    _apply(conn, trip_id, parsed, all_msgs, spot_ids, trip["tz"] or default_tz(),
           trip["source"])
    return trip_id


# ---------------------------------------------------------------------------
# Re-parse (#56)
# ---------------------------------------------------------------------------

def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else k))
        return out
    if isinstance(value, list):
        if not value:
            return {prefix: []}
        out = {}
        for i, v in enumerate(value):
            out.update(_flatten(v, f"{prefix}[{i}]"))
        return out
    return {prefix: value}


def changed_fields(old: Optional[dict], new: dict) -> list[str]:
    """Flattened paths (e.g. 'my_catches[0].lure') that differ between two
    parser outputs (JSON dicts)."""
    a, b = _flatten(old or {}), _flatten(new)
    return [k for k in sorted(set(a) | set(b)) if a.get(k, None) != b.get(k, None)]


def diff_parsed(old: Optional[dict], new: dict) -> list[str]:
    """Human-readable field changes between two parser outputs (JSON dicts)."""
    a, b = _flatten(old or {}), _flatten(new)
    return [f"{key}: {a.get(key)!r} -> {b.get(key)!r}" for key in changed_fields(old, new)]


@dataclass
class ReparseResult:
    trip_id: int
    changes: list[str] = field(default_factory=list)
    written: bool = False
    skipped: Optional[str] = None


def captured_trip_ids(db_path: Optional[Path] = None) -> list[int]:
    """Trips that have stored text messages (i.e. can be re-parsed)."""
    with db.connect(db_path) as conn:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT trip_id FROM trip_messages WHERE kind='text' "
            "AND text IS NOT NULL ORDER BY trip_id")]


def reparse_trip(trip_id: int, parse_fn: Optional[ParseFn] = None,
                 dry_run: bool = False, db_path: Optional[Path] = None,
                 radius_m: Optional[float] = None) -> ReparseResult:
    """Re-run the parser on a trip's stored messages and rebuild parser-owned rows.

    No writes when the parser output is unchanged (idempotent).
    """
    with db.connect(db_path) as conn:
        trip = _trip_row(conn, trip_id)
        messages = load_messages(trip_id, conn=conn) if trip else []
    if trip is None:
        return ReparseResult(trip_id, skipped="not found")
    if not any(m.is_text for m in messages):
        return ReparseResult(trip_id, skipped="no stored messages")
    tz = trip["tz"] or default_tz()
    parsed = parse_messages(messages, parse_fn or default_parse_fn, tz)
    new = parsed.model_dump(mode="json")
    old = json.loads(trip["parsed_json"]) if trip.get("parsed_json") else None
    result = ReparseResult(trip_id, changes=diff_parsed(old, new))
    if dry_run or (old == new and trip.get("parser_schema_version") == parsed.schema_version):
        return result
    text_spot = find_text_spot(parsed, db_path)
    with db.connect(db_path) as conn:
        spot_ids = resolve_trip_spots(conn, parsed, messages, text_spot, radius_m)
        _update_pin_spots(conn, trip_id, messages)
        _apply(conn, trip_id, parsed, messages, spot_ids, tz, trip["source"])
    result.written = True
    return result


# ---------------------------------------------------------------------------
# Enrichment (best effort)
# ---------------------------------------------------------------------------

def enrich_best_effort(trip_id: int, enrich_fn: Optional[Callable[[int], Any]] = None,
                       db_path: Optional[Path] = None) -> tuple[bool, str]:
    """Run environmental enrichment; never raises. Returns (ok, message)."""
    try:
        trip = db.get_trip(trip_id, db_path)
        if trip is None:
            return False, "trip not found"
        if trip["lat"] is None or trip["lon"] is None:
            return False, "skipped: the spot has no coordinates yet"
        if not trip["start_time"] or not trip["end_time"]:
            return False, "skipped: start/end time unknown"
        if enrich_fn is None:
            from pipeline.fetch_env import enrich_trip
            ok = enrich_trip(trip_id, db_path=db_path)
        else:
            ok = enrich_fn(trip_id)
        return (True, "conditions fetched") if ok else (False, "enrichment failed")
    except Exception as e:  # noqa: BLE001 - enrichment must never lose a trip
        log.warning("Enrichment of trip %s failed: %s: %s", trip_id, type(e).__name__, e)
        return False, f"enrichment failed ({type(e).__name__})"


# ---------------------------------------------------------------------------
# Human summary
# ---------------------------------------------------------------------------

def _catch_line(c) -> str:
    s = f"{c.qty}x {c.species}"
    if c.lure:
        lure = " ".join(x for x in (c.lure_color, c.lure) if x)
        if c.lure_oz:
            lure += f" {c.lure_oz:g}oz"
        s += f" on {lure}"
    extra = []
    if c.max_weight_lb:
        extra.append(f"biggest {c.max_weight_lb:g} lb")
    if c.max_length_in:
        extra.append(f'{c.max_length_in:g}"')
    if c.time:
        extra.append(c.time)
    if c.tide_stage:
        extra.append(_tide_label(c.tide_stage).lower())
    if c.kept is not None:
        extra.append("kept" if c.kept else "released")
    if c.location_detail:
        extra.append(c.location_detail)
    return s + (f" ({', '.join(extra)})" if extra else "")


def format_summary(parsed: ParsedTrip, spot_label: Optional[str] = None) -> str:
    """Compact multi-line summary for the bot / CLI confirmation."""
    t, oc, bait = parsed.trip, parsed.observed_conditions, parsed.bait
    when = t.date.strftime("%a %Y-%m-%d") if t.date else "date ?"
    if t.start_time or t.end_time:
        when += f" {t.start_time or '?'}-{t.end_time or '?'}"
        if t.ends_next_day:
            when += " (+1d)"
    spot = spot_label or t.spot_name or t.spot_raw or "spot ?"
    lines = [f"{when}, {spot}" + (f" ({t.trip_type})" if t.trip_type else "")]
    if parsed.my_catches:
        lines += ["Catch: " + _catch_line(c) for c in parsed.my_catches]
    elif t.skunked:
        lines.append("Catch: skunked")
    else:
        lines.append("Catch: none reported")
    for o in parsed.others:
        lines.append("Others: " + _join([o.who, o.activity, o.location_detail], ", "))
    cond = _join([
        " ".join(x for x in (oc.wind_direction, f"{oc.wind_speed_mph:g} mph"
                             if oc.wind_speed_mph else None) if x) or None,
        oc.wind_description,
        oc.sea_state and oc.sea_state.replace("_", " "),
        oc.surf_description,
        oc.water_clarity and f"{oc.water_clarity.replace('_', ' ')} water",
        oc.water_color, oc.sky, "fog" if oc.fog else None, "rain" if oc.rain else None,
        oc.moon, oc.water_temp_f and f"water {oc.water_temp_f:g}F",
        oc.air_temp_f and f"air {oc.air_temp_f:g}F", *oc.other,
    ], ", ")
    if cond:
        lines.append("Conditions: " + cond)
    if bait.present is not None or bait.type:
        b = _join([bait.type, bait.behavior, bait.location_detail], ", ")
        lines.append("Bait: " + (b or ("yes" if bait.present else "none seen")))
    for lesson in parsed.lessons:
        lines.append("Tip: " + lesson)
    return "\n".join(lines)


def questions(parsed: Optional[ParsedTrip]) -> list[str]:
    return [u.question for u in parsed.uncertainties] if parsed else []
