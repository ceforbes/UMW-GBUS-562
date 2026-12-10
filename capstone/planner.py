"""30-day training planner: fits pitching, catching and fitness sessions into the free
time on a family's schedule.

How a plan request works
  1. scheduler.prepare works out the open slots (free, with minutes, not blocked by the
     24-hour competition rule or a 36-hour injury hold), where each program is in its
     sequence, the event minutes and the baseball-specific target.
  2. One Claude call chooses which programs go in each open slot, in order, and gives a
     short reason, as JSON that must match PLAN_SCHEMA.
  3. Code checks every choice and fills in the session numbers in order (skipping any
     too long for the slot). If a choice breaks a rule or the 20/80 split is off target,
     Claude gets one retry with the list of problems. Choices still breaking a rule are
     dropped and listed.
  4. The plan is saved as out/plan-<start>.json (read by the app).

Feedback on a session is saved into the plan, with the sections of the made-up club
feedback guide that match its notes (found by library.py; no Claude call). Feedback with
"injured" checked re-plans every slot after it (one more Claude call), keeping the slots
up to it as they were.

Every request (plan or feedback) appends one line to runs/log.jsonl.

Usage (from the top of the repository)
  .venv/bin/python capstone/planner.py plan --schedule capstone/data/sample-schedule.json
  .venv/bin/python capstone/planner.py feedback --plan capstone/out/plan-2027-01-04.json \
      --slot "2027-01-05 PM" --session F1 --injured --notes "rolled ankle"
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import scheduler as sch

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
KEY_FILE = REPO.parent / "API-Key.txt"        # outside the repository; never copied anywhere
DEFAULT_MODEL = "claude-sonnet-5-5"
LOG_FILE = HERE / "runs" / "log.jsonl"
OUT = HERE / "out"
SYSTEM_PROMPT = HERE / "prompts" / "planner.txt"

PLAN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "slots", "notes"],
    "properties": {
        "summary": {"type": "string"},
        "slots": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["slot", "programs", "reason"],
            "properties": {
                "slot": {"type": "string"},
                "programs": {"type": "array",
                             "items": {"type": "string", "enum": list(sch.PROGRAMS)}},
                "reason": {"type": "string"}}}},
        "notes": {"type": "array", "items": {"type": "string"}},
    },
}


# ---------------------------------------------------------------- run log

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


def new_usage() -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "seconds": 0.0, "models": []}


def served(usage: dict, fallback: str = "none (no Claude call)") -> str:
    return ",".join(dict.fromkeys(usage["models"])) or fallback


# ---------------------------------------------------------------- Claude

def make_client():
    import anthropic
    return anthropic.Anthropic(api_key=KEY_FILE.read_text().strip(), timeout=300, max_retries=1)


def call_claude(client, model: str, system: str, user: str, usage: dict,
                schema: dict = PLAN_SCHEMA) -> dict:
    """One structured-output call. Adds its tokens and time to `usage`."""
    t0 = time.perf_counter()
    extra = {}
    if not model.startswith("claude-haiku"):
        # If the model declines on a safety classifier, the API retries on a fallback model.
        # Claude Haiku 5.5 has no server-side fallback, so it is not sent there.
        extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    try:
        # Streamed, so a long answer keeps the connection busy instead of stalling it.
        # No prompt caching: no cache_control is set.
        with client.beta.messages.stream(
            model=model,
            max_tokens=64000,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"format": {"type": "json_schema", "schema": schema},
                           "effort": "medium"},
            **extra,
        ) as stream:
            resp = stream.get_final_message()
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

def build_prompt(ctx: dict, programs: dict) -> str:
    slots = ctx["slots"]
    by_key = {s["key"]: s for s in slots}
    open_rows = []
    for s in ctx["open"]:
        nearby = []
        for j in (s["index"] - 1, s["index"] + 1):
            if 0 <= j < len(slots) and slots[j]["events"]:
                nearby.append(f"{'before' if j < s['index'] else 'after'}: "
                              f"{', '.join(slots[j]['events'])}")
        open_rows.append({"slot": s["key"], "day": by_key[s["key"]]["time"].strftime("%a"),
                          "minutes": s["minutes"], "events_this_slot": s["events"],
                          "events_next_to_it": nearby})
    lo, hi = ctx["share_range"]
    context = {
        "period_start": ctx["schedule"]["start"],
        "position": ctx["schedule"]["position"],
        "programs_allowed": ctx["allowed"],
        "event_minutes_counted": {
            "baseball_specific": ctx["events"]["baseball"],
            "fitness": ctx["events"]["fitness"],
            "events": ctx["events"]["counts"]},
        "kept_slots_from_earlier_plan": len(ctx["locked"]),
        "open_minutes_total": ctx["open_minutes"],
        "target_baseball_session_minutes": ctx["target_baseball_session_minutes"],
        "baseball_share_possible": f"{lo:.0%} (all open time fitness) to {hi:.0%} (all baseball)",
        "next_sessions_in_order": {p: v for p, v in sch.next_sessions(ctx["pointers"], programs).items()
                                   if p in ctx["allowed"]},
        "open_slots": open_rows,
        "blocked_slots": {k: v for k, v in ctx["blocks"].items()
                          if by_key[k]["available"] or v == sch.INJURY_NOTE},
    }
    return f"<schedule>\n{json.dumps(context, indent=1)}\n</schedule>"


def plan_once(schedule: dict, model: str, client, usage: dict, previous: dict | None = None,
              programs: dict | None = None) -> dict:
    """Make a plan (Claude call, checks, at most one retry). Adds to `usage`."""
    programs = programs or sch.load_programs()
    ctx = sch.prepare(schedule, programs, previous)
    summary, notes, errors = "", [], []
    choices: dict = {}
    if ctx["open"]:
        system = SYSTEM_PROMPT.read_text()
        user = build_prompt(ctx, programs)
        answer = call_claude(client, model, system, user, usage)
        choices, errors = sch.check_choices(answer["slots"], ctx)
        result = sch.apply_choices(ctx, programs, choices)
        problems = list(errors)
        split_issue = sch.split_problem(result["split"], ctx)
        if split_issue:
            problems.append(split_issue)
        if problems:
            fix = (user + "\n\n<previous_answer>\n" + json.dumps(answer) + "\n</previous_answer>\n\n"
                   "<problems>\n" + "\n".join(f"- {p}" for p in problems)
                   + (f"\nSessions skipped because they were too long: {', '.join(result['skipped'])}"
                      if result["skipped"] else "")
                   + (f"\n" + "\n".join(result["unfilled"]) if result["unfilled"] else "")
                   + "\n</problems>\n\nGive the whole answer again with these problems fixed.")
            answer = call_claude(client, model, system, fix, usage)
            choices, errors = sch.check_choices(answer["slots"], ctx)
        summary, notes = answer["summary"], answer["notes"]
    result = sch.apply_choices(ctx, programs, choices)
    warnings = [f"Dropped: {e}" for e in errors] + sch.split_warnings(result["split"], ctx)
    if ctx["injured"]:
        notes = [sch.INJURY_NOTE] + notes
    return {"created": datetime.now().astimezone().isoformat(timespec="seconds"),
            "model": served(usage, model if ctx["open"] else "none (no Claude call)"),
            "schedule": ctx["schedule"], "summary": summary, "notes": notes,
            "warnings": warnings, **result}


def plan_path(plan_or_schedule: dict, out_dir: Path = OUT) -> Path:
    start = plan_or_schedule.get("schedule", plan_or_schedule)["start"]
    return Path(out_dir) / f"plan-{start}.json"


def save_plan(plan: dict, out_dir: Path = OUT) -> Path:
    path = plan_path(plan, out_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan, indent=1, ensure_ascii=False))
    return path


def plan_request(schedule: dict, model: str = DEFAULT_MODEL, client=None,
                 out_dir: Path = OUT, source: str = "app") -> dict:
    """Handle one 'plan' request: plan, save, log. Returns the plan with 'text' and 'path'."""
    usage = new_usage()
    request = {"request": "plan", "source": source}
    try:
        request["schedule"] = sch.compact(sch.normalize(schedule))
        plan = plan_once(schedule, model, client or (make_client() if _has_open(schedule) else None),
                         usage)
        path = save_plan(plan, out_dir)
        text = sch.format_plan(plan)
    except Exception as e:
        log_run(served(usage, model), request, f"ERROR: {e}", usage)
        raise
    log_run(served(usage), request, text, usage)
    return plan | {"text": text, "path": str(path), "usage": usage}


def _has_open(schedule: dict) -> bool:
    ctx = sch.prepare(schedule, sch.load_programs())
    return bool(ctx["open"])


# ---------------------------------------------------------------- feedback

def club_guidance(notes: str) -> list[dict]:
    """Sections of the made-up club feedback guide that match the notes (RAG, no Claude
    call: see library.feedback_guidance). Empty if there are no notes or the library
    can't be searched."""
    try:
        import library
        return [{"id": g["id"], "section": g["section"]}
                for g in library.feedback_guidance(notes)]
    except Exception:
        return []


