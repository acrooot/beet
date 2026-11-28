"""Lifelong memory: capture, name-lock recall, the place radar, the web, and the archive."""

from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from beet import recall
from beet.app import create_app
from beet.parse import heuristic_parse
from beet.radar import active
from beet.store import Store

from test_beet import TOKEN, TZ, brain, settings  # noqa: F401 — fixture

NOW = datetime(2026, 11, 28, 9, 0, tzinfo=TZ)
JORDAN = "Met Jordan at Mantra Sukha Tea Lounge on Oak Ave, tall, studies robotics, knows Pranav, grab matcha next week."


# ── capture ─────────────────────────────────────────────────────────────

def test_a_brain_dump_becomes_person_place_cue_fact_edge_and_thread():
    p = heuristic_parse(JORDAN, [], [], NOW)
    [jordan] = p.people  # Pranav is someone Jordan knows, not someone who was there
    assert jordan.name == "Jordan" and p.place == "Mantra Sukha Tea Lounge"
    assert jordan.cues == ["tall"] and jordan.facts == ["studies robotics"]
    assert [(l.person, l.kind) for l in jordan.links] == [("Pranav", "knows")]
    assert [(f.text, f.due, f.kind) for f in p.follow_ups] == [("Grab matcha next week", "2026-12-05", "ask")]


def test_shifts_become_time_windows():
    p = heuristic_parse("Tara works the front desk at Oceanside Gym Mon-Fri 5-10am, red beanie", [], [], NOW)
    [tara] = p.people
    [tie] = tara.places
    assert (tie.place, tie.relation_type) == ("Oceanside Gym", "WORKED_AT")
    assert tie.routine.days == ["mon", "tue", "wed", "thu", "fri"] and (tie.routine.start, tie.routine.end) == ("05:00", "10:00")
    assert tara.cues == ["red beanie"]


def test_titles_shared_are_threads_not_people():
    p = heuristic_parse("Priya lent me Range by David Epstein, Devin introduced us", [], [], NOW)
    assert [x.name for x in p.people] == ["Priya"]
    assert p.people[0].links[0].person == "Devin" and p.people[0].links[0].kind == "introduced_by"
    assert p.follow_ups[0].kind == "shared"


def test_logging_stores_everything_and_returns_pills(brain):
    reply = brain.handle(JORDAN, "web")
    kinds = [x["type"] for x in reply.extracted]
    assert kinds[:2] == ["person", "place"] and {"cue", "fact", "link", "thread"} <= set(kinds)
    people = {p["name"]: p for p in brain.store.people()}
    assert set(people) == {"Jordan", "Pranav"} and people["Pranav"]["moments"] == 0
    assert [l["kind"] for l in brain.store.links(people["Jordan"]["id"])] == ["knows"]
    assert {f["kind"] for f in brain.store.facts(people["Jordan"]["id"])} == {"cue", "fact"}
    brain.handle("undo", "web")  # undo takes it all back, Pranav included
    assert brain.store.people() == []


# ── recall ──────────────────────────────────────────────────────────────

def test_new_names_climb_the_ladder_then_grow_by_ease():
    ease, interval, reps = 2.5, 0.0, 0
    steps = []
    for _ in range(4):
        ease, interval, reps = recall.schedule(ease, interval, reps, "instant")
        steps.append(interval)
    assert steps[:2] == [3.0, 7.0] and steps[2] > 7 and steps[3] > steps[2]
    assert recall.schedule(2.5, 30, 5, "blank")[1:] == (1.0, 0)
    assert recall.schedule(2.5, 30, 5, "slow")[1] == 3.0


