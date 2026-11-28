"""Name-lock: a minute a day of remembering faces and names, spaced so they stick.

A lightweight SM-2. Each person carries an ease (`recall_strength`, 1.3–3.0), an interval in
days and a count of reviews in a row that went well. New names come back on a fixed ladder,
a day, three days and a week after you meet, because that's when a name either takes root
or slips away; after that the interval grows by the ease.

Grades are honest, not scores: nothing here counts streaks or shows a backlog.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Literal

from .store import Store, akas

Grade = Literal["blank", "slow", "instant"]
LADDER = (1, 3, 7)  # days after meeting: the first three reviews of a new name
MIN_EASE, MAX_EASE = 1.3, 3.0
DRILL_SIZE = 7  # about a minute


def schedule(ease: float, interval: float, reps: int, grade: Grade) -> tuple[float, float, int]:
    """(ease, interval_days, reps) after one review."""
    if grade == "blank":  # it slipped: tomorrow, back to the bottom of the ladder
        return max(MIN_EASE, ease - 0.2), 1.0, 0
    if grade == "slow":  # it came, with effort: three days, a little less ease, no step up
        return max(MIN_EASE, ease - 0.15), 3.0, reps
    reps += 1  # instant: up the ladder, then out by the ease
    ease = min(MAX_EASE, ease + 0.1)
    interval = float(LADDER[reps]) if reps < len(LADDER) else round(max(interval, 7.0) * ease, 1)
    return ease, interval, reps


def grade(store: Store, person_id: int, g: Grade, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    with store.tx() as db:
        row = db.execute("SELECT recall_strength, recall_interval, recall_reps FROM people WHERE id = ?",
                         (person_id,)).fetchone()
        if not row:
            raise KeyError(person_id)
        ease, interval, reps = schedule(row[0], row[1], row[2], g)
        due = now + timedelta(days=interval)
        db.execute(
            """UPDATE people SET recall_strength = ?, recall_interval = ?, recall_reps = ?,
               last_recalled_at = ?, next_review_at = ? WHERE id = ?""",
            (ease, interval, reps, now.isoformat(timespec="seconds"), due.isoformat(timespec="seconds"), person_id),
        )
    return {"next_review_at": due.isoformat(timespec="seconds"), "interval_days": interval}


def due(store: Store, now: datetime | None = None, limit: int = DRILL_SIZE) -> list[int]:
    """Who to revisit now: new names first (they're the fragile ones), then the longest waiting."""
    now = now or datetime.now(timezone.utc)
    with store.tx() as db:
        rows = db.execute(
            """SELECT id FROM people WHERE next_review_at IS NOT NULL AND next_review_at <= ?
               ORDER BY (recall_reps < 3) DESC, next_review_at ASC LIMIT ?""",
            (now.isoformat(timespec="seconds"), limit),
        ).fetchall()
    return [r[0] for r in rows]


def card(store: Store, person_id: int) -> dict | None:
    """One flashcard. The prompt carries every clue except the name; the reveal holds the name."""
    p = store.person(person_id)
    if not p:
        return None
    names = [p["name"], *akas(p.get("aka"))]
    hide = re.compile(r"\b(" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")\b", re.I)
    blank = lambda text: hide.sub("____", text or "")  # noqa: E731

    timeline = store.moments(limit=200, person_id=person_id)
    first = timeline[-1] if timeline else None
    last = timeline[0] if timeline else None
    ties = store.person_places(person_id)
    met = next((t for t in reversed(ties) if t["relation_type"] == "MET_AT"), None)
    windows = []
    for t in ties:
        if t["relation_type"] != "MET_AT" and t["routine_window"]:
            windows.append({"place": t["name"], "relation": t["relation_type"], "routine": json.loads(t["routine_window"])})
    mutual = sorted({l["to_name"] if l["from_id"] == person_id else l["from_name"] for l in store.links(person_id)})
    facts = store.facts(person_id)

    return {
        "id": person_id,
        "prompt": {
            "met_at": met["name"] if met else (first or {}).get("place"),
            "met_on": first["occurred_at"] if first else p["created_at"],
            "first_moment": blank(first["summary"]) if first else None,
            "relation": blank(p["relation"]) or None,
            "cues": [blank(f["text"]) for f in facts if f["kind"] == "cue"],
            "facts": [blank(f["text"]) for f in facts if f["kind"] != "cue"][:2],
            "mutual": mutual,
            "windows": windows,
            "pets": [{"name": pet["name"], "species": pet["species"]} for pet in store.pets(person_id)],
            "has_photo": bool(p.get("photo")),
            "how_met": blank(p.get("how_met")) or None,
        },
        "reveal": {
            "name": p["name"],
            "aka": akas(p.get("aka")),
            "phonetic": p.get("phonetic"),
            "hook": p.get("hook"),
            "last_moment": last["summary"] if last else None,
            "last_at": last["occurred_at"] if last else None,
        },
        "reps": p.get("recall_reps", 0),
    }


def drill(store: Store, now: datetime | None = None, limit: int = DRILL_SIZE) -> list[dict]:
    return [c for pid in due(store, now, limit) if (c := card(store, pid))]
