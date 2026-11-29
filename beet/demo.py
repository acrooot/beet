"""A sample garden for screenshots and demos (`make demo`). Never touches your real data."""

from __future__ import annotations

from datetime import timedelta, timezone

from .brain import Brain
from .parse import heuristic_parse

PEOPLE = [
    # name, relation, circle, every_n_days, count, days_since_last, place, moments, facts
    ("Maya", "sister", "family", 7, 30, 5, "Encinitas Farmers Market",
     ["Sunday market with Maya", "Maya made her famous peach galette", "Walked the bluffs with Maya",
      "Maya's puppy Miso finally learned to sit", "Helped Maya repaint her kitchen", "Sunset tacos with Maya",
      "Maya talked through the ceramics studio lease", "Farmers market run, Maya bought way too many figs",
      "Maya called after her pottery class, she threw her first bowl", "Movie night at Maya's"],
     ["wants to take a ceramics class", "training her puppy, Miso"]),
    ("Devin", "friend", "friend", 6, 12, 19, "Carlsbad Coffee Shop",
     ["Coffee with Devin at Carlsbad Coffee Shop", "Devin showed me his studio sketches",
      "Devin is nervous about telling his boss", "Devin picked a name for the studio: Halfmoon",
      "Devin sent the logo drafts, the third one is the one"],
     ["leaving his job to start a design studio"]),
    ("Priya", "Devin's friend, product lead at Northwind", "friend", 10, 4, 12, "Carlsbad Coffee Shop",
     ["Bouldering with Priya", "Priya lent me her favorite book on craft",
      "Priya sent her V3 send video", "Priya's team shipped the Northwind redesign"],
     ["just got into bouldering"]),
    ("Tara", "owner of Oceanside Gym", "acquaintance", 0, 1, 3, "Oceanside Gym",
     ["Met Tara after the morning spin class"], ["grew up in Kauai"]),
    ("John", "co-owner of Oceanside Gym", "acquaintance", 0, 1, 3, "Oceanside Gym",
     ["John showed me the new trail running group"], ["into trail running"]),
]


# Real coordinates, so proximity queries work in the demo without calling a geocoder.
PLACES = {
    "Oceanside Gym": ("gym", 33.1959, -117.3795, "Oceanside, CA"),
    "Carlsbad Coffee Shop": ("cafe", 33.1581, -117.3506, "Carlsbad Village, Carlsbad, CA"),
    "Encinitas Farmers Market": ("shop", 33.0461, -117.2930, "Leucadia, Encinitas, CA"),
    "Leucadia": ("area", 33.0645, -117.3014, "Leucadia, Encinitas, CA"),
    "UC Berkeley": ("campus", 37.8719, -122.2585, "Berkeley, CA"),
    "Moffitt Library": ("campus", 37.8726, -122.2608, "UC Berkeley, Berkeley, CA"),
    "Santa Clara, CA": ("area", 37.3541, -121.9552, "Santa Clara, CA"),
}


