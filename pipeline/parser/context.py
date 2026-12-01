"""
Context the parser passes to the model (issue #53): message sent-at time and
timezone, known spots with aliases, species aliases and the lure glossary.

Files (paths overridable via env vars):
  seed/spots.json     FISHING_LOG_SPOTS_FILE     list of {"name": ..., "aliases": [...]}; optional
  seed/glossary.json  FISHING_LOG_GLOSSARY_FILE  {"species": [...], "lures": [...], "terms": {...}}
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
SEED_DIR = REPO_ROOT / "seed"
DEFAULT_TZ = os.environ.get("FISHING_LOG_TZ", "America/New_York")


def spots_path() -> Path:
    return Path(os.environ.get("FISHING_LOG_SPOTS_FILE", SEED_DIR / "spots.json"))


def glossary_path() -> Path:
    return Path(os.environ.get("FISHING_LOG_GLOSSARY_FILE", SEED_DIR / "glossary.json"))


@dataclass(frozen=True)
class Spot:
    name: str
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class GlossaryEntry:
    name: str
    aliases: tuple[str, ...] = ()
    description: str | None = None


@dataclass(frozen=True)
class Glossary:
    species: tuple[GlossaryEntry, ...] = ()
    lures: tuple[GlossaryEntry, ...] = ()
    terms: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ParseContext:
    sent_at: datetime  # timezone-aware, in `tz`
    tz: str = DEFAULT_TZ
    spots: tuple[Spot, ...] = ()
    glossary: Glossary = field(default_factory=Glossary)
    previous_message: str | None = None  # earlier report this message may correct


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as e:
        log.warning("Ignoring unreadable %s: %s", path, e)
        return None


def _entries(raw) -> tuple[GlossaryEntry, ...]:
    out = []
    for item in raw or []:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        out.append(
            GlossaryEntry(
                name=str(item["name"]),
                aliases=tuple(str(a) for a in item.get("aliases") or []),
                description=item.get("description"),
            )
        )
    return tuple(out)


def load_spots(path: Path | None = None) -> tuple[Spot, ...]:
    """Load spots from seed/spots.json; returns () if the file is absent or malformed."""
    raw = _read_json(path or spots_path())
    if isinstance(raw, dict):  # tolerate {"spots": [...]}
        raw = raw.get("spots")
    if not isinstance(raw, list):
        return ()
    return tuple(Spot(e.name, e.aliases) for e in _entries(raw))


def load_glossary(path: Path | None = None) -> Glossary:
    raw = _read_json(path or glossary_path())
    if not isinstance(raw, dict):
        return Glossary()
    terms = raw.get("terms") or {}
    return Glossary(
        species=_entries(raw.get("species")),
        lures=_entries(raw.get("lures")),
        terms=tuple((str(k), str(v)) for k, v in terms.items() if not str(k).startswith("_")),
    )


def resolve_sent_at(sent_at: datetime | str | None, tz: str = DEFAULT_TZ) -> datetime:
    """Return an aware datetime in `tz`. Naive inputs are taken as local `tz` time."""
    zone = ZoneInfo(tz)
    if sent_at is None:
        return datetime.now(zone)
    if isinstance(sent_at, str):
        sent_at = datetime.fromisoformat(sent_at.replace("Z", "+00:00"))
    if sent_at.tzinfo is None:
        return sent_at.replace(tzinfo=zone)
    return sent_at.astimezone(zone)


def build_context(
    sent_at: datetime | str | None = None,
    tz: str = DEFAULT_TZ,
    previous_message: str | None = None,
    spots_file: Path | None = None,
    glossary_file: Path | None = None,
) -> ParseContext:
    return ParseContext(
        sent_at=resolve_sent_at(sent_at, tz),
        tz=tz,
        spots=load_spots(spots_file),
        glossary=load_glossary(glossary_file),
        previous_message=previous_message,
    )
