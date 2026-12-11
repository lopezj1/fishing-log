"""Helpers shared by the pal tools: errors, spot lookup, compact output."""

import sqlite3
from datetime import date, datetime, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from pipeline import db
from pipeline.models import Spot

SEASONS = ("Winter", "Spring", "Summer", "Fall")
TEXT_LIMIT = 300            # free text (notes, tips) is cut to this many characters


class ToolError(ValueError):
    """Bad tool input (unknown spot, invalid date, ...). The message is meant
    for the model, so it says what to do instead."""


def compact(d: dict) -> dict:
    """Drop None, empty strings and empty lists/dicts; round floats."""
    out = {}
    for k, v in d.items():
        if v is None or v == "" or v == [] or v == {}:
            continue
        if isinstance(v, float):
            v = round(v, 2)
        out[k] = v
    return out


def clip(text: Optional[str], limit: int = TEXT_LIMIT) -> Optional[str]:
    if not text:
        return None
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def parse_date(value: Optional[str], label: str) -> Optional[date]:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise ToolError(f"{label} must be a date like 2025-05-31, got {value!r}.") from None


def norm_season(value: Optional[str]) -> Optional[str]:
    if value in (None, ""):
        return None
    s = str(value).strip().title()
    if s == "Autumn":
        s = "Fall"
    if s not in SEASONS:
        raise ToolError(f"season must be one of {', '.join(SEASONS)}, got {value!r}.")
    return s


def spot_names(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM spots ORDER BY name")]


def resolve_spot(conn: sqlite3.Connection, name: str) -> Spot:
    """Spot by name or alias (fuzzy, as ``db.find_spot``); ToolError listing
    the known spots when nothing matches."""
    spot = db.find_spot(name, conn=conn)
    if spot is None:
        names = spot_names(conn)
        known = ", ".join(names[:40]) if names else "none"
        raise ToolError(f"No spot matches {name!r}. Known spots: {known}.")
    return spot


def parse_utc(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def local_hm(utc_value: Any, tz: Optional[str]) -> Optional[str]:
    """UTC timestamp -> local 'YYYY-MM-DD HH:MM' (None if unknown)."""
    dt = parse_utc(utc_value)
    if dt is None or not tz:
        return None
    return dt.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M")


def f_to_c(f: Optional[float]) -> Optional[float]:
    return None if f is None else round((f - 32) / 1.8, 1)


MPH_TO_MPS = 1 / 2.23694
FT_TO_M = 0.3048
INHG_TO_HPA = 33.8639