def seed_demo(brain: Brain) -> None:
    store = brain.store
    if store.people():
        return
    now = brain.now()
    place_ids = {
        name: store.add_place(name, cat, address, lat, lng, f"demo:{name}")
        for name, (cat, lat, lng, address) in PLACES.items()
    }
    today = now.astimezone(timezone.utc).isoformat(timespec="seconds")
    with store.tx() as db:
        for name, relation, circle, every, count, since, place, summaries, facts in PEOPLE:
            pid = None
            for i in range(count):
                when = now - timedelta(days=since + every * (count - 1 - i), hours=i % 5)
                stamp = when.astimezone(timezone.utc).isoformat(timespec="seconds")
                summary = summaries[i % len(summaries)]
                mid = db.execute(
                    "INSERT INTO moments (raw, summary, place, place_id, occurred_at, source) VALUES (?, ?, ?, ?, ?, 'demo')",
                    (summary, summary, place, place_ids[place], stamp),
                ).lastrowid
                if pid is None:
                    pid = store.add_person(db, name, relation, circle, mid)
                db.execute("INSERT INTO moment_people VALUES (?, ?)", (mid, pid))
                store.add_edge(db, pid, place_ids[place], "MET_AT", stamp, mid)
            if name == "Maya":
                store.add_edge(db, pid, place_ids["Leucadia"], "LIVES_IN", today)
            if name == "John":
                store.add_edge(db, pid, place_ids["Oceanside Gym"], "FREQUENTS", today,
                               routine_window='{"days": ["mon", "wed"], "time_of_day": "morning", "start": "06:00", "end": "08:00"}')
            if name == "Tara":
                store.add_edge(db, pid, place_ids["Oceanside Gym"], "WORKED_AT", today,
                               routine_window='{"days": ["mon", "tue", "wed", "thu", "fri"], "time_of_day": "morning", "start": "05:00", "end": "10:00"}')
            for fact in facts:
                db.execute(
                    "INSERT INTO facts (person_id, text, created_at) VALUES (?, ?, ?)",
                    (pid, fact, now.isoformat(timespec="seconds")),
                )
            if name == "Maya":
                db.execute(
                    "INSERT INTO follow_ups (person_id, text, due, created_at) VALUES (?, ?, ?, ?)",
                    (pid, "Maya's birthday", (now + timedelta(days=2)).date().isoformat(), now.isoformat()),
                )
            if name == "Devin":
                db.execute(
                    "INSERT INTO follow_ups (person_id, text, created_at) VALUES (?, ?, ?)",
                    (pid, "Ask Devin how the studio launch went", now.isoformat()),
                )

    # Identity anchors, people who know people, and a few names ready for recall.
    anchors = {
        "Tara": ("TAH-rah", "rhymes with far-ah; red beanie at the front desk", ["red beanie", "big laugh"]),
        "John": (None, "John from the gym, always in trail shoes", ["tall", "trail shoes"]),
        "Priya": ("PREE-yah", None, ["curly hair"]),
    }
    ids = {p["name"]: p["id"] for p in store.people()}
    for name, (phonetic, hook, cues) in anchors.items():
        store.update_person(ids[name], phonetic=phonetic or "", hook=hook or "")
        for cue in cues:
            store.add_fact(ids[name], cue, "cue")
    with store.tx() as db:
        store.add_link(db, ids["Priya"], ids["Devin"], "introduced_by")
        store.add_link(db, ids["Tara"], ids["John"], "collaborates_with")
        store.add_link(db, ids["Devin"], ids["Maya"], "knows")
    note = "Met Jordan at Mantra Sukha Tea Lounge on Oak Ave, tall, studies robotics, knows Priya, grab matcha next week."
    brain._log(note, heuristic_parse(note, store.people(), [], now), "demo")
    store.add_fact(ids["Maya"], "opening a ceramics studio in the spring", "arc")
    due = (now - timedelta(hours=1)).astimezone(timezone.utc).isoformat(timespec="seconds")
    with store.tx() as db:
        db.execute("UPDATE people SET next_review_at = ? WHERE name IN ('Tara', 'John', 'Priya', 'Jordan')", (due,))

    # Pets have their own place; birthdays come from contacts or from you.
    with store.tx() as db:
        store.add_pet(db, ids["Maya"], "Miso", "dog", "in puppy training")
        store.add_pet(db, ids["Tara"], "Kona", "dog")
        store.add_pet(db, None, "Biscuit", "dog", "a very good boy")
    store.update_person(ids["Devin"], birthday=f"1999-{(now + timedelta(days=9)):%m-%d}")

    # Pranav, who's building Beet too.
    with store.tx() as db:
        stamp = (now - timedelta(days=1, hours=3)).astimezone(timezone.utc).isoformat(timespec="seconds")
        mid = db.execute(
            "INSERT INTO moments (raw, summary, place, place_id, occurred_at, source) VALUES (?, ?, ?, ?, ?, 'demo')",
            ("Late night at Moffitt with Pranav sketching Beet", "Late night at Moffitt with Pranav sketching Beet",
             "Moffitt Library", place_ids["Moffitt Library"], stamp),
        ).lastrowid
        pranav = store.add_person(db, "Pranav", "Berkeley classmate, building Beet", "friend", mid)
        db.execute("INSERT INTO moment_people VALUES (?, ?)", (mid, pranav))
        store.add_edge(db, pranav, place_ids["Moffitt Library"], "MET_AT", stamp, mid)
        store.add_edge(db, pranav, place_ids["UC Berkeley"], "FREQUENTS", today)
        store.add_edge(db, pranav, place_ids["Santa Clara, CA"], "LIVES_IN", today, notes="family home")
        store.add_fact(pranav, "graduating Spring 2027", "arc", mid, db=db)
        store.add_link(db, ids["Priya"], pranav, "knows")
