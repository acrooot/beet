"""Importing Apple Contacts, pets as pets, and birthdays."""

from __future__ import annotations

import io
import zipfile
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from beet.app import create_app
from beet.brain import Brain
from beet.contacts import apply, parse_vcards, preview
from beet.parse import heuristic_parse
from beet.store import Store

from test_beet import TOKEN, TZ, settings

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="

# What Contacts on a Mac writes (vCard 3.0): grouped labels, folded lines, escapes, 1604 for "no year".
APPLE = f"""BEGIN:VCARD\r
VERSION:3.0\r
PRODID:-//Apple Inc.//macOS 16.0//EN\r
N:Rivera;Maya;;;\r
FN:Maya Rivera\r
NICKNAME:May\r
ORG:Leucadia Clay Studio;\r
TITLE:Founder\r
item1.TEL;type=CELL;type=VOICE;type=pref:(760) 555-0101\r
EMAIL;type=INTERNET;type=HOME;type=pref:maya@example.com\r
item2.ADR;type=HOME;type=pref:;;123 Neptune Ave;Encinitas;CA;92024;United States\r
item2.X-ABADR:us\r
BDAY:1604-04-12\r
NOTE:Loves peach galette. Dog: Miso\\nAllergic to cats\r
item3.X-ABRELATEDNAMES:Pepper\r
item3.X-ABLabel:dog\r
item4.X-ABRELATEDNAMES:Devin Shah\r
item4.X-ABLabel:_$!<Friend>!$_\r
PHOTO;ENCODING=b;TYPE=PNG:{PNG}\r
UID:ABC-123\r
END:VCARD\r
BEGIN:VCARD\r
VERSION:3.0\r
N:;Pranav;;;\r
FN:Pranav\r
item1.ADR;type=HOME:;;;Santa Clara;CA;;United States\r
BDAY:2004-03-09\r
NOTE:Berkeley classmate\\, graduating Spring 2027\r
UID:DEF-456\r
END:VCARD\r
BEGIN:VCARD\r
VERSION:3.0\r
FN:Biscuit (dog)\r
NOTE:Our very good boy\r
END:VCARD\r
"""


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "beet.db")


def test_vcards_are_read_the_way_apple_writes_them():
    maya, pranav, biscuit = parse_vcards(APPLE)
    assert (maya.name, maya.nickname, maya.birthday, maya.uid) == ("Maya Rivera", "May", "--04-12", "ABC-123")
    assert ("phone", "cell", "(760) 555-0101") in maya.fields and ("email", "home", "maya@example.com") in maya.fields
    assert maya.homes[0]["city"] == "Encinitas" and maya.note == "Loves peach galette. Dog: Miso\nAllergic to cats"
    assert sorted(maya.pets) == [("Miso", "dog"), ("Pepper", "dog")]  # a related name and a note, never "cats"
    assert ("related", "friend", "Devin Shah") in maya.fields and maya.photo[0] == "png"
    assert pranav.birthday == "2004-03-09" and pranav.note == "Berkeley classmate, graduating Spring 2027"
    assert (biscuit.name, biscuit.is_pet) == ("Biscuit", "dog")


def test_preview_changes_nothing_and_apply_fills_without_overwriting(store, tmp_path):
    with store.tx() as db:  # someone you already noted, with your own relation
        store.add_person(db, "Maya", "my sister", "family", None)
    store.add_aka(1, "Maya Rivera")
    cards = parse_vcards(APPLE)
    p = preview(store, cards)
    assert (p["new"], p["matched"], p["birthdays"], p["photos"]) == (1, 1, 2, 1)
    assert {x["name"] for x in p["pets"]} == {"Miso", "Pepper", "Biscuit"}
    assert len(store.people()) == 1  # preview touched nothing

    result = apply(store, cards, tmp_path / "photos")
    assert (result["created"], result["updated"]) == (1, 1)
    people = {x["name"]: x for x in store.people()}
    assert set(people) == {"Maya", "Pranav"}  # Biscuit is a pet, not a person
    maya = people["Maya"]
    assert maya["relation"] == "my sister" and maya["circle"] == "family"  # yours wins
    assert maya["birthday"] == "--04-12" and "May" in maya["aka"] and maya["photo"]
    assert {pet["name"] for pet in store.pets(maya["id"])} == {"Miso", "Pepper"}
    assert [pet["name"] for pet in store.pets(None)] == ["Biscuit"]
    kinds = {c["kind"] for c in store.contact_fields(maya["id"])}
    assert {"phone", "email", "address", "note", "related"} <= kinds
    assert people["Pranav"]["imported_from"] == "contacts" and people["Pranav"]["next_review_at"] is None
    towns = {pl["name"] for pl in store.places()}
    assert {"Encinitas, CA", "Santa Clara, CA"} <= towns

    again = apply(store, parse_vcards(APPLE), tmp_path / "photos")  # re-import: no duplicates
    assert again["created"] == 0 and len(store.people()) == 2
    assert len(store.contact_fields(maya["id"])) == len(store.contact_fields(maya["id"]))
    assert len(store.pets(maya["id"])) == 2


