"""Who's connected to an area, ranked so the people most alive in your life there come first.

    score = 0.6 · recency + 0.4 · frequency
    recency   = exp(-days since your latest tie to the area / 30)   (≈ halves every 3 weeks)
    frequency = log(1 + ties in the area) / log(1 + most ties anyone has there)

Recency leads because Beet is about who's in your life now; frequency keeps the people
you see there often above someone you met once last week.
"""

from __future__ import annotations

import json
import math
from datetime import datetime

RECENCY_DAYS = 30.0
RECENCY_WEIGHT, FREQUENCY_WEIGHT = 0.6, 0.4


def rank(edges: list[dict], places: dict[int, dict], now: datetime) -> list[dict]:
    """Group person↔place edges by person and rank them.

    `edges` come from `Store.edges_at`; `places` maps place id → place row (with an optional
    `distance_km`). Returns one entry per person, best first.
    """
    people: dict[int, dict] = {}
    for e in edges:
        p = people.setdefault(e["person_id"], {
            "id": e["person_id"], "name": e["person_name"], "relation": e["relation"], "circle": e["circle"],
            "moments": e["moments"], "ties": 0, "last_at": e["occurred_at"], "places": {},
        })
        p["ties"] += 1
        p["last_at"] = max(p["last_at"], e["occurred_at"], key=datetime.fromisoformat)
        place = places[e["place_id"]]
        tie = p["places"].setdefault(e["place_id"], {
            "id": e["place_id"], "name": place["name"], "category": place["category"],
            "distance_km": place.get("distance_km"), "relations": [], "routine": None,
        })
        if e["relation_type"] not in tie["relations"]:
            tie["relations"].append(e["relation_type"])
        if e.get("routine_window") and not tie["routine"]:
            tie["routine"] = json.loads(e["routine_window"])

    most = max((p["ties"] for p in people.values()), default=1)
    for p in people.values():
        days = max(0.0, (now - datetime.fromisoformat(p["last_at"])).total_seconds() / 86400)
        recency = math.exp(-days / RECENCY_DAYS)
        frequency = math.log1p(p["ties"]) / math.log1p(most)
        p["score"] = round(RECENCY_WEIGHT * recency + FREQUENCY_WEIGHT * frequency, 4)
        p["days_since"] = round(days, 1)
        p["places"] = sorted(p["places"].values(), key=lambda t: (t["distance_km"] is None, t["distance_km"] or 0))
        distances = [t["distance_km"] for t in p["places"] if t["distance_km"] is not None]
        p["nearest_km"] = min(distances) if distances else None
    return sorted(people.values(), key=lambda p: (p["score"], p["last_at"]), reverse=True)