def test_the_drill_hides_the_name_and_new_people_come_first(brain):
    brain.handle("Coffee with Devin at Lofty", "web")
    brain.handle(JORDAN, "web")
    later = datetime.now(timezone.utc) + timedelta(days=1, minutes=1)
    cards = recall.drill(brain.store, later)
    jordan = next(c for c in cards if c["reveal"]["name"] == "Jordan")
    prompt = json.dumps(jordan["prompt"])
    assert "Jordan" not in prompt and "____" in prompt
    assert jordan["prompt"]["met_at"] == "Mantra Sukha Tea Lounge" and jordan["prompt"]["cues"] == ["tall"]
    assert jordan["prompt"]["mutual"] == ["Pranav"]
    recall.grade(brain.store, jordan["id"], "instant", later)
    assert jordan["id"] not in recall.due(brain.store, later)
    assert jordan["id"] in recall.due(brain.store, later + timedelta(days=3, minutes=1))


def test_nothing_is_due_the_moment_you_meet_someone(brain):
    brain.handle("Coffee with Devin", "web")
    assert recall.due(brain.store) == []


# ── radar ───────────────────────────────────────────────────────────────

def test_windows_open_and_close():
    shift = {"days": ["mon", "tue", "wed", "thu", "fri"], "time_of_day": "morning", "start": "05:00", "end": "10:00"}
    friday_9am = datetime(2026, 11, 27, 9, 0, tzinfo=TZ)
    assert active(shift, friday_9am)
    assert not active(shift, friday_9am.replace(hour=11)) and not active(shift, NOW)  # Saturday
    assert active({"days": [], "time_of_day": "evening"}, friday_9am.replace(hour=19))


# ── API, archive, migration ─────────────────────────────────────────────

@pytest.fixture
def client(tmp_path):
    c = TestClient(create_app(settings(tmp_path)), base_url="https://beet.test")
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    return c


def test_editing_a_person_and_removing_a_misread_pill(client):
    res = client.post("/api/log", json={"text": JORDAN}).json()
    pid = res["extracted"][0]["id"]
    cue = next(x for x in res["extracted"] if x["type"] == "cue")
    assert client.patch(f"/api/people/{pid}", json={"phonetic": "JOR-dun", "hook": "Jordan like the river"}).status_code == 200
    assert client.delete(f"/api/cue/{cue['id']}").json() == {"ok": True}
    client.post(f"/api/people/{pid}/notes", json={"kind": "arc", "text": "building a robot arm"})
    person = client.get(f"/api/people/{pid}").json()
    assert person["phonetic"] == "JOR-dun" and person["cues"] == []
    assert [f["text"] for f in person["facts"]] == ["building a robot arm", "studies robotics"]
    assert person["links"][0]["other"] == "Pranav"


def test_a_misheard_person_can_be_taken_off_the_moment(client):
    res = client.post("/api/log", json={"text": "Coffee with Sam and Lofty"}).json()
    lofty = next(x for x in res["extracted"] if x["label"] == "Lofty")
    state = client.delete(f"/api/moments/{res['moment_id']}/people/{lofty['id']}").json()
    assert [p["name"] for p in state["people"]] == ["Sam"]


def test_photos_are_stored_privately_and_replaced(client, tmp_path):
    pid = client.post("/api/log", json={"text": "Coffee with Sam"}).json()["person_ids"][0]
    png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    assert client.post(f"/api/people/{pid}/photo", json={"data": png}).status_code == 200
    assert client.post(f"/api/people/{pid}/photo", json={"data": png}).status_code == 200
    assert len(list((tmp_path / "photos").iterdir())) == 1  # the old one is gone
    assert client.get(f"/api/people/{pid}/photo").headers["content-type"] == "image/png"
    assert TestClient(client.app, base_url="https://beet.test").get(f"/api/people/{pid}/photo").status_code == 401
    assert client.post(f"/api/people/{pid}/photo", json={"data": "data:text/html;base64,PGI+"}).status_code == 415


def test_radar_and_graph(client):
    client.post("/api/log", json={"text": "Tara works the front desk at Oceanside Gym Mon-Fri 5-10am, red beanie"})
    client.post("/api/log", json={"text": "Spin class with Tara and John at Oceanside Gym"})
    radar = client.get("/api/radar", params={"at": "2026-11-27T09:00:00-08:00"}).json()
    gym = radar["places"][0]
    assert gym["name"] == "Oceanside Gym" and gym["active"] == 1
    tara = gym["people"][0]
    assert tara["name"] == "Tara" and tara["active"] and tara["cue"] == "red beanie" and tara["last"]["summary"]
    graph = client.get("/api/graph").json()
    kinds = {e["kind"] for e in graph["edges"]}
    assert {"together", "place"} <= kinds and any(n["kind"] == "place" for n in graph["nodes"])


