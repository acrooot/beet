from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from beet.app import create_app, twilio_signature
from beet.brain import Brain, rhythm_days, stage
from beet.config import Settings
from beet.parse import FollowUp, Parsed, PersonMention, Unavailable, heuristic_parse
from beet.store import Store

TZ = ZoneInfo("America/Los_Angeles")
TOKEN = "test-token"
TWILIO = "twilio-secret"
OWNER = "+17605550100"


def settings(tmp_path, **overrides) -> Settings:
    base = dict(
        data_dir=tmp_path, token=TOKEN, ai_enabled=False, model="claude-opus-5-5",
        twilio_auth_token=TWILIO, owner_phones=frozenset({OWNER}), sms_number=None,
        tz=TZ, host="127.0.0.1", port=8000, demo=False, hosted=False, geocoder="off",
    )
    return Settings(**{**base, **overrides})


class FakeReader:
    """Stands in for Claude: returns a canned parse, or raises Unavailable."""

    def __init__(self, parsed: Parsed | None = None):
        self.parsed = parsed

    def parse(self, text, known, today):
        if self.parsed is None:
            raise Unavailable
        return self.parsed

    def answer(self, question, notes):
        return f"From notes: {notes.splitlines()[0]}"


@pytest.fixture
def brain(tmp_path):
    return Brain(Store(tmp_path / "beet.db"), TZ)


# ── parsing ─────────────────────────────────────────────────────────────

def test_heuristic_finds_name_place_and_role():
    p = heuristic_parse("Met Sarah, the head coach at Oceanside Gym. Training for a marathon.", known=[])
    assert [m.name for m in p.people] == ["Sarah"]
    assert p.place == "Oceanside Gym"
    assert p.people[0].relation == "coach at Oceanside Gym"
    assert p.intent == "log"


def test_heuristic_matches_known_people_in_lowercase_texts():
    p = heuristic_parse("coffee w devin, he's starting a studio", known=[{"name": "Devin", "relation": None}])
    assert [m.name for m in p.people] == ["Devin"]


def test_heuristic_ignores_months_and_named_things():
    p = heuristic_parse("Bumped into Tara at Oceanside Gym, she's running the Carlsbad half in March", known=[])
    assert [m.name for m in p.people] == ["Tara"]
    assert p.place == "Oceanside Gym"


def test_heuristic_reads_a_real_first_note():
    note = ("I met with my friends Joseph, EJ, and Mateo. We played tennis together! Joseph goes to ASU, "
            "I picked him up on the way to Tennis and we drove there together.")
    p = heuristic_parse(note, known=[])
    assert [m.name for m in p.people] == ["Joseph", "EJ", "Mateo"]  # initials count; a sport doesn't
    assert {m.circle for m in p.people} == {"friend"}
    joseph = p.people[0]
    assert [(link.place, link.relation_type) for link in joseph.places] == [("ASU", "FREQUENTS")]
    assert p.summary == note  # the whole note, not a truncated one


def test_heuristic_detects_questions():
    assert heuristic_parse("what's new with Devin?", known=[]).intent == "ask"
    assert heuristic_parse("remind me about Tara", known=[]).intent == "ask"


# ── logging, undo, forgetting ───────────────────────────────────────────

def test_log_creates_person_and_moment_then_undo_removes_both(brain):
    reply = brain.handle("Met Sarah, the head coach at Oceanside Gym", "web")
    assert "Sarah" in reply.text and reply.moment_id
    assert [p["name"] for p in brain.store.people()] == ["Sarah"]

    brain.handle("undo", "sms")
    assert brain.store.people() == [] and brain.store.moments() == []


def test_second_moment_grows_the_same_person(brain):
    brain.handle("Coffee with Devin at Carlsbad Coffee Shop", "web")
    brain.handle("coffee w devin again", "sms")
    people = brain.store.people()
    assert len(people) == 1 and people[0]["moments"] == 2


def test_claude_parse_stores_facts_and_follow_ups(tmp_path):
    parsed = Parsed(
        intent="log",
        people=[PersonMention(name="Maya", relation="sister", circle="family", facts=["wants to take a ceramics class"])],
        place="Encinitas Farmers Market",
        summary="Sunday market with Maya",
        follow_ups=[FollowUp(person="Maya", text="Maya's birthday", due=(date.today() + timedelta(days=2)).isoformat())],
    )
    brain = Brain(Store(tmp_path / "b.db"), TZ, FakeReader(parsed))
    reply = brain.handle("market w maya, her bday is in 2 days, wants to do ceramics", "sms")

    maya = brain.store.find_person("maya")
    assert maya["circle"] == "family"
    assert [f["text"] for f in brain.store.facts(maya["id"])] == ["wants to take a ceramics class"]
    assert "ceramics" in reply.text and "birthday" in reply.text


