"""Timezone helpers shared by the DB layer, importers and migrations."""

from datetime import datetime, timezone
from functools import lru_cache
from typing import Optional
from zoneinfo import ZoneInfo

import config


@lru_cache(maxsize=1)
def _tz_finder():
    from timezonefinder import TimezoneFinder
    return TimezoneFinder()


def resolve_tz(lat: Optional[float], lon: Optional[float]) -> str:
    """IANA timezone for a coordinate; config.DEFAULT_TZ when unknown."""
    if lat is None or lon is None:
        return config.DEFAULT_TZ
    try:
        return _tz_finder().timezone_at(lat=lat, lng=lon) or config.DEFAULT_TZ
    except Exception:
        return config.DEFAULT_TZ


def utc_to_local(utc_iso: Optional[str], tz: str) -> Optional[str]:
    """'2024-06-01T10:00:00+00:00' -> '2024-06-01T06:00:00-04:00' in tz."""
    if not utc_iso:
        return None
    try:
        dt = datetime.fromisoformat(utc_iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(tz)).isoformat()


def local_to_utc(local_iso: Optional[str], tz: str) -> Optional[str]:
    """Naive or offset-aware local ISO time -> ISO 8601 UTC."""
    if not local_iso:
        return None
    try:
        dt = datetime.fromisoformat(local_iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz))
    return dt.astimezone(timezone.utc).isoformat()


def localize(local_iso: Optional[str], tz: str) -> Optional[str]:
    """Attach tz's UTC offset to a naive local ISO time (aware input kept)."""
    if not local_iso:
        return None
    try:
        dt = datetime.fromisoformat(local_iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz))
    return dt.isoformat()
