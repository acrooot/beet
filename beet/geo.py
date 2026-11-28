"""Small, dependency-free geometry: great-circle distance and search boxes.

Proximity queries run in two passes: a bounding box narrows candidates cheaply (through
the R*Tree index when SQLite has it), then the Haversine formula gives the exact distance.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

EARTH_RADIUS_KM = 6371.0088  # mean Earth radius (IUGG)


def validate(lat: float, lng: float) -> None:
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lng <= 180.0):
        raise ValueError(f"Coordinates out of range: {lat}, {lng}")


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance between two points, in kilometers."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


@dataclass(frozen=True)
class BBox:
    """A latitude/longitude box. When `wraps` is true it crosses the antimeridian, and the
    longitude range is [min_lng, 180] ∪ [-180, max_lng]."""

    min_lat: float
    max_lat: float
    min_lng: float
    max_lng: float
    wraps: bool = False

    def contains(self, lat: float, lng: float) -> bool:
        if not self.min_lat <= lat <= self.max_lat:
            return False
        if self.wraps:
            return lng >= self.min_lng or lng <= self.max_lng
        return self.min_lng <= lng <= self.max_lng

    def lng_ranges(self) -> list[tuple[float, float]]:
        return [(self.min_lng, 180.0), (-180.0, self.max_lng)] if self.wraps else [(self.min_lng, self.max_lng)]


def bounding_box(lat: float, lng: float, radius_km: float) -> BBox:
    """The smallest lat/lng box containing every point within `radius_km` of (lat, lng)."""
    validate(lat, lng)
    angular = radius_km / EARTH_RADIUS_KM
    dlat = math.degrees(angular)
    min_lat, max_lat = lat - dlat, lat + dlat
    if max_lat >= 90 or min_lat <= -90 or angular >= math.pi / 2:
        # The circle reaches a pole: every longitude is in range.
        return BBox(max(min_lat, -90.0), min(max_lat, 90.0), -180.0, 180.0)
    dlng = math.degrees(math.asin(math.sin(angular) / math.cos(math.radians(lat))))
    min_lng, max_lng = lng - dlng, lng + dlng
    if min_lng < -180:
        return BBox(min_lat, max_lat, min_lng + 360, max_lng, wraps=True)
    if max_lng > 180:
        return BBox(min_lat, max_lat, min_lng, max_lng - 360, wraps=True)
    return BBox(min_lat, max_lat, min_lng, max_lng)
