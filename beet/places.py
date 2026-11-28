"""Resolving a place name from a note into one canonical Place node.

Order of resolution, cheapest first:
1. A place you've already named this way: reused with no network call.
2. A geocoder hit whose provider id is already known: same place, reused.
3. An existing place within 100 m with a similar name: reused (and enriched).
4. Otherwise a new Place, geocoded when possible, kept by name when not.
"""

from __future__ import annotations

import logging
import re
from difflib import SequenceMatcher

from .geocode import CATEGORIES, Geocoder, GeoResult
from .store import Store

log = logging.getLogger("beet.places")

DEDUPE_RADIUS_KM = 0.1

# Words that say what kind of place it is, not which one ("Oceanside Gym" vs "Oceanside Fitness").
_GENERIC = {
    "the", "a", "an", "at", "of", "and", "cafe", "café", "coffee", "shop", "tea", "lounge", "house", "bar",
    "restaurant", "gym", "fitness", "club", "center", "centre", "park", "studio", "co", "company",
}


def similar_names(a: str, b: str) -> bool:
    """Two names plausibly mean the same place: a shared distinctive word, or close spelling."""
    words = lambda s: {w for w in re.findall(r"[a-z0-9']+", s.lower()) if w not in _GENERIC}  # noqa: E731
    if words(a) & words(b):
        return True
    return SequenceMatcher(None, a.lower(), b.lower()).ratio() >= 0.75


class PlaceResolver:
    def __init__(self, store: Store, geocoder: Geocoder | None = None, home: tuple[float, float] | None = None):
        self.store = store
        self.geocoder = geocoder
        self.home = home

    def bias_point(self) -> tuple[float, float] | None:
        """Where results should lean: your configured home, else the middle of places you know."""
        if self.home:
            return self.home
        known = self.store.places(geocoded=True)
        if not known:
            return None
        return (sum(p["latitude"] for p in known) / len(known), sum(p["longitude"] for p in known) / len(known))

    def resolve(self, name: str, category: str | None = None) -> int:
        name = " ".join(name.split()).strip(" .,")
        hint = category if category in CATEGORIES and category != "other" else None

        if existing := self.store.find_place(name=name):
            if existing["latitude"] is None:
                self._enrich(existing["id"], name, hint)
            return existing["id"]

        geo = self._lookup(name)
        if geo:
            if known := self.store.find_place(external_id=geo.external_place_id):
                return known["id"]
            for nearby in self.store.places_within(geo.latitude, geo.longitude, DEDUPE_RADIUS_KM):
                if similar_names(nearby["name"], name) or similar_names(nearby["name"], geo.name):
                    missing = {k: getattr(geo, k) for k in ("external_place_id", "formatted_address") if not nearby[k]}
                    self.store.set_place_location(nearby["id"], **missing)
                    return nearby["id"]
            # Keep the name the way *you* say it; the provider supplies the address and coordinates.
            return self.store.add_place(
                name, hint or geo.category, geo.formatted_address, geo.latitude, geo.longitude, geo.external_place_id
            )
        return self.store.add_place(name, hint or "other")

    def _lookup(self, name: str) -> GeoResult | None:
        if not self.geocoder:
            return None
        return self.geocoder.lookup(name, self.bias_point())

    def _enrich(self, place_id: int, name: str, hint: str | None) -> None:
        """A place known only by name gets coordinates the first time a geocoder can find it."""
        geo = self._lookup(name)
        if geo and not self.store.find_place(external_id=geo.external_place_id):
            self.store.set_place_location(
                place_id, latitude=geo.latitude, longitude=geo.longitude,
                formatted_address=geo.formatted_address, external_place_id=geo.external_place_id,
                category=hint or geo.category,
            )

    def backfill(self) -> int:
        """Geocode every place still missing coordinates. Returns how many were resolved."""
        resolved = 0
        for p in self.store.places(geocoded=False):
            self._enrich(p["id"], p["name"], p["category"] if p["category"] != "other" else None)
            resolved += bool(self.store.place(p["id"])["latitude"] is not None)
        return resolved
