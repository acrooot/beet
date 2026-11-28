"""The spatiotemporal graph: geometry, migration, geocoding resolution, parsing, proximity."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from beet.app import create_app
from beet.brain import Brain
from beet.geo import bounding_box, haversine_km
from beet.geocode import ChainGeocoder, GeoResult, categorize
from beet.parse import heuristic_parse
from beet.places import PlaceResolver, similar_names
from beet.store import SCHEMA_VERSION, Store

from test_beet import TOKEN, TZ, settings

GYM = (33.1959, -117.3795)
CAFE = (33.1581, -117.3506)  # ~5 km south of the gym


class FakeGeocoder:
    """Answers from a fixed table and counts calls, so tests never touch the network."""

    def __init__(self, table: dict[str, GeoResult]):
        self.table = table
        self.calls: list[str] = []

    def lookup(self, query, near=None):
        self.calls.append(query)
        return self.table.get(query.lower())


def geo(name, lat, lng, ext, category="other"):
    return GeoResult(name, f"{name}, CA", lat, lng, category, ext)


# ── geometry ────────────────────────────────────────────────────────────

def test_haversine_matches_known_distance():
    sf, la = (37.7749, -122.4194), (34.0522, -118.2437)
    assert haversine_km(*sf, *la) == pytest.approx(559.1, abs=1.0)
    assert haversine_km(*GYM, *GYM) == 0


def test_bounding_box_contains_the_circle_and_handles_the_antimeridian():
    box = bounding_box(*GYM, 5)
    assert box.contains(*GYM)
    assert box.contains(GYM[0] + 0.044, GYM[1])  # ~4.9 km north: inside
    assert not box.contains(GYM[0] + 0.1, GYM[1])  # ~11 km north: outside
    fiji = bounding_box(-17.7, 179.95, 50)
    assert fiji.wraps and fiji.contains(-17.7, -179.9) and fiji.contains(-17.7, 179.9)
    assert bounding_box(89.99, 0, 10).min_lng == -180  # reaches the pole


# ── schema & migration ──────────────────────────────────────────────────

def test_v1_database_migrates_free_text_places_into_the_graph(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL, relation TEXT,
            circle TEXT NOT NULL DEFAULT 'acquaintance', origin_moment_id INTEGER, created_at TEXT NOT NULL);
        CREATE TABLE moments (id INTEGER PRIMARY KEY, raw TEXT NOT NULL, summary TEXT NOT NULL, place TEXT,
            occurred_at TEXT NOT NULL, source TEXT NOT NULL);
        CREATE TABLE moment_people (moment_id INTEGER NOT NULL, person_id INTEGER NOT NULL);
        INSERT INTO people VALUES (1, 'Tara', NULL, 'acquaintance', 1, '2026-01-01');
        INSERT INTO moments VALUES (1, 'x', 'Spin class', 'Oceanside Gym', '2026-01-01T10:00:00+00:00', 'sms');
        INSERT INTO moments VALUES (2, 'x', 'Again', 'oceanside gym', '2026-01-08T10:00:00+00:00', 'sms');
        INSERT INTO moment_people VALUES (1, 1), (2, 1);
    """)
    db.commit()
    db.close()

    store = Store(path)
    places = store.places()
    assert [p["name"] for p in places] == ["Oceanside Gym"]  # case-insensitive dedupe
    edges = store.person_places(1)
    assert edges[0]["relation_type"] == "MET_AT" and edges[0]["times"] == 2
    with store.tx() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    Store(path)  # running again is a no-op
    assert len(store.person_places(1)) == 1


def test_places_within_uses_the_index_and_exact_distance(tmp_path):
    store = Store(tmp_path / "b.db")
    gym = store.add_place("Oceanside Gym", "gym", latitude=GYM[0], longitude=GYM[1])
    store.add_place("Carlsbad Coffee Shop", "cafe", latitude=CAFE[0], longitude=CAFE[1])
    store.add_place("Somewhere unknown")  # never geocoded: never in a radius
    near = store.places_within(*GYM, 1)
    assert [p["id"] for p in near] == [gym] and near[0]["distance_km"] == 0
    assert len(store.places_within(*GYM, 10)) == 2


