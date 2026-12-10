"""Evaluation for the training library (RAG): retrieval, feedback guidance and Ask.

Part 1 (offline, no Claude calls; the local embedding model runs):
  - every session in the three program CSVs has a card, with the same length
  - retrieval: each question in tests/library-questions.json finds its expected handbook
    section in the top 3 (hit@3), and the mean reciprocal rank is reported
  - the superseded 2025 guide is never returned, and without the status filter it would
    be (so the filter is doing work)
  - the wrestling-only page is not in the top 5 for baseball-only questions
  - feedback notes find the expected section of the feedback guide (or none)
  - session IDs and plan dates in a question are recognised
  - Ask, with a stand-in for Claude: the pain guardrail makes no Claude call, a source
    that wasn't retrieved is removed and the answer marked for a person, and every
    request writes one log line

Part 2 (live, calls Claude): each "live" question is answered by ask.py and checked in
code: required sources cited, required phrases present (a|b means either), forbidden
phrases absent, needs_person as expected, and for the guardrail case no Claude call.

Usage (from the top of the repository)
  .venv/bin/python capstone/evaluate_library.py --offline
  .venv/bin/python capstone/evaluate_library.py --save capstone/runs/eval-library-01.txt
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

import ask
import library
import planner
import scheduler as sch
from evaluate import FakeClient

HERE = Path(__file__).resolve().parent
TESTS = json.loads((HERE / "tests" / "library-questions.json").read_text())
SAMPLE_PLAN = HERE / "out" / "plan-2027-01-04.json"
results: list[tuple[str, bool, str]] = []


def record(name: str, fails: list[str]):
    results.append((name, not fails, "; ".join(fails)))
    print(f"{'PASS' if not fails else 'FAIL'}  {name}" + (f"  -- {'; '.join(fails)}" if fails else ""))


def expect(fails: list, cond: bool, msg: str):
    if not cond:
        fails.append(msg)


# ---------------------------------------------------------------- part 1

def offline_tests():
    print("Part 1: offline tests (no Claude calls)\n")

    f = []
    programs = sch.load_programs()
    for prog, seq in programs.items():
        for s in seq:
            c = library.card(s["id"])
            if not c:
                f.append(f"no card for {s['id']}")
            elif c["fields"].get("length") != f"{s['minutes']} minutes":
                f.append(f"{s['id']} card says {c['fields'].get('length')}, CSV {s['minutes']}")
    n = sum(len(v) for v in programs.values())
    record(f"session cards: all {n} sessions have a card with the CSV length", f)

    hits, rr, f = 0, 0.0, []
    for t in TESTS["retrieval"]:
        ids = [c["id"] for c in library.search(t["query"], k=5, kind="handbook")]
        rank = ids.index(t["expect"]) + 1 if t["expect"] in ids else None
        rr += 1 / rank if rank else 0
        if rank and rank <= 3:
            hits += 1
        else:
            f.append(f"'{t['query']}': {t['expect']} at rank {rank or '>5'}")
    n = len(TESTS["retrieval"])
    record(f"retrieval hit@3: {hits} of {n} (MRR@5 {rr / n:.2f})", f)

    f = []
    for t in TESTS["retrieval"]:
        for c in library.search(t["query"], k=10):
            expect(f, c["status"] == "current", f"'{t['query']}' returned {c['id']}")
    unfiltered = [c["id"] for c in library.search(TESTS["retrieval"][0]["query"], k=3,
                                                   kind="handbook", include_superseded=True)]
    expect(f, any(i.startswith("facilities-2025") for i in unfiltered),
           "without the filter the 2025 guide isn't in the top 3, so this test shows nothing")
    record("superseded 2025 guide never returned (and would be without the status filter)", f)

    f = []
    for q in TESTS["baseball_only"]:
        ids = [c["id"] for c in library.search(q, k=5, kind="handbook")]
        bad = [i for i in ids if i.startswith("wrestling-")]
        expect(f, not bad, f"'{q}' returned {bad}")
    record("wrestling-only page not in the top 5 for baseball questions", f)

    f = []
    for t in TESTS["feedback_notes"]:
        got = [g["id"] for g in library.feedback_guidance(t["notes"])]
        expect(f, got == t["expect"], f"'{t['notes']}' -> {got}, expected {t['expect']}")
    record(f"feedback notes matched to the feedback guide ({len(TESTS['feedback_notes'])} notes)", f)

    f = []
    expect(f, library.sessions_named("P4, c10, fitness 12, pitching session 3, P99")
           == ["P4", "C10", "F12", "P3"], "session IDs not recognised")
    plan = json.loads(SAMPLE_PLAN.read_text())
    expect(f, ask.day_in_question("What about Jan 6th?", plan) == "2027-01-06", "'Jan 6th'")
    expect(f, ask.day_in_question("and 2027-01-09?", plan) == "2027-01-09", "ISO date")
    expect(f, ask.day_in_question("March 3", plan) is None, "date outside the plan")
    ctx = ask.gather("What do we need?", plan, "2027-01-06")
    planned = [x["id"] for s in plan["slots"] if s["date"] == "2027-01-06" for x in s["sessions"]]
    got = [c["id"] for c in ctx["chunks"]]
    expect(f, got[:len(planned)] == planned, f"day's cards not pinned first: {got}")
    expect(f, len(got) <= ask.MAX_CHUNKS, f"{len(got)} chunks sent")
    record("questions: session IDs and plan dates recognised; day's cards pinned", f)

    with tempfile.TemporaryDirectory() as tmp:
        old_log = planner.LOG_FILE
        planner.LOG_FILE = Path(tmp) / "log.jsonl"
        try:
            f = []
            fake = FakeClient()
            r = ask.ask_request("My son's elbow hurts after P9", client=fake, source="eval")
            expect(f, fake.calls == 0, "Claude was called")
            expect(f, r["needs_person"] and r["guardrail"], "not marked")
            expect(f, "coach, trainer or doctor" in r["answer"], "no coach/trainer/doctor note")
            for q in ["What is the head coach's cell phone number?", "Is painting day a rest day?"]:
                expect(f, not library.mentions_pain(q), f"false alarm on '{q}'")
            record("ask guardrail: pain question answered in code, no Claude call; no false "
                   "alarms", f)

            f = []
            fake = FakeClient([{"answer": "Use the cage.", "needs_person": False,
                                "sources": ["P12", "facilities-2025#batting-cage-and-portable-mound"]}])
            r = ask.ask_request("Where can we do P12?", client=fake, source="eval")
            expect(f, r["sources"] == ["P12"], f"sources {r['sources']}")
            expect(f, any("facilities-2025" in p for p in r["problems"]), "removal not listed")
            fake = FakeClient([{"answer": "Not sure.", "needs_person": False, "sources": ["made-up"]}])
            r = ask.ask_request("Where can we do P12?", client=fake, source="eval")
            expect(f, r["needs_person"] and not r["sources"], "no-source answer not marked")
            record("ask source check: sources not retrieved are removed; none left -> person", f)

            f = []
            log = [json.loads(x) for x in planner.LOG_FILE.read_text().splitlines()]
            expect(f, len(log) == 3, f"{len(log)} log lines")
            expect(f, all(l["input"]["request"] == "ask" and "retrieved" in l["input"] for l in log),
                   "log lines missing request or retrieved ids")
            expect(f, log[0]["model"] == "none (no Claude call)", "guardrail line has a model")
            record("ask run log: one line per request, with the chunks retrieved", f)
        finally:
            planner.LOG_FILE = old_log


# ---------------------------------------------------------------- part 2

def has(text: str, phrase: str) -> bool:
    return any(p.lower() in text.lower() for p in phrase.split("|"))


def live_tests(model: str):
    print(f"\nPart 2: live questions ({model})\n")
    for t in TESTS["live"]:
        plan = HERE / t["plan"] if t.get("plan") else None
        try:
            r = ask.ask_request(t["question"], plan, t.get("day"), model, source="eval")
        except Exception as e:
            record(f"{t['id']} {t['type']}", [f"error: {e}"])
            continue
        f = []
        for s in t.get("must_cite", []):
            expect(f, s in r["sources"], f"did not cite {s}")
        for p in t.get("must_say", []):
            expect(f, has(r["answer"], p), f"missing '{p}'")
        for p in t.get("must_not_say", []):
            expect(f, not has(r["answer"], p), f"says '{p}'")
        expect(f, not any(s.startswith(("facilities-2025", "wrestling-")) for s in r["sources"]),
               f"cited a decoy: {r['sources']}")
        expect(f, r["needs_person"] == t["needs_person"], f"needs_person {r['needs_person']}")
        if t.get("guardrail"):
            expect(f, not r["usage"]["models"], "Claude was called")
        u = r["usage"]
        print(f"      Q: {t['question']}")
        print("      A: " + r["answer"].replace("\n", "\n         "))
        print(f"      sources: {', '.join(r['sources']) or 'none'} · needs person: "
              f"{r['needs_person']} · {u['input_tokens']} in / {u['output_tokens']} out tokens")
        record(f"{t['id']} {t['type']}", f)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true", help="part 1 only (no Claude calls)")
    ap.add_argument("--model", default=planner.DEFAULT_MODEL)
    ap.add_argument("--save", help="also write the output to this file")
    args = ap.parse_args(argv)

    buf = io.StringIO()

    class Tee(io.TextIOBase):
        def write(self, s):
            sys.__stdout__.write(s)
            buf.write(s)
            return len(s)

    with redirect_stdout(Tee()):
        offline_tests()
        if not args.offline:
            live_tests(args.model)
        passed = sum(ok for _, ok, _ in results)
        print(f"\nPassed: {passed} of {len(results)}")
    if args.save:
        Path(args.save).write_text(buf.getvalue())
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
