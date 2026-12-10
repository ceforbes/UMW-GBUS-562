"""Ask about the plan: answers a parent's or coordinator's question from the made-up
training library (RAG), optionally for one day of a saved plan.

How an ask request works
  1. Guardrail in code: a question that mentions pain or injury gets a fixed reply (check
     "Injured" on the session, check with a coach, trainer or doctor). Claude is not called.
  2. Retrieval (library.py), all in code:
     - session cards pinned by ID: sessions named in the question ("P4", "fitness 12")
       and every session planned on the chosen day, read directly by ID;
     - for each pinned card, the handbook sections about the space and equipment it needs;
     - a search of the handbook with the question (top 5), and of the session cards (top 2).
     Handbook and cards are searched separately so 65 similar cards can't crowd out the
     handbook. Only current documents are searched (the 2025 guide is superseded).
  3. One Claude call with the chunks, the plan day and the question, answered as JSON
     (ASK_SCHEMA): answer, sources (chunk ids), needs_person.
  4. Checks in code: every source must be one of the chunks sent; an answer with no valid
     source is marked needs_person. Unknown ids are removed and listed.
  5. One line is appended to runs/log.jsonl (same format as plan and feedback requests).

Usage (from the top of the repository)
  .venv/bin/python capstone/ask.py --question "What do we need for P12?"
  .venv/bin/python capstone/ask.py --plan capstone/out/plan-2027-01-04.json \
      --day 2027-01-06 --question "What do we need to bring, and where can we do it?"
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

import library
import planner
import scheduler as sch

HERE = Path(__file__).resolve().parent
ASK_PROMPT = HERE / "prompts" / "ask.txt"
HANDBOOK_K = 5
CARDS_K = 2
RELATED_K = 2
MAX_CHUNKS = 14

ASK_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answer", "sources", "needs_person"],
    "properties": {
        "answer": {"type": "string"},
        "sources": {"type": "array", "items": {"type": "string"}},
        "needs_person": {"type": "boolean"},
    },
}

GUARDRAIL_REPLY = ("This sounds like pain or an injury, so the planner won't answer it. If it "
                   "happened during a session, check \"Injured\" on that session in the Plan "
                   "tab: training stops for 36 hours. " + sch.INJURY_NOTE.split(". ", 1)[1]
                   + " For a return to throwing, ask the club athletic trainer.")
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug",
                                      "sep", "oct", "nov", "dec"], start=1)}


# ---------------------------------------------------------------- plan day

def plan_days(plan: dict) -> list[str]:
    return sorted({s["date"] for s in plan["slots"] if s["sessions"] or s["events"]})


def day_in_question(question: str, plan: dict) -> str | None:
    """A plan date written in the question: 2027-01-06, Jan 6, January 6th."""
    days = {s["date"] for s in plan["slots"]}
    m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", question)
    if m and m.group(1) in days:
        return m.group(1)
    for mon, d in re.findall(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
                             r"(\d{1,2})(?:st|nd|rd|th)?\b", question, re.I):
        for iso in days:
            x = date.fromisoformat(iso)
            if x.month == MONTHS[mon.lower()] and x.day == int(d):
                return iso
    return None


def plan_day_rows(plan: dict, day: str) -> list[dict]:
    rows = []
    for s in plan["slots"]:
        if s["date"] != day:
            continue
        rows.append({"slot": s["key"], "weekday": date.fromisoformat(day).strftime("%A"),
                     "minutes_free": s["minutes"] if s["available"] else 0,
                     "events": s["events"], "blocked": s["blocked"],
                     "sessions": [{"id": x["id"], "minutes": x["minutes"],
                                   **({"focus": x["focus"]} if x["focus"] else {}),
                                   **({"feedback": x["feedback"]} if x.get("feedback") else {})}
                                  for x in s["sessions"]]})
    return rows


# ---------------------------------------------------------------- retrieval

def gather(question: str, plan: dict | None = None, day: str | None = None) -> dict:
    """Everything sent to Claude: the chunks (pinned first, then searched) and the plan day."""
    pinned = library.sessions_named(question)
    rows = plan_day_rows(plan, day) if plan and day else []
    pinned += [x["id"] for r in rows for x in r["sessions"]]
    pinned = list(dict.fromkeys(pinned))

    chunks, why = {}, {}

    def add(c, reason):
        if c and c["id"] not in chunks and len(chunks) < MAX_CHUNKS:
            chunks[c["id"]], why[c["id"]] = c, reason

    named = set(library.sessions_named(question))
    for sid in pinned:
        add(library.card(sid), "pinned: named in the question" if sid in named
            else "pinned: planned that day")
    for c in library.search(question, k=HANDBOOK_K, kind="handbook"):
        add(c, f"handbook search ({c['similarity']:.2f})")
    for sid in pinned:
        for c in library.related_to_card(sid, k=RELATED_K):
            add(c, f"needed by {sid} ({c['similarity']:.2f})")
    for c in library.search(question, k=CARDS_K, kind="session"):
        add(c, f"card search ({c['similarity']:.2f})")
    return {"chunks": list(chunks.values()), "why": why, "plan_day": rows, "pinned": pinned}


def build_prompt(question: str, ctx: dict, day: str | None) -> str:
    docs = "\n\n".join(f'<document id="{c["id"]}">\n{c["text"]}\n</document>'
                       for c in ctx["chunks"])
    parts = [f"<documents>\n{docs}\n</documents>"]
    if ctx["plan_day"]:
        parts.append(f"<plan_day date=\"{day}\">\n{json.dumps(ctx['plan_day'], indent=1)}\n"
                     "</plan_day>")
    parts.append(f"<question>\n{question}\n</question>")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- request

def ask_request(question: str, plan_file: Path | None = None, day: str | None = None,
                model: str = planner.DEFAULT_MODEL, client=None, source: str = "app") -> dict:
    """Answer one question. Returns answer, sources, needs_person, the chunks retrieved,
    any problems found by the checks, and usage."""
    usage = planner.new_usage()
    request = {"request": "ask", "source": source, "question": question,
               "plan": Path(plan_file).name if plan_file else None, "day": day}
    try:
        question = question.strip()
        if not question:
            raise ValueError("the question is empty")
        if library.mentions_pain(question):
            result = {"answer": GUARDRAIL_REPLY, "sources": [], "needs_person": True,
                      "guardrail": "pain or injury", "chunks": [], "why": {}, "problems": [],
                      "day": day}
        else:
            plan = json.loads(Path(plan_file).read_text()) if plan_file else None
            if plan and not day:
                day = day_in_question(question, plan)
            request["day"] = day
            ctx = gather(question, plan, day)
            answer = planner.call_claude(client or planner.make_client(), model,
                                         ASK_PROMPT.read_text(), build_prompt(question, ctx, day),
                                         usage, schema=ASK_SCHEMA)
            sent = {c["id"] for c in ctx["chunks"]}
            sources = list(dict.fromkeys(answer["sources"]))
            bad = [s for s in sources if s not in sent]
            problems = [f"Removed source not retrieved: {s}" for s in bad]
            sources = [s for s in sources if s in sent]
            needs_person = bool(answer["needs_person"])
            if not sources and not needs_person:
                needs_person = True
                problems.append("No valid source cited, so a person should check this answer.")
            result = {"answer": answer["answer"], "sources": sources,
                      "needs_person": needs_person, "guardrail": None,
                      "chunks": ctx["chunks"], "why": ctx["why"], "problems": problems,
                      "day": day}
    except Exception as e:
        planner.log_run(planner.served(usage, model), request, f"ERROR: {e}", usage)
        raise
    text = format_answer(result)
    request["retrieved"] = [c["id"] for c in result["chunks"]]
    planner.log_run(planner.served(usage), request, text, usage)
    return result | {"text": text, "usage": usage}


def format_answer(r: dict) -> str:
    lines = [r["answer"], ""]
    lines.append("Sources: " + (", ".join(r["sources"]) or "none"))
    lines.append(f"Needs a person: {'yes' if r['needs_person'] else 'no'}")
    if r.get("guardrail"):
        lines.append(f"Guardrail: {r['guardrail']} (Claude not called)")
    for p in r.get("problems", []):
        lines.append(f"Check: {p}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--question", required=True)
    ap.add_argument("--plan", help="a saved plan file, e.g. capstone/out/plan-2027-01-04.json")
    ap.add_argument("--day", help="a date in the plan (YYYY-MM-DD)")
    ap.add_argument("--model", default=planner.DEFAULT_MODEL)
    ap.add_argument("--show-chunks", action="store_true", help="list the chunks retrieved")
    args = ap.parse_args(argv)
    if args.day and not args.plan:
        ap.error("--day needs --plan")
    try:
        r = ask_request(args.question, Path(args.plan) if args.plan else None, args.day,
                        args.model, source="cli")
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    if args.show_chunks:
        print("Retrieved:")
        for c in r["chunks"]:
            print(f"  {c['id']:<48} {r['why'][c['id']]}")
        print()
    if r["day"]:
        print(f"Plan day: {r['day']}\n")
    print(r["text"])
    u = r["usage"]
    print(f"\n[{len(u['models'])} Claude call(s), {u['input_tokens']} input + "
          f"{u['output_tokens']} output tokens, {u['seconds']:.1f} s]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