# ── geocoding & resolution ──────────────────────────────────────────────

def test_resolver_reuses_names_without_a_network_call(tmp_path):
    store = Store(tmp_path / "b.db")
    fake = FakeGeocoder({"oceanside gym": geo("Oceanside Gym", *GYM, "osm:node/1", "gym")})
    resolver = PlaceResolver(store, fake)
    first = resolver.resolve("Oceanside Gym")
    assert resolver.resolve("oceanside gym") == first
    assert fake.calls == ["Oceanside Gym"]
    assert store.place(first)["category"] == "gym"


def test_resolver_merges_places_within_100m_with_similar_names(tmp_path):
    store = Store(tmp_path / "b.db")
    fake = FakeGeocoder({
        "oceanside gym": geo("Oceanside Gym", *GYM, "osm:node/1"),
        "oceanside fitness": geo("Oceanside Fitness Club", GYM[0] + 0.0004, GYM[1], "osm:way/9"),  # ~45 m
        "taco stand": geo("Taco Stand", GYM[0] + 0.0004, GYM[1], "osm:node/7"),  # close, but different
    })
    resolver = PlaceResolver(store, fake)
    gym = resolver.resolve("Oceanside Gym")
    assert resolver.resolve("Oceanside Fitness") == gym
    assert resolver.resolve("Taco Stand") != gym


def test_resolver_keeps_unfound_places_by_name_and_enriches_later(tmp_path):
    store = Store(tmp_path / "b.db")
    offline = PlaceResolver(store, None)
    pid = offline.resolve("Mantra Sukha Tea Lounge", "cafe")
    assert store.place(pid)["latitude"] is None and store.place(pid)["category"] == "cafe"
    online = PlaceResolver(store, FakeGeocoder({"mantra sukha tea lounge": geo("Mantra Sukha", 33.0, -117.2, "osm:node/5")}))
    assert online.backfill() == 1
    assert store.place(pid)["latitude"] == 33.0 and store.place(pid)["category"] == "cafe"


def test_chain_falls_back_when_a_provider_fails():
    class Broken:
        def lookup(self, q, near=None):
            raise OSError("network down")
    backup = FakeGeocoder({"blue bottle": geo("Blue Bottle", 1, 2, "mapbox:x")})
    assert ChainGeocoder([Broken(), backup]).lookup("Blue Bottle").external_place_id == "mapbox:x"


def test_names_and_categories():
    assert similar_names("Oceanside Gym", "Oceanside Fitness") and not similar_names("Taco Stand", "Oceanside Gym")
    assert categorize(["Mantra", "Sukha", "Tea", "Lounge"]) == "cafe"
    assert categorize(["Barcelona"]) == "other"  # whole words only
    assert categorize(["amenity", "cafe"]) == "cafe" and categorize(["place", "city"]) == "area"


# ── parsing ─────────────────────────────────────────────────────────────

NOW = datetime(2026, 11, 27, 14, 30, tzinfo=TZ)


def test_example_note_extracts_person_place_relation_and_time():
    p = heuristic_parse("Met Alex at Mantra Sukha Tea Lounge at 9am, he's building robotics", [], now=NOW)
    assert [m.name for m in p.people] == ["Alex"]
    assert p.place == "Mantra Sukha Tea Lounge" and p.place_category == "cafe"
    assert p.occurred_at == "2026-11-27T09:00"


def test_standing_ties_are_not_mistaken_for_where_you_met():
    p = heuristic_parse(
        "Coffee with Priya at Blue Bottle, she works at Northwind and climbs at Mesa Rim on tuesdays", [], now=NOW
    )
    assert p.place == "Blue Bottle"
    links = {link.relation_type: link for link in p.people[0].places}
    assert links["WORKED_AT"].place == "Northwind"
    assert links["FREQUENTS"].place == "Mesa Rim" and links["FREQUENTS"].routine.days == ["tue"]
    assert heuristic_parse("ran into Sam yesterday", [], now=NOW).occurred_at.startswith("2026-11-26")


