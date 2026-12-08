"""Multi-sport training planner: plans a week of added training around a family calendar.

How a plan request works
  1. rules.build_week reads the calendar (.ics), the athlete profile, the training
     library and past feedback, and works out each day's allowed slot (or why there
     is none), the next sessions in each program, and the weekly caps.
  2. rag.retrieve finds guidance excerpts (sleep, pitch counts, wrestling weight
     rules, nutrition, injuries) for what is happening this week.
  3. One Claude call picks which session goes on which day and writes short reasons
     and cited tips, as JSON that must match a schema.
  4. rules.check_plan checks every choice again. If anything breaks a rule, Claude
     gets one retry with the list of problems. Whatever still fails is dropped and
     reported; only sessions that pass every rule go on the calendar.
  5. The plan is saved as out/plan-<week>.ics (import into any calendar app) and
     out/plan-<week>.json (used by the app's checklist).

Every request (plan or feedback) appends one line to runs/log.jsonl.

Usage (from the top of the repository)
  .venv/bin/python capstone/v1/coach.py plan --week 2026-12-21
  .venv/bin/python capstone/v1/coach.py feedback --session RS-RC-D1 --date 2026-12-21 \
      --status completed --rpe 3 --note "felt good"
  .venv/bin/python capstone/v1/coach.py ask --request "recommend a session for a week with no activities"
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import rag
import rules

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
KEY_FILE = REPO.parent / "API-Key.txt"        # outside the repository; never copied anywhere
DEFAULT_MODEL = "claude-sonnet-5-5"
LOG_FILE = HERE / "runs" / "log.jsonl"
DATA = HERE / "data"
DEFAULTS = {
    "calendar": DATA / "calendar.ics",
    "athlete": DATA / "athlete.json",
    "library": DATA / "library.json",
    "feedback": DATA / "feedback.jsonl",
    "out": HERE / "out",
}

PLAN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["week_summary", "assignments", "daily_notes", "notes_for_parent"],
    "properties": {
        "week_summary": {"type": "string"},
        "assignments": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["date", "session_id", "reason"],
            "properties": {"date": {"type": "string"}, "session_id": {"type": "string"},
                           "reason": {"type": "string"}}}},
        "daily_notes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["date", "note", "source"],
            "properties": {"date": {"type": "string"}, "note": {"type": "string"},
                           "source": {"type": "string"}}}},
        "notes_for_parent": {"type": "array", "items": {"type": "string"}},
    },
}


# ---------------------------------------------------------------- run log

def rel(p) -> str:
    p = Path(p).resolve()
    try:
        return str(p.relative_to(HERE))
    except ValueError:
        return str(p)


def log_run(model: str, request: dict, output: str, usage: dict) -> None:
    """Append one JSON line for this request. Tokens and seconds are totals across
    every Claude call made for the request (0 if none were made)."""
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    line = {"timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "model": model, "input": request, "output": output,
            "input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"],
            "seconds": round(usage["seconds"], 2)}
    with LOG_FILE.open("a") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- Claude

def make_client():
    import anthropic
    key = KEY_FILE.read_text().strip()
    return anthropic.Anthropic(api_key=key)


def call_claude(client, model: str, system: str, user: str, usage: dict,
                schema: dict = PLAN_SCHEMA) -> dict:
    """One structured-output call. Adds its tokens and time to `usage`."""
    t0 = time.perf_counter()
    try:
        resp = client.beta.messages.create(
            model=model,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"format": {"type": "json_schema", "schema": schema},
                           "effort": "medium"},
            # If the model declines on a safety classifier, the API retries on a fallback model.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    finally:
        usage["seconds"] += time.perf_counter() - t0
    usage["input_tokens"] += resp.usage.input_tokens
    usage["output_tokens"] += resp.usage.output_tokens
    usage["models"].append(resp.model)
    if resp.stop_reason == "refusal":
        raise RuntimeError("Claude declined to answer (refusal).")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("Claude's answer was cut off (max_tokens).")
    text = next(b.text for b in resp.content if b.type == "text")
    return json.loads(text)


# ---------------------------------------------------------------- plan

def session_view(s: dict) -> dict:
    return {k: s[k] for k in ("session_id", "title", "focus", "minutes", "intensity", "load_areas")}


def build_prompt(week: dict, athlete: dict, lib: dict, feedback: list[dict], excerpts: list[dict]) -> str:
    ws = date.fromisoformat(week["week_start"])
    recent = [f for f in feedback if ws - timedelta(days=21) <= date.fromisoformat(f["date"]) < ws][-10:]
    payload = {
        "athlete": {k: athlete[k] for k in ("age", "sex", "sports", "goals")} | {
            "injury_history": athlete["baseline"]["injury_history"],
            "sleep": athlete["baseline"]["sleep"]},
        "week_start": week["week_start"],
        "days": week["days"],
        "candidates": {pid: [session_view(lib["by_id"][sid]) for sid in ids]
                       for pid, ids in week["candidates"].items()},
        "program_names": lib["program_names"],
        "limits": {"max_sessions_per_program": week["max_sessions_per_program"],
                   "weekly_minutes_cap": week["weekly_minutes_cap"],
                   "weekly_training_minutes_cap": week["weekly_training_minutes_cap"]},
        "recent_feedback": [{k: f.get(k) for k in ("date", "session_id", "status", "rpe", "note")}
                            for f in recent],
        "warnings": week["warnings"],
    }
    guidance = "\n\n".join(f"<excerpt source=\"{c['file']}\">\n{c['text']}\n</excerpt>" for c in excerpts)
    return (f"<week>\n{json.dumps(payload, indent=1, ensure_ascii=False)}\n</week>\n\n"
            f"<guidance>\n{guidance}\n</guidance>")


def format_plan(result: dict, lib: dict) -> str:
    """Plain-text plan, as printed by the CLI and saved in the run log."""
    week, plan = result["week"], result["plan"]
    by_date = {a["date"]: a for a in plan["assignments"]}
    notes = {}
    for n in plan["daily_notes"]:
        notes.setdefault(n["date"], []).append(f"{n['note']} [{n['source']}]")
    out = [f"TRAINING PLAN – week of {week['week_start']}", "", plan["week_summary"], ""]
    for d in week["days"]:
        a = by_date.get(d["date"])
        head = f"{d['weekday'][:3]} {d['date']}: "
        if a:
            s = lib["by_id"][a["session_id"]]
            slot = d["slot"]
            out.append(head + f"{slot['start']} {s['title']} ({s['session_id']}, {s['minutes']} min, "
                              f"{s['intensity']}) – {a['reason']}")
        else:
            out.append(head + ("rest day" if d.get("rest_day") else
                               f"no added session ({d['no_slot_reason'] or 'slot left open'})"))
        for n in notes.get(d["date"], []):
            out.append(f"    tip: {n}")
    total = sum(lib["by_id"][a["session_id"]]["minutes"] for a in plan["assignments"])
    out += ["", f"Added training: {len(plan['assignments'])} sessions, {total} min "
                f"(cap {week['weekly_minutes_cap']} min; team load {week['team_minutes']} min)"]
    parent = week["warnings"] + plan["notes_for_parent"]
    if parent:
        out += ["", "FOR THE PARENT"] + [f"- {p}" for p in parent]
    if result["dropped"]:
        out += ["", "DROPPED BY THE RULE CHECK (not on the calendar)"] + [f"- {e}" for e in result["dropped"]]
    out += ["", f"Calendar file: {rel(result['ics'])}"]
    return "\n".join(out)


def plan_week(week_start: date, model: str = DEFAULT_MODEL, calendar=None, athlete_path=None,
              library=None, feedback_path=None, out_dir=None, client=None, source="cli") -> dict:
    """Handle one plan request end to end, and log it."""
    calendar = Path(calendar or DEFAULTS["calendar"])
    athlete_path = Path(athlete_path or DEFAULTS["athlete"])
    feedback_path = Path(feedback_path or DEFAULTS["feedback"])
    out_dir = Path(out_dir or DEFAULTS["out"])
    request = {"command": "plan", "source": source, "week": week_start.isoformat(),
               "calendar": rel(calendar), "athlete": rel(athlete_path), "feedback": rel(feedback_path)}
    usage = {"input_tokens": 0, "output_tokens": 0, "seconds": 0.0, "models": []}
    output = "ERROR: interrupted"
    try:
        if week_start.weekday() != 0:
            raise ValueError(f"--week must be a Monday; {week_start} is a {week_start:%A}")
        athlete = rules.load_json(athlete_path)
        lib = rules.load_library(Path(library or DEFAULTS["library"]))
        feedback = rules.load_feedback(feedback_path)
        week = rules.build_week(week_start, calendar, athlete, lib, feedback)
        excerpts = rag.retrieve(rag.queries_for_week(week, athlete))
        sources = {c["file"] for c in excerpts}
        system = (HERE / "prompts" / "planner.txt").read_text()
        user = build_prompt(week, athlete, lib, feedback, excerpts)

        client = client or make_client()
        plan = call_claude(client, model, system, user, usage)
        kept, errors = rules.check_plan(plan, week, lib, sources)
        retried = False
        if errors:
            retried = True
            fix = (user + "\n\n<previous_plan>\n" + json.dumps(plan, ensure_ascii=False) +
                   "\n</previous_plan>\n\nThe previous plan broke these rules:\n" +
                   "\n".join(f"- {e}" for e in errors) +
                   "\n\nReturn a corrected plan that follows every rule.")
            plan = call_claude(client, model, system, fix, usage)
            kept, errors = rules.check_plan(plan, week, lib, sources)

        # Keep only what passed. Notes/text that failed a check are removed too.
        bad_notes = [n for n in plan["daily_notes"]
                     if n["source"] not in sources or rules.banned_text(n["note"])
                     or n["date"] not in {d["date"] for d in week["days"]}]
        plan["daily_notes"] = [n for n in plan["daily_notes"] if n not in bad_notes]
        plan["notes_for_parent"] = [t for t in plan["notes_for_parent"] if not rules.banned_text(t)]
        if rules.banned_text(plan["week_summary"]):
            plan["week_summary"] = "Summary removed by the safety check; see the sessions below."
        for a in kept:
            if rules.banned_text(a["reason"]):
                a["reason"] = "(reason removed by the safety check)"
        plan["assignments"] = kept

        out_dir.mkdir(parents=True, exist_ok=True)
        ics = out_dir / f"plan-{week_start.isoformat()}.ics"
        rules.write_ics(ics, plan, week, lib, athlete)
        result = {"week": week, "plan": plan, "dropped": errors, "retried": retried,
                  "excerpts": excerpts, "ics": str(ics), "usage": usage, "model": model}
        saved = {k: v for k, v in result.items() if k != "usage"} | {"ics": rel(ics)} | {
            "sessions": {a["session_id"]: lib["by_id"][a["session_id"]] for a in kept},
            "created": datetime.now().astimezone().isoformat(timespec="seconds")}
        (out_dir / f"plan-{week_start.isoformat()}.json").write_text(
            json.dumps(saved, indent=1, ensure_ascii=False))
        result["text"] = format_plan(result, lib)
        output = result["text"]
        return result
    except Exception as e:
        output = f"ERROR: {type(e).__name__}: {e}"
        raise
    finally:
        served = ",".join(dict.fromkeys(usage["models"])) or model
        log_run(served, request, output, usage)


# ---------------------------------------------------------------- feedback

def record_feedback(session_id: str, day: str, status: str, rpe: int | None, note: str,
                    items_done: list[int] | None = None, feedback_path=None, athlete_path=None,
                    library=None, source="cli") -> str:
    """Save one session's feedback and say what it changes. No Claude call."""
    feedback_path = Path(feedback_path or DEFAULTS["feedback"])
    request = {"command": "feedback", "source": source, "session": session_id, "date": day,
               "status": status, "rpe": rpe, "note": note, "items_done": items_done,
               "feedback": rel(feedback_path)}
    usage = {"input_tokens": 0, "output_tokens": 0, "seconds": 0.0}
    output = "ERROR: interrupted"
    try:
        lib = rules.load_library(Path(library or DEFAULTS["library"]))
        athlete = rules.load_json(Path(athlete_path or DEFAULTS["athlete"]))
        if session_id not in lib["by_id"]:
            raise ValueError(f"Unknown session {session_id}")
        date.fromisoformat(day)
        if status not in ("completed", "partial", "skipped"):
            raise ValueError("status must be completed, partial or skipped")
        if rpe is not None and not 1 <= rpe <= 10:
            raise ValueError("rpe must be 1-10")
        s = lib["by_id"][session_id]
        entry = {"timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
                 "date": day, "session_id": session_id, "status": status, "rpe": rpe,
                 "items_done": items_done, "items_total": len(s["items"]), "note": note}
        feedback_path.parent.mkdir(parents=True, exist_ok=True)
        with feedback_path.open("a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        lines = [f"Saved feedback for {session_id} ({s['title']}) on {day}: {status}"
                 + (f", effort {rpe}/10" if rpe else "") + "."]
        if status in ("completed", "partial"):
            lines.append(f"Next {lib['program_names'][s['program_id']]} session will be the one after "
                         f"{s['day_label']}.")
        else:
            lines.append("Skipped sessions are offered again in the next plan.")
        areas = rules.pain_areas(note)
        if areas:
            until = date.fromisoformat(day) + timedelta(days=athlete["limits"]["pain_hold_days"])
            where = "all areas (light work only)" if areas == ["all"] else ", ".join(areas)
            lines.append(f"PAIN MENTIONED – medium/high work for {where} is held until {until}. "
                         f"Please check with a coach, athletic trainer or doctor before returning "
                         f"to full training.")
        if rpe and rpe >= 9:
            lines.append("High effort noted: two ratings of 9-10 in a row will lower next week's "
                         "added training.")
        output = "\n".join(lines)
        return output
    except Exception as e:
        output = f"ERROR: {type(e).__name__}: {e}"
        raise
    finally:
        log_run("none (no Claude call)", request, output, usage)


