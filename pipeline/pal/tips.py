"""Pal tool: tips relevant to a spot, season and conditions (#77).

Tips (``tips`` table) come from the workbook's Notes tabs and from trip
lessons. Each has optional ``spot_id``, ``season`` and ``conditions`` (JSON,
e.g. ``{"region": "Florida"}``). ``find_tips`` scores every tip:

- spot: same spot +3; a spot in the same region, or ``conditions.region``
  naming that region, +1.5; another spot elsewhere is left out; general tips
  (no spot) score 0;
- season: same season +2; another season is left out; tips with no season 0;
- conditions: for each given key, a tip with the same value in its
  ``conditions`` +1.5 (a different value -1); the value (or a synonym, such as
  "ebb" for outgoing) appearing in the text +1;
- query: each keyword found in the text +1; with a query, tips matching none
  of its words are left out.

Results come with their tip id so the pal can cite them ("tip #12").
"""

import json
import re
from pathlib import Path
from typing import Optional

from pipeline import db, derive_metrics
from pipeline.pal.common import ToolError, clip, compact, norm_season, parse_date, resolve_spot

SPOT_SCORE = 3.0
REGION_SCORE = 1.5
SEASON_SCORE = 2.0
CONDITION_MATCH = 1.5
CONDITION_MISMATCH = -1.0
TEXT_SCORE = 1.0
DEFAULT_LIMIT = 8
MAX_LIMIT = 30

# Words that mean the same thing in tip text.
SYNONYMS = {
    "outgoing": ("outgoing", "ebb", "falling tide", "dropping tide", "outgoing tide"),
    "incoming": ("incoming", "flood", "rising tide", "incoming tide"),
    "slack high": ("slack high", "high slack", "high tide", "top of the tide"),
    "slack low": ("slack low", "low slack", "low tide", "bottom of the tide"),
    "dawn": ("dawn", "sunrise", "first light"),
    "dusk": ("dusk", "sunset", "last light"),
    "night": ("night", "dark"),
    "falling": ("falling", "dropping barometer", "front"),
    "rising": ("rising barometer",),
}
STOPWORDS = {"the", "and", "for", "with", "when", "what", "how", "fish", "fishing", "tip", "tips",
             "about", "are", "you", "best", "good", "any"}


def _contains(text: str, phrase: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(phrase.lower()) + r"(?![a-z0-9])",
                     text) is not None


def _keywords(query: Optional[str]) -> list[str]:
    words = re.findall(r"[a-z0-9]+", (query or "").lower())
    return list(dict.fromkeys(w for w in words if len(w) >= 3 and w not in STOPWORDS))


def find_tips(spot: Optional[str] = None, season: Optional[str] = None,
              on_date: Optional[str] = None, conditions: Optional[dict] = None,
              query: Optional[str] = None, include_general: bool = True,
              limit: Optional[int] = DEFAULT_LIMIT, db_path: Optional[Path] = None) -> dict:
    """Most relevant tips first, each with ``tip_id``, text, spot, season,
    source and ``why`` (what matched). ``on_date`` (ISO) sets the season when
    ``season`` is not given. ``conditions`` maps names such as tide_stage,
    sun_phase, wind_dir, pressure_trend or species to values."""
    season = norm_season(season)
    day = parse_date(on_date, "on_date")
    if conditions is not None and not isinstance(conditions, dict):
        raise ToolError('conditions must be an object such as {"tide_stage": "outgoing"}.')
    conds = {str(k).strip().lower(): str(v).strip().lower()
             for k, v in (conditions or {}).items() if v not in (None, "")}
    words = _keywords(query)
    n = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))

    with db.connect_readonly(db_path) as conn:
        target = resolve_spot(conn, spot) if spot else None
        if season is None and day is not None:
            season = derive_metrics.season(day, target.lat if target else None)
        rows = [dict(r) for r in conn.execute(
            """SELECT t.id, t.text, t.spot_id, t.season, t.conditions, t.source, t.trip_id,
                      s.name AS spot_name, s.region AS spot_region, tr.trip_date
               FROM tips t
               LEFT JOIN spots s ON s.id = t.spot_id
               LEFT JOIN trips tr ON tr.id = t.trip_id
               ORDER BY t.id""")]

    region = (target.region or "").lower() if target else ""
    scored = []
    for r in rows:
        text = (r["text"] or "").lower()
        try:
            tip_conds = json.loads(r["conditions"]) if r["conditions"] else {}
        except ValueError:
            tip_conds = {}
        tip_conds = {str(k).lower(): v for k, v in (tip_conds or {}).items()}
        score, why = 0.0, []

        if target is not None:
            tip_region = str(tip_conds.get("region") or "").lower()
            if r["spot_id"] == target.id:
                score += SPOT_SCORE
                why.append("same spot")
            elif r["spot_id"] is not None:
                if region and (r["spot_region"] or "").lower() == region:
                    score += REGION_SCORE
                    why.append("same region")
                else:
                    continue
            elif tip_region:
                if region and (tip_region in region or region in tip_region):
                    score += REGION_SCORE
                    why.append("same region")
                else:
                    continue
            elif not include_general:
                continue

        if season is not None:
            tip_season = (r["season"] or "").strip().title()
            if tip_season == season:
                score += SEASON_SCORE
                why.append(f"{season.lower()} tip")
            elif tip_season:
                continue
            elif not include_general and target is None:
                continue

        for key, value in conds.items():
            if key in tip_conds and tip_conds[key] not in (None, ""):
                if str(tip_conds[key]).strip().lower() == value:
                    score += CONDITION_MATCH
                    why.append(f"{key} {value}")
                else:
                    score += CONDITION_MISMATCH
            if any(_contains(text, p) for p in SYNONYMS.get(value, (value,))):
                score += TEXT_SCORE
                why.append(f"mentions {value}")

        if words:
            hits = [w for w in words if w in text]
            if not hits:
                continue
            score += TEXT_SCORE * len(hits)
            why.append("mentions " + ", ".join(hits))

        scored.append((score, r, tip_conds, why))

    scored.sort(key=lambda x: (-x[0], x[1]["spot_id"] is None, x[1]["id"]))
    tips = [compact({
        "tip_id": r["id"],
        "text": clip(r["text"], 500),
        "spot": r["spot_name"],
        "season": r["season"],
        "conditions": tip_conds or None,
        "source": r["source"],
        "from_trip": compact({"trip_id": r["trip_id"], "date": r["trip_date"]})
        if r["trip_id"] else None,
        "why": list(dict.fromkeys(why)),
        "score": round(score, 2),
    }) for score, r, tip_conds, why in scored[:n]]
    filters = compact({"spot": target.name if target else None, "season": season,
                       "conditions": conds, "query": query})
    return {"filters": filters, "matched": len(scored), "tips": tips}
