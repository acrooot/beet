"""Turning a place name into coordinates.

Providers share one tiny interface, `Geocoder.lookup(query, near)`, so adding another is
a single class. Only the place name (and an optional bias point) is ever sent to a
provider: never your notes or the people in them.

- `NominatimGeocoder`: OpenStreetMap, no key. Honors the public usage policy
  (identifying User-Agent, at most one request per second).
- `MapboxGeocoder`: set `BEET_MAPBOX_TOKEN`.
- `GooglePlacesGeocoder`: set `BEET_GOOGLE_PLACES_KEY`.

`build_geocoder` chains them: Nominatim first, then any keyed provider as a fallback.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Iterable, Literal, Protocol

log = logging.getLogger("beet.geocode")

Category = Literal[
    "gym", "cafe", "restaurant", "bar", "campus", "office", "park", "event", "home", "shop", "area", "other"
]
CATEGORIES: tuple[str, ...] = Category.__args__  # type: ignore[attr-defined]

# Provider type tags → Beet's small set of categories. First match wins.
_CATEGORY_HINTS: list[tuple[str, tuple[str, ...]]] = [
    ("gym", ("gym", "fitness", "sports_centre", "climbing", "yoga", "crossfit", "stadium")),
    ("cafe", ("cafe", "coffee", "tea", "bakery")),
    ("bar", ("bar", "pub", "biergarten", "nightclub", "brewery", "wine")),
    ("restaurant", ("restaurant", "fast_food", "food_court", "meal", "diner")),
    ("campus", ("university", "college", "school", "campus", "library")),
    ("office", ("office", "coworking", "company", "corporate")),
    ("park", ("park", "beach", "garden", "trail", "nature", "playground", "viewpoint")),
    ("event", ("theatre", "theater", "cinema", "arts_centre", "conference", "events_venue", "concert", "museum")),
    ("home", ("house", "residential", "apartments")),
    ("shop", ("shop", "store", "mall", "supermarket", "market", "retail")),
    ("area", ("city", "town", "village", "suburb", "neighbourhood", "neighborhood", "locality",
              "administrative", "postcode", "region", "street")),
]


def categorize(tags: Iterable[str]) -> Category:
    """Map provider tags or the words of a place's name to a category, by whole word."""
    words = {w.removesuffix("s") for t in tags if t for w in re.split(r"[\s\-/,.]+", t.lower()) if w}
    for category, hints in _CATEGORY_HINTS:
        if any(h in words or h.removesuffix("s") in words for h in hints):
            return category  # type: ignore[return-value]
    return "other"


@dataclass(frozen=True)
class GeoResult:
    name: str
    formatted_address: str | None
    latitude: float
    longitude: float
    category: Category
    external_place_id: str  # provider-prefixed, e.g. "osm:node/123", so ids never collide


class Geocoder(Protocol):
    def lookup(self, query: str, near: tuple[float, float] | None = None) -> GeoResult | None: ...


def _http_json(url: str, headers: dict[str, str], timeout: float, body: dict | None = None) -> object:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Accept": "application/json", **headers})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — fixed https endpoints
        return json.load(resp)


class NominatimGeocoder:
    """OpenStreetMap's public geocoder. https://operations.osmfoundation.org/policies/nominatim/"""

    def __init__(self, user_agent: str, base_url: str = "https://nominatim.openstreetmap.org", timeout: float = 4.0):
        self.user_agent = user_agent
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._lock = threading.Lock()
        self._last_call = 0.0

    def lookup(self, query: str, near: tuple[float, float] | None = None) -> GeoResult | None:
        params = {"q": query, "format": "jsonv2", "limit": "1", "addressdetails": "0"}
        if near:  # prefer results around where you usually are, without excluding the rest
            lat, lng = near
            params |= {"viewbox": f"{lng - 0.5},{lat + 0.5},{lng + 0.5},{lat - 0.5}", "bounded": "0"}
        with self._lock:  # public policy: one request per second, per application
            wait = 1.0 - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()
        rows = _http_json(f"{self.base_url}/search?{urllib.parse.urlencode(params)}",
                          {"User-Agent": self.user_agent}, self.timeout)
        if not isinstance(rows, list) or not rows:
            return None
        top = rows[0]
        return GeoResult(
            name=top.get("name") or query,
            formatted_address=top.get("display_name"),
            latitude=float(top["lat"]),
            longitude=float(top["lon"]),
            category=categorize([top.get("category", ""), top.get("type", "")]),
            external_place_id=f"osm:{top['osm_type']}/{top['osm_id']}",
        )


