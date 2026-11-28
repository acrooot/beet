"""What Beet does with a message, wherever it came from (SMS, web, Shortcut)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from statistics import median

from .parse import ClaudeReader, Parsed, Unavailable, heuristic_parse
from .places import PlaceResolver
from .store import Store

log = logging.getLogger("beet.brain")

SMS_LIMIT = 320

HELP = (
    "Beet remembers the people in your life. Text it like a friend: "
    "\"coffee w Devin at Carlsbad, he's starting a studio\". "
    "Ask \"what's new with Devin?\". Text \"today\" for a nudge, \"undo\" to take back the last note."
)


@dataclass
class Reply:
    text: str
    moment_id: int | None = None
    person_ids: list[int] = field(default_factory=list)
    kind: str = "log"  # log | ask | undo | today | help


@dataclass
class Nudge:
    key: str  # stable id used for "later"
    line: str
    sub: str | None
    person_id: int | None
    follow_up_id: int | None


# ── growth ──────────────────────────────────────────────────────────────

def stage(moments: int, circle: str) -> tuple[str, str]:
    if circle == "family" and moments >= 25:
        return "🌸", "In bloom"
    if moments >= 25:
        return "🌳", "Deep-rooted"
    if moments >= 10:
        return "🪴", "Rooted"
    if moments >= 3:
        return "🌿", "Growing"
    return "🌱", "New"


def ago(iso: str | None, now: datetime) -> str:
    if not iso:
        return "not yet"
    days = (now.date() - datetime.fromisoformat(iso).astimezone(now.tzinfo).date()).days
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 14:
        return f"{days} days ago"
    if days < 60:
        return f"{days // 7} weeks ago"
    return f"{days // 30} months ago"


def span(days: float) -> str:
    days = int(days)
    if days < 14:
        return f"{days} days"
    if days < 60:
        return f"{round(days / 7)} weeks"
    return f"{round(days / 30)} months"


def when(due: date, today: date) -> str:
    delta = (due - today).days
    if delta < 0:
        return "was " + ("yesterday" if delta == -1 else f"on {due:%b} {due.day}")
    if delta == 0:
        return "is today"
    if delta == 1:
        return "is tomorrow"
    if delta < 7:
        return f"is {due:%A}"
    return f"is on {due:%b} {due.day}"


def rhythm_days(times: list[str]) -> float | None:
    """Typical days between moments with someone (median), once there's a pattern."""
    if len(times) < 3:
        return None
    stamps = [datetime.fromisoformat(t) for t in times]
    gaps = [(b - a).total_seconds() / 86400 for a, b in zip(stamps, stamps[1:])]
    gaps = [g for g in gaps if g > 0.5]  # two notes from the same evening aren't two visits
    return median(gaps) if len(gaps) >= 2 else None


