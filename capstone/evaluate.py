"""Evaluation for the 30-day training planner.

Part 1 (offline, no Claude calls): rule tests. Each one checks one rule in code:
session order, skipping, starting over, the 24-hour and 36-hour blocks, the 20/80 split
math, the choice checks, and the whole request (retry, run log, injury re-plan) with a
stand-in for Claude.

Part 2 (live, calls Claude): scenarios in tests/scenarios.json. Each plan is checked
in code by verify_plan: no training in a blocked slot, sessions fit their slot, every
program in order with only allowed skips, programs allowed for the position, the split
within 20% +/- 5 (unless the schedule makes that impossible), the injury hold, and the
run log line.

Usage (from the top of the repository)
  .venv/bin/python capstone/evaluate.py --offline        # part 1 only (free)
  .venv/bin/python capstone/evaluate.py                  # both parts
  .venv/bin/python capstone/evaluate.py --save capstone/runs/eval-run-01.txt
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import planner
import scheduler as sch

HERE = Path(__file__).resolve().parent
PROGRAMS = sch.load_programs()
results: list[tuple[str, bool, str]] = []


def record(name: str, fails: list[str]):
    results.append((name, not fails, "; ".join(fails)))
    print(f"{'PASS' if not fails else 'FAIL'}  {name}" + (f"  -- {'; '.join(fails)}" if fails else ""))


def expect(fails: list, cond: bool, msg: str):
    if not cond:
        fails.append(msg)


def make_schedule(start="2027-01-04", position="both", days=None, event_minutes=None):
    return {"start": start, "position": position, "event_minutes": event_minutes or {},
            "days": days or {}}


def day(available="None", am=0, pm=0, am_ev=(), pm_ev=()):
    return {"available": available, "AM": {"minutes": am, "events": list(am_ev)},
            "PM": {"minutes": pm, "events": list(pm_ev)}}


# ---------------------------------------------------------------- stand-in for Claude

class FakeClient:
    """Answers like Claude would, from the <schedule> in the prompt. `answers` can give
    fixed answers first (as dicts); after those it plans greedily."""

    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.calls = 0
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self.stream))

    def stream(self, **kw):
        resp = self.create(**kw)

        class Stream:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get_final_message(self):
                return resp
        return Stream()

    def create(self, **kw):
        self.calls += 1
        text = kw["messages"][0]["content"]
        ans = self.answers.pop(0) if self.answers else greedy(text)
        return SimpleNamespace(
            stop_reason="end_turn", model="fake-model",
            usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
            content=[SimpleNamespace(type="text", text=json.dumps(ans))])


def greedy(prompt: str) -> dict:
    ctx = json.loads(re.search(r"<schedule>\n(.*?)\n</schedule>", prompt, re.S).group(1))
    target = ctx["target_baseball_session_minutes"]
    baseball = [p for p in ctx["programs_allowed"] if p != "fitness"]
    done, k, slots = 0, 0, []
    for s in ctx["open_slots"]:
        progs = ["fitness"]
        if baseball and done < target and s["minutes"] >= 25:
            progs.append(baseball[k % len(baseball)])
            k += 1
            done += 15
        slots.append({"slot": s["slot"], "programs": progs, "reason": "test"})
    return {"summary": "test plan", "slots": slots, "notes": []}


# ---------------------------------------------------------------- plan checks (used by both parts)

def verify_plan(plan: dict, programs=PROGRAMS) -> list[str]:
    fails = []
    schedule = sch.normalize(plan["schedule"])
    slots = sch.build_slots(schedule)
    comp = sch.competition_blocks(slots)
    inj = sch.injury_blocks(slots, sch.injured_slots(plan))
    rows = {s["key"]: s for s in plan["slots"]}
    allowed = sch.POSITIONS[schedule["position"]]
    ptr = {p: 0 for p in programs}
    for s in slots:
        row = rows[s["key"]]
        sess = row["sessions"]
        locked_fb = any(x.get("feedback") for x in sess)
        if sess and s["key"] in comp:
            fails.append(f"{s['key']}: training in a blocked slot ({comp[s['key']]})")
        if sess and s["key"] in inj and not locked_fb:
            fails.append(f"{s['key']}: training during an injury hold")
        if s["key"] in inj and not locked_fb and row.get("blocked") != sch.INJURY_NOTE:
            fails.append(f"{s['key']}: injury hold has no coach/trainer/doctor note")
        if sess and not s["available"]:
            fails.append(f"{s['key']}: training in a slot that isn't free")
        used = sum(x["minutes"] for x in sess)
        if used > s["minutes"]:
            fails.append(f"{s['key']}: {used} min of sessions in a {s['minutes']} min slot")
        left = s["minutes"]
        for x in sess:
            if x["program"] not in allowed:
                fails.append(f"{s['key']}: {x['program']} not allowed for '{schedule['position']}'")
            seq = programs[x["program"]]
            i = x["number"] - 1
            j = ptr[x["program"]]
            # every session between the pointer and this one must have been too long
            while j != i:
                if seq[j]["minutes"] <= left:
                    fails.append(f"{s['key']}: {x['id']} out of order ({seq[j]['id']} "
                                 f"fits in {left} min but was skipped)")
                    break
                j = (j + 1) % len(seq)
            ptr[x["program"]] = (i + 1) % len(seq)
            left -= x["minutes"]
    sp = sch.measure_split(plan["slots"], sch.event_minutes(slots, schedule["event_minutes"]))
    if abs(sp["baseball_share"] - sch.BASEBALL_TARGET) > sch.TOLERANCE + 1e-9 and \
            not any("split" in w.lower() or "baseball practices alone" in w.lower()
                    or "enough open time" in w.lower() for w in plan["warnings"]):
        fails.append(f"split {sp['baseball_share']:.0%} is off target with no warning")
    if sp != plan["split"]:
        fails.append("saved split doesn't match the sessions")
    return fails


# ---------------------------------------------------------------- part 1: rule tests

def offline_tests():
    print("Part 1: rule tests (no Claude calls)\n")
    P = PROGRAMS

    f = []
    expect(f, {k: len(v) for k, v in P.items()} == {"pitching": 15, "catching": 20, "fitness": 30},
           "program lengths")
    expect(f, P["fitness"][5] == {"id": "F6", "program": "fitness", "number": 6, "minutes": 60,
                                  "focus": "Work Capacity"}, "F6 read wrong")
    record("programs load from the three CSV files", f)

    f, ptr = [], {"pitching": 0, "catching": 0, "fitness": 0}
    got, skip, unf = sch.fill_slot(["fitness"], 60, ptr, P)
    expect(f, [x["id"] for x in got] == ["F1"] and not skip and ptr["fitness"] == 1, f"{got} {ptr}")
    record("sessions start at number 1 and go in order", f)

    f, ptr = [], {"pitching": 0, "catching": 0, "fitness": 5}       # next is F6 (60 min)
    got, skip, unf = sch.fill_slot(["fitness"], 30, ptr, P)
    expect(f, [x["id"] for x in got] == ["F9"], f"picked {[x['id'] for x in got]}")
    expect(f, skip == ["F6", "F7", "F8"], f"skipped {skip}")
    expect(f, ptr["fitness"] == 9, f"pointer {ptr['fitness']} (want 9 = F10 next)")
    record("too-long sessions are skipped and the program continues after the one used", f)

    f, ptr = [], {"pitching": 14, "catching": 0, "fitness": 0}      # next is P15
    a, _, _ = sch.fill_slot(["pitching"], 30, ptr, P)
    b, _, _ = sch.fill_slot(["pitching"], 30, ptr, P)
    expect(f, [x["id"] for x in a + b] == ["P15", "P1"], f"{[x['id'] for x in a + b]}")
    record("after the last session the program starts over at 1", f)

    f, ptr = [], {"pitching": 0, "catching": 17, "fitness": 0}      # C18:20 C19:15 C20:10
    got, skip, _ = sch.fill_slot(["catching"], 10, ptr, P)
    expect(f, [x["id"] for x in got] == ["C20"] and skip == ["C18", "C19"] and ptr["catching"] == 0,
           f"{[x['id'] for x in got]} {skip} {ptr}")
    record("skipping works across the end of a program", f)

    f, ptr = [], {"pitching": 0, "catching": 0, "fitness": 0}
    got, skip, unf = sch.fill_slot(["pitching"], 5, ptr, P)
    expect(f, not got and not skip and unf == ["pitching"] and ptr["pitching"] == 0,
           f"{got} {skip} {unf} {ptr}")
    record("nothing fits: no session, nothing skipped, program stays put", f)

    f, ptr = [], {"pitching": 0, "catching": 0, "fitness": 0}
    got, _, _ = sch.fill_slot(["fitness", "pitching"], 25, ptr, P)   # F1 15 + P1 10
    expect(f, [x["id"] for x in got] == ["F1", "P1"], f"{[x['id'] for x in got]}")
    got, _, unf = sch.fill_slot(["fitness", "pitching"], 35, ptr, P)  # F2 30, then 5 left
    expect(f, [x["id"] for x in got] == ["F2"] and unf == ["pitching"],
           f"{[x['id'] for x in got]} {unf}")
    record("two programs in one slot share its minutes", f)

    # Game Saturday Jan 9 PM (17:00).
    s = sch.normalize(make_schedule(days={"2027-01-09": day(pm_ev=["Baseball Game"])}))
    b = sch.competition_blocks(sch.build_slots(s))
    f = []
    expect(f, set(b) == {"2027-01-08 PM", "2027-01-09 AM", "2027-01-09 PM"}, f"blocked {sorted(b)}")
    record("PM game: blocks the 24 hours before it and the game slot", f)

    # Meet Saturday Jan 9 AM (9:00).
    s = sch.normalize(make_schedule(days={"2027-01-09": day(am_ev=["Wrestling Meet"])}))
    b = sch.competition_blocks(sch.build_slots(s))
    f = []
    expect(f, set(b) == {"2027-01-08 AM", "2027-01-08 PM", "2027-01-09 AM", "2027-01-09 PM"},
           f"blocked {sorted(b)}")
    record("AM meet: blocks the 24 hours before it and the rest of that day", f)

    s = sch.normalize(make_schedule())
    slots = sch.build_slots(s)
    b = sch.injury_blocks(slots, ["2027-01-05 PM"])
    f = []
    expect(f, set(b) == {"2027-01-06 AM", "2027-01-06 PM", "2027-01-07 AM"}, f"blocked {sorted(b)}")
    expect(f, all("coach, trainer or doctor" in v for v in b.values()), "missing note")
    record("injury: next 3 slots (36 hours or more) blocked, with the coach/trainer/doctor note", f)

    s = sch.normalize(make_schedule(days={
        "2027-01-04": day(pm_ev=["Baseball Practice"]), "2027-01-05": day(pm_ev=["Wrestling Practice"]),
        "2027-01-06": day(am_ev=["Fitness Clinic"]), "2027-01-07": day(pm_ev=["Baseball Game"]),
        "2027-01-08": day(am_ev=["Wrestling Meet"])}))
    ev = sch.event_minutes(sch.build_slots(s), s["event_minutes"])
    f = []
    expect(f, (ev["baseball"], ev["fitness"]) == (45, 45 + 90 + 60), f"{ev}")
    record("split: baseball practice 50/50, wrestling and clinic fitness, games/meets not counted", f)

    rows = [{"sessions": [P["pitching"][0], P["fitness"][1]]}]       # 10 + 30
    sp = sch.measure_split(rows, ev)
    f = []
    expect(f, sp["baseball_minutes"] == 55 and sp["total_minutes"] == 280
           and sp["baseball_share"] == round(55 / 280, 3), f"{sp}")
    record("split: share = (sessions + events) baseball / all training minutes", f)

    s = make_schedule(position="pitching", days={
        "2027-01-04": day("PM", pm=30), "2027-01-05": day("Both", am=20, pm=40),
        "2027-01-06": day(pm_ev=["Wrestling Meet"])})
    ctx = sch.prepare(s, P)
    valid, errs = sch.check_choices([
        {"slot": "2027-01-04 PM", "programs": ["fitness", "catching"]},
        {"slot": "2027-01-05 AM", "programs": ["fitness", "fitness"]},
        {"slot": "2027-01-05 PM", "programs": ["fitness"]},
        {"slot": "2027-01-04 AM", "programs": ["fitness"]},
        {"slot": "2027-01-04 PM", "programs": ["fitness"]}], ctx)
    f = []
    expect(f, list(valid) == ["2027-01-04 PM"] and len(errs) == 4, f"valid {list(valid)} errors {errs}")
    expect(f, any("24 hours" in e for e in errs), f"blocked-slot error missing: {errs}")
    record("choice checks: blocked slot, position, duplicates and unfree slots are refused", f)

    f = []
    try:
        sch.normalize(make_schedule(days={"2027-01-04": day(pm_ev=["Soccer Game"])}))
        f.append("unknown event accepted")
    except ValueError:
        pass
    record("unknown event types are refused", f)

    # Whole request with a stand-in for Claude. First answer breaks rules, so it retries.
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        old_log = planner.LOG_FILE
        planner.LOG_FILE = tmp / "log.jsonl"
        try:
            sample = sch.load_json(sch.DATA / "sample-schedule.json")
            bad = {"summary": "x", "notes": [], "slots": [
                {"slot": "2027-01-08 PM", "programs": ["fitness"], "reason": "x"},   # blocked
                {"slot": "2027-01-04 PM", "programs": ["fitness"], "reason": "x"}]}
            fake = FakeClient([bad])
            with redirect_stdout(io.StringIO()):
                r = planner.plan_request(sample, "test-model", client=fake, out_dir=tmp,
                                         source="evaluate")
            f = verify_plan(r)
            expect(f, fake.calls == 2, f"{fake.calls} Claude calls (want 2: first + retry)")
            log = [json.loads(x) for x in planner.LOG_FILE.read_text().splitlines()]
            expect(f, len(log) == 1, f"{len(log)} log lines")
            keys = ["timestamp", "model", "input", "output", "input_tokens", "output_tokens", "seconds"]
            expect(f, list(log[-1]) == keys, f"log fields {list(log[-1])}")
            expect(f, log[-1]["input_tokens"] == 2000 and log[-1]["output_tokens"] == 400,
                   "tokens are not totals across both calls")
            record("plan request: bad first answer gets one retry; one log line with totals", f)

            # Injury on the first session; the rest is re-planned.
            first = next(s for s in r["slots"] if s["sessions"])
            sid = first["sessions"][0]["id"]
            fake2 = FakeClient()
            with redirect_stdout(io.StringIO()):
                r2 = planner.feedback_request(Path(r["path"]), first["key"], sid, True, "sore knee",
                                              "test-model", client=fake2, source="evaluate")
            f = verify_plan(r2)
            idx = next(i for i, s in enumerate(r2["slots"]) if s["key"] == first["key"])
            held = r2["slots"][idx + 1: idx + 4]
            expect(f, all(not s["sessions"] and s["blocked"] == sch.INJURY_NOTE for s in held),
                   "next 3 slots not held")
            expect(f, r2["slots"][idx]["sessions"][0]["feedback"]["injured"], "feedback not kept")
            expect(f, sch.INJURY_NOTE in r2["notes"], "injury note missing from plan notes")
            # the program continues after the injured session (verify_plan checks the order
            # from session 1 through the kept and re-planned slots, so nothing is re-done)
            nxt = next((x for s in r2["slots"][idx + 1:] for x in s["sessions"]
                        if x["program"] == first["sessions"][0]["program"]), None)
            expect(f, nxt is not None and nxt["number"] == first["sessions"][0]["number"] + 1,
                   f"program did not continue after {sid}: next is {nxt and nxt['id']}")
            log = [json.loads(x) for x in planner.LOG_FILE.read_text().splitlines()]
            expect(f, len(log) == 2 and log[-1]["input"]["request"] == "feedback"
                   and log[-1]["input_tokens"] == 1000 * fake2.calls and fake2.calls >= 1,
                   "feedback log line wrong (tokens should total every call)")
            record("injury feedback: 36-hour hold, note, re-plan continues the sequence, logged", f)

            later = next(s for s in r2["slots"][idx + 4:] if s["sessions"])
            with redirect_stdout(io.StringIO()):
                r3 = planner.feedback_request(Path(r["path"]), later["key"],
                                              later["sessions"][0]["id"], False, "felt good",
                                              "test-model", client=FakeClient(), source="evaluate")
            log = [json.loads(x) for x in planner.LOG_FILE.read_text().splitlines()]
            f = []
            expect(f, log[-1]["model"] == "none (no Claude call)" and log[-1]["input_tokens"] == 0,
                   f"{log[-1]['model']}")
            expect(f, r3["slots"] == json.loads(Path(r["path"]).read_text())["slots"],
                   "plan not saved")
            record("feedback without injury: saved, no Claude call, logged with 0 tokens", f)
        finally:
            planner.LOG_FILE = old_log

    f = []
    bad_plan = json.loads(json.dumps(r))
    row = next(s for s in bad_plan["slots"] if s["key"] == "2027-01-08 PM")
    row["sessions"] = [dict(PROGRAMS["fitness"][0], feedback=None)]
    expect(f, any("blocked" in x for x in verify_plan(bad_plan)), "verify_plan missed it")
    record("verify_plan catches training in a blocked slot", f)


# ---------------------------------------------------------------- part 2: live scenarios

def load_scenarios() -> list[dict]:
    return json.loads((HERE / "tests" / "scenarios.json").read_text())


def run_scenario(sc: dict, model: str, client, out: Path, source: str) -> tuple[dict, list[str]]:
    """Run one scenario (plan, then injury feedback if the scenario has it) and check the
    result in code. Returns (final plan, list of failures). Raises if a request fails."""
    schedule = sch.load_json(HERE / sc["schedule"])
    r = planner.plan_request(schedule, model, client=client, out_dir=out, source=source)
    if sc.get("injure_after"):
        row = next(s for s in r["slots"] if s["sessions"] and s["date"] >= sc["injure_after"])
        key = row["key"]
        print(f"  (feedback: injured on {row['sessions'][0]['id']} {key})")
        r = planner.feedback_request(Path(r["path"]), key, row["sessions"][0]["id"],
                                     True, "hurt my shoulder", model, client=client,
                                     source=source)
    return r, check_scenario(sc, r)


def check_scenario(sc: dict, r: dict) -> list[str]:
    f = verify_plan(r)
    exp = sc.get("expect", {})
    progs = {x["program"] for s in r["slots"] for x in s["sessions"]}
    if "no_programs" in exp:
        bad = progs & set(exp["no_programs"])
        expect(f, not bad, f"has {sorted(bad)} sessions")
    if "min_sessions" in exp:
        n = sum(len(s["sessions"]) for s in r["slots"])
        expect(f, n >= exp["min_sessions"], f"only {n} sessions")
    if "warning_mentions" in exp:
        expect(f, any(exp["warning_mentions"] in w for w in r["warnings"]),
               f"no warning mentioning '{exp['warning_mentions']}'")
    rows = {s["key"]: s for s in r["slots"]}
    for key in exp.get("empty_slots", []):          # too short: no session, none skipped
        expect(f, not rows[key]["sessions"], f"{key}: has sessions")
        expect(f, not rows[key]["skipped"], f"{key}: sessions marked skipped")
    for key in exp.get("blocked_slots", []):        # game or meet: blocked and empty
        expect(f, not rows[key]["sessions"], f"{key}: has sessions")
        expect(f, str(rows[key]["blocked"] or "").startswith("No training"),
               f"{key}: not blocked for a game or meet")
    if "share_between" in exp:                      # strict: no warning excuses it
        lo, hi = exp["share_between"]
        share = r["split"]["baseball_share"]
        expect(f, lo <= share <= hi, f"split {share:.0%} is outside {lo:.0%}-{hi:.0%}")
    log = json.loads(planner.LOG_FILE.read_text().splitlines()[-1])
    expect(f, log["input_tokens"] > 0 and log["output_tokens"] > 0 and log["seconds"] > 0,
           "log line has no token/time totals")
    return f


def describe(sc: dict, r: dict) -> str:
    return (f"{sc['name']}: split {r['split']['baseball_share']:.0%}, "
            f"{sum(len(s['sessions']) for s in r['slots'])} sessions, "
            f"{len(r['skipped'])} skipped, {len(r['usage']['models'])} Claude call(s) on the last "
            f"request, warnings: {r['warnings'] or 'none'}")


def live_scenarios(model: str, only: str | None):
    print(f"\nPart 2: scenarios (Claude, model {model})\n")
    client = planner.make_client()
    for sc in load_scenarios():
        if only and sc["name"] != only:
            continue
        try:
            r, f = run_scenario(sc, model, client, HERE / "out" / "eval" / sc["name"],
                                f"evaluate:{sc['name']}")
        except Exception as e:
            record(f"scenario {sc['name']}", [f"ERROR: {e}"])
            continue
        print("  " + describe(sc, r))
        record(f"scenario {sc['name']}: {sc['about']}", f)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="rule tests only (no Claude calls)")
    ap.add_argument("--only", help="run one scenario by name")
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
        if not args.only:
            offline_tests()
        if not args.offline:
            live_scenarios(args.model, args.only)
        passed = sum(ok for _, ok, _ in results)
        print(f"\nPassed: {passed} of {len(results)}")
    if args.save:
        Path(args.save).write_text(buf.getvalue())
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