class MapboxGeocoder:
    """Mapbox Geocoding API v6. https://docs.mapbox.com/api/search/geocoding/"""

    def __init__(self, token: str, timeout: float = 4.0):
        self.token = token
        self.timeout = timeout

    def lookup(self, query: str, near: tuple[float, float] | None = None) -> GeoResult | None:
        params = {"q": query, "limit": "1", "access_token": self.token}
        if near:
            params["proximity"] = f"{near[1]},{near[0]}"
        data = _http_json(f"https://api.mapbox.com/search/geocode/v6/forward?{urllib.parse.urlencode(params)}",
                          {}, self.timeout)
        features = data.get("features") if isinstance(data, dict) else None
        if not features:
            return None
        f = features[0]
        lng, lat = f["geometry"]["coordinates"][:2]
        props = f.get("properties", {})
        return GeoResult(
            name=props.get("name") or query,
            formatted_address=props.get("full_address") or props.get("place_formatted"),
            latitude=float(lat),
            longitude=float(lng),
            category=categorize([props.get("feature_type", ""), *(props.get("poi_category") or [])]),
            external_place_id=f"mapbox:{props.get('mapbox_id') or f.get('id')}",
        )


class GooglePlacesGeocoder:
    """Google Places API (New) Text Search. https://developers.google.com/maps/documentation/places/web-service/text-search"""

    FIELDS = "places.id,places.displayName,places.formattedAddress,places.location,places.types"

    def __init__(self, key: str, timeout: float = 4.0):
        self.key = key
        self.timeout = timeout

    def lookup(self, query: str, near: tuple[float, float] | None = None) -> GeoResult | None:
        body: dict = {"textQuery": query, "pageSize": 1}
        if near:
            body["locationBias"] = {"circle": {"center": {"latitude": near[0], "longitude": near[1]}, "radius": 50000.0}}
        data = _http_json("https://places.googleapis.com/v1/places:searchText",
                          {"X-Goog-Api-Key": self.key, "X-Goog-FieldMask": self.FIELDS}, self.timeout, body)
        places = data.get("places") if isinstance(data, dict) else None
        if not places:
            return None
        p = places[0]
        return GeoResult(
            name=(p.get("displayName") or {}).get("text") or query,
            formatted_address=p.get("formattedAddress"),
            latitude=float(p["location"]["latitude"]),
            longitude=float(p["location"]["longitude"]),
            category=categorize(p.get("types", [])),
            external_place_id=f"google:{p['id']}",
        )


class ChainGeocoder:
    """Tries each provider in order. A failure or an empty result moves on to the next one."""

    def __init__(self, providers: list[Geocoder]):
        self.providers = providers

    def lookup(self, query: str, near: tuple[float, float] | None = None) -> GeoResult | None:
        for provider in self.providers:
            try:
                if result := provider.lookup(query, near):
                    return result
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, TypeError) as e:
                log.warning("%s failed for %r: %s", type(provider).__name__, query, e)
        return None


def build_geocoder(
    mode: str, user_agent: str, nominatim_url: str | None = None,
    mapbox_token: str | None = None, google_key: str | None = None,
) -> Geocoder | None:
    if mode == "off":
        return None
    providers: list[Geocoder] = [NominatimGeocoder(user_agent, nominatim_url or "https://nominatim.openstreetmap.org")]
    if mapbox_token:
        providers.append(MapboxGeocoder(mapbox_token))
    if google_key:
        providers.append(GooglePlacesGeocoder(google_key))
    return ChainGeocoder(providers)
