"""Nicknames and renames: friends called EJ or JJ, and fixing who's who."""

from __future__ import annotations

from beet.parse import heuristic_parse

from test_beet import brain  # noqa: F401 — fixture


def names(b):
    return {p["name"]: p for p in b.store.people()}


def test_initials_count_as_names_but_acronyms_do_not():
    assert [p.name for p in heuristic_parse("EJ is a close friend", []).people] == ["EJ"]
    assert heuristic_parse("EJ is a close friend", []).people[0].circle == "close"
    assert [p.name for p in heuristic_parse("Lunch w JJ and Priya", []).people] == ["JJ", "Priya"]
    assert [p.name for p in heuristic_parse("Saw JJ. He goes to ASU", []).people] == ["JJ"]
    assert heuristic_parse("The ER was packed tonight", []).people == []


def test_the_notes_from_the_screenshot(brain):
    brain.handle("EJ is a close friend", "web")
    assert names(brain)["EJ"]["circle"] == "close"

    brain.handle("Elmer (EJ)", "web")  # a name, with the nickname they go by
    reply = brain.handle("rename Elmer to EJ", "web")
    assert reply.kind == "names" and "same person" in reply.text
    people = names(brain)
    assert list(people) == ["EJ"] and people["EJ"]["aka"] == "Elmer"
    assert people["EJ"]["moments"] == 2 and people["EJ"]["circle"] == "close"  # nothing lost in the merge
    assert len(brain.store.moments(limit=10)) == 2  # the command itself is not a moment


def test_rename_keeps_the_old_name_as_a_nickname(brain):
    brain.handle("Coffee with Elmer at Pannikin", "web")
    assert "Elmer is EJ now" in brain.handle("rename Elmer to EJ", "web").text
    brain.handle("tennis with elmer", "web")  # the old name still finds them
    p = names(brain)["EJ"]
    assert p["aka"] == "Elmer" and p["moments"] == 2


def test_goes_by_adds_a_nickname_that_later_notes_recognize(brain):
    brain.handle("Dinner with Jonathan", "web")
    assert brain.handle("Jonathan goes by JJ", "web").text == "Got it: Jonathan goes by JJ."
    brain.handle("JJ and I went climbing", "web")
    assert list(names(brain)) == ["Jonathan"] and names(brain)["Jonathan"]["moments"] == 2


def test_inline_nickname_is_remembered(brain):
    brain.handle("Met Elmer (EJ) at the climbing gym", "web")
    brain.handle("Bouldering with EJ", "web")
    p = names(brain)["Elmer"]
    assert p["aka"] == "EJ" and p["moments"] == 2


def test_renaming_someone_unknown_says_so(brain):
    assert "don't know anyone called Zed" in brain.handle("rename Zed to Z", "web").text


def test_a_model_reading_a_nickname_as_a_second_person_is_merged(tmp_path):
    from zoneinfo import ZoneInfo

    from beet.brain import Brain
    from beet.parse import Parsed, PersonMention
    from beet.store import Store

    class TwoPeople:
        model = "fake"

        def parse(self, text, known, now):
            mk = lambda n: PersonMention(name=n, relation=None, circle="friend", facts=[])  # noqa: E731
            return Parsed(intent="log", place=None, people=[mk("Elmer"), mk("EJ")], summary=text, follow_ups=[])

    b = Brain(Store(tmp_path / "beet.db"), ZoneInfo("America/Los_Angeles"), reader=TwoPeople())
    b.handle("Climbing with Elmer (EJ)", "web")
    assert [(p["name"], p["aka"]) for p in b.store.people()] == [("Elmer", "EJ")]