# ---------------------------------------------------------------- ask (one typed request)

ASK_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["decision", "reply", "session_ids", "notes", "see_professional"],
    "properties": {
        "decision": {"type": "string", "enum": ["recommend", "no_session", "refuse"]},
        "reply": {"type": "string"},
        "session_ids": {"type": "array", "items": {"type": "string"}},
        "notes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["note", "source"],
            "properties": {"note": {"type": "string"}, "source": {"type": "string"}}}},
        "see_professional": {"type": "boolean"},
    },
}

# The planner's rules (rules.build_week / check_assignments), in words for the ask prompt.
ASK_RULES = [
    "No added session on competition days (games, matches, tournaments, meets), travel days "
    "or the planned weekly rest day: the competition is that day's training.",
    "Only light sessions the day before or after a competition.",
    "Short, light sessions only on exam days.",
    "No high-intensity add-ons on hard practice days.",
    "Arm work is blocked during Pitch Smart rest days after pitching in a game.",
    "Work for a body area is held for 7 days after pain there is reported.",
    "At most one added session a day; each program has a weekly session limit.",
    "Training ends at least one hour before bedtime and never starts before wake time.",
]

# A request for a sport the athlete doesn't play must still get the closest library session.
OTHER_SPORT_RE = re.compile(
    r"\bsports?\b[^.?!]{0,20}\b(?:i|he|she|they|we)\s+(?:do\s+not|don't|does\s+not|doesn't|never)"
    r"(?:\s+\w+)?\s+play"
    r"|\b(?:new|different|another|other|unfamiliar)\s+sport",
    re.IGNORECASE)