def test_falls_back_to_heuristics_when_claude_is_unavailable(tmp_path):
    brain = Brain(Store(tmp_path / "b.db"), TZ, FakeReader(None))
    brain.handle("Lunch with Priya at Northwind", "web")
    assert brain.store.find_person("Priya")


def test_forget_erases_person_and_their_solo_moments_but_keeps_shared_ones(brain):
    brain.handle("Coffee with Devin", "web")
    brain.handle("Dinner with Devin and Maya", "web")
    devin = brain.store.find_person("Devin")
    brain.store.forget_person(devin["id"])
    summaries = [m["summary"] for m in brain.store.moments()]
    assert summaries == ["Dinner with Devin and Maya"]
    assert brain.store.find_person("Devin") is None


# ── nudges ──────────────────────────────────────────────────────────────

def test_upcoming_follow_up_becomes_the_nudge_and_done_clears_it(brain):
    brain.handle("Coffee with Maya", "web")
    maya = brain.store.find_person("Maya")
    with brain.store.tx() as db:
        db.execute(
            "INSERT INTO follow_ups (person_id, text, due, created_at) VALUES (?, ?, ?, ?)",
            (maya["id"], "Maya's birthday", (brain.now().date() + timedelta(days=1)).isoformat(), "x"),
        )
    n = brain.nudge()
    assert n.line == "Maya's birthday is tomorrow."
    brain.complete(n.key)
    assert brain.nudge() is None


def test_rhythm_nudge_for_close_people_and_later_snoozes_it(brain):
    now = datetime.now(timezone.utc)
    with brain.store.tx() as db:
        first = None
        for days in (40, 33, 26):  # weekly, then nothing for 26 days
            mid = db.execute(
                "INSERT INTO moments (raw, summary, occurred_at, source) VALUES ('x', 'Coffee', ?, 'web')",
                ((now - timedelta(days=days)).isoformat(),),
            ).lastrowid
            first = first or brain.store.add_person(db, "Devin", "roommate", "close", mid)
            db.execute("INSERT INTO moment_people VALUES (?, ?)", (mid, first))
    n = brain.nudge()
    assert "Devin" in n.line and n.sub == "You usually see each other every 7 days."
    brain.later(n.key)
    assert brain.nudge() is None


def test_rhythm_needs_a_pattern():
    assert rhythm_days(["2026-01-01T00:00:00+00:00", "2026-01-08T00:00:00+00:00"]) is None
    assert stage(1, "acquaintance")[0] == "🌱" and stage(30, "family")[0] == "🌸"


# ── HTTP: auth, API, SMS ────────────────────────────────────────────────

@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(settings(tmp_path)), base_url="https://beet.test")


def test_api_requires_the_key(client):
    assert client.get("/api/state").status_code == 401
    assert client.post("/api/login", json={"token": "nope"}).status_code == 401
    assert client.post("/api/login", json={"token": TOKEN}).status_code == 200
    assert client.get("/api/state").status_code == 200  # cookie set


def test_the_demo_opens_without_a_key(tmp_path):
    demo = TestClient(create_app(settings(tmp_path, demo=True)), base_url="https://beet.test")
    assert demo.get("/api/state").status_code == 200
    assert demo.get("/api/state").json()["channels"]["demo"] is True


def test_shortcut_can_log_with_a_bearer_token(client):
    res = client.post("/api/log", json={"text": "Met Tara at Oceanside Gym", "source": "shortcut"},
                      headers={"Authorization": f"Bearer {TOKEN}"})
    assert res.status_code == 200 and "Tara" in res.json()["reply"]


def _sms(client, body, sender=OWNER, secret=TWILIO):
    params = {"From": sender, "Body": body, "To": "+17605559999"}
    sig = twilio_signature(secret, "https://beet.test/sms", params)
    return client.post("/sms", data=params, headers={"X-Twilio-Signature": sig})


def test_sms_from_owner_is_remembered_and_answered(client):
    res = _sms(client, "coffee with Devin at Carlsbad Coffee Shop")
    assert res.status_code == 200
    assert "<Message>" in res.text and "Devin" in res.text


def test_sms_with_bad_signature_is_rejected(client):
    assert _sms(client, "hi", secret="wrong").status_code == 403


def test_sms_from_a_stranger_is_ignored(client):
    res = _sms(client, "Met Eve", sender="+15555550123")
    assert res.status_code == 200 and "<Message>" not in res.text
    client.post("/api/login", json={"token": TOKEN})
    assert client.get("/api/state").json()["people"] == []
