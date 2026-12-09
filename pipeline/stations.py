"""Spot-based NOAA tide station lookup.

Station resolution order for a trip:

1. the ``noaa_tide_station`` of the trip's own spots (first one that has one);
2. the station of the nearest spot (haversine) within
   ``config.SPOT_MATCH_RADIUS_KM`` of the trip's position;
3. ``config.DEFAULT_NOAA_STATION`` (may be None: no tide enrichment).
"""

import math
from pathlib import Path
from typing import Iterable, Optional

import config
from pipeline import db
from pipeline.models import Spot

EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres between two lat/lon points (degrees)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def nearest_spot(lat: Optional[float], lon: Optional[float],
                 radius_km: Optional[float] = None,
                 db_path: Optional[Path] = None,
                 require_station: bool = False) -> Optional[tuple[Spot, float]]:
    """Closest spot with coordinates within ``radius_km`` (default
    ``config.SPOT_MATCH_RADIUS_KM``) as ``(spot, distance_km)``, or None.

    With ``require_station``, spots without a NOAA tide station are ignored.
    """
    if lat is None or lon is None:
        return None
    radius = config.SPOT_MATCH_RADIUS_KM if radius_km is None else radius_km
    best: Optional[tuple[Spot, float]] = None
    for spot in db.list_spots(db_path):
        if spot.lat is None or spot.lon is None:
            continue
        if require_station and not spot.noaa_tide_station:
            continue
        dist = haversine_km(lat, lon, spot.lat, spot.lon)
        if dist <= radius and (best is None or dist < best[1]):
            best = (spot, dist)
    return best


def resolve_station(spots: Iterable[Spot] = (),
                    lat: Optional[float] = None, lon: Optional[float] = None,
                    radius_km: Optional[float] = None,
                    db_path: Optional[Path] = None) -> Optional[str]:
    """NOAA tide station for a trip: its spots, then the nearest spot, then
    ``config.DEFAULT_NOAA_STATION``."""
    for spot in spots:
        if spot.noaa_tide_station:
            return spot.noaa_tide_station
    near = nearest_spot(lat, lon, radius_km, db_path, require_station=True)
    if near is not None:
        return near[0].noaa_tide_station
    return config.DEFAULT_NOAA_STATION


def resolve_spot_attr(attr: str, spots: Iterable[Spot] = (),
                      lat: Optional[float] = None, lon: Optional[float] = None,
                      radius_km: Optional[float] = None,
                      db_path: Optional[Path] = None) -> Optional[str]:
    """A per-spot station field (``ndbc_buoy``, ``usgs_gauge``) for a trip:
    the first of its spots that has one, else the nearest spot within
    ``radius_km`` (default ``config.SPOT_MATCH_RADIUS_KM``) that has one."""
    for spot in spots:
        if getattr(spot, attr):
            return getattr(spot, attr)
    if lat is None or lon is None:
        return None
    radius = config.SPOT_MATCH_RADIUS_KM if radius_km is None else radius_km
    best: Optional[tuple[float, str]] = None
    for spot in db.list_spots(db_path):
        if spot.lat is None or spot.lon is None or not getattr(spot, attr):
            continue
        dist = haversine_km(lat, lon, spot.lat, spot.lon)
        if dist <= radius and (best is None or dist < best[0]):
            best = (dist, getattr(spot, attr))
    return best[1] if best else None
