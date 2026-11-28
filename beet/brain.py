"""What Beet does with a message, wherever it came from (SMS, web, Shortcut)."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from statistics import median

from .parse import ClaudeReader, Parsed, Unavailable, heuristic_parse
from .places import PlaceResolver
from .store import Store, match_person

log = logging.getLogger("beet.brain")

SMS_LIMIT = 320

HELP = (
    "Beet remembers the people in your life. Text it like a friend: "
    "\"coffee w Devin at Carlsbad, he's starting a studio\". "
    "Ask \"what's new with Devin?\". Text \"today\" for a nudge, \"undo\" to take back the last note, "
    "\"rename Elmer to EJ\" or \"Elmer goes by EJ\" for nicknames."
)

_NAME = r"([A-Za-z][\w'’.-]*(?:\s+[A-Za-z][\w'’.-]*){0,2})"
_RENAME_RE = re.compile(rf"^(?:rename|change)\s+{_NAME}\s+to\s+{_NAME}$", re.I)
_AKA_RES = [
    re.compile(rf"^{_NAME}\s+(?:also\s+)?(?:goes by|is also called|is called|is known as)\s+{_NAME}$", re.I),
    re.compile(rf"^{_NAME}['’]s\s+nickname\s+is\s+{_NAME}$", re.I),
    re.compile(rf"^(?:call|nickname)\s+{_NAME}\s+{_NAME}$", re.I),
]
# "Elmer (EJ)" inside a note: a name with the nickname they go by.
_PAREN_AKA_RE = re.compile(r"\b([A-Z][a-z'’-]+(?:\s+[A-Z][a-z'’-]+)?)\s*\(\s*([A-Za-z][\w'’.-]{1,15})\s*\)")


@dataclass
class Reply:
    text: str
    moment_id: int | None = None
    person_ids: list[int] = field(default_factory=list)
    kind: str = "log"  # log | ask | undo | today | help | names
    extracted: list[dict] = field(default_factory=list)  # what was understood, as editable pills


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

        # 1b. A birthday from your contacts (or that you added), coming up.
        for p in self.store.people():
            bday = p.get("birthday")
            if not bday or p["id"] == exclude_person:
                continue
            try:
                month, day_ = int(bday[-5:-3]), int(bday[-2:])
                upcoming = date(today.year, month, day_)
            except ValueError:
                continue
            if (upcoming - today).days < -1:
                upcoming = upcoming.replace(year=today.year + 1)
            key = f"bday:{p['id']}:{upcoming.year}"
            if -1 <= (upcoming - today).days <= 3 and not is_snoozed(key):
                facts = self.store.facts(p["id"])
                age = upcoming.year - int(bday[:4]) if bday[:4].isdigit() else None
                sub = f"You noted: {facts[0]['text']}." if facts else (f"Turning {age}." if age and age < 120 else None)
                return Nudge(key, f"{p['name']}'s birthday {when(upcoming, today)}.", sub, p["id"], None)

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

        if reply := self._names_command(text.strip(" .!")):
            return reply

        parsed = self._read(text)
        if parsed.intent == "ask":
            return self._answer(text, parsed)
        return self._log(text, parsed, source)

    def _log(self, raw: str, parsed: Parsed, source: str) -> Reply:
        # "Elmer (EJ)" is one person with a nickname, even if a model reads it as two.
        nicks = {nick.lower() for _, nick in _PAREN_AKA_RE.findall(raw)}
        if nicks and len(parsed.people) > 1:
            parsed = parsed.model_copy(update={"people": [m for m in parsed.people if m.name.lower() not in nicks]})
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
        pills: list[dict] = []
        with self.store.tx() as db:
            moment_id = db.execute(
                "INSERT INTO moments (raw, summary, place, place_id, occurred_at, source) VALUES (?, ?, ?, ?, ?, ?)",
                (raw, parsed.summary or raw, parsed.place, place_id, occurred, source),
            ).lastrowid
            ids_by_name: dict[str, int] = {}
            for mention in parsed.people:
                row = match_person(db, mention.name)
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
                pills.append({"type": "person", "id": pid, "label": row["name"] if row else mention.name, "new": not row})
                db.execute("INSERT INTO moment_people (moment_id, person_id) VALUES (?, ?)", (moment_id, pid))
                if place_id:
                    self.store.add_edge(db, pid, place_id, "MET_AT", occurred, moment_id)
                for link in mention.places:
                    routine = link.routine.model_dump_json() if link.routine else None
                    tie = self.store.add_edge(db, pid, linked[id(link)], link.relation_type, occurred, moment_id,
                                              routine, link.notes)
                    pills.append({"type": "tie", "id": tie, "person_id": pid, "place_id": linked[id(link)],
                                  "relation": link.relation_type, "label": link.place,
                                  "routine": link.routine.model_dump() if link.routine else None})
                for pet in mention.pets:
                    pet_id = self.store.add_pet(db, pid, pet.name, pet.species, pet.notes, moment_id=moment_id)
                    pills.append({"type": "pet", "id": pet_id, "person_id": pid, "label": pet.name, "species": pet.species})
                for kind, texts in (("cue", mention.cues), ("fact", mention.facts)):
                    for text in texts:
                        fid = self.store.add_fact(pid, text, kind, moment_id, db=db)
                        pills.append({"type": kind, "id": fid, "person_id": pid, "label": text})
            for mention in parsed.people:  # people know people; the other person may be new to you
                pid = ids_by_name.get(mention.name.lower())
                for link in mention.links:
                    other = ids_by_name.get(link.person.lower())
                    if other is None:
                        row = match_person(db, link.person)
                        other = row["id"] if row else self.store.add_person(db, link.person, None, "acquaintance", moment_id)
                        ids_by_name[link.person.lower()] = other
                    lid = self.store.add_link(db, pid, other, link.kind, moment_id) if pid else None
                    if lid:
                        pills.append({"type": "link", "id": lid, "person_id": pid, "other_id": other,
                                      "kind": link.kind, "label": link.person})
            for pet in parsed.pets:  # your own
                pet_id = self.store.add_pet(db, None, pet.name, pet.species, pet.notes, moment_id=moment_id)
                pills.append({"type": "pet", "id": pet_id, "person_id": None, "label": pet.name, "species": pet.species, "yours": True})
            for f in parsed.follow_ups:
                pid = ids_by_name.get(f.person.lower()) or (person_ids[0] if person_ids else None)
                if pid is None:
                    continue
                due = f.due if f.due and _valid_date(f.due) else None
                fid = db.execute(
                    "INSERT INTO follow_ups (person_id, moment_id, text, due, created_at, kind) VALUES (?, ?, ?, ?, ?, ?)",
                    (pid, moment_id, f.text, due, now.isoformat(timespec="seconds"), f.kind),
                ).lastrowid
                pills.append({"type": "thread", "id": fid, "person_id": pid, "label": f.text, "due": due, "kind": f.kind})

        for written, nick in _PAREN_AKA_RE.findall(raw):  # "Met Elmer (EJ)": Elmer goes by EJ
            for pid in person_ids:
                person = self.store.person(pid)
                if person and written.lower().endswith(person["name"].lower()) and nick.lower() != person["name"].lower():
                    self.store.add_aka(pid, nick)

        # The web app already shows the nudge; texts and Shortcuts have no screen, so the reply carries it.
        text = self._log_reply(parsed, new_names, person_ids, with_nudge=source != "web")
        if place_id:
            pills.insert(len([p for p in pills if p["type"] == "person"]),
                         {"type": "place", "id": place_id, "label": parsed.place, "moment_id": moment_id})
        return Reply(text, moment_id, person_ids, "log", pills)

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

    def _names_command(self, text: str) -> Reply | None:
        """"rename Elmer to EJ", "Elmer goes by EJ": changes to who's who, not moments."""
        if m := _RENAME_RE.match(text):
            old, new = m.group(1), m.group(2)
            person = self.store.find_person(old)
            if not person:
                return Reply(f"I don't know anyone called {old} yet.", kind="names")
            merging = self.store.find_person(new)
            new = new if new.isupper() or not new.islower() else new.title()
            keep = self.store.rename_person(person["id"], new)
            if merging and merging["id"] != person["id"]:
                return Reply(f"{person['name']} and {merging['name']} are the same person now: "
                             f"{merging['name']}, who also goes by {person['name']}.", person_ids=[keep], kind="names")
            return Reply(f"{person['name']} is {new} now. I'll still know who you mean by {person['name']}.",
                         person_ids=[keep], kind="names")
        for pattern in _AKA_RES:
            if m := pattern.match(text):
                name, nick = m.group(1), m.group(2)
                person = self.store.find_person(name) or self.store.find_person(nick)
                if not person:
                    return Reply(f"I don't know anyone called {name} yet.", kind="names")
                other = nick if person["name"].lower() == name.lower() or name.lower() not in person["name"].lower() else name
                self.store.add_aka(person["id"], other)
                return Reply(f"Got it: {person['name']} goes by {other}.", person_ids=[person["id"]], kind="names")
        return None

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
