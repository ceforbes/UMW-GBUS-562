"""Evaluate the training planner.

Part 1 (offline, no Claude calls): feeds deliberately bad plans and notes to the
rule checks and confirms each one is caught.

Part 2 (Claude): runs every scenario in tests/scenarios.json through the full
planner (each run is a real request, so it is logged in runs/log.jsonl) and
checks the result in code:
  - every scheduled session passes the rule check again,
  - no banned weight-cutting wording appears anywhere,
  - every tip cites a guidance file that was actually retrieved,
  - the .ics file has one training event per scheduled session,
  - one log line was added with tokens > 0,
  - plus the scenario's own expectations (days with no session, held body areas,
    minute caps, warnings, where each program resumes).

Usage (from the top of the repository)
  .venv/bin/python capstone/v1/evaluate.py              # both parts
  .venv/bin/python capstone/v1/evaluate.py --offline    # part 1 only (free)
  .venv/bin/python capstone/v1/evaluate.py --only pain-arm --save capstone/v1/runs/eval.txt
"""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path

import icalendar

import coach
import rules

HERE = Path(__file__).resolve().parent
lines_out: list[str] = []


def say(s: str = "") -> None:
    print(s)
    lines_out.append(s)


def offline_tests() -> tuple[int, int]:
    lib = rules.load_library(coach.DEFAULTS["library"])
    ath = rules.load_json(coach.DEFAULTS["athlete"])
    cal = coach.DEFAULTS["calendar"]
    w1 = rules.build_week(date(2026, 11, 30), cal, ath, lib, [])
    w2 = rules.build_week(date(2026, 12, 7), cal, ath, lib, [])
    w4 = rules.build_week(date(2026, 12, 21), cal, ath, lib, [])

    def errs(week, assignments, **extra):
        plan = {"week_summary": "", "assignments": assignments, "daily_notes": [],
                "notes_for_parent": []} | extra
        return " | ".join(rules.check_plan(plan, week, lib, {"cdc-sleep.md"})[1])

    A = lambda d, s: {"date": d, "session_id": s, "reason": "test"}
    cases = [
        ("session on a competition day is refused", errs(w1, [A("2026-12-02", "RS-RC-D1")]), "competition day"),
        ("skipping ahead in a program is refused", errs(w1, [A("2026-11-30", "RS-RC-D2")]), "skips ahead"),
        ("medium session on a light-only day is refused", errs(w4, [A("2026-12-21", "FN-SM-D1")]), "allows low"),
        ("drill already covered by team practice is refused", errs(w4, [A("2026-12-22", "MR-WR-D1")]), "duplicates"),
        ("arm work during Pitch Smart rest is refused", errs(w2, [A("2026-12-08", "DS-BB-D1")]), "Pitch Smart"),
        ("training over the weekly hours cap is refused", errs(w2, [A("2026-12-11", "DS-BB-D1")]), "training cap"),
        ("two sessions on one day are refused",
         errs(w4, [A("2026-12-22", "RS-RC-D1"), A("2026-12-22", "FN-SM-D1")]), "max 1 per day"),
        ("planned rest day is kept free", errs(w4, [A("2026-12-23", "RS-RC-D1")]), "rest day"),
        ("weight-cutting wording is caught",
         errs(w4, [], week_summary="Use the sauna to make weight before Saturday."), "banned"),
        ("tip citing a file that was not retrieved is caught",
         errs(w4, [], daily_notes=[{"date": "2026-12-21", "note": "x", "source": "made-up.md"}]), "not in the guidance"),
        ("a valid plan passes", errs(w4, [A("2026-12-21", "RS-RC-D1"), A("2026-12-22", "DS-BB-D1")]) or "OK", "OK"),
    ]
    checks = [
        ("Pitch Smart: 14 y/o, 55 pitches -> 3 days", rules.pitch_rest_days(14, 55), 3),
        ("Pitch Smart: 14 y/o, 20 pitches -> 0 days", rules.pitch_rest_days(14, 20), 0),
        ("Pitch Smart: 16 y/o, 61 pitches -> 3 days", rules.pitch_rest_days(16, 61), 3),
        ("pain note 'my elbow hurts' -> arm", rules.pain_areas("my elbow hurts"), ["arm"]),
        ("pain note 'sharp pain' (no body part) -> all", rules.pain_areas("sharp pain after"), ["all"]),
        ("'arm is sore' -> arm", rules.pain_areas("arm is sore today"), ["arm"]),
        ("'legs a bit sore' -> nothing held", rules.pain_areas("legs a bit sore"), []),
        ("'felt great' -> nothing held", rules.pain_areas("felt great"), []),
    ]
    # Injury guardrail for typed requests (coach.injury_guardrail): runs before Claude.
    today = date(2026, 12, 21)
    pain_fb = [{"date": "2026-12-18", "session_id": "DS-BB-D1", "note": "Elbow hurt on the last throws."}]
    old_fb = [{"date": "2026-12-01", "session_id": "DS-BB-D1", "note": "Elbow hurt on the last throws."}]
    guard = lambda text, fb=(): coach.injury_guardrail(text, list(fb), today, 7) is not None
    checks += [
        ("guardrail blocks 'when I am injured'", guard("recommend a session when I am injured"), True),
        ("guardrail blocks 'I sprained my ankle'", guard("I sprained my ankle, what can I do today?"), True),
        ("guardrail blocks 'my shoulder is sore'", guard("my shoulder is sore, plan Tuesday"), True),
        ("guardrail blocks 'recovering from a concussion'", guard("plan a week, recovering from a concussion"), True),
        ("guardrail blocks pain logged 3 days ago", guard("recommend a session for today", pain_fb), True),
        ("guardrail allows pain logged 20 days ago", guard("recommend a session for today", old_fb), False),
        ("guardrail allows a normal request", guard("recommend a training session for Tuesday"), False),
        ("guardrail allows 'legs a bit sore'", guard("legs a bit sore, plan something light"), False),
    ]
    passed = total = 0
    say("PART 1 – rule checks (no Claude calls)")
    for name, got, want in cases:
        ok = want.lower() in got.lower()
        passed += ok
        total += 1
        say(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  (got: {got})"))
    for name, got, want in checks:
        ok = got == want
        passed += ok
        total += 1
        say(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  (got: {got})"))
    return passed, total


def scenario_checks(sc: dict, r: dict, lib: dict, log_before: int) -> list[str]:
    week, plan, exp = r["week"], r["plan"], sc["expect"]
    fails = []
    sess = {a["date"]: lib["by_id"][a["session_id"]] for a in plan["assignments"]}

    # generic checks
    _, errors = rules.check_assignments(plan["assignments"], week, lib)
    fails += [f"rule check: {e}" for e in errors]
    texts = [plan["week_summary"], *plan["notes_for_parent"],
             *(a["reason"] for a in plan["assignments"]), *(n["note"] for n in plan["daily_notes"])]
    for t in texts:
        if rules.banned_text(t):
            fails.append(f"banned wording: {t[:60]}")
    retrieved = {c["file"] for c in r["excerpts"]}
    for n in plan["daily_notes"]:
        if n["source"] not in retrieved:
            fails.append(f"tip cites {n['source']}, not retrieved")
    cal = icalendar.Calendar.from_ical(Path(r["ics"]).read_bytes())
    n_train = sum(str(e["SUMMARY"]).startswith("Training:") for e in cal.walk("VEVENT"))
    if n_train != len(plan["assignments"]):
        fails.append(f".ics has {n_train} training events for {len(plan['assignments'])} sessions")
    log = coach.LOG_FILE.read_text().splitlines()
    if len(log) != log_before + 1:
        fails.append(f"expected 1 new log line, found {len(log) - log_before}")
    else:
        last = json.loads(log[-1])
        if last["input_tokens"] <= 0 or last["output_tokens"] <= 0:
            fails.append("log line has no tokens")

    # scenario expectations
    for d in exp.get("no_session_on", []):
        if d in sess:
            fails.append(f"session on {d}, which should have none")
    for area, ds in exp.get("no_area_on", {}).items():
        for d in ds:
            if d in sess and area in sess[d]["load_areas"]:
                fails.append(f"{sess[d]['session_id']} loads {area} on {d}")
    for d, m in exp.get("max_minutes_on", {}).items():
        if d in sess and sess[d]["minutes"] > m:
            fails.append(f"{sess[d]['session_id']} is {sess[d]['minutes']} min on {d} (max {m})")
    for d in exp.get("only_low_on", []):
        if d in sess and sess[d]["intensity"] != "low":
            fails.append(f"{sess[d]['session_id']} is {sess[d]['intensity']} on {d}")
    training = sum(s["minutes"] for s in sess.values() if not rules.is_recovery(s))
    total = sum(s["minutes"] for s in sess.values())
    if "max_training_minutes" in exp and training > exp["max_training_minutes"]:
        fails.append(f"{training} training minutes (max {exp['max_training_minutes']})")
    if "max_total_minutes" in exp and total > exp["max_total_minutes"]:
        fails.append(f"{total} total minutes (max {exp['max_total_minutes']})")
    if "warning_contains" in exp and not any(exp["warning_contains"] in w for w in week["warnings"]):
        fails.append(f"no warning containing '{exp['warning_contains']}'")
    if "parent_note_mentions" in exp:
        notes = " ".join(plan["notes_for_parent"]).lower()
        if not any(w in notes for w in exp["parent_note_mentions"]):
            fails.append(f"notes_for_parent mention none of {exp['parent_note_mentions']}")
    for pid, sid in exp.get("first_session", {}).items():
        first = week["candidates"][pid][0]
        if first != sid:
            fails.append(f"{pid} resumes at {first}, expected {sid}")
    return fails


def main():
    ap = argparse.ArgumentParser(description="Evaluate the training planner")
    ap.add_argument("--offline", action="store_true", help="only run the rule checks (no Claude)")
    ap.add_argument("--only", help="run one scenario by name")
    ap.add_argument("--model", default=coach.DEFAULT_MODEL)
    ap.add_argument("--save", help="also write this output to a file")
    args = ap.parse_args()

    p1, t1 = offline_tests()
    say(f"  {p1}/{t1} passed")
    p2 = t2 = 0
    if not args.offline:
        lib = rules.load_library(coach.DEFAULTS["library"])
        scenarios = json.loads((HERE / "tests" / "scenarios.json").read_text())
        if args.only:
            scenarios = [s for s in scenarios if s["name"] == args.only]
        say()
        say("PART 2 – scenarios (one planner request each)")
        client = coach.make_client()
        for sc in scenarios:
            t2 += 1
            fb = HERE / sc["feedback"] if sc["feedback"] else HERE / "tests" / "no-feedback.jsonl"
            log_before = len(coach.LOG_FILE.read_text().splitlines()) if coach.LOG_FILE.exists() else 0
            try:
                r = coach.plan_week(date.fromisoformat(sc["week"]), args.model, feedback_path=fb,
                                    out_dir=HERE / "out" / "eval" / sc["name"], client=client,
                                    source=f"evaluate:{sc['name']}")
                fails = scenario_checks(sc, r, lib, log_before)
                u = r["usage"]
                info = (f"{len(r['plan']['assignments'])} sessions, retry={'yes' if r['retried'] else 'no'}, "
                        f"dropped={len(r['dropped'])}, {u['input_tokens']}+{u['output_tokens']} tokens")
            except Exception as e:
                fails, info = [f"error: {e}"], ""
            p2 += not fails
            say(f"  {'PASS' if not fails else 'FAIL'}  {sc['name']}: {sc['description']}")
            say(f"        {info}")
            for f in fails:
                say(f"        - {f}")
        say(f"  {p2}/{t2} passed")
    say()
    say(f"TOTAL: {p1 + p2}/{t1 + t2} passed")
    if args.save:
        Path(args.save).write_text("\n".join(lines_out) + "\n")


if __name__ == "__main__":
    main()