# ── logging builds the graph ────────────────────────────────────────────

def test_logging_creates_edges_backdates_the_moment_and_undo_removes_them(tmp_path):
    store = Store(tmp_path / "b.db")
    fake = FakeGeocoder({"mantra sukha tea lounge": geo("Mantra Sukha", 33.04, -117.29, "osm:node/5", "cafe")})
    brain = Brain(store, TZ, places=PlaceResolver(store, fake))
    brain.handle("Met Alex at Mantra Sukha Tea Lounge at 9am, he lives in Encinitas", "web")

    alex = store.find_person("Alex")
    ties = {(t["name"], t["relation_type"]) for t in store.person_places(alex["id"])}
    assert ties == {("Mantra Sukha Tea Lounge", "MET_AT"), ("Encinitas", "LIVES_IN")}
    moment = store.moments()[0]
    logged_at = datetime.fromisoformat(moment["occurred_at"]).astimezone(TZ)
    now = datetime.now(TZ)
    # "at 9am" backdates the moment, unless 9am hasn't happened yet today (then it's now).
    assert logged_at.hour == (9 if now.hour >= 9 else now.hour)
    brain.handle("undo", "web")
    assert store.find_person("Alex") is None
    with store.tx() as db:
        assert db.execute("SELECT COUNT(*) FROM person_places").fetchone()[0] == 0


# ── the proximity endpoint ──────────────────────────────────────────────

@pytest.fixture
def client(tmp_path):
    app = create_app(settings(tmp_path))
    store = app.state.brain.store
    gym = store.add_place("Oceanside Gym", "gym", latitude=GYM[0], longitude=GYM[1])
    cafe = store.add_place("Carlsbad Coffee Shop", "cafe", latitude=CAFE[0], longitude=CAFE[1])
    now = datetime.now(timezone.utc)
    with store.tx() as db:
        for name, place, days_ago in [("Tara", gym, 2), ("John", gym, 40), ("John", gym, 33), ("John", gym, 30),
                                      ("Devin", cafe, 1)]:
            row = db.execute("SELECT id FROM people WHERE name = ?", (name,)).fetchone()
            pid = row[0] if row else store.add_person(db, name, None, "friend", 0)
            store.add_edge(db, pid, place, "MET_AT", (now - timedelta(days=days_ago)).isoformat(timespec="seconds"))
    c = TestClient(app, base_url="https://beet.test")
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    c.gym, c.cafe = gym, cafe
    return c


def test_proximity_ranks_people_tied_to_the_area(client):
    res = client.get("/api/proximity", params={"lat": GYM[0], "lng": GYM[1], "radius_km": 1}).json()
    assert [p["name"] for p in res["people"]] == ["Tara", "John"]  # recent beats frequent-but-faded
    assert res["people"][0]["places"][0]["relations"] == ["MET_AT"]
    wide = client.get("/api/proximity", params={"lat": GYM[0], "lng": GYM[1], "radius_km": 10}).json()
    assert {p["name"] for p in wide["people"]} == {"Tara", "John", "Devin"}


def test_proximity_by_place_id_and_validation(client):
    res = client.get("/api/proximity", params={"place_id": client.cafe}).json()
    assert [p["name"] for p in res["people"]] == ["Devin"]
    assert client.get("/api/proximity", params={"place_id": 999}).status_code == 404
    assert client.get("/api/proximity", params={"lat": 95, "lng": 0}).status_code == 422
    assert client.get("/api/proximity", params={"lat": 33}).status_code == 422
    assert client.get("/api/proximity", params={"lat": 33, "lng": -117, "radius_km": 0}).status_code == 422


def test_proximity_requires_the_key(tmp_path):
    c = TestClient(create_app(settings(tmp_path)), base_url="https://beet.test")
    assert c.get("/api/proximity", params={"lat": 33, "lng": -117}).status_code == 401