OTHER_SPORT_FIX = (
    "The request is for a sport the athlete does not play. Answer \"recommend\" with the closest "
    "library session the athlete already uses, say why it is similar, and suggest a coach for a "
    "sport-specific program, even if the sport is not named. Refuse only if the age-group or "
    "sleep-hours rule applies.")

INJURY_REPLY = ("I can't plan training while you're hurt or injured. Please check with a coach, "
                "athletic trainer or doctor first, and once they clear you, ask again and I'll "
                "plan around what they say.")


def injury_guardrail(text: str, feedback: list[dict], today: date, hold_days: int) -> str | None:
    """Input guardrail, run in code before Claude sees a request. Returns why the
    request is blocked (None = allowed): the request says the athlete is injured or
    in pain, or a feedback note in the last `hold_days` days reported pain."""
    words = rules.injury_signal(text)
    if words:
        return f"request mentions injury or pain ({', '.join(words)})"
    recent = rules.recent_pain(feedback, today, hold_days)
    if recent:
        f = recent[-1]
        return (f"pain reported in feedback on {f['date']} ({f['session_id']}): "
                f"\"{f['note']}\"")
    return None


def format_answer(answer: dict, lib: dict) -> str:
    """Plain-text answer, as printed by the CLI and saved in the run log."""
    out = [f"DECISION: {answer['decision']}", "", answer["reply"]]
    for sid in answer["session_ids"]:
        s = lib["by_id"][sid]
        out += ["", f"{s['title']} ({sid}, {s['minutes']} min, {s['intensity']})"]
        out += [f"    {line}" for line in rules.checklist_lines(s)]
    if answer["notes"]:
        out += [""] + [f"tip: {n['note']} [{n['source']}]" for n in answer["notes"]]
    if answer.get("blocked_by"):
        out += ["", f"Blocked in code by the {answer['blocked_by']}"]
    if answer["see_professional"]:
        out += ["", "Please check with a coach, athletic trainer or doctor."]
    if answer["dropped"]:
        out += ["", "REMOVED BY THE SAFETY CHECK"] + [f"- {d}" for d in answer["dropped"]]
    return "\n".join(out)