def test_import_over_the_api_and_into_the_archive(tmp_path):
    c = TestClient(create_app(settings(tmp_path)), base_url="https://beet.test")
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    body = APPLE.encode()
    assert c.post("/api/import/contacts/preview", content=body).json()["new"] == 2
    assert c.post("/api/import/contacts/preview", content=b"hello").status_code == 415
    res = c.post("/api/import/contacts", content=body).json()
    assert res["created"] == 2 and {p["name"] for p in res["state"]["pets"]} == {"Miso", "Pepper", "Biscuit"}
    maya = next(p for p in res["state"]["people"] if p["name"] == "Maya Rivera")
    page = c.get(f"/api/people/{maya['id']}").json()
    assert {p["name"] for p in page["pets"]} == {"Miso", "Pepper"} and page["birthday"] == "--04-12"
    assert c.post(f"/api/people/{maya['id']}/notes", json={"kind": "pet", "text": "Luna (cat)"}).status_code == 200
    radar = c.get("/api/radar").json()
    assert any(pl["name"] == "Santa Clara, CA" and pl["people"][0]["name"] == "Pranav" for pl in radar["places"])
    z = zipfile.ZipFile(io.BytesIO(c.get("/api/export").content))
    md = z.read("people/maya-rivera.md").decode()
    assert "## Pets" in md and "- Luna (cat)" in md and "**Birthday:** 04-12" in md and "Phone (cell)" in md
    assert "Biscuit (dog)" in z.read("pets.md").decode()
    assert c.post("/api/import/contacts", content=body).json()["created"] == 0


def test_pets_in_notes_are_never_people(tmp_path):
    brain = Brain(Store(tmp_path / "beet.db"), TZ)
    reply = brain.handle("Sunday market with Maya, she is training her puppy, Miso", "web")
    assert [p["name"] for p in brain.store.people()] == ["Maya"]
    assert [(p["name"], p["species"], p["owner"]) for p in brain.store.pets(everyone=True)] == [("Miso", "dog", "Maya")]
    assert any(x["type"] == "pet" for x in reply.extracted)
    brain.handle("Walked my dog Biscuit with Devin", "web")
    assert [p["name"] for p in brain.store.pets(None)] == ["Biscuit"]
    brain.handle("undo", "web")
    assert brain.store.pets(None) == []
    assert heuristic_parse("Hiking with Priya and her dog Pepper", []).people[0].pets[0].name == "Pepper"


def test_birthdays_from_contacts_become_a_nudge(tmp_path):
    brain = Brain(Store(tmp_path / "beet.db"), TZ)
    soon = datetime.now(TZ).date() + timedelta(days=2)
    with brain.store.tx() as db:
        db.execute("INSERT INTO people (name, circle, created_at, birthday, imported_from) VALUES ('Pranav', 'friend', ?, ?, 'contacts')",
                   ("2026-01-01T00:00:00+00:00", f"2004-{soon:%m-%d}"))
    n = brain.nudge()
    assert n and n.line.startswith("Pranav's birthday is") and n.sub == f"Turning {soon.year - 2004}."
    brain.later(n.key)
    assert brain.nudge() is None


def test_a_person_named_just_before_someones_pet_stays_a_person():
    p = heuristic_parse("Met Sofia at Caffe Strada, curly hair, knows Pranav, her dog Mango, send her the studio tour link tomorrow", [])
    [sofia] = p.people
    assert [(x.name, x.species) for x in sofia.pets] == [("Mango", "dog")]
    assert [l.person for l in sofia.links] == ["Pranav"] and sofia.cues == ["curly hair"]
    assert p.follow_ups[0].text == "Send her the studio tour link"


def test_breeds_and_pet_lists_are_pets():
    note = ("I'm going to meet Jim, in Carlsbad, to walk dogs with him. his dogs' names are: "
            "(Kay: regular/party poodle, Juju: toy poodle). they are both 12 years old, and Jim is 66")
    p = heuristic_parse(note, [])
    [jim] = p.people
    assert [(x.name, x.species, x.notes) for x in jim.pets] == [("Kay", "dog", "regular/party poodle"), ("Juju", "dog", "toy poodle")]
    assert jim.cues == []
    assert [x.name for x in heuristic_parse("Coffee with Ana, her cats are Luna and Sol", []).people[0].pets] == ["Luna", "Sol"]
    assert heuristic_parse("Hiked with Raj and Pepper, a golden retriever", []).people[0].pets[0].notes == "golden retriever"


def test_a_misread_person_becomes_a_pet(tmp_path):
    c = TestClient(create_app(settings(tmp_path)), base_url="https://beet.test")
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    # how Beet stored Jim's note before it knew poodles: Kay and Juju as people
    with c.app.state.brain.store.tx() as db:
        mid = db.execute("INSERT INTO moments (raw, summary, occurred_at, source) VALUES ('walk with Jim, Kay and Juju', 'x', '2026-11-28T16:25:06+00:00', 'web')").lastrowid
        ids = [c.app.state.brain.store.add_person(db, n, None, "acquaintance", mid) for n in ("Jim", "Kay", "Juju")]
        db.executemany("INSERT INTO moment_people VALUES (?, ?)", [(mid, i) for i in ids])
    jim, kay, juju = ids
    c.app.state.brain.store.add_fact(juju, "toy poodle")
    assert c.get(f"/api/people/{juju}").json()["companions"][0]["name"] == "Jim"
    res = c.post(f"/api/people/{juju}/pet", json={"owner_id": jim, "species": "Dog"}).json()
    assert [p["name"] for p in res["state"]["people"]] == ["Jim", "Kay"]
    [pet] = res["state"]["pets"]
    assert (pet["name"], pet["species"], pet["owner"], pet["notes"]) == ("Juju", "dog", "Jim", "toy poodle")
    assert len(c.get(f"/api/people/{jim}").json()["timeline"]) == 1  # the moment stays
