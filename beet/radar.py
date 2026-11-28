"""Seeing your people by place and hour, and as a web.

`places_index` answers "who might I see here, now?": every place with the people tied to it,
their windows ("Mon–Fri 05:00–10:00"), a cue to recognize them by, and the last thing you
talked about, so you have it before you walk through the door.

`graph` is the web: people, the places that gather them, and the edges between (who knows
whom, who you saw together, who's tied to where).
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime

from .store import Store

PART_OF_DAY = {"morning": (5, 12), "afternoon": (12, 17), "evening": (17, 21), "night": (21, 29)}
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def active(routine: dict | None, at: datetime) -> bool:
    """Is a window open at this local time? Days, hours or part of day, whichever it gives."""
    if not routine:
        return False
    days = routine.get("days") or []
    if days and WEEKDAYS[at.weekday()] not in days:
        return False
    minutes = at.hour * 60 + at.minute
    if routine.get("start") and routine.get("end"):
        s = int(routine["start"][:2]) * 60 + int(routine["start"][3:5])
        e = int(routine["end"][:2]) * 60 + int(routine["end"][3:5])
        return s <= minutes < e if s < e else minutes >= s or minutes < e
    if tod := routine.get("time_of_day"):
        a, b = PART_OF_DAY[tod]
        h = at.hour if at.hour >= 5 else at.hour + 24
        return a <= h < b
    return bool(days)


def part_of_day(at: datetime) -> str:
    h = at.hour if at.hour >= 5 else at.hour + 24
    return next(k for k, (a, b) in PART_OF_DAY.items() if a <= h < b)


def places_index(store: Store, at: datetime) -> dict:
    with store.tx() as db:
        edges = [dict(r) for r in db.execute(
            """SELECT e.person_id, e.place_id, e.relation_type, e.routine_window, e.occurred_at,
                      p.name, p.circle, p.photo, p.hook, p.relation
               FROM person_places e JOIN people p ON p.id = e.person_id ORDER BY e.occurred_at DESC""")]
        cues = {}
        for r in db.execute("SELECT person_id, text FROM facts WHERE kind = 'cue' ORDER BY id DESC"):
            cues.setdefault(r[0], r[1])
        # The last thing you noted with each person, and at each place.
        last_with = {}
        for r in db.execute(
            """SELECT mp.person_id, m.summary, m.occurred_at, m.place_id FROM moments m
               JOIN moment_people mp ON mp.moment_id = m.id ORDER BY m.occurred_at DESC"""):
            last_with.setdefault(r[0], {"summary": r[1], "at": r[2]})
            last_with.setdefault((r[0], r[3]), {"summary": r[1], "at": r[2]})
        places = {r["id"]: dict(r) for r in db.execute("SELECT * FROM places")}

    grouped: dict[int, dict[int, dict]] = defaultdict(dict)
    for e in edges:
        person = grouped[e["place_id"]].setdefault(e["person_id"], {
            "id": e["person_id"], "name": e["name"], "circle": e["circle"], "has_photo": bool(e["photo"]),
            "hook": e["hook"], "relation": e["relation"], "cue": cues.get(e["person_id"]),
            "relations": [], "windows": [], "active": False, "times": 0, "last_at": e["occurred_at"],
        })
        if e["relation_type"] not in person["relations"]:
            person["relations"].append(e["relation_type"])
        if e["relation_type"] == "MET_AT":
            person["times"] += 1
        if e["routine_window"]:
            routine = json.loads(e["routine_window"])
            if routine not in person["windows"]:
                person["windows"].append(routine)
                person["active"] = person["active"] or active(routine, at)

    out = []
    for place_id, people in grouped.items():
        if place_id not in places:
            continue
        rows = list(people.values())
        for p in rows:
            p["last"] = last_with.get((p["id"], place_id)) or last_with.get(p["id"])
        rows.sort(key=lambda p: (not p["active"], -p["times"], p["name"].lower()))
        place = places[place_id]
        out.append({
            "id": place_id, "name": place["name"], "category": place["category"],
            "address": place["formatted_address"], "people": rows,
            "latitude": place["latitude"], "longitude": place["longitude"],
            "active": sum(p["active"] for p in rows), "last_at": max(p["last_at"] for p in rows),
        })
    out.sort(key=lambda p: (-p["active"], -len(p["people"])))
    return {"now": at.isoformat(timespec="minutes"), "part_of_day": part_of_day(at),
            "weekday": WEEKDAYS[at.weekday()], "places": out}


def graph(store: Store) -> dict:
    with store.tx() as db:
        people = [dict(r) for r in db.execute(
            """SELECT p.id, p.name, p.circle, p.photo IS NOT NULL AS has_photo, COUNT(mp.moment_id) AS moments
               FROM people p LEFT JOIN moment_people mp ON mp.person_id = p.id GROUP BY p.id""")]
        links = [dict(r) for r in db.execute("SELECT from_id, to_id, kind FROM person_links")]
        together = [dict(r) for r in db.execute(
            """SELECT a.person_id AS a, b.person_id AS b, COUNT(*) AS n FROM moment_people a
               JOIN moment_people b ON a.moment_id = b.moment_id AND a.person_id < b.person_id
               GROUP BY a.person_id, b.person_id""")]
        ties = [dict(r) for r in db.execute(
            """SELECT person_id, place_id, relation_type, COUNT(*) AS n FROM person_places
               GROUP BY person_id, place_id, relation_type""")]
        places = {r["id"]: dict(r) for r in db.execute("SELECT id, name, category FROM places")}

    # A place is worth drawing when it gathers people or holds a standing tie.
    gathering = defaultdict(set)
    for t in ties:
        gathering[t["place_id"]].add(t["person_id"])
    shown = {pid for pid, who in gathering.items()
             if len(who) > 1 or any(t["place_id"] == pid and t["relation_type"] != "MET_AT" for t in ties)}

    nodes = [{"id": f"p{p['id']}", "kind": "person", "ref": p["id"], "label": p["name"], "circle": p["circle"],
              "weight": p["moments"], "has_photo": bool(p["has_photo"])} for p in people]
    nodes += [{"id": f"l{pid}", "kind": "place", "ref": pid, "label": places[pid]["name"],
               "category": places[pid]["category"], "weight": len(gathering[pid])} for pid in shown if pid in places]
    edges = [{"source": f"p{l['from_id']}", "target": f"p{l['to_id']}", "kind": l["kind"]} for l in links]
    edges += [{"source": f"p{t['a']}", "target": f"p{t['b']}", "kind": "together", "weight": t["n"]} for t in together]
    seen = set()
    for t in ties:
        key = (t["person_id"], t["place_id"])
        if t["place_id"] in shown and key not in seen:
            seen.add(key)
            edges.append({"source": f"p{t['person_id']}", "target": f"l{t['place_id']}", "kind": "place",
                          "relation": t["relation_type"]})
    return {"nodes": nodes, "edges": edges}