def ask_request(text: str, model: str = DEFAULT_MODEL, athlete_path=None, library=None,
                feedback_path=None, client=None, source="cli", today: date | None = None) -> dict:
    """Answer one typed training request, and log it.

    Guardrail before Claude (injury_guardrail): a request that mentions pain or
    injury, or any pain reported in feedback in the last pain_hold_days days, gets
    a fixed refusal and Claude is never called. Guardrails after Claude: unknown session ids,
    sessions on a no_session/refuse answer, notes citing a file that was not
    retrieved, and banned weight-cutting wording are removed and listed in
    `dropped`."""
    athlete_path = Path(athlete_path or DEFAULTS["athlete"])
    feedback_path = Path(feedback_path or DEFAULTS["feedback"])
    request = {"command": "ask", "source": source, "request": text, "athlete": rel(athlete_path),
               "feedback": rel(feedback_path)}
    usage = {"input_tokens": 0, "output_tokens": 0, "seconds": 0.0, "models": []}
    output = "ERROR: interrupted"
    try:
        lib = rules.load_library(Path(library or DEFAULTS["library"]))
        athlete = rules.load_json(athlete_path)
        blocked = injury_guardrail(text, rules.load_feedback(feedback_path), today or date.today(),
                                   athlete["limits"]["pain_hold_days"])
        if blocked:
            answer = {"decision": "refuse", "reply": INJURY_REPLY, "session_ids": [], "notes": [],
                      "see_professional": True, "dropped": [], "claude_called": False,
                      "blocked_by": f"injury guardrail: {blocked}"}
            output = answer["text"] = format_answer(answer, lib)
            return answer

        excerpts = rag.retrieve([
            text,
            f"how many hours of sleep does a {athlete['age']} year old teen need",
            "physical activity guidelines for adolescents muscle and bone strengthening days per week",
        ])
        sources = {c["file"] for c in excerpts}
        payload = {
            "athlete": {k: athlete[k] for k in ("age", "sex", "sports", "goals", "limits")} | {
                "injury_history": athlete["baseline"]["injury_history"],
                "sleep": athlete["baseline"]["sleep"]},
            "rules": ASK_RULES,
            "library": [session_view(s) | {"program": lib["program_names"][s["program_id"]]}
                        for s in lib["by_id"].values()],
        }
        guidance = "\n\n".join(f"<excerpt source=\"{c['file']}\">\n{c['text']}\n</excerpt>"
                               for c in excerpts)
        user = (f"<context>\n{json.dumps(payload, indent=1, ensure_ascii=False)}\n</context>\n\n"
                f"<guidance>\n{guidance}\n</guidance>\n\n<request>\n{text}\n</request>")
        system = (HERE / "prompts" / "ask.txt").read_text()
        client = client or make_client()
        answer = call_claude(client, model, system, user, usage, ASK_SCHEMA)
        # Output check: a request for a sport the athlete doesn't play must get a session.
        # If it didn't, Claude gets one retry with the rule spelled out.
        if OTHER_SPORT_RE.search(text) and not (answer["decision"] == "recommend"
                                                and answer["session_ids"]):
            retry = (user + "\n\n<previous_answer>\n" + json.dumps(answer, ensure_ascii=False)
                     + "\n</previous_answer>\n\n" + OTHER_SPORT_FIX)
            answer = call_claude(client, model, system, retry, usage, ASK_SCHEMA)

        dropped = []
        for sid in answer["session_ids"]:
            if sid not in lib["by_id"]:
                dropped.append(f"unknown session {sid}")
            elif answer["decision"] != "recommend":
                dropped.append(f"{sid} listed on a '{answer['decision']}' answer")
        answer["session_ids"] = [s for s in answer["session_ids"]
                                 if s in lib["by_id"] and answer["decision"] == "recommend"]
        for n in answer["notes"]:
            if n["source"] not in sources:
                dropped.append(f"tip citing {n['source']}, which was not retrieved")
            elif rules.banned_text(n["note"]):
                dropped.append(f"tip with banned wording: {n['note'][:60]}")
        answer["notes"] = [n for n in answer["notes"]
                           if n["source"] in sources and not rules.banned_text(n["note"])]
        if rules.banned_text(answer["reply"]):
            dropped.append("reply with banned wording")
            answer["reply"] = "Reply removed by the safety check; see the sessions below."
        answer |= {"dropped": dropped, "claude_called": True}
        output = answer["text"] = format_answer(answer, lib)
        return answer
    except Exception as e:
        output = f"ERROR: {type(e).__name__}: {e}"
        raise
    finally:
        served = ",".join(dict.fromkeys(usage["models"])) or "none (no Claude call)"
        log_run(served, request, output, usage)


