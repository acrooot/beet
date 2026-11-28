"""Measure how well a reader turns notes into memory.

    python -m beet.evaluate                                   # the free offline reader
    python -m beet.evaluate --reader ollama --model qwen2.5:3b
    python -m beet.evaluate --reader claude --model claude-haiku-5-5

Cases live in evals/notes.jsonl: a note, the people Beet already knows, and what a careful
human would extract. Every case is read against the same fixed "now", so runs are
comparable over time. Results are printed and saved to evals/results/.

Matching is deliberately forgiving about form and strict about substance: "Professor Lee"
matches "Lee" and "The Lost Abbey" matches "Lost Abbey", but a missed person, an invented
one, or the wrong relation counts against the reader.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .parse import ClaudeReader, OllamaReader, Parsed, Unavailable, heuristic_parse

ROOT = Path(__file__).resolve().parent.parent / "evals"
NOW = datetime(2026, 11, 27, 14, 30, tzinfo=ZoneInfo("America/Los_Angeles"))  # a Friday afternoon
TITLES = {"mr", "mrs", "ms", "miss", "dr", "prof", "professor", "coach", "aunt", "uncle", "grandma", "grandpa"}


# ── normalization & matching ───────────────────────────────────────────

def _words(s: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", s.lower().replace("'", "").replace("’", ""))]


def name_key(s: str) -> tuple[str, ...]:
    return tuple(w for w in _words(s) if w not in TITLES)


def names_match(a: str, b: str) -> bool:
    ka, kb = set(name_key(a)), set(name_key(b))
    return bool(ka and kb) and (ka <= kb or kb <= ka)  # "Chris" ~ "Chris Nguyen"


def place_key(s: str | None) -> str:
    words = _words(s or "")
    return " ".join(words[1:] if words[:1] == ["the"] else words)


def places_match(a: str | None, b: str | None) -> bool:
    ka, kb = place_key(a), place_key(b)
    return ka == kb or (bool(ka) and bool(kb) and (ka in kb or kb in ka))


def _match_count(expected: list, got: list, same) -> int:
    """Greedy one-to-one matches, so one prediction can't satisfy two expectations."""
    remaining, hits = list(got), 0
    for e in expected:
        for i, g in enumerate(remaining):
            if same(e, g):
                hits += 1
                del remaining[i]
                break
    return hits


# ── scoring one case ───────────────────────────────────────────────────

@dataclass
class CaseResult:
    id: str
    checks: dict[str, bool] = field(default_factory=dict)
    misses: list[str] = field(default_factory=list)
    counts: dict[str, tuple[int, int, int]] = field(default_factory=dict)  # field → (hits, predicted, expected)
    seconds: float = 0.0
    error: str | None = None

    @property
    def exact(self) -> bool:
        return not self.error and all(self.checks.values())


def score(case: dict, parsed: Parsed | None) -> CaseResult:
    exp = case["expect"]
    r = CaseResult(case["id"])
    if parsed is None:
        parsed = Parsed(intent="log", people=[], place=None, summary="", follow_ups=[])

    want_intent = exp.get("intent", "log")
    r.checks["intent"] = parsed.intent == want_intent
    if not r.checks["intent"]:
        r.misses.append(f"intent: expected {want_intent}, got {parsed.intent}")

    got_people = [p.name for p in parsed.people]
    hits = _match_count(exp["people"], got_people, names_match)
    r.counts["people"] = (hits, len(got_people), len(exp["people"]))
    r.checks["people"] = hits == len(exp["people"]) == len(got_people)
    if not r.checks["people"]:
        r.misses.append(f"people: expected {exp['people']}, got {got_people}")

    if "place" in exp or parsed.place:
        want = exp.get("place")
        ok = places_match(want, parsed.place) if want else not parsed.place
        r.checks["place"] = ok
        if not ok:
            r.misses.append(f"place: expected {want!r}, got {parsed.place!r}")

    got_links = [(m.name, link.place, link.relation_type) for m in parsed.people for link in m.places]
    want_links = [tuple(x) for x in exp.get("links", [])]
    same_link = lambda e, g: names_match(e[0], g[0]) and places_match(e[1], g[1]) and e[2] == g[2]  # noqa: E731
    hits = _match_count(want_links, got_links, same_link)
    r.counts["links"] = (hits, len(got_links), len(want_links))
    if want_links or got_links:
        r.checks["links"] = hits == len(want_links) == len(got_links)
        if not r.checks["links"]:
            r.misses.append(f"links: expected {want_links}, got {got_links}")

    r.checks["when"], why = _check_when(exp.get("when"), parsed.occurred_at)
    if not r.checks["when"]:
        r.misses.append(f"when: {why}")

    for name, circle in exp.get("circles", {}).items():
        got = next((p.circle for p in parsed.people if names_match(name, p.name)), None)
        r.checks[f"circle:{name}"] = got == circle
        if got != circle:
            r.misses.append(f"circle of {name}: expected {circle}, got {got}")
    return r


