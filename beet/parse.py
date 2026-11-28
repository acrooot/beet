"""Turning a sentence into memory.

Claude does the reading when credentials are present. A small heuristic parser keeps
Beet working offline, during an outage, and in tests — it understands less, but it
never loses what you wrote.
"""

from __future__ import annotations

import logging
import re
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
abbreviations ("coffee w devin", "ran into tara @ the gym"). Turn each note into structured memory.

intent: "ask" if the user is asking Beet to recall something (a question, "remind me \
about…", "who was…"); otherwise "log".

people: everyone the user actually spent time with or meaningfully mentioned. Never the \
user themself. Capitalize names properly. If a name matches someone in the known-people \
list, reuse that exact spelling. For "ask" notes, list the people the question is about.
- relation: a short phrase describing who they are to the user or what they do, only if \
the note says so ("sister", "owner of Oceanside Gym", "Devin's coworker"); otherwise null. \
For a known person, null unless the note gives new information.
- circle: family, close (close friend or partner), friend, or acquaintance. Default to \
acquaintance for someone new unless the note says otherwise.
- facts: things this person would be glad the user remembered: interests, plans, life \
events, preferences, what they're working through. Short phrases written about them \
("training for a marathon", "just adopted a puppy named Miso"). Record only what the note \
states. Never infer sensitive traits or add judgments.

- places: standing ties between this person and a place that the note states, beyond \
where you met today: LIVES_IN ("lives in Encinitas"), WORKED_AT ("works at Northwind", \
"used to work at Qualcomm"), FREQUENTS ("climbs at Mesa Rim most Tuesdays"). Give the \
place as a proper name, its category, and a routine (days, time_of_day) only when the note \
says when they're usually there. notes: a short phrase of context, or null. Empty if none.

place: where this moment happened, as a proper name ("Carlsbad Coffee Shop"), or null. \
Everyone in the note is linked to it as MET_AT; don't repeat it in their places.

place_category: what kind of place that is: gym, cafe, restaurant, bar, campus, office, \
park, event, home, shop, area (a city or neighborhood), or other. Null when place is null.

occurred_at: when the moment happened, as a local ISO datetime (YYYY-MM-DDTHH:MM), only \
if the note says ("at 9am", "yesterday evening", "last Saturday"). Resolve it against the \
current date and time. Null when the note doesn't say, which means just now.

summary: the moment in at most 12 words, in the user's voice, using the people's names \
("Coffee with Devin at Carlsbad Coffee Shop"). For "ask" notes, restate the question.

follow_ups: anything worth bringing up later: birthdays, events, promises, things to ask \
about next time. text is a short phrase naming the person ("Maya's birthday", "Ask Devin \
how the studio launch went"). due is an ISO date (YYYY-MM-DD) when the note implies one, \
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
        "relation_type": {"type": "string", "enum": ["MET_AT", "LIVES_IN", "FREQUENTS", "WORKED_AT"]},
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
        roster = "\n".join(
            f"- {p['name']}" + (f" ({p['relation']})" if p.get("relation") else "") for p in known[:200]
        )
        raw = self._create(
            system=SYSTEM_PROMPT,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
            messages=[
                {
                    "role": "user",
                    "content": f"It is now {now:%A, %B %d, %Y, %H:%M}.\n\n"
                    f"Known people:\n{roster or '(none yet)'}\n\n"
                    f"Note:\n{text}",
                }
            ],
        )
        try:
            return Parsed.model_validate_json(raw)
        except ValidationError as e:
            log.warning("Claude returned unexpected JSON: %s", e)
            raise Unavailable from e

    def answer(self, question: str, notes: str) -> str:
        return self._create(
            system=ANSWER_PROMPT,
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": f"My notes:\n{notes}\n\nQuestion: {question}"}],
        ).strip()


# ── Heuristic fallback ──────────────────────────────────────────────────

_STOP = set(
    """I I'm Im Me My Met Meet Meeting Today Yesterday Tonight This Morning Afternoon Evening The A An
    Had Ran Saw Caught Grabbed Bumped Just Talked Chatted Coffee Lunch Dinner Drinks Breakfast With And
    At On In Into Spoke Called Texted Monday Tuesday Wednesday Thursday Friday Saturday Sunday New Quick
    Great Finally Got Introduced Went Hung Played We She He They Her His Their Who What When Where Did
    Tell Remind How Is Was Were Ask Asked Also Then Later Hi Hey Ok Okay January February March April
    May June July August September October November December Christmas Thanksgiving Easter""".split()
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

    names: list[str] = []
    for person in known:  # known names match in any case — texts are often lowercase
        if re.search(rf"\b{re.escape(person['name'].lower())}\b", lowered):
            names.append(person["name"])
    for m in _NAME_RE.finditer(text):
        words = [w.removesuffix("'s").removesuffix("’s") for w in m.group(0).split()]
        starts_sentence = m.start() == 0 or text[: m.start()].rstrip().endswith((".", "!", "?"))
        if starts_sentence and words[0].lower().endswith(("ing", "ed", "ly")):
            words = words[1:]  # "Training for a marathon." — capitalized, but not a name
        if text[: m.start()].lower().rstrip().endswith(_NOT_A_PERSON_AFTER):
            continue
        words = [w for w in words if w not in _STOP and w not in place_words]
        candidate = " ".join(words)
        if candidate and not any(candidate.lower() == n.lower() for n in names):
            names.append(candidate)

    role_match = re.search(rf"\b({'|'.join(_ROLES)})\b", lowered)
    role = role_match.group(1) if role_match else None
    relation = f"{role} at {place}" if role and place and role not in _FAMILY else role

    people = [
        PersonMention(
            name=n,
            relation=relation if i == 0 else None,
            circle="family" if role in _FAMILY and i == 0 else "acquaintance",
            facts=[],
            places=links if i == 0 else [],  # "he lives in…" almost always means the main person
        )
        for i, n in enumerate(names[:4])
    ]
    summary = " ".join(text.split())
    if len(summary) > 90:
        summary = summary[:87].rstrip() + "…"
    return Parsed(
        intent=intent, people=people, place=place,
        place_category=categorize(place.split()) if place else None,
        occurred_at=_when(lowered, now), summary=summary, follow_ups=[],
    )