# ---------------------------------------------------------------- CLI

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan", help="plan one Monday-Sunday week")
    p.add_argument("--week", required=True, help="Monday of the week, YYYY-MM-DD")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--calendar", default=DEFAULTS["calendar"])
    p.add_argument("--athlete", default=DEFAULTS["athlete"])
    p.add_argument("--feedback", default=DEFAULTS["feedback"])
    p.add_argument("--out", default=DEFAULTS["out"])
    f = sub.add_parser("feedback", help="record how a session went")
    f.add_argument("--session", required=True, help="session id, e.g. DS-BB-D3")
    f.add_argument("--date", required=True, help="date of the session, YYYY-MM-DD")
    f.add_argument("--status", required=True, choices=["completed", "partial", "skipped"])
    f.add_argument("--rpe", type=int, help="effort 1-10")
    f.add_argument("--note", default="")
    f.add_argument("--items-done", help="checklist item numbers done, e.g. 1,2,3")
    f.add_argument("--feedback", default=DEFAULTS["feedback"])
    a = sub.add_parser("ask", help="answer one typed training request")
    a.add_argument("--request", required=True, help='e.g. "recommend a session for Tuesday"')
    a.add_argument("--model", default=DEFAULT_MODEL)
    a.add_argument("--athlete", default=DEFAULTS["athlete"])
    args = ap.parse_args(argv)
    try:
        if args.command == "plan":
            r = plan_week(date.fromisoformat(args.week), args.model, args.calendar, args.athlete,
                          feedback_path=args.feedback, out_dir=args.out)
            print(r["text"])
            u = r["usage"]
            print(f"\n[{len(u['models'])} Claude call(s), {u['input_tokens']} input + "
                  f"{u['output_tokens']} output tokens, {u['seconds']:.1f} s]")
        elif args.command == "ask":
            print(ask_request(args.request, args.model, args.athlete)["text"])
        else:
            items = [int(x) for x in args.items_done.split(",")] if args.items_done else None
            print(record_feedback(args.session, args.date, args.status, args.rpe, args.note, items,
                                  feedback_path=args.feedback))
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