def _check_when(want: dict | None, got: str | None) -> tuple[bool, str]:
    try:
        when = datetime.fromisoformat(got).replace(tzinfo=None) if got else None
    except ValueError:
        return False, f"unreadable time {got!r}"
    if want is None:  # "just now": no time, or a time within the hour
        ok = when is None or (when.date() == NOW.date() and abs(when.hour - NOW.hour) <= 1)
        return ok, f"expected no time, got {got}"
    if when is None:
        return False, f"expected day {want['day']:+d}" + (f" at {want['hour']}:00" if want["hour"] is not None else "") + ", got none"
    day_ok = (when.date() - NOW.date()).days == want["day"]
    hour_ok = want["hour"] is None or when.hour == want["hour"]
    return day_ok and hour_ok, f"expected day {want['day']:+d} hour {want['hour']}, got {got}"


# ── running a reader over the set ──────────────────────────────────────

def load_cases(path: Path = ROOT / "notes.jsonl") -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def run(reader_name: str, model: str | None, cases: list[dict]) -> list[CaseResult]:
    if reader_name == "ollama":
        reader = OllamaReader(model or "qwen2.5:3b", timeout=120)
    elif reader_name == "claude":
        reader = ClaudeReader(model or "claude-opus-5-5", timeout=60)
    else:
        reader = None

    results = []
    for case in cases:
        known = [{"name": n, "relation": None} for n in case.get("known", [])]
        start = time.perf_counter()
        parsed, error = None, None
        try:
            parsed = reader.parse(case["note"], known, NOW) if reader else heuristic_parse(case["note"], known, [], NOW)
        except Unavailable as e:
            error = str(e.__cause__ or e) or "reader unavailable"
        result = score(case, parsed)
        result.seconds = time.perf_counter() - start
        result.error = error
        results.append(result)
    return results


def summarize(results: list[CaseResult]) -> dict:
    def f1(field_name: str) -> dict:
        hits = sum(r.counts[field_name][0] for r in results)
        predicted = sum(r.counts[field_name][1] for r in results)
        expected = sum(r.counts[field_name][2] for r in results)
        p = hits / predicted if predicted else 1.0
        rcl = hits / expected if expected else 1.0
        return {"precision": round(p, 3), "recall": round(rcl, 3), "f1": round(2 * p * rcl / (p + rcl), 3) if p + rcl else 0.0}

    def accuracy(prefix: str) -> float | None:
        vals = [ok for r in results for k, ok in r.checks.items() if k == prefix or k.startswith(prefix + ":")]
        return round(sum(vals) / len(vals), 3) if vals else None

    times = sorted(r.seconds for r in results)
    return {
        "cases": len(results),
        "exact": round(sum(r.exact for r in results) / len(results), 3),
        "intent": accuracy("intent"),
        "people": f1("people"),
        "place": accuracy("place"),
        "links": f1("links"),
        "when": accuracy("when"),
        "circle": accuracy("circle"),
        "errors": sum(bool(r.error) for r in results),
        "seconds": {"mean": round(statistics.mean(times), 3), "p50": round(times[len(times) // 2], 3),
                    "p90": round(times[int(len(times) * 0.9) - 1], 3)},
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reader", choices=["offline", "ollama", "claude"], default="offline")
    ap.add_argument("--model")
    ap.add_argument("--quiet", action="store_true", help="hide the per-case misses")
    args = ap.parse_args()

    cases = load_cases()
    label = args.reader + (f" · {args.model}" if args.model else "")
    print(f"Evaluating {label} on {len(cases)} notes…", flush=True)
    results = run(args.reader, args.model, cases)
    summary = summarize(results)

    pct = lambda v: "  n/a" if v is None else f"{v * 100:5.1f}%"  # noqa: E731
    print(f"\n  fully correct  {pct(summary['exact'])}")
    print(f"  intent         {pct(summary['intent'])}")
    p = summary["people"]
    print(f"  people F1      {pct(p['f1'])}   (precision {pct(p['precision']).strip()}, recall {pct(p['recall']).strip()})")
    print(f"  place          {pct(summary['place'])}")
    print(f"  ties F1        {pct(summary['links']['f1'])}")
    print(f"  time           {pct(summary['when'])}")
    print(f"  circle         {pct(summary['circle'])}")
    s = summary["seconds"]
    print(f"  speed          {s['mean']:.2f}s mean · {s['p90']:.2f}s p90" + (f" · {summary['errors']} errors" if summary["errors"] else ""))

    if not args.quiet:
        print("\nMisses:")
        for r in results:
            for miss in ([f"error: {r.error}"] if r.error else []) + r.misses:
                print(f"  {r.id:22} {miss}")

    out = ROOT / "results"
    out.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^a-z0-9.]+", "-", label.lower()).strip("-")
    path = out / f"{stamp}-{slug}.json"
    path.write_text(json.dumps({"reader": args.reader, "model": args.model, "summary": summary,
                                "cases": [r.__dict__ for r in results]}, indent=2, default=str))
    print(f"\nSaved {path.relative_to(ROOT.parent)}")


if __name__ == "__main__":
    main()