class Brain:
    def __init__(
        self, store: Store, tz: tzinfo, reader: ClaudeReader | None = None, places: PlaceResolver | None = None
    ):
        self.store = store
        self.tz = tz
        self.reader = reader
        self.places = places or PlaceResolver(store)

    def now(self) -> datetime:
        return datetime.now(self.tz)

    # ── the one thing worth your attention ─────────────────────────────

    def nudge(self, exclude_person: int | None = None) -> Nudge | None:
        now = self.now()
        today = now.date()

        def is_snoozed(key: str) -> bool:
            until = self.store.snoozed_until(key)
            return bool(until and datetime.fromisoformat(until) > now)

        # 1. Something you promised to remember, coming up soon.
        for f in self.store.follow_ups():
            if not f["due"] or f["person_id"] == exclude_person:
                continue
            due = date.fromisoformat(f["due"])
            key = f"follow:{f['id']}"
            if -1 <= (due - today).days <= 3 and not is_snoozed(key):
                # What you know about them is often exactly what the moment needs (a gift, a question).
                facts = self.store.facts(f["person_id"])
                sub = f"You noted: {facts[0]['text']}." if facts else None
                return Nudge(key, f"{f['text']} {when(due, today)}.", sub, f["person_id"], f["id"])

        # 2. Someone close you're seeing less often than you usually do.
        best: tuple[float, Nudge] | None = None
        for p in self.store.people():
            if p["circle"] == "acquaintance" or p["id"] == exclude_person or not p["last_seen"]:
                continue
            key = f"person:{p['id']}"
            if is_snoozed(key):
                continue
            usual = rhythm_days(self.store.moment_times(p["id"]))
            since = (now - datetime.fromisoformat(p["last_seen"]).astimezone(self.tz)).total_seconds() / 86400
            threshold = max(7.0, 1.5 * usual) if usual else 21.0
            if since < threshold:
                continue
            overdue = since / threshold
            sub = f"You usually see each other every {round(usual)} days." if usual else None
            n = Nudge(key, f"It's been {span(since)} since you saw {p['name']}.", sub, p["id"], None)
            if not best or overdue > best[0]:
                best = (overdue, n)
        if best:
            open_items = self.store.follow_ups(person_id=best[1].person_id)
            if open_items and not best[1].sub:
                best[1].sub = f"Next time: {open_items[0]['text']}."
            return best[1]
        return None

    def complete(self, n_key: str) -> None:
        kind, _, ident = n_key.partition(":")
        if kind == "follow":
            self.store.complete_follow_up(int(ident))
        else:  # "Reached out" — give it a week before asking again
            self.later(n_key, days=7)

    def later(self, n_key: str, days: int = 3) -> None:
        self.store.snooze(n_key, (self.now() + timedelta(days=days)).isoformat())

    # ── handling a message ─────────────────────────────────────────────

    def _read(self, text: str) -> Parsed:
        known = self.store.people()
        if self.reader:
            try:
                return self.reader.parse(text, known, self.now())
            except Unavailable:
                pass
        places = [p["name"] for p in self.store.places()]
        return heuristic_parse(text, known, places, self.now())

    def _occurred_at(self, hint: str | None, now: datetime) -> datetime:
        """When the note says it happened, if that's believable; otherwise now."""
        if not hint:
            return now
        try:
            when = datetime.fromisoformat(hint)
        except ValueError:
            return now
        when = when.replace(tzinfo=self.tz) if when.tzinfo is None else when.astimezone(self.tz)
        if when > now + timedelta(minutes=5) or when < now - timedelta(days=3650):
            return now
        return when

    def handle(self, text: str, source: str) -> Reply:
        text = " ".join(text.split())
        command = text.lower().strip(" .!")
        if not text:
            return Reply("Tell me who you saw.", kind="help")
        if command in ("help", "hi", "hello", "hey", "start", "?"):
            return Reply(HELP, kind="help")
        if command in ("undo", "oops", "undo that"):
            return self._undo()
        if command in ("today", "nudge", "now"):
            n = self.nudge()
            line = f"{n.line} {n.sub or ''}".strip() if n else "Nothing needs you today. Enjoy it."
            return Reply(line, kind="today")

        parsed = self._read(text)
        if parsed.intent == "ask":
            return self._answer(text, parsed)
        return self._log(text, parsed, source)

    def _log(self, raw: str, parsed: Parsed, source: str) -> Reply:
        now = self.now()
        occurred = self._occurred_at(parsed.occurred_at, now).astimezone(timezone.utc).isoformat(timespec="seconds")
        # Resolve places first: geocoding may touch the network, which must never hold a DB lock.
        place_id = self.places.resolve(parsed.place, parsed.place_category) if parsed.place else None
        linked = {
            id(link): self.places.resolve(link.place, link.category)
            for mention in parsed.people for link in mention.places
        }
        new_names: dict[str, str | None] = {}
        person_ids: list[int] = []
        with self.store.tx() as db:
            moment_id = db.execute(
                "INSERT INTO moments (raw, summary, place, place_id, occurred_at, source) VALUES (?, ?, ?, ?, ?, ?)",
                (raw, parsed.summary or raw, parsed.place, place_id, occurred, source),
            ).lastrowid
            ids_by_name: dict[str, int] = {}
            for mention in parsed.people:
                row = db.execute(
                    "SELECT * FROM people WHERE lower(name) = lower(?) ORDER BY id LIMIT 1", (mention.name,)
                ).fetchone()
                if row:
                    pid = row["id"]
                    if mention.relation and not row["relation"]:
                        db.execute("UPDATE people SET relation = ? WHERE id = ?", (mention.relation, pid))
                    if mention.circle != "acquaintance" and row["circle"] == "acquaintance":
                        db.execute("UPDATE people SET circle = ? WHERE id = ?", (mention.circle, pid))
                else:
                    pid = self.store.add_person(db, mention.name, mention.relation, mention.circle, moment_id)
                    new_names[mention.name] = mention.relation
                ids_by_name[mention.name.lower()] = pid
                if pid in person_ids:
                    continue
                person_ids.append(pid)
                db.execute("INSERT INTO moment_people (moment_id, person_id) VALUES (?, ?)", (moment_id, pid))
                if place_id:
                    self.store.add_edge(db, pid, place_id, "MET_AT", occurred, moment_id)
                for link in mention.places:
                    routine = link.routine.model_dump_json() if link.routine else None
                    self.store.add_edge(db, pid, linked[id(link)], link.relation_type, occurred, moment_id,
                                        routine, link.notes)
                for fact in mention.facts:
                    db.execute(
                        "INSERT INTO facts (person_id, moment_id, text, created_at) VALUES (?, ?, ?, ?)",
                        (pid, moment_id, fact, now.isoformat(timespec="seconds")),
                    )
            for f in parsed.follow_ups:
                pid = ids_by_name.get(f.person.lower()) or (person_ids[0] if person_ids else None)
                if pid is None:
                    continue
                due = f.due if f.due and _valid_date(f.due) else None
                db.execute(
                    "INSERT INTO follow_ups (person_id, moment_id, text, due, created_at) VALUES (?, ?, ?, ?, ?)",
                    (pid, moment_id, f.text, due, now.isoformat(timespec="seconds")),
                )

        # The web app already shows the nudge; texts and Shortcuts have no screen, so the reply carries it.
        text = self._log_reply(parsed, new_names, person_ids, with_nudge=source != "web")
        return Reply(text, moment_id, person_ids, "log")

    def _log_reply(self, parsed: Parsed, new_names: dict[str, str | None], person_ids: list[int], with_nudge: bool) -> str:
        if not person_ids:
            return "Noted. (I didn't catch a name — add one and I'll remember who it was.)"
        people = {p["id"]: p for p in self.store.people()}
        tags = []
        for pid in person_ids:
            p = people[pid]
            emoji, _ = stage(p["moments"], p["circle"])
            if p["name"] in new_names and new_names[p["name"]]:
                tags.append(f"{emoji} {p['name']}, {new_names[p['name']]}")
            else:
                tags.append(f"{emoji} {p['name']}")
        parts = [" · ".join(tags) + "."]
        facts = [fact for m in parsed.people for fact in m.facts]
        if facts:
            parts.append(f"I'll remember: {facts[0]}.")
        today = self.now().date()
        for f in parsed.follow_ups:
            if f.due and _valid_date(f.due):
                d = date.fromisoformat(f.due)
                parts.append(f"I'll bring up {f.text.rstrip('.')} on {d:%a, %b} {d.day}.")
            else:
                parts.append(f"Next time: {f.text.rstrip('.')}.")
            break
        nudge = self.nudge(exclude_person=person_ids[0]) if with_nudge else None
        if nudge and len(" ".join(parts)) < 200:
            parts.append(f"Also: {nudge.line}")
        return _fit(" ".join(parts))

    def _undo(self) -> Reply:
        last = self.store.last_moment()
        if not last:
            return Reply("Nothing to undo.", kind="undo")
        self.store.undo_moment(last["id"])
        return Reply(f"Took back: \"{last['summary']}\".", kind="undo")

    # ── recall ─────────────────────────────────────────────────────────

    def notes_about(self, person_ids: list[int], place: str | None) -> str:
        now = self.now()
        people = self.store.people()
        chosen = [p for p in people if p["id"] in person_ids]
        if place and not chosen:
            chosen = [
                p for p in people
                if any((m["place"] or "").lower() == place.lower() for m in self.store.moments(50, p["id"]))
            ]
        if not chosen:
            chosen = people[:60]
        blocks = []
        for p in chosen:
            lines = [f"{p['name']}" + (f" ({p['relation']})" if p["relation"] else "") + f", last seen {ago(p['last_seen'], now)}"]
            lines += [f"  fact: {f['text']}" for f in self.store.facts(p["id"])[:6]]
            for m in self.store.moments(4, p["id"]):
                where = f" at {m['place']}" if m["place"] else ""
                lines.append(f"  moment {ago(m['occurred_at'], now)}{where}: {m['raw']}")
            lines += [f"  follow-up: {f['text']}" + (f" (due {f['due']})" if f["due"] else "") for f in self.store.follow_ups(p["id"])]
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def _answer(self, question: str, parsed: Parsed) -> Reply:
        ids = [p["id"] for m in parsed.people if (p := self.store.find_person(m.name))]
        if self.reader:
            try:
                answer = self.reader.answer(question, self.notes_about(ids, parsed.place) or "(no notes yet)")
                return Reply(_fit(answer), person_ids=ids, kind="ask")
            except Unavailable:
                pass
        return Reply(self._plain_answer(ids, parsed.place), person_ids=ids, kind="ask")

    def _plain_answer(self, ids: list[int], place: str | None) -> str:
        now = self.now()
        if ids:
            p = self.store.person(ids[0])
            emoji, _ = stage(p["moments"], p["circle"])
            bits = [f"{emoji} {p['name']}" + (f", {p['relation']}" if p["relation"] else "") + "."]
            bits.append(f"Last together {ago(p['last_seen'], now)}.")
            facts = [f["text"] for f in self.store.facts(p["id"])[:2]]
            if facts:
                bits.append("You noted: " + "; ".join(facts) + ".")
            return _fit(" ".join(bits))
        if place:
            names = sorted({
                person["name"]
                for m in self.store.moments(200)
                if (m["place"] or "").lower() == place.lower()
                for person in m["people"]
            })
            if names:
                return _fit(f"At {place}: " + ", ".join(names) + ".")
        return "I don't have that yet."


def _valid_date(s: str) -> bool:
    try:
        date.fromisoformat(s)
        return True
    except ValueError:
        return False


def _fit(text: str, limit: int = SMS_LIMIT) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