def test_export_is_a_readable_archive(client):
    client.post("/api/log", json={"text": JORDAN})
    res = client.get("/api/export")
    assert res.headers["content-type"] == "application/zip" and "beet-archive-" in res.headers["content-disposition"]
    z = zipfile.ZipFile(io.BytesIO(res.content))
    assert {"README.md", "archive.json", "people/jordan.md", "people/pranav.md"} <= set(z.namelist())
    snap = json.loads(z.read("archive.json"))
    assert snap["format"] == "beet-archive" and len(snap["people"]) == 2 and snap["person_links"]
    md = z.read("people/jordan.md").decode()
    for line in ("# Jordan", "## How to recognize them", "- tall", "- studies robotics",
                 "Jordan knows Pranav", "Next time: Grab matcha next week", "Met at Mantra Sukha Tea Lounge"):
        assert line in md


def test_a_v2_database_upgrades_without_losing_anyone(tmp_path):
    path = tmp_path / "beet.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL, relation TEXT,
            circle TEXT NOT NULL DEFAULT 'acquaintance', origin_moment_id INTEGER, created_at TEXT NOT NULL);
        CREATE TABLE moments (id INTEGER PRIMARY KEY, raw TEXT NOT NULL, summary TEXT NOT NULL, place TEXT,
            occurred_at TEXT NOT NULL, source TEXT NOT NULL);
        CREATE TABLE facts (id INTEGER PRIMARY KEY, person_id INTEGER NOT NULL, moment_id INTEGER,
            text TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE follow_ups (id INTEGER PRIMARY KEY, person_id INTEGER NOT NULL, moment_id INTEGER,
            text TEXT NOT NULL, due TEXT, done INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
        INSERT INTO people VALUES (1, 'Tara', NULL, 'friend', NULL, '2026-01-01T00:00:00+00:00');
        INSERT INTO facts VALUES (1, 1, NULL, 'grew up in Kauai', '2026-01-01T00:00:00+00:00');
        PRAGMA user_version = 2;
    """)
    db.close()
    store = Store(path)
    [tara] = store.people()
    assert tara["name"] == "Tara" and tara["aka"] == "" and tara["recall_strength"] == 2.5
    assert tara["next_review_at"] == "2026-01-01T00:00:00+00:00"  # joins the recall rotation
    assert store.facts(1)[0]["kind"] == "fact"
    assert recall.due(store) == [1]


def test_rules_fill_in_what_a_small_model_leaves_out():
    from beet.parse import LITE_PROMPT, LITE_SCHEMA, Parsed, PersonMention, PlaceLink, Routine, enrich, ground
    assert "- cues:" not in LITE_PROMPT and "cues" not in LITE_SCHEMA["properties"]["people"]["items"]["properties"]
    note = "Tara works at Oceanside Gym Mon-Fri 5-10am, red beanie, knows John, lend her my foam roller"
    model = Parsed(intent="log", place=None, summary="", follow_ups=[], people=[PersonMention(
        name="Tara", relation=None, circle="acquaintance", facts=[],
        places=[PlaceLink(place="Oceanside Gym", category="gym", relation_type="WORKED_AT",
                          routine=Routine(days=["mon", "tue", "wed", "thu", "fri"], time_of_day="morning"), notes=None)])])
    [tara] = ground(enrich(model, note, NOW), note).people
    assert tara.cues == ["red beanie"] and [(l.person, l.kind) for l in tara.links] == [("John", "knows")]
    assert (tara.places[0].routine.start, tara.places[0].routine.end) == ("05:00", "10:00")
    assert enrich(model, note, NOW).follow_ups[0].text == "Lend her my foam roller"
