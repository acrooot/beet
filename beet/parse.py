"""Turning a sentence into memory.

Claude does the reading when credentials are present. A small heuristic parser keeps
Beet working offline, during an outage, and in tests — it understands less, but it
never loses what you wrote.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from typing import Literal, Optional

import anthropic
from pydantic import BaseModel, ValidationError

from .geocode import CATEGORIES, Category, categorize

log = logging.getLogger("beet.parse")

Circle = Literal["family", "close", "friend", "acquaintance"]
RelationType = Literal["MET_AT", "LIVES_IN", "FREQUENTS", "WORKED_AT"]
Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
TimeOfDay = Literal["morning", "afternoon", "evening", "night"]


class Routine(BaseModel):
    """When someone tends to be somewhere ("Tuesday mornings")."""

    days: list[Weekday]
    time_of_day: Optional[TimeOfDay]


class PlaceLink(BaseModel):
    """A standing tie between a person and a place, beyond where you met today."""

    place: str
    category: Category
    relation_type: RelationType
    routine: Optional[Routine]
    notes: Optional[str]


class PersonMention(BaseModel):
    name: str
    relation: Optional[str]
    circle: Circle
    facts: list[str]
    places: list[PlaceLink] = []


class FollowUp(BaseModel):
    person: str
    text: str
    due: Optional[str]


class Parsed(BaseModel):
    intent: Literal["log", "ask"]
    people: list[PersonMention]
    place: Optional[str]  # where this moment happened; everyone present gets a MET_AT edge
    place_category: Optional[Category] = None
    occurred_at: Optional[str] = None  # local ISO datetime when the note says when ("at 9am", "yesterday")
    summary: str
    follow_ups: list[FollowUp]


class Unavailable(Exception):
    """Claude couldn't be reached or declined; fall back to the heuristic parser."""


# ── Claude ──────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """\
You are the memory of Beet, a personal app that helps one person remember the people in \
their life with care. Beet is a garden, not a CRM: people are never leads or contacts.

The user sends short, informal notes, often typed quickly on a phone, in lowercase, with \
abbreviations ("coffee w <name>", "ran into <name> @ the gym"). Turn each note into structured memory.

Use only what this note says. Every person and place you return must be named in the note \
itself; the examples below use <placeholders>, never copy them, and never fill in a place \
the note doesn't mention.

intent: "ask" only if the user is asking Beet to recall something: a question, usually \
ending in "?", or "remind me…" / "tell me…". A note about something that happened is \
always "log", even if it mentions talking to someone.

people: everyone the user actually spent time with or meaningfully mentioned. Never the \
user themself. Capitalize names properly. If a name matches someone in the known-people \
list, reuse that exact spelling. For "ask" notes, list the people the question is about.
- relation: a short phrase describing who they are to the user or what they do, only if \
the note says so ("sister", "owner of <gym>", "<name>'s coworker"); otherwise null. \
For a known person, null unless the note gives new information.
- circle: family, close (close friend or partner), friend, or acquaintance. Default to \
acquaintance for someone new unless the note says otherwise.
- facts: things this person would be glad the user remembered: interests, plans, life \
events, preferences, what they're working through. Short phrases written about them \
("training for a marathon", "just adopted a puppy named Miso"). Record only what the note \
states. Never infer sensitive traits or add judgments.

- places: usually empty. Only standing ties the note states outright, in words like \
"lives in <town>" (LIVES_IN), "works at <company>" or "used to work at <company>" \
(WORKED_AT), "goes to <school>" or "climbs at <gym> every Tuesday" (FREQUENTS). Where you \
were together today is never a tie: that belongs in place, not here. Give the place as \
named, its category, and a routine (days, time_of_day) only when the note says when \
they're usually there. notes: a short phrase of context, or null.

place: where this moment happened, as the note names it, or null when the note doesn't \
name one ("texted", "called" and "at his place" have no place).

place_category: what kind of place that is: gym, cafe, restaurant, bar, campus, office, \
park, event, home, shop, area (a city or neighborhood), or other. Null when place is null.

occurred_at: when the moment happened, as a local ISO datetime (YYYY-MM-DDTHH:MM), only \
if the note says ("at 9am", "yesterday evening", "last Saturday"). Resolve it against the \
current date and time. Null when the note doesn't say, which means just now.

summary: the moment in at most 12 words, in the user's voice, using the people's names \
("Coffee with <name> at <place>"). For "ask" notes, restate the question.

