"""The life archive: everything Beet knows, in files you can read without Beet.

`archive.json` holds every table, row for row, so another tool (or a future Beet) can rebuild
the garden exactly. `people/<name>.md` is one dossier per person, written for a human: who they
are, how to say their name, where you see them, who they know, and every moment you noted.
Photos ride along in `photos/`. Nothing here depends on Beet still existing.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from .store import SCHEMA_VERSION, Store, akas

TABLES = ("people", "moments", "moment_people", "facts", "follow_ups", "places", "person_places", "person_links",
          "contact_fields", "pets")
VERB = {"MET_AT": "Met at", "LIVES_IN": "Lives in", "FREQUENTS": "Often at", "WORKED_AT": "Works at"}
LINK = {"knows": "knows", "introduced_by": "was introduced by", "collaborates_with": "works with"}
THREAD = {"ask": "Next time", "shared": "Shared", "favor": "Favor"}
DAYS = {"mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu", "fri": "Fri", "sat": "Sat", "sun": "Sun"}


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "someone"


def window_text(routine: dict | None) -> str:
    """{"days": ["mon"…"fri"], "start": "05:00", "end": "10:00"} → "Mon–Fri 05:00–10:00"."""
    if not routine:
        return ""
    days = routine.get("days") or []
    order = list(DAYS)
    idx = [order.index(d) for d in days if d in order]
    if len(idx) > 2 and idx == list(range(idx[0], idx[-1] + 1)):
        day_text = f"{DAYS[order[idx[0]]]}–{DAYS[order[idx[-1]]]}"
    else:
        day_text = ", ".join(DAYS[d] for d in days if d in DAYS)
    hours = f"{routine['start']}–{routine['end']}" if routine.get("start") and routine.get("end") else ""
    tod = "" if hours else (f"{routine['time_of_day']}s" if routine.get("time_of_day") else "")
    return " ".join(x for x in (day_text, hours or tod) if x)


def snapshot(store: Store) -> dict:
    with store.tx() as db:
        data = {t: [dict(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in TABLES}
    return {
        "format": "beet-archive",
        "schema_version": SCHEMA_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **data,
    }


def dossier(snap: dict, person: dict) -> str:
    pid = person["id"]
    places = {p["id"]: p for p in snap["places"]}
    people = {p["id"]: p for p in snap["people"]}
    moment_ids = {mp["moment_id"] for mp in snap["moment_people"] if mp["person_id"] == pid}
    moments = sorted((m for m in snap["moments"] if m["id"] in moment_ids), key=lambda m: m["occurred_at"], reverse=True)
    facts = [f for f in snap["facts"] if f["person_id"] == pid]
    threads = [f for f in snap["follow_ups"] if f["person_id"] == pid and not f["done"]]
    ties = [e for e in snap["person_places"] if e["person_id"] == pid]
    links = [l for l in snap["person_links"] if pid in (l["from_id"], l["to_id"])]
    pets = [p for p in snap["pets"] if p["owner_id"] == pid]
    contact = [c for c in snap["contact_fields"] if c["person_id"] == pid]

    out = [f"# {person['name']}", ""]
    meta = []
    if names := akas(person.get("aka")):
        meta.append(f"**Also called:** {', '.join(names)}")
    if person.get("phonetic"):
        meta.append(f"**Say it:** {person['phonetic']}")
    if person.get("hook"):
        meta.append(f"**Memory hook:** {person['hook']}")
    if person.get("relation"):
        meta.append(f"**Who they are:** {person['relation']}")
    meta.append(f"**Circle:** {person['circle']}")
    if person.get("birthday"):
        meta.append(f"**Birthday:** {person['birthday'].removeprefix('--')}")
    if person.get("how_met"):
        meta.append(f"**How you met:** {person['how_met']}")
    elif moments:
        meta.append(f"**First noted:** {moments[-1]['occurred_at'][:10]} — {moments[-1]['summary']}")
    if person.get("photo"):
        meta.append(f"![{person['name']}](../photos/{person['photo']})")
    out += [line + "  " for line in meta] + [""]

    def section(title: str, lines: list[str]) -> None:
        if lines:
            out.extend([f"## {title}", "", *[f"- {line}" for line in lines], ""])

    section("How to recognize them", [f["text"] for f in facts if f["kind"] == "cue"])
    section("What matters to them", [f["text"] for f in facts if f["kind"] != "cue"])
    section("Pets", [f"{p['name']}" + (f" ({p['species']})" if p.get("species") else "") + (f" — {p['notes']}" if p.get("notes") else "")
                     for p in pets])
    standing = {}
    for e in ties:  # one line per place and relation, encounters counted
        key = (e["place_id"], e["relation_type"])
        standing.setdefault(key, []).append(e)
    section("Where", [
        f"{VERB[rel]} {places[place]['name']}"
        + (f" ({len(es)}×)" if rel == "MET_AT" and len(es) > 1 else "")
        + (f" · {window_text(json.loads(es[-1]['routine_window']))}" if es[-1].get("routine_window") else "")
        for (place, rel), es in standing.items() if place in places
    ])
    section("People they know", [
        f"{person['name']} {LINK[l['kind']]} {people[l['to_id']]['name']}" if l["from_id"] == pid
        else f"{people[l['from_id']]['name']} {LINK[l['kind']]} {person['name']}"
        for l in links if l["from_id"] in people and l["to_id"] in people
    ])
    section("Threads", [f"{THREAD.get(t.get('kind') or 'ask', 'Next time')}: {t['text']}" + (f" (by {t['due']})" if t["due"] else "")
                        for t in threads])
    section("From your contacts", [
        f"{c['kind'].title()}{' (' + c['label'] + ')' if c.get('label') else ''}: {c['value']}".replace("\n", " ")
        for c in contact
    ])
    section("Moments", [f"{m['occurred_at'][:10]} — {m['summary']}" + (f" · {m['place']}" if m.get("place") else "")
                        for m in moments])
    return "\n".join(out).rstrip() + "\n"


README = """# Your Beet archive

Exported {when}. Everything Beet knew about the people in your life, in plain files.

- `archive.json`: every table, row for row (schema version {version}). Enough to rebuild the garden.
- `people/`: one Markdown dossier per person. Open them in any editor.
- `photos/`: the photos you added.

These files are yours. Keep them somewhere safe; they're as private as a diary.
"""


def build_zip(store: Store, photos_dir: Path | None = None) -> bytes:
    snap = snapshot(store)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.md", README.format(when=snap["exported_at"], version=snap["schema_version"]))
        z.writestr("archive.json", json.dumps(snap, indent=2, ensure_ascii=False))
        used: set[str] = set()
        yours = [p for p in snap["pets"] if p["owner_id"] is None]
        if yours:
            z.writestr("pets.md", "# Your pets\n\n" + "".join(
                f"- {p['name']}" + (f" ({p['species']})" if p.get("species") else "") + "\n" for p in yours))
        for person in sorted(snap["people"], key=lambda p: p["name"].lower()):
            name = slug(person["name"])
            if name in used:
                name = f"{name}-{person['id']}"
            used.add(name)
            z.writestr(f"people/{name}.md", dossier(snap, person))
            photo = person.get("photo")
            if photo and photos_dir and (photos_dir / photo).is_file():
                z.write(photos_dir / photo, f"photos/{photo}")
    return buf.getvalue()
