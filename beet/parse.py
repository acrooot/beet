"""Turning a sentence into memory.

Claude does the reading when credentials are present. A small heuristic parser keeps
Beet working offline, during an outage, and in tests — it understands less, but it
never loses what you wrote.
"""

from __future__ import annotations

import logging
import re
from datetime import date
from typing import Literal, Optional

import anthropic
from pydantic import BaseModel, ValidationError

log = logging.getLogger("beet.parse")

Circle = Literal["family", "close", "friend", "acquaintance"]


class PersonMention(BaseModel):
    name: str
    relation: Optional[str]
    circle: Circle
    facts: list[str]


class FollowUp(BaseModel):
    person: str
    text: str
    due: Optional[str]


class Parsed(BaseModel):
    intent: Literal["log", "ask"]
    people: list[PersonMention]
    place: Optional[str]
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

place: where it happened, as a proper name ("Carlsbad Coffee Shop"), or null.

summary: the moment in at most 12 words, in the user's voice, using the people's names \
("Coffee with Devin at Carlsbad Coffee Shop"). For "ask" notes, restate the question.

follow_ups: anything worth bringing up later: birthdays, events, promises, things to ask \
about next time. text is a short phrase naming the person ("Maya's birthday", "Ask Devin \
how the studio launch went"). due is an ISO date (YYYY-MM-DD) when the note implies one, \
resolved against today's date; otherwise null.
"""

_STR_OR_NULL = {"anyOf": [{"type": "string"}, {"type": "null"}]}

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
                },
                "required": ["name", "relation", "circle", "facts"],
                "additionalProperties": False,
            },
        },
        "place": _STR_OR_NULL,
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
    "required": ["intent", "people", "place", "summary", "follow_ups"],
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

    def parse(self, text: str, known: list[dict], today: date) -> Parsed:
        roster = "\n".join(
            f"- {p['name']}" + (f" ({p['relation']})" if p.get("relation") else "") for p in known[:200]
        )
        raw = self._create(
            system=SYSTEM_PROMPT,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
            messages=[
                {
                    "role": "user",
                    "content": f"Today is {today:%A, %B %d, %Y}.\n\n"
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

_PLACE_RE = re.compile(r"\b(?:at|@)\s+(?:the\s+)?([A-Z][\w'&-]*(?:\s+[A-Z][\w'&-]*)*)")
_NAME_RE = re.compile(r"\b[A-Z][a-z'’-]+(?:\s+[A-Z][a-z'’-]+)*")


def heuristic_parse(text: str, known: list[dict], known_places: list[str] = ()) -> Parsed:
    lowered = text.lower()
    intent = "ask" if text.rstrip().endswith("?") or lowered.startswith(_ASK_STARTS) else "log"

    place = None
    if m := _PLACE_RE.search(text):
        place = m.group(1).strip()
    else:
        place = next((p for p in known_places if p.lower() in lowered), None)
    place_words = set(place.split()) if place else set()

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
        )
        for i, n in enumerate(names[:4])
    ]
    summary = " ".join(text.split())
    if len(summary) > 90:
        summary = summary[:87].rstrip() + "…"
    return Parsed(intent=intent, people=people, place=place, summary=summary, follow_ups=[])
