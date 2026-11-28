"""Turning a sentence into memory.

Claude does the reading when credentials are present. A small heuristic parser keeps
Beet working offline, during an outage, and in tests — it understands less, but it
never loses what you wrote.
"""

from __future__ import annotations

import json
import threading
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
    """When someone tends to be somewhere ("Tuesday mornings", "Mon–Fri 05:00–10:00")."""

    days: list[Weekday]
    time_of_day: Optional[TimeOfDay]
    start: Optional[str] = None  # "05:00", 24-hour, when the note gives hours
    end: Optional[str] = None


class PlaceLink(BaseModel):
    """A standing tie between a person and a place, beyond where you met today."""

    place: str
    category: Category
    relation_type: RelationType
    routine: Optional[Routine]
    notes: Optional[str]


LinkKind = Literal["introduced_by", "knows", "collaborates_with"]
ThreadKind = Literal["ask", "shared", "favor"]


class PersonLink(BaseModel):
    """This person's tie to someone else ("knows Pranav"); that someone needn't have been there."""

    person: str
    kind: LinkKind


class PetMention(BaseModel):
    """A pet, kept apart from people: "her puppy, Miso" is Maya's dog, not a person named Miso."""

    name: str
    species: Optional[str] = None
    notes: Optional[str] = None  # the breed, or anything else the note says ("toy poodle")


class PersonMention(BaseModel):
    name: str
    relation: Optional[str]
    circle: Circle
    facts: list[str]
    places: list[PlaceLink] = []
    cues: list[str] = []  # how they look or come across ("tall", "red beanie"), to recognize them
    links: list[PersonLink] = []
    pets: list[PetMention] = []


class FollowUp(BaseModel):
    person: str
    text: str
    due: Optional[str]
    kind: ThreadKind = "ask"  # ask about next time · something shared · a favor


class Parsed(BaseModel):
    intent: Literal["log", "ask"]
    people: list[PersonMention]
    place: Optional[str]  # where this moment happened; everyone present gets a MET_AT edge
    place_category: Optional[Category] = None
    occurred_at: Optional[str] = None  # local ISO datetime when the note says when ("at 9am", "yesterday")
    summary: str
    follow_ups: list[FollowUp]
    pets: list[PetMention] = []  # your own pets ("walked my dog Biscuit")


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

- cues: how they look or come across, as the note puts it, so the user can recognize them \
("tall", "red beanie", "big laugh"). Only what the note says; never judge looks, and never \
infer ethnicity, health, religion or other sensitive traits.

- links: usually empty. When the note says this person knows someone else ("knows <name>", \
"friends with <name>"), was introduced by someone ("introduced by <name>", "<name> introduced \
us"), or works with someone ("works with <name>"), add {person: that name, kind}. Everyone \
the user spent time with still goes in people.

