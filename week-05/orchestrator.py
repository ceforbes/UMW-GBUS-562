"""Orchestrator for one supplier email to any company (week 5): Claude picks the specialists.

An agent (claude-sonnet-5) with the system prompt in the company folder's
prompts/orchestrator.txt (default week-05/brookfield-bikes) gets four tools:
  run_supply_analyst      runs the supply analyst on the email (specialists.py)
  draft_supplier_reply    supplier reply from the analyst's brief, through the review step
  draft_customer_notice   notice for one order the analyst found at risk, through the
                          review step
  finish                  a summary for a person, and whether a person must decide

It stops after 10 tool calls. Each choice it makes is printed, along with the
analyst's brief in full and each final draft (as in pipeline.py), and the run
ends with the same summary as pipeline.py. Drafts go to
week-05/drafts/<company folder>/.

Usage (from the top of the repository)
  .venv/bin/python week-05/orchestrator.py --email week-05/brookfield-bikes/supplier-emails/02-kendall-tire-options.eml
  .venv/bin/python week-05/orchestrator.py --org week-05/copperline-coffee --email week-05/copperline-coffee/supplier-emails/01-danforth-pump-delay.eml
  .venv/bin/python week-05/orchestrator.py --email EMAIL.eml --save run.txt
"""

from __future__ import annotations

import json
from pathlib import Path

import specialists as sp
from pipeline import print_header, print_summary, run_cli, shown

MAX_TOOL_CALLS = 10

TOOLS = [
    {
        "name": "run_supply_analyst",
        "description": ("Run the supply analyst on the supplier email. It checks stock, "
                        "shipments and open orders with the supply tools and returns a brief "
                        "(JSON): part_id, what_changed, orders_at_risk, options, "
                        "decisions_for_a_person, supplier_questions."),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "draft_supplier_reply",
        "description": ("Draft a reply to the supplier from the analyst's latest brief. The "
                        "draft is reviewed (at most 2 revisions), checked for customer names, "
                        "and saved for a person. Returns where it was saved and whether it "
                        "is marked for a person. Run the analyst first if the reply depends "
                        "on how the email affects orders."),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "draft_customer_notice",
        "description": ("Draft a notice to the customer of one order the analyst listed in "
                        "orders_at_risk. The draft is reviewed (at most 2 revisions), "
                        "checked for supplier names, and saved for a person. If the email "
                        "offers options, the notice is marked for a person, since whether "
                        "the order is late depends on the option chosen. Returns where "
                        "it was saved and whether it is marked for a person."),
        "input_schema": {
            "type": "object",
            "properties": {"order_id": {"type": "string",
                                        "description": "an order ID from orders_at_risk"}},
            "required": ["order_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "finish",
        "description": ("End the job. Give a short summary for the company's purchasing manager "
                        "and say whether a person must make a decision."),
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "person_must_decide": {"type": "boolean"},
            },
            "required": ["summary", "person_must_decide"],
            "additionalProperties": False,
        },
    },
]


def draft_result(r: dict) -> str:
    if r["path"] is None:
        return json.dumps({"saved": False, "draft": r["draft"].strip()})
    return json.dumps({"saved": True, "path": shown(r["path"]),
                       "marked_for_a_person": r["needs_person"], "reasons": r["reasons"],
                       "draft": r["draft"]})


async def run(email_path: Path) -> None:
    email = sp.read_email(email_path)
    print_header(email_path, email)

    brief: dict | None = None
    results: list[tuple[str, dict]] = []
    drafted: set[str] = set()
    finish: dict | None = None
    calls_used = 0

    async def call_tool(name: str, args: dict) -> tuple[str, bool]:
        nonlocal brief, finish
        if name == "run_supply_analyst":
            brief = await sp.run_analyst_async(email)
            return json.dumps(brief), False
        if name == "draft_supplier_reply":
            if "supplier" in drafted:
                return "A supplier reply was already drafted and saved.", True
            use = brief or {"part_id": "reply",
                            "note": "The supply analyst was not run for this email."}
            r = await sp.reviewed_supplier_reply_async(email, use)
            drafted.add("supplier")
            results.append((f"supplier {use['part_id']}", r))
            return draft_result(r), False
        if name == "draft_customer_notice":
            order_id = str(args.get("order_id", "")).strip().upper()
            if brief is None:
                return "Run the supply analyst first; notices need its facts.", True
            order = next((o for o in brief["orders_at_risk"]
                          if o["order_id"].upper() == order_id), None)
            if order is None:
                listed = ", ".join(o["order_id"] for o in brief["orders_at_risk"]) or "none"
                return f"{order_id or '(empty)'} is not in orders_at_risk ({listed}).", True
            if order_id in drafted:
                return f"A notice for {order_id} was already drafted and saved.", True
            r = await sp.reviewed_customer_notice_async(order, bool(brief["options"]))
            drafted.add(order_id)
            results.append((f"customer {order['order_id']}", r))
            return draft_result(r), False
        if name == "finish":
            finish = args
            return "Finished.", False
        return f"Unknown tool {name!r}.", True

    print("\n=== Orchestrator ===")
    messages = [{"role": "user", "content": f"Supplier email:\n\n{email}"}]
    stop_note = ""
    while finish is None:
        response = await sp.client().messages.create(
            model=sp.MODEL, max_tokens=sp.MAX_TOKENS, system=sp.load_prompt("orchestrator"),
            thinking={"type": "adaptive"}, tools=TOOLS, messages=messages,
        )
        sp.record_tokens("orchestrator", response.usage)
        messages.append({"role": "assistant", "content": response.content})
        text = "\n".join(b.text for b in response.content if b.type == "text").strip()
        if text:
            print(f"    orchestrator says: {text}")
        if response.stop_reason != "tool_use":
            stop_note = f"the orchestrator stopped without calling finish ({response.stop_reason})."
            break

        tool_results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            if calls_used >= MAX_TOOL_CALLS or finish is not None:
                out, is_error = "Not run: the job has ended or the tool-call limit is reached.", True
            else:
                calls_used += 1
                args = ", ".join(f"{k}={v!r}" for k, v in block.input.items())
                print(f"\n*** CHOICE {calls_used}/{MAX_TOOL_CALLS}: {block.name}({args})", flush=True)
                out, is_error = await call_tool(block.name, block.input)
                if is_error:
                    print(f"    refused: {out}")
            tool_results.append({"type": "tool_result", "tool_use_id": block.id,
                                 "content": out, "is_error": is_error})
        messages.append({"role": "user", "content": tool_results})
        if finish is None and calls_used >= MAX_TOOL_CALLS:
            stop_note = f"the limit of {MAX_TOOL_CALLS} tool calls was reached before finish."
            break

    if finish:
        print("\n=== Orchestrator's summary for a person ===")
        print(finish["summary"])
        print(f"A person must make a decision: {'YES' if finish['person_must_decide'] else 'no'}")
    else:
        print(f"\nStopped: {stop_note}")

    decisions = list(brief["decisions_for_a_person"]) if brief else []
    if finish and finish["person_must_decide"] and not decisions:
        decisions.append("The orchestrator says a person must decide; see its summary.")
    print_summary(results, decisions)


if __name__ == "__main__":
    run_cli("Let Claude choose which specialists to run on one supplier email.", run)
