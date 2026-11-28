"""Grounding, the evaluation scorer, and choosing a reader."""

from __future__ import annotations

import pytest

from beet.app import choose_reader
from beet.evaluate import NOW, load_cases, names_match, places_match, run, score, summarize
from beet.parse import ClaudeReader, OllamaReader, Parsed, PersonMention, PlaceLink, Unavailable, ground

from test_beet import settings


def person(name, circle="acquaintance", places=()):
    return PersonMention(name=name, relation=None, circle=circle, facts=[], places=list(places))


def link(place, relation):
    return PlaceLink(place=place, category="other", relation_type=relation, routine=None, notes=None)


# ── grounding ───────────────────────────────────────────────────────────

def test_grounding_removes_what_the_note_does_not_say():
    note = "Brunch at Lofty Coffee with Hannah"
    raw = Parsed(
        intent="ask", place="Carlsbad Coffee Shop", summary="",
        people=[person("Hannah", places=[link("Lofty Coffee", "FREQUENTS"), link("<town>", "LIVES_IN")]),
                person("Devin")],
        follow_ups=[],
    )
    g = ground(raw, note)
    assert g.intent == "log"                     # no question in the note
    assert g.place is None                       # a place the note never names
    assert [p.name for p in g.people] == ["Hannah"]  # a person the note never names
    assert g.people[0].places == []              # no tie cue, and a copied placeholder


def test_grounding_keeps_supported_ties_and_lifts_friends():
    note = "Met my friends Olivia and Sam, she works at Qualcomm and lives in Carmel Valley"
    raw = Parsed(
        intent="log", place=None, summary="",
        people=[person("Olivia", places=[link("Qualcomm", "WORKED_AT"), link("Carmel Valley", "LIVES_IN")]),
                person("Sam", circle="close")],
        follow_ups=[],
    )
    g = ground(raw, note)
    assert [(l.place, l.relation_type) for l in g.people[0].places] == [("Qualcomm", "WORKED_AT"), ("Carmel Valley", "LIVES_IN")]
    assert g.people[0].circle == "friend" and g.people[1].circle == "close"  # raises, never lowers


def test_grounding_drops_invented_follow_ups_but_keeps_real_ones():
    from beet.parse import FollowUp
    raw = Parsed(intent="log", place=None, summary="", people=[person("Joseph"), person("Maya")], follow_ups=[
        FollowUp(person="Joseph", text="Joseph's birthday", due=None),             # never mentioned
        FollowUp(person="Maya", text="Ask Maya how the studio launch went", due=None),  # rests on "studio"
    ])
    g = ground(raw, "tennis with Joseph, and Maya is opening a studio next month")
    assert [f.text for f in g.follow_ups] == ["Ask Maya how the studio launch went"]


def test_grounding_rejects_calls_as_places_and_keeps_known_names():
    g = ground(Parsed(intent="log", place="Zoom call", people=[person("Devin")], summary="", follow_ups=[]),
               "zoom call w dev", known=[{"name": "Devin"}])
    assert g.place is None and [p.name for p in g.people] == ["Devin"]


# ── the scorer ──────────────────────────────────────────────────────────

def test_matching_is_forgiving_about_form_only():
    assert names_match("Professor Lee", "Lee") and names_match("Chris", "Chris Nguyen")
    assert not names_match("Sam", "Samantha")
    assert places_match("The Lost Abbey", "Lost Abbey") and places_match("Trader Joe's", "trader joes")
    assert not places_match("Blue Bottle", "Northwind")


def test_score_flags_invented_people_and_wrong_ties():
    case = {"id": "x", "note": "", "expect": {"people": ["Priya"], "place": "Blue Bottle",
                                             "links": [["Priya", "Northwind", "WORKED_AT"]]}}
    good = Parsed(intent="log", place="Blue Bottle", summary="", follow_ups=[],
                  people=[person("Priya", places=[link("Northwind", "WORKED_AT")])])
    assert score(case, good).exact
    bad = good.model_copy(update={"people": [person("Priya", places=[link("Blue Bottle", "FREQUENTS")]), person("Zoom")]})
    r = score(case, bad)
    assert not r.exact and not r.checks["people"] and not r.checks["links"]


def test_offline_reader_runs_over_the_whole_set():
    cases = load_cases()
    assert len(cases) >= 40 and len({c["id"] for c in cases}) == len(cases)
    summary = summarize(run("offline", None, cases))
    assert summary["cases"] == len(cases) and summary["errors"] == 0
    assert summary["exact"] >= 0.6  # a regression floor for the free reader


def test_an_unreachable_local_model_falls_back_instead_of_crashing():
    reader = OllamaReader("x", url="http://127.0.0.1:9", timeout=0.5)  # nothing listens on port 9
    with pytest.raises(Unavailable):
        reader.parse("coffee with Devin", [], NOW)


# ── choosing a reader ───────────────────────────────────────────────────

def test_reader_selection(tmp_path):
    assert choose_reader(settings(tmp_path)) is None
    local = choose_reader(settings(tmp_path, ollama_model="qwen2.5:3b"))
    assert isinstance(local, OllamaReader) and local.model == "qwen2.5:3b"
    assert isinstance(choose_reader(settings(tmp_path, ai_enabled=True, ollama_model="qwen2.5:3b")), ClaudeReader)
    assert isinstance(choose_reader(settings(tmp_path, ai_enabled=True, reader="ollama")), OllamaReader)
    assert choose_reader(settings(tmp_path, reader="claude")) is None  # asked for Claude, but no key


def test_grounding_drops_facts_with_details_the_note_never_gave():
    m = PersonMention(name="Elmer", relation=None, circle="friend", places=[],
                      facts=["climbing at Mesa Rim every Saturday morning", "climbs at Mesa Rim"])
    g = ground(Parsed(intent="log", place=None, people=[m], summary="", follow_ups=[]), "Climbing with Elmer at Mesa Rim")
    assert g.people[0].facts == ["climbs at Mesa Rim"]