- places: usually empty. Only standing ties the note states outright, in words like \
"lives in <town>" (LIVES_IN), "works at <company>" or "used to work at <company>" \
(WORKED_AT), "goes to <school>" or "climbs at <gym> every Tuesday" (FREQUENTS). Where you \
were together today is never a tie: that belongs in place, not here. Give the place as \
named, its category, and a routine (days, time_of_day, and start/end as 24-hour "HH:MM" \
when the note gives hours, as in "Mon–Fri 5–10am") only when the note says when they're \
usually there. notes: a short phrase of context, or null.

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
resolved against today's date; otherwise null. kind: "ask" for things to ask or do next \
time ("grab matcha next week"), "shared" for books, links or recommendations exchanged, \
"favor" for a favor owed either way.
"""

def _lite_prompt(full: str) -> str:
    """The prompt for small local models: without cues and links, which a 3B model reads
    as a reason to leave people out. The offline capture rules fill those in instead."""
    paragraphs = full.split("\n\n")
    lite = "\n\n".join(p for p in paragraphs if not p.startswith(("- cues:", "- links:")))
    lite = re.sub(r"\(days, time_of_day, and start/end as 24-hour \"HH:MM\"\s+when the note gives hours, as in \"Mon–Fri 5–10am\"\)",
                  "(days, time_of_day)", lite)
    return re.sub(r"\s+kind: \"ask\" for things.*?either way\.", "", lite, flags=re.S)


_STR_OR_NULL = {"anyOf": [{"type": "string"}, {"type": "null"}]}
_CATEGORY = {"type": "string", "enum": list(CATEGORIES)}
_ROUTINE = {
    "anyOf": [
        {
            "type": "object",
            "properties": {
                "days": {"type": "array", "items": {"type": "string", "enum": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}},
                "time_of_day": {"anyOf": [{"type": "string", "enum": ["morning", "afternoon", "evening", "night"]}, {"type": "null"}]},
                "start": _STR_OR_NULL,
                "end": _STR_OR_NULL,
            },
            "required": ["days", "time_of_day", "start", "end"],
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
                    "cues": {"type": "array", "items": {"type": "string"}},
                    "links": {"type": "array", "items": {
                        "type": "object",
                        "properties": {"person": {"type": "string"},
                                       "kind": {"type": "string", "enum": ["introduced_by", "knows", "collaborates_with"]}},
                        "required": ["person", "kind"],
                        "additionalProperties": False,
                    }},
                },
                "required": ["name", "relation", "circle", "facts", "places", "cues", "links"],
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
                "properties": {"person": {"type": "string"}, "text": {"type": "string"}, "due": _STR_OR_NULL,
                               "kind": {"type": "string", "enum": ["ask", "shared", "favor"]}},
                "required": ["person", "text", "due", "kind"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["intent", "people", "place", "place_category", "occurred_at", "summary", "follow_ups"],
    "additionalProperties": False,
}

def _lite_schema(full: dict) -> dict:
    import copy

    lite = copy.deepcopy(full)
    person = lite["properties"]["people"]["items"]
    for key in ("cues", "links"):
        person["properties"].pop(key)
        person["required"].remove(key)
    routine = person["properties"]["places"]["items"]["properties"]["routine"]["anyOf"][0]
    routine["required"] = ["days", "time_of_day"]
    thread = lite["properties"]["follow_ups"]["items"]
    thread["required"] = ["person", "text", "due"]
    return lite


LITE_PROMPT = _lite_prompt(SYSTEM_PROMPT)
LITE_SCHEMA = _lite_schema(OUTPUT_SCHEMA)

ANSWER_PROMPT = """\
You are Beet, helping one person remember the people in their life. Answer their question \
using only the notes provided. If the notes don't say, reply that you don't have that yet. \
Write warmly and plainly, in at most 300 characters, with no markdown. Your reply may be \
sent as a text message.
"""


def parse_request(text: str, known: list[dict], now: datetime) -> str:
    """The user turn every model reader sends: the time, who you already know, and the note."""
    roster = "\n".join(
        f"- {p['name']}" + (f" (also called {p['aka']})" if p.get("aka") else "")
        + (f" ({p['relation']})" if p.get("relation") else "")
        for p in known[:200]
    )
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


_LINK_CUES = {
    "knows": r"\bknows?\b|\bfriends? with\b|\bmutuals?\b|\bfriend of\b",
    "introduced_by": r"\bintroduc|\bintro'?d\b|\bmet (?:through|via)\b",
    "collaborates_with": r"\b(?:works?|working|worked) with\b|\bcollaborat|\bteammates?\b|\bco-?found|\bpartners? with\b",
}

_WHEN_WORDS = (
    "monday|tuesday|wednesday|thursday|friday|saturday|sunday|weekends?|mornings?|afternoons?|evenings?|nights?|"
    "daily|weekly|monthly|every|january|february|march|april|june|july|august|september|october|november|december"
)


def enrich(parsed: Parsed, note: str, now: datetime | None = None) -> Parsed:
    """Add what the offline capture rules see and the model left out: cues, links between
    people, thread kinds, and hours for a window. Only fills gaps; never overrides the model.
    Grounding runs afterwards, so anything added here must still be supported by the note."""
    if parsed.intent != "log":
        return parsed
    found_pets = pets_in(note)
    pet_names = {p[1].lower() for p in found_pets}
    if pet_names:  # a model may read "her puppy, Miso" as a person named Miso
        parsed = parsed.model_copy(update={
            "people": [m for m in parsed.people if m.name.lower() not in pet_names],
            "pets": parsed.pets or [PetMention(name=n, species=s, notes=b) for _, n, s, yours, b in found_pets if yours],
        })
    if not parsed.people:
        return parsed
    names = [m.name for m in parsed.people]
    details, _, threads = capture(note, names, now)
    window = _routine(note.lower())
    people = []
    for m in parsed.people:
        d = details.get(m.name, {"cues": [], "facts": [], "links": []})
        places = [
            l.model_copy(update={"routine": l.routine.model_copy(update={"start": window.start, "end": window.end})})
            if l.routine and not l.routine.start and window and window.start else l
            for l in m.places
        ]
        people.append(m.model_copy(update={
            "cues": m.cues or d["cues"], "links": m.links or d["links"], "places": places,
            "pets": m.pets or d.get("pets", []),
            "facts": m.facts or d["facts"],
        }))
    follow_ups = list(parsed.follow_ups)
    for t in threads:  # the model's own follow-ups win; capture adds kinds and any it missed
        match = next((i for i, f in enumerate(follow_ups) if _overlap(f.text, t.text)), None)
        if match is None:
            follow_ups.append(t)
        elif follow_ups[match].kind == "ask" and t.kind != "ask":
            follow_ups[match] = follow_ups[match].model_copy(update={"kind": t.kind})
    return parsed.model_copy(update={"people": people, "follow_ups": follow_ups})


def _overlap(a: str, b: str) -> bool:
    words = lambda s: {w for w in re.findall(r"[a-z]{4,}", s.lower())}  # noqa: E731
    wa, wb = words(a), words(b)
    return bool(wa & wb) and len(wa & wb) >= min(len(wa), len(wb)) / 2


def ground(parsed: Parsed, note: str, known: list[dict] = ()) -> Parsed:
    lowered = note.lower()
    known_names = {n.lower() for p in known for n in [p["name"], *(p.get("aka") or "").split(",")] if n.strip()}
    known_names = {n.strip() for n in known_names}
    looks_like_question = note.rstrip().endswith("?") or bool(re.match(r"\s*(who|what|when|where|did|how|remind me|tell me)\b", lowered))
    intent = parsed.intent if parsed.intent == "log" or looks_like_question else "log"

    friends = re.search(r"\b(?:my|is a|is my|are|are my) (best |close |good )?friends?\b", lowered)
    group_circle = ("close" if friends and friends.group(1) in ("best ", "close ") else "friend") if friends else None

    # Facts and follow-ups must rest on something the note says ("studio" → "ask how the studio
    # launch went"), not just a name: "Joseph's birthday" from a note about tennis is invented. A
    # fact also can't add a when the note never gave ("every Saturday morning").
    names = {w.lower() for p in parsed.people for w in p.name.split()}
    filler = {"ask", "about", "next", "time", "their", "they", "them", "with", "from", "this", "that", "went", "going"}
    def grounded(text: str) -> bool:
        words = [w for w in re.findall(r"[a-z]+", text.lower().replace("'s", "")) if len(w) > 3 and w not in names | filler]
        return any(re.search(rf"\b{w[:5]}", lowered) for w in words)
    def stated(fact: str) -> bool:
        specifics = re.findall(rf"\b(?:{_WHEN_WORDS}|\d+)\b", fact.lower())
        return grounded(fact) and all(re.search(rf"\b{re.escape(w[:5])}", lowered) for w in specifics)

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
        if not re.search(r"\d", note):  # hours the note never gave
            links = [l.model_copy(update={"routine": l.routine.model_copy(update={"start": None, "end": None})})
                     if l.routine else l for l in links]
        circle = group_circle if group_circle and m.circle == "acquaintance" else m.circle
        facts = [f for f in m.facts if stated(f)]
        cues = [c for c in m.cues if _supported(c, note)]
        ties = [] if intent == "ask" else [
            l for l in m.links
            if l.person.lower() != m.name.lower()
            and (_supported(l.person.split()[0], note) or l.person.lower() in known_names)
            and re.search(_LINK_CUES[l.kind], lowered)
        ]
        pets = [pet for pet in m.pets if _supported(pet.name, note)]
        people.append(m.model_copy(update={"places": links, "circle": circle, "facts": facts, "cues": cues,
                                           "links": ties, "pets": pets}))

    place = parsed.place if _real_place(parsed.place, note) else None

    follow_ups = [] if intent == "ask" else [f for f in parsed.follow_ups if grounded(f.text)]

    return parsed.model_copy(update={
        "intent": intent, "people": people, "place": place,
        "place_category": parsed.place_category if place else None, "follow_ups": follow_ups,
        "pets": [pet for pet in parsed.pets if _supported(pet.name, note)],
    })


class ClaudeReader:
    """Calls Claude with a tight timeout, so a text message still gets a timely reply."""

    def __init__(self, model: str, timeout: float = 30.0):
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
        return ground(enrich(validate(raw, "Claude"), text, now), text, known)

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

    def warm(self) -> None:
        """Load the model into memory now, so the first note isn't the one that waits for it."""
        def load() -> None:
            body = json.dumps({"model": self.model, "keep_alive": "30m"}).encode()
            req = urllib.request.Request(f"{self.url}/api/generate", data=body,
                                         headers={"Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=120).close()  # noqa: S310 — your own server
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                log.warning("Could not preload %s: %s", self.model, e)
        threading.Thread(target=load, daemon=True).start()

    def parse(self, text: str, known: list[dict], now: datetime) -> Parsed:
        raw = self._chat(LITE_PROMPT, parse_request(text, known, now), LITE_SCHEMA)
        return ground(enrich(validate(raw, "Ollama"), text, now), text, known)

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
    Practice Class School Work Church Temple Mosque Mass Campus Office Home Brunch Practice Rehearsal
    Mon Tue Tues Wed Thu Thur Thurs Fri Sat Sun Weekdays Weekends""".split()
)
# Short all-caps names ("EJ", "JJ") count in a list of people, after "with"/"friend", or starting a
# sentence ("EJ is a close friend"), unless they're a common acronym.
_INITIALS_RE = re.compile(r"(?:^|[.!?]\s+|,|&|(?i:\band\b|\bwith\b|\bw/?|\bfriends?\b|\bsaw\b|\bmet\b))\s*([A-Z]{2,3})\b(?![A-Za-z])")
_ACRONYMS = set(
    """ASU UCSD UCLA USC UCI SDSU NYU MIT BYU UW UT LA SF SD NYC DC US USA UK EU AI ML IT HR PR PM AM
    OK CEO CTO CFO COO VP MBA PHD MD ER ICU TV DM FYI BTW LOL OMG IRL TBH ASAP RSVP BBQ NBA NFL MLB YMCA
    REI CVS UPS DMV GYM""".split()
)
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
    ("WORKED_AT", re.compile(rf"\b(?:works?|worked|working|interns?|interned|coaches|teaches|bartends|volunteers)\s+(?:[\w-]+\s+){{0,4}}?(?:at|for)\s+{_PROPER}")),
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


_ORDER = list(_DAYS)
_DAY_WORD = r"(mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*"
_RANGE_RE = re.compile(rf"\b{_DAY_WORD}\s*(?:-|–|—|to|thru|through)\s*{_DAY_WORD}\b")
_HOURS_RE = re.compile(
    r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(?:-|–|—|to|until|til)\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", re.I)


_DAY_TAIL = re.compile(r"(?:\s+(?:Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun)[a-z]*(?:\s*[-–—]\s*\w+)?|\s+Weekdays?|\s+Weekends?)+$")


def _clean_place(name: str) -> str:
    return _DAY_TAIL.sub("", name).strip()


def _hhmm(hour: int, minute: int, meridiem: str | None) -> str:
    if meridiem:
        hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
    return f"{hour:02d}:{minute:02d}"


def _routine(lowered: str) -> Routine | None:
    """'Mon–Fri 5–10am', 'weekday mornings', 'Tuesdays' → a Routine, or None."""
    days: list[str] = []
    if m := _RANGE_RE.search(lowered):
        a, b = _ORDER.index(m.group(1)[:3]), _ORDER.index(m.group(2)[:3])
        days = _ORDER[a:b + 1] if a <= b else _ORDER[a:] + _ORDER[:b + 1]
    elif re.search(r"\bweekdays?\b", lowered):
        days = _ORDER[:5]
    elif re.search(r"\bweekends?\b", lowered):
        days = _ORDER[5:]
    else:
        days = [short for short, full in _DAYS.items() if re.search(rf"\b{full}s?\b|\b{short}s\b", lowered)]
    time_of_day = next((t for t in ("morning", "afternoon", "evening", "night")
                        if f"{t}s" in lowered or f"every {t}" in lowered or f"weekday {t}" in lowered), None)
    start = end = None
    if (m := _HOURS_RE.search(lowered)) and (m.group(3) or m.group(6) or m.group(2) or m.group(5)):
        end_mer = m.group(6)
        start_mer = m.group(3) or (end_mer if end_mer and int(m.group(1)) <= int(m.group(4)) % 12 + (12 if end_mer == "pm" and int(m.group(4)) != 12 else 0) else None)
        if not m.group(3) and end_mer == "pm" and int(m.group(1)) > int(m.group(4)) and int(m.group(4)) != 12:
            start_mer = "am"  # "9-1pm" is nine in the morning to one
        start = _hhmm(int(m.group(1)), int(m.group(2) or 0), start_mer)
        end = _hhmm(int(m.group(4)), int(m.group(5) or 0), end_mer)
        if not time_of_day:
            h = int(start[:2])
            time_of_day = "morning" if h < 12 else "afternoon" if h < 17 else "evening" if h < 21 else "night"
    if not (days or time_of_day or start):
        return None
    return Routine(days=days, time_of_day=time_of_day, start=start, end=end)


# ── capturing the texture of a person from a brain-dump ─────────────────
# "Met Jordan at Mantra Sukha, tall, studies robotics, knows Pranav, grab matcha next week."

_CUE_NOUNS = (
    "beanie hat cap glasses sunglasses beard mustache moustache stubble tattoo tattoos freckles braids dreads "
    "locs curls hair bun ponytail mohawk jacket hoodie scarf boots smile laugh accent voice earrings piercing "
    "piercings nose ring eyes dimples"
).split()
_CUE_ADJ = set(
    "tall short petite lanky bearded bald blonde blond redhead brunette curly tatted soft-spoken loud quiet "
    "bubbly calm funny chill energetic shy warm gentle".split()
)
_FACT_START = re.compile(
    r"^(?:is\s+|was\s+|has\s+been\s+)?(?:studies|studying|majoring|works on|working on|building|builds|training for|"
    r"trains for|plays|loves|into|obsessed with|just|recently|moving|moved|teaches|teaching|coaches|coaching|runs|"
    r"wants to|learning|learns|writing|writes|starting|started|launching|launched|raising|expecting|getting|"
    r"from|grew up|has a|has two|has three|a (?:\w+ )?(?:student|engineer|designer|nurse|teacher|founder|artist|"
    r"chef|developer|researcher|musician|photographer|barista|coach|doctor|lawyer|writer|parent|dad|mom))\b"
)
_THREAD_START = re.compile(
    r"^(?:grab|get|send|ask|bring|lend|return|call|text|invite|follow up|check in|intro|introduce|share|email|"
    r"plan|book|schedule|meet up|catch up|remember to|need to|should|must|i owe|owe|we should|let'?s|promised)\b"
)
_SHARED = re.compile(r"\b(?:lent|lend|recommended|recommends|sent me|shared|book|link|podcast|article|playlist|album|movie|show)\b")
_FAVOR = re.compile(r"\b(?:owe|owes|favor|favour|helped me|help (?:him|her|them) with)\b")
_LINK_PHRASES = [
    ("knows", re.compile(r"\b(?:knows|is friends with|friends with|friend of|mutuals? with)\s+([A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+)?)")),
    ("introduced_by", re.compile(r"\b(?:introduced by|intro'?d by|met (?:through|via))\s+([A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+)?)")),
    ("collaborates_with", re.compile(r"\b(?:works with|working with|collaborates with|teammates with|co-?founded \w+ with|partners with)\s+([A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+)?)")),
]
_TITLE_RE = re.compile(r"\b(?:lent me|lend me|recommended|recommends|sent me|reading|read|watching|watched|listening to|gave me)\s+([^,.;!?]+)")
_INTRO_US = re.compile(r"\b([A-Z][\w'’-]+)\s+introduced\s+(?:us|me)\b")
_PRONOUN = re.compile(r"^(?:he|she|they)(?:'s|’s|'re|’re)?\s+|^(?:he|she|they)\s+(?=\w)", re.I)


_SPECIES = {"puppy": "dog", "pup": "dog", "doggo": "dog", "kitten": "cat", "kitty": "cat", "bunny": "rabbit", "pony": "horse"}
_PET_WORD = (r"(?:guinea pig|dog|doggo|puppy|pup|cat|kitten|kitty|bunny|rabbit|horse|pony|parrot|bird|hamster|gerbil|"
             r"ferret|turtle|tortoise|lizard|gecko|snake|goldfish|fish|chicken|goat|pet)")
_PET_AFTER = re.compile(rf"\b(?:(my|his|her|their|the|a|our)\s+)?(?:new\s+|little\s+|rescue\s+)?({_PET_WORD})s?(?:,\s*|\s+named\s+|\s+called\s+|\s+)([A-Z][a-z'’]+)\b")
_PET_BEFORE = re.compile(rf"\b([A-Z][a-z'’]+),\s+(my|his|her|their|our)\s+(?:new\s+|little\s+|rescue\s+)?({_PET_WORD})\b(?!s?,?\s+(?:named\s+|called\s+)?[A-Z])")


_BREEDS = {  # comma-separated so "toy poodle" and "golden retriever" stay whole
    "dog": [b.strip() for b in (
        "toy poodle, standard poodle, party poodle, poodle, labradoodle, goldendoodle, bernedoodle, doodle, "
        "labrador retriever, labrador, lab, golden retriever, retriever, husky, siberian husky, corgi, pug, beagle, "
        "terrier, jack russell, german shepherd, australian shepherd, shepherd, french bulldog, bulldog, frenchie, "
        "chihuahua, dachshund, border collie, collie, spaniel, cocker spaniel, schnauzer, pit bull, pitbull, boxer, "
        "rottweiler, greyhound, maltese, shih tzu, yorkie, pomeranian, dalmatian, malamute, samoyed, akita, shiba, "
        "bernese, mastiff, heeler, aussie, cockapoo, cavapoo, mutt").split(",")],
    "cat": [b.strip() for b in "tabby, siamese, persian, ragdoll, bengal, sphynx, calico, tuxedo, maine coon".split(",")],
}
_BREED_WORD = "|".join(sorted({b for bs in _BREEDS.values() for b in bs}, key=len, reverse=True))
_BREED_SPECIES = {b: species for species, bs in _BREEDS.items() for b in bs}
# "his dogs' names are: (Kay: party poodle, Juju: toy poodle)", "her cats are Luna and Sol"
_PET_LIST = re.compile(
    rf"\b(?:(my|his|her|their|our)\s+)?({_PET_WORD})s?(?:'s|’s|'|’)?\s+(?:names?\s+(?:are|is)|are|named|called)\s*:?\s*\(?([^.;!?)]+)")
# "Juju: toy poodle", "Kay (standard poodle)", "Biscuit the beagle", "Pepper, a golden retriever"
_PET_BREED = re.compile(rf"\b([A-Z][a-z'’]+)\s*(?::|\(|,\s*an?|\s+the|\s+is\s+an?)\s*((?:[\w/-]+\s+){{0,2}}?({_BREED_WORD}))\b", re.I)


def _species_of(word: str) -> str | None:
    word = word.lower().rstrip("s")
    if word in _BREED_SPECIES:
        return _BREED_SPECIES[word]
    return None if word == "pet" else _SPECIES.get(word, word)


def pets_in(text: str) -> list[tuple[int, str, str | None, bool, str | None]]:
    """(position, name, species, is_yours, breed) for every pet named in a note."""
    found: list[tuple[int, str, str | None, bool, str | None]] = []
    seen: set[str] = set()

    def add(pos: int, name: str, species: str | None, yours: bool, breed: str | None = None) -> None:
        if name in _STOP or name.lower() in ("and", "the", "a", "an") or name.lower() in seen:
            return
        seen.add(name.lower())
        found.append((pos, name, species, yours, breed))

    for m in _PET_LIST.finditer(text):
        species, yours = _species_of(m.group(2)), m.group(1) in ("my", "our")
        for item in re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+|\s*&\s*", m.group(3)):
            if not (nm := re.match(r"\(?\s*([A-Z][a-z'’]+)", item)):
                continue
            breed = re.search(rf"\b((?:[\w/-]+\s+){{0,2}}?(?:{_BREED_WORD}))\b", item[nm.end():], re.I)
            add(m.start() + m.group(0).find(nm.group(1)), nm.group(1),
                _species_of(breed.group(1).split()[-1]) if breed else species, yours, breed.group(1).lower() if breed else None)
    for m in _PET_BREED.finditer(text):
        if m.group(1)[0].isupper():
            add(m.start(), m.group(1), _BREED_SPECIES.get(m.group(3).lower(), "dog"), False, m.group(2).lower())
    for m in _PET_AFTER.finditer(text):
        add(m.start(), m.group(3), _species_of(m.group(2)), m.group(1) in ("my", "our"))
    for m in _PET_BEFORE.finditer(text):
        add(m.start(), m.group(1), _species_of(m.group(3)), m.group(2) in ("my", "our"))
    return sorted(found)


def _due(clause: str, now: datetime | None) -> str | None:
    if now is None:
        return None
    today = now.date()
    if "tomorrow" in clause:
        return (today + timedelta(days=1)).isoformat()
    if "next week" in clause:
        return (today + timedelta(days=7)).isoformat()
    if "this weekend" in clause or "weekend" in clause:
        return (today + timedelta(days=(5 - today.weekday()) % 7 or 7)).isoformat()
    if "next month" in clause:
        return (today + timedelta(days=30)).isoformat()
    for i, short in enumerate(_ORDER):
        if re.search(rf"\b{_DAYS[short]}\b", clause):
            return (today + timedelta(days=(i - today.weekday()) % 7 or 7)).isoformat()
    return None


def _cue(clause: str) -> str | None:
    words = clause.split()
    if not words or len(words) > 5:
        return None
    bare = re.sub(r"^(?:has|have|wears|wearing|always wears|with|in)\s+(?:a|an|the)?\s*", "", clause).strip()
    if len(words) == 1 and words[0] in _CUE_ADJ:
        return bare
    if any(w.rstrip("s") in _CUE_NOUNS or w in _CUE_NOUNS for w in bare.split()) or (bare.split() and bare.split()[0] in _CUE_ADJ):
        return bare
    return None


def capture(text: str, names: list[str], now: datetime | None = None):
    """Cues, facts, links and threads in a brain-dump, each owned by the person named before it.

    Returns (per-name details, link targets that weren't present, follow-ups).
    """
    details = {n: {"cues": [], "facts": [], "links": [], "pets": []} for n in names}
    targets: set[str] = set()
    follow_ups: list[FollowUp] = []
    if not names:
        return details, targets, follow_ups
    lowered = text.lower()

    def owner(pos: int) -> str:
        best, at = names[0], -1
        for n in names:
            for m in re.finditer(rf"\b{re.escape(n.lower())}\b", lowered):
                if at < m.start() < pos or (m.start() < pos and m.start() > at):
                    best, at = n, m.start()
        return best

    for kind, pattern in _LINK_PHRASES:
        for m in pattern.finditer(text):
            target = m.group(1)
            who = owner(m.start())
            if target.lower() != who.lower():
                details[who]["links"].append(PersonLink(person=target, kind=kind))
                targets.add(target)
    for m in _INTRO_US.finditer(text):
        if m.group(1) not in names or len(names) > 1:
            target = m.group(1)
            who = next((n for n in names if n != target), None)
            if who:
                details[who]["links"].append(PersonLink(person=target, kind="introduced_by"))
                targets.add(target)

    for at, pet, species, yours, breed in pets_in(text):
        if not yours:
            details[owner(at + 1)]["pets"].append(PetMention(name=pet, species=species, notes=breed))

    pos = 0
    for raw in re.split(r"(?<=[,.;!?])\s+|\s+-\s+", text):
        start = text.find(raw, pos)
        pos = max(pos, start + len(raw))
        clause = raw.strip(" ,.;!?").strip()
        low = _PRONOUN.sub("", clause.lower()).strip()
        for n in names:  # "Priya lent me Range" → "lent me range"
            if low.startswith(n.lower() + " "):
                low = low[len(n) + 1:]
        if not low or any(n.lower() == low for n in names):
            continue
        who = owner(start + 1)
        if re.search(r"\b(?:knows|friends with|introduced|works with|working with|collaborates)\b", low):
            continue
        if re.search(r"\b(?:lives?|living|moved) (?:in|to)\b|\bworks? (?:at|for)\b|\bgoes to\b", low):
            continue  # standing ties are read separately
        if _THREAD_START.match(low) or re.match(r"^(?:lent me|recommended|owes me|i owe)\b", low):
            kind = "favor" if _FAVOR.search(low) else "shared" if _SHARED.search(low) else "ask"
            text_ = re.sub(r"\s+(?:tomorrow|next week|next month|this weekend|(?:on |this |next )?(?:mon|tues|wednes|thurs|fri|satur|sun)day)$",
                           "", clause, flags=re.I) or clause
            follow_ups.append(FollowUp(person=who, text=text_[0].upper() + text_[1:], due=_due(low, now), kind=kind))
        elif re.search(rf"\b{_PET_WORD}s?\b", low):
            continue  # "her dog Mango" is a pet, read separately
        elif cue := _cue(low):
            details[who]["cues"].append(cue)
        elif _FACT_START.match(low):
            details[who]["facts"].append(re.sub(r"^(?:is|was)\s+", "", low))
    return details, targets, follow_ups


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
            name = _clean_place(m.group(1).strip())
            category = categorize(name.split())
            if category == "other" and relation_type == "LIVES_IN":
                category = "area"
            links.append(PlaceLink(
                place=name, category=category, relation_type=relation_type,
                routine=_routine(lowered) if relation_type != "LIVES_IN" else None, notes=None,
            ))

    place = None
    for m in _PLACE_RE.finditer(text):
        if not any(a <= m.start() < b for a, b in linked_spans):
            place = _clean_place(m.group(1).strip())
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
    titles = [t.span(1) for t in _TITLE_RE.finditer(text)]
    for m in _NAME_RE.finditer(text):
        if any(a <= m.start() < b for a, b in titles):
            continue  # "lent me Range by David Epstein": a book, not people
        words = [w.removesuffix("'s").removesuffix("’s").rstrip("-") for w in m.group(0).split()]
        starts_sentence = m.start() == 0 or text[: m.start()].rstrip().endswith((".", "!", "?"))
        if starts_sentence and words[0].lower().endswith(("ing", "ed", "ly")):
            words = words[1:]  # "Training for a marathon." — capitalized, but not a name
        if text[: m.start()].lower().rstrip().endswith(_NOT_A_PERSON_AFTER):
            continue
        add(m.start(), " ".join(w for w in words if w not in _STOP and w not in place_words))
    for person in known:  # and by any nickname they go by ("EJ" for Elmer)
        for nick in (n.strip() for n in (person.get("aka") or "").split(",")):
            if nick and (m := re.search(rf"\b{re.escape(nick.lower())}\b", lowered)):
                add(m.start(), person["name"])
    taken = {n.strip().lower() for p in known for n in [p["name"], *(p.get("aka") or "").split(",")]}
    for m in _INITIALS_RE.finditer(text):  # "Joseph, EJ, and Mateo", "EJ is a close friend"
        if m.group(1) not in place_words and m.group(1) not in _ACRONYMS and m.group(1).lower() not in taken:
            add(m.start(1), m.group(1))
    found.sort()
    names = [n for _, n in found][:6]
    # "knows Pranav": Pranav is someone Jordan knows, not someone who was there. "Her puppy, Miso":
    # Miso is a dog.
    found_pets = pets_in(text)
    pet_names = {p[1].lower() for p in found_pets}
    names = [n for n in names if n.lower() not in pet_names]
    _, link_targets, _ = capture(text, names, now)
    names = [n for n in names if n not in link_targets] or names
    details, _, captured_follow_ups = capture(text, names, now)

    role_match = re.search(rf"\b({'|'.join(_ROLES)})\b", lowered)
    role = role_match.group(1) if role_match else None
    relation = f"{role} at {place}" if role and place and role not in _FAMILY else role
    friends = re.search(r"\b(?:my|is a|is my|are|are my) (best |close |good )?friends?\b", lowered)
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
    # "…at Mesa Rim, he climbs there weekday mornings 6-8am": a window at the place you met.
    window = _routine(lowered)
    if (place and names and window and (window.start or window.days) and not any(l.routine for l in links)
            and re.search(r"\b(?:there|usually|always|every|shifts?|works|regular)\b", lowered)):
        stay = PlaceLink(place=place, category=categorize(place.split()), relation_type="FREQUENTS", routine=window, notes=None)
        links.append(stay)
        link_owner[id(stay)] = names[0]
    people = [
        PersonMention(
            name=n,
            relation=relation if i == 0 else None,
            circle="family" if role in _FAMILY and i == 0 else group_circle,
            facts=details[n]["facts"],
            places=[link for link in links if link_owner[id(link)] == n],
            cues=details[n]["cues"],
            links=details[n]["links"],
            pets=details[n]["pets"],
        )
        for i, n in enumerate(names)
    ]
    summary = " ".join(text.split())
    if len(summary) > 500:
        summary = summary[:499].rstrip() + "…"
    return Parsed(
        intent=intent, people=people, place=place,
        place_category=categorize(place.split()) if place else None,
        occurred_at=_when(lowered, now), summary=summary, follow_ups=captured_follow_ups if intent == "log" else [],
        pets=[PetMention(name=n, species=s, notes=b) for _, n, s, yours, b in found_pets if yours] if intent == "log" else [],
    )