follow_ups: anything worth bringing up later: birthdays, events, promises, things to ask \
about next time. text is a short phrase naming the person ("<name>'s birthday", "Ask \
<name> how the launch went"). due is an ISO date (YYYY-MM-DD) when the note implies one, \
resolved against today's date; otherwise null.
"""

_STR_OR_NULL = {"anyOf": [{"type": "string"}, {"type": "null"}]}
_CATEGORY = {"type": "string", "enum": list(CATEGORIES)}
_ROUTINE = {
    "anyOf": [
        {
            "type": "object",
            "properties": {
                "days": {"type": "array", "items": {"type": "string", "enum": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}},
                "time_of_day": {"anyOf": [{"type": "string", "enum": ["morning", "afternoon", "evening", "night"]}, {"type": "null"}]},
            },
            "required": ["days", "time_of_day"],
            "additionalProperties": False,
        },
        {"type": "null"},
    ]
}
_PLACE_LINK = {
    "type": "object",
    "properties": {
        "place": {"type": "string"},
        "category": _CATEGORY,
        # MET_AT comes only from `place`; leaving it out here makes the duplicate unrepresentable.
        "relation_type": {"type": "string", "enum": ["LIVES_IN", "FREQUENTS", "WORKED_AT"]},
        "routine": _ROUTINE,
        "notes": _STR_OR_NULL,
    },
    "required": ["place", "category", "relation_type", "routine", "notes"],
    "additionalProperties": False,
}

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": ["log", "ask"]},
        "people": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "relation": _STR_OR_NULL,
                    "circle": {"type": "string", "enum": ["family", "close", "friend", "acquaintance"]},
                    "facts": {"type": "array", "items": {"type": "string"}},
                    "places": {"type": "array", "items": _PLACE_LINK},
                },
                "required": ["name", "relation", "circle", "facts", "places"],
                "additionalProperties": False,
            },
        },
        "place": _STR_OR_NULL,
        "place_category": {"anyOf": [_CATEGORY, {"type": "null"}]},
        "occurred_at": _STR_OR_NULL,
        "summary": {"type": "string"},
        "follow_ups": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"person": {"type": "string"}, "text": {"type": "string"}, "due": _STR_OR_NULL},
                "required": ["person", "text", "due"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["intent", "people", "place", "place_category", "occurred_at", "summary", "follow_ups"],
    "additionalProperties": False,
}

ANSWER_PROMPT = """\
You are Beet, helping one person remember the people in their life. Answer their question \
using only the notes provided. If the notes don't say, reply that you don't have that yet. \
Write warmly and plainly, in at most 300 characters, with no markdown. Your reply may be \
sent as a text message.
"""


def parse_request(text: str, known: list[dict], now: datetime) -> str:
    """The user turn every model reader sends: the time, who you already know, and the note."""
    roster = "\n".join(f"- {p['name']}" + (f" ({p['relation']})" if p.get("relation") else "") for p in known[:200])
    return f"It is now {now:%A, %B %d, %Y, %H:%M}.\n\nKnown people:\n{roster or '(none yet)'}\n\nNote:\n{text}"


def validate(raw: str, source: str) -> Parsed:
    try:
        return Parsed.model_validate_json(raw)
    except ValidationError as e:
        log.warning("%s returned unexpected JSON: %s", source, e)
        raise Unavailable from e


# ── Grounding: a model may only return what the note supports ───────────
#
# Small models fill every field they're given; even large ones occasionally embellish.
# These checks are deterministic and model-agnostic. They never add information, they
# only remove what the note doesn't back up (the one exception: "my friends" can raise
# someone from acquaintance to friend, never lower anyone).

_TIE_CUES = {
    "LIVES_IN": r"\b(lives?|living|moved|home is|house in|apartment)\b",
    "WORKED_AT": r"\b(works?|worked|working|job|interns?|interned|employed|boss)\b",
    "FREQUENTS": r"\b(goes|go to|attends?|every|always|usually|often|regular|weekly|most (days|mornings|nights|weekends)|(mon|tues|wednes|thurs|fri|satur|sun)days)\b",
}
_NOT_PLACES = {"zoom", "facetime", "call", "phone", "text", "texted", "game", "next door", "his place",
               "her place", "their place", "my place", "online", "discord", "slack"}


def _supported(phrase: str | None, note: str) -> bool:
    """Every meaningful word of `phrase` appears in the note (order may differ)."""
    words = [w for w in re.findall(r"[a-z0-9]+", (phrase or "").lower().replace("'", "")) if w not in ("the", "a", "an", "s")]
    text = note.lower().replace("'", "")
    return bool(words) and all(re.search(rf"\b{re.escape(w)}", text) for w in words)


def _real_place(phrase: str | None, note: str) -> bool:
    if not phrase or "<" in phrase:
        return False
    key = " ".join(re.findall(r"[a-z0-9]+", phrase.lower().replace("'", "")))
    key = key.removeprefix("the ")
    return key not in _NOT_PLACES and not any(key.startswith(n + " ") for n in ("zoom", "facetime", "phone")) \
        and _supported(phrase, note)


def ground(parsed: Parsed, note: str, known: list[dict] = ()) -> Parsed:
    lowered = note.lower()
    known_names = {p["name"].lower() for p in known}
    looks_like_question = note.rstrip().endswith("?") or bool(re.match(r"\s*(who|what|when|where|did|how|remind me|tell me)\b", lowered))
    intent = parsed.intent if parsed.intent == "log" or looks_like_question else "log"

    friends = re.search(r"\bmy (best |close |good )?friends?\b", lowered)
    group_circle = ("close" if friends and friends.group(1) in ("best ", "close ") else "friend") if friends else None

    people = []
    for m in parsed.people:
        first = m.name.split()[-1] if m.name.split()[0].lower().rstrip(".") in ("mr", "mrs", "ms", "dr", "professor", "prof") else m.name.split()[0]
        if not (_supported(first, note) or m.name.lower() in known_names):
            continue  # a name the note never mentions
        links = [] if intent == "ask" else [
            link for link in m.places
            if link.relation_type != "MET_AT"
            and _real_place(link.place, note)
            and re.search(_TIE_CUES[link.relation_type], lowered)
        ]
        circle = group_circle if group_circle and m.circle == "acquaintance" else m.circle
        people.append(m.model_copy(update={"places": links, "circle": circle}))

    place = parsed.place if _real_place(parsed.place, note) else None

    # A follow-up must rest on something the note says ("studio" → "ask how the studio launch
    # went"), not just a person's name: "Joseph's birthday" from a note about tennis is invented.
    names = {w.lower() for p in people for w in p.name.split()}
    filler = {"ask", "about", "next", "time", "their", "they", "them", "with", "from", "this", "that", "went", "going"}
    def grounded(text: str) -> bool:
        words = [w for w in re.findall(r"[a-z]+", text.lower().replace("'s", "")) if len(w) > 3 and w not in names | filler]
        return any(re.search(rf"\b{w[:5]}", lowered) for w in words)
    follow_ups = [] if intent == "ask" else [f for f in parsed.follow_ups if grounded(f.text)]

    return parsed.model_copy(update={
        "intent": intent, "people": people, "place": place,
        "place_category": parsed.place_category if place else None, "follow_ups": follow_ups,
    })


class ClaudeReader:
    """Calls Claude with a tight timeout, so a text message still gets a timely reply."""

    def __init__(self, model: str, timeout: float = 12.0):
        self.model = model
        self.client = anthropic.Anthropic(timeout=timeout, max_retries=0)

    def _create(self, **kwargs) -> str:
        try:
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=8000,
                # On a policy decline, the API re-runs the request on a fallback model.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                **kwargs,
            )
        except (anthropic.APIConnectionError, anthropic.RateLimitError, anthropic.APIStatusError) as e:
            log.warning("Claude unavailable: %s", e)
            raise Unavailable from e
        if response.stop_reason in ("refusal", "max_tokens"):
            log.warning("Claude stopped early: %s", response.stop_reason)
            raise Unavailable
        return next((b.text for b in response.content if b.type == "text"), "")

    def parse(self, text: str, known: list[dict], now: datetime) -> Parsed:
        raw = self._create(
            system=SYSTEM_PROMPT,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
            messages=[{"role": "user", "content": parse_request(text, known, now)}],
        )
        return ground(validate(raw, "Claude"), text, known)

    def answer(self, question: str, notes: str) -> str:
        return self._create(
            system=ANSWER_PROMPT,
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": f"My notes:\n{notes}\n\nQuestion: {question}"}],
        ).strip()


# ── A local model (Ollama) ──────────────────────────────────────────────

class OllamaReader:
    """A model on your own hardware, served by Ollama (https://ollama.com).

    Same prompt and schema as Claude; Ollama constrains generation to the JSON schema, so
    even a small model returns well-formed output. Notes never leave the machine.
    """

    def __init__(self, model: str, url: str = "http://localhost:11434", timeout: float = 12.0):
        self.model = model
        self.url = url.rstrip("/")
        self.timeout = timeout

    def _chat(self, system: str, user: str, schema: dict | None = None) -> str:
        body: dict = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": False,
            "options": {"temperature": 0},
            "keep_alive": "30m",  # stay loaded between notes; first call after idle pays the load
        }
        if schema:
            body["format"] = schema
        req = urllib.request.Request(f"{self.url}/api/chat", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 — your own server
                return json.load(resp)["message"]["content"]
        except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError) as e:
            log.warning("Ollama unavailable: %s", e)
            raise Unavailable from e

    def parse(self, text: str, known: list[dict], now: datetime) -> Parsed:
        raw = self._chat(SYSTEM_PROMPT, parse_request(text, known, now), OUTPUT_SCHEMA)
        return ground(validate(raw, "Ollama"), text, known)

    def answer(self, question: str, notes: str) -> str:
        return self._chat(ANSWER_PROMPT, f"My notes:\n{notes}\n\nQuestion: {question}").strip()


# ── Heuristic fallback ──────────────────────────────────────────────────

_STOP = set(
    """I I'm Im Me My Met Meet Meeting Today Yesterday Tonight This Morning Afternoon Evening The A An
    Had Ran Saw Caught Grabbed Bumped Just Talked Chatted Coffee Lunch Dinner Drinks Breakfast With And
    At On In Into Spoke Called Texted Monday Tuesday Wednesday Thursday Friday Saturday Sunday New Quick
    Great Finally Got Introduced Went Hung Played We She He They Her His Their Who What When Where Did
    Tell Remind How Is Was Were Ask Asked Also Then Later Hi Hey Ok Okay January February March April
    May June July August September October November December Christmas Thanksgiving Easter
    Tennis Pickleball Soccer Basketball Football Baseball Volleyball Golf Hockey Rugby Cricket Lacrosse
    Yoga Pilates Crossfit Spin Gym Run Running Hike Hiking Swim Swimming Climbing Bouldering Surfing Skiing
    Practice Class School Work Church Temple Mosque Mass Campus Office Home Brunch Practice Rehearsal""".split()
)
# Short all-caps names ("EJ", "AJ") only count inside a list of people, never as acronyms elsewhere.
_INITIALS_RE = re.compile(r"(?:,|&|\band\b|\bwith\b|\bfriends?\b)\s+([A-Z]{2,3})\b")
# A capitalized word right after these is a thing or a place ("the Carlsbad half", "in Encinitas").
_NOT_A_PERSON_AFTER = ("the", "in", "on", "from", "near", "around", "to the")
_ROLES = (
    "sister brother mom dad mother father wife husband partner cousin aunt uncle grandma grandpa "
    "co-owner owner founder manager coach trainer barista investor designer engineer doctor neighbor "
    "colleague coworker director ceo cto recruiter teacher professor realtor chef friend roommate mentor"
).split()
_FAMILY = {"sister", "brother", "mom", "dad", "mother", "father", "wife", "husband", "cousin", "aunt", "uncle", "grandma", "grandpa"}
_ASK_STARTS = ("who ", "what ", "when ", "where ", "did ", "tell me", "remind me", "how ")

_PROPER = r"(?:the\s+)?([A-Z][\w'&-]*(?:\s+[A-Z][\w'&-]*)*)"
_PLACE_RE = re.compile(rf"\b(?:at|@)\s+{_PROPER}")
_NAME_RE = re.compile(r"\b[A-Z][a-z'’-]+(?:\s+[A-Z][a-z'’-]+)*")
_LINK_RES: list[tuple[str, re.Pattern]] = [
    ("LIVES_IN", re.compile(rf"\b(?:lives?|living|moved)\s+(?:in|to)\s+{_PROPER}")),
    ("WORKED_AT", re.compile(rf"\b(?:works?|worked|working|interns?|interned)\s+(?:at|for)\s+{_PROPER}")),
    ("FREQUENTS", re.compile(rf"\b(?:goes|go|climbs|trains|runs|swims|hangs out|is a regular)\s+(?:to|at)\s+{_PROPER}")),
]
_DAYS = {"mon": "monday", "tue": "tuesday", "wed": "wednesday", "thu": "thursday", "fri": "friday", "sat": "saturday", "sun": "sunday"}
_CLOCK_RE = re.compile(r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", re.I)


def _when(lowered: str, now: datetime | None) -> str | None:
    """Local ISO datetime for "at 9am", "yesterday", "this morning"… or None for "just now"."""
    if now is None:
        return None
    day, hour, minute = now.date(), None, 0
    if "yesterday" in lowered or "last night" in lowered:
        day -= timedelta(days=1)
    if m := _CLOCK_RE.search(lowered):
        hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
        minute = int(m.group(2) or 0)
    elif "last night" in lowered or "tonight" in lowered:
        hour = 20
    elif "this morning" in lowered:
        hour = 9
    if hour is None and day == now.date():
        return None
    when = datetime.combine(day, now.time() if hour is None else datetime.min.time().replace(hour=hour, minute=minute))
    return when.strftime("%Y-%m-%dT%H:%M")


def _routine(lowered: str) -> Routine | None:
    days = [short for short, full in _DAYS.items() if re.search(rf"\b{full}s?\b|\b{short}s\b", lowered)]
    time_of_day = next((t for t in ("morning", "afternoon", "evening", "night") if f"{t}s" in lowered or f"every {t}" in lowered), None)
    return Routine(days=days, time_of_day=time_of_day) if days or time_of_day else None


def heuristic_parse(
    text: str, known: list[dict], known_places: list[str] = (), now: datetime | None = None
) -> Parsed:
    lowered = text.lower()
    intent = "ask" if text.rstrip().endswith("?") or lowered.startswith(_ASK_STARTS) else "log"

    # Standing ties first ("works at Northwind"), so their places aren't mistaken for where you met.
    links: list[PlaceLink] = []
    linked_spans: list[tuple[int, int]] = []
    for relation_type, pattern in _LINK_RES:
        for m in pattern.finditer(text):
            linked_spans.append(m.span())
            name = m.group(1).strip()
            category = categorize(name.split())
            if category == "other" and relation_type == "LIVES_IN":
                category = "area"
            links.append(PlaceLink(
                place=name, category=category, relation_type=relation_type,
                routine=_routine(lowered) if relation_type == "FREQUENTS" else None, notes=None,
            ))

    place = None
    for m in _PLACE_RE.finditer(text):
        if not any(a <= m.start() < b for a, b in linked_spans):
            place = m.group(1).strip()
            break
    if not place:
        place = next((p for p in known_places if p.lower() in lowered), None)
    place_words = set(place.split()) if place else set()
    place_words |= {w for link in links for w in link.place.split()}

    found: list[tuple[int, str]] = []  # (position in the note, name), so order follows the note

    def add(pos: int, name: str) -> None:
        if name and not any(name.lower() == n.lower() for _, n in found):
            found.append((pos, name))

    for person in known:  # known names match in any case — texts are often lowercase
        if m := re.search(rf"\b{re.escape(person['name'].lower())}\b", lowered):
            add(m.start(), person["name"])
    for m in _NAME_RE.finditer(text):
        words = [w.removesuffix("'s").removesuffix("’s") for w in m.group(0).split()]
        starts_sentence = m.start() == 0 or text[: m.start()].rstrip().endswith((".", "!", "?"))
        if starts_sentence and words[0].lower().endswith(("ing", "ed", "ly")):
            words = words[1:]  # "Training for a marathon." — capitalized, but not a name
        if text[: m.start()].lower().rstrip().endswith(_NOT_A_PERSON_AFTER):
            continue
        add(m.start(), " ".join(w for w in words if w not in _STOP and w not in place_words))
    for m in _INITIALS_RE.finditer(text):  # "Joseph, EJ, and Mateo"
        if m.group(1) not in place_words:
            add(m.start(1), m.group(1))
    found.sort()
    names = [n for _, n in found][:6]

    role_match = re.search(rf"\b({'|'.join(_ROLES)})\b", lowered)
    role = role_match.group(1) if role_match else None
    relation = f"{role} at {place}" if role and place and role not in _FAMILY else role
    friends = re.search(r"\bmy (best |close |good )?friends?\b", lowered)
    group_circle = ("close" if friends.group(1) in ("best ", "close ") else "friend") if friends else "acquaintance"

    # A standing tie ("Joseph goes to ASU") belongs to the person named just before it.
    def owner(span_start: int) -> str | None:
        latest = {
            n: max((m.start() for m in re.finditer(rf"\b{re.escape(n.lower())}\b", lowered) if m.start() < span_start),
                   default=-1)
            for n in names
        }
        best = max(latest, key=latest.get, default=None)
        return best if best and latest[best] >= 0 else (names[0] if names else None)

    link_owner = {id(link): owner(span[0]) for link, span in zip(links, linked_spans)}
    people = [
        PersonMention(
            name=n,
            relation=relation if i == 0 else None,
            circle="family" if role in _FAMILY and i == 0 else group_circle,
            facts=[],
            places=[link for link in links if link_owner[id(link)] == n],
        )
        for i, n in enumerate(names)
    ]
    summary = " ".join(text.split())
    if len(summary) > 500:
        summary = summary[:499].rstrip() + "…"
    return Parsed(
        intent=intent, people=people, place=place,
        place_category=categorize(place.split()) if place else None,
        occurred_at=_when(lowered, now), summary=summary, follow_ups=[],
    )