def feedback_request(path: Path, slot: str, session_id: str, injured: bool, notes: str,
                     model: str = DEFAULT_MODEL, client=None, source: str = "app") -> dict:
    """Save feedback on one session. If injured, re-plan every slot after it."""
    usage = new_usage()
    request = {"request": "feedback", "source": source, "plan": Path(path).name, "slot": slot,
               "session": session_id, "injured": injured, "notes": notes}
    try:
        plan = json.loads(Path(path).read_text())
        row = next((s for s in plan["slots"] if s["key"] == slot), None)
        sess = next((x for x in (row or {}).get("sessions", []) if x["id"] == session_id), None)
        if not sess:
            raise ValueError(f"session {session_id} is not planned in slot {slot}")
        sess["feedback"] = {"injured": bool(injured), "notes": notes,
                            "saved": datetime.now().astimezone().isoformat(timespec="seconds"),
                            "guidance": club_guidance(notes)}
        if injured:
            plan = plan_once(plan["schedule"], model, client or make_client(), usage, previous=plan)
            text = (f"Feedback saved for {session_id} ({sch.pretty_slot(slot)}): injured. "
                    f"{sch.INJURY_NOTE}\nThe plan after this session was redone.\n\n"
                    + sch.format_plan(plan))
        else:
            text = f"Feedback saved for {session_id} ({sch.pretty_slot(slot)})."
        if sess["feedback"]["guidance"]:
            text += "\nClub guidance for this note: " + "; ".join(
                g["section"] for g in sess["feedback"]["guidance"])
        save_plan(plan, Path(path).parent)
    except Exception as e:
        log_run(served(usage, model) if injured else served(usage), request, f"ERROR: {e}", usage)
        raise
    log_run(served(usage), request, text, usage)
    return plan | {"text": text, "path": str(path), "usage": usage}


# ---------------------------------------------------------------- CLI

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="plan 30 days from a schedule JSON file")
    p.add_argument("--schedule", required=True)
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--out", default=str(OUT))
    f = sub.add_parser("feedback", help="save feedback on one planned session")
    f.add_argument("--plan", required=True)
    f.add_argument("--slot", required=True, help='e.g. "2027-01-05 PM"')
    f.add_argument("--session", required=True, help="e.g. F3, P2, C10")
    f.add_argument("--injured", action="store_true")
    f.add_argument("--notes", default="")
    f.add_argument("--model", default=DEFAULT_MODEL)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "plan":
            r = plan_request(sch.load_json(args.schedule), args.model, out_dir=Path(args.out),
                             source="cli")
        else:
            r = feedback_request(Path(args.plan), args.slot, args.session, args.injured,
                                 args.notes, args.model, source="cli")
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(r["text"])
    u = r["usage"]
    print(f"\n[{len(u['models'])} Claude call(s), {u['input_tokens']} input + "
          f"{u['output_tokens']} output tokens, {u['seconds']:.1f} s] -> {r['path']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
