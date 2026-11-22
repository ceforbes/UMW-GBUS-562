"""Specialists shared by the supplier-response coordinators (week 5).

The team works for any company folder laid out like week-05/brookfield-bikes
(the default) or week-05/copperline-coffee: five CSV files, supplier-emails/
and prompts/ (see company_data.py). Coordinators call set_org(PATH) to pick the
company; its CSV column names are worked out from each header row.

Four specialists, each a Claude model (claude-sonnet-5) whose system prompt is
read from the company's prompts/ folder on every run, so prompt edits take
effect without a restart:

  run_analyst(email)                   an agent with the tools of
                                       supply_mcp_server.py; stops after 10 tool
                                       calls and returns its brief as a dict.
  write_supplier_reply(email, brief)   one model call; customer names are
                                       removed from the email and brief first.
  write_customer_notice(order)         one model call, given only that one
                                       order's facts.
  review(draft, facts, recipient)      one model call; returns APPROVE or
                                       REVISE with the reviewer's reasons.

Review step (what coordinators normally call for drafts):

  reviewed_supplier_reply(email, brief)
  reviewed_customer_notice(order, pending_choice=False)

  Each runs the writer, then the reviewer, revising at most 2 times. Then code
  checks that no customer name is in a supplier draft and no supplier name is
  in a customer draft. The draft is saved in week-05/drafts/<company folder>/
  and marked for a person if the reviewer never approved it, a name check
  failed, or (for a customer notice) its order has a late penalty or depends
  on a choice nobody has made yet (pending_choice=True, used when the email
  offers options).

Every handoff between specialists is printed, along with the tokens each model
call used. The analyst's brief is printed in full, and after each review step
the final draft is printed once, between a "FINAL DRAFT TO SUPPLIER" (or "FINAL
DRAFT TO CUSTOMER <order ID>") line and a "Marked for a person: yes/no" line.
print_token_report() prints the totals per specialist.

API key: the ANTHROPIC_API_KEY environment variable if set, otherwise
API-Key.txt in the folder above the repository. The key is never written
anywhere.

Quick test (from the top of the repository):
  .venv/bin/python week-05/specialists.py week-05/brookfield-bikes/supplier-emails/01-northgate-controller-delay.eml
  .venv/bin/python week-05/specialists.py --org week-05/copperline-coffee week-05/copperline-coffee/supplier-emails/01-danforth-pump-delay.eml
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import datetime
from email import policy
from email.parser import Parser
from email.utils import parseaddr
from pathlib import Path

import anthropic
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

import company_data
from company_data import DataError

HERE = Path(__file__).resolve().parent              # week-05/
REPO = HERE.parent
ORG = company_data.Org(company_data.DEFAULT_ORG)    # changed by set_org()
PROMPTS = ORG.path / "prompts"
DRAFTS = HERE / "drafts" / ORG.name
SERVER_SCRIPT = HERE / "supply_mcp_server.py"
KEY_FILE = REPO.parent / "API-Key.txt"

MODEL = "claude-sonnet-5"
MAX_TOKENS = 16000
MAX_TOOL_CALLS = 10
MAX_REVISIONS = 2
REDACTED = "[customer]"


# --------------------------------------------------------------------------
# Setup: company, API key, prompts, company data
# --------------------------------------------------------------------------

def set_org(value: str | None) -> company_data.Org:
    """Point the team at a company folder (a path, or a folder name under week-05/).

    None means the default, week-05/brookfield-bikes. Raises DataError if the
    folder is missing a file or a header row can't be matched.
    """
    global ORG, PROMPTS, DRAFTS
    ORG = company_data.resolve_org(value)
    PROMPTS = ORG.path / "prompts"
    DRAFTS = HERE / "drafts" / ORG.name
    return ORG


def load_api_key() -> str:
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key and KEY_FILE.is_file():
        key = KEY_FILE.read_text(encoding="utf-8").strip()
    if not key:
        sys.exit(f"No API key: set ANTHROPIC_API_KEY or put the key in {KEY_FILE}.")
    return key


_clients: dict[int, anthropic.AsyncAnthropic] = {}


def client() -> anthropic.AsyncAnthropic:
    """One client per event loop, so the sync wrappers (asyncio.run) work too."""
    loop_id = id(asyncio.get_running_loop())
    if loop_id not in _clients:
        _clients.clear()
        _clients[loop_id] = anthropic.AsyncAnthropic(api_key=load_api_key())
    return _clients[loop_id]


def load_prompt(name: str) -> str:
    """Read a system prompt fresh on every run."""
    return (PROMPTS / f"{name}.txt").read_text(encoding="utf-8").strip()


def csv_rows(filename: str) -> list[dict[str, str]]:
    """Rows keyed by field name (see company_data.FIELDS), whatever the columns are called."""
    return ORG.rows(filename)


def customer_names() -> list[str]:
    return sorted({r["customer"] for r in csv_rows("orders.csv") if r["customer"]},
                  key=len, reverse=True)


def customer_emails() -> list[str]:
    return sorted({r["contact_email"] for r in csv_rows("orders.csv")
                   if r.get("contact_email")})


def supplier_names() -> list[str]:
    names = {r["supplier"] for r in csv_rows("suppliers.csv")}
    names |= {r["contact_name"] for r in csv_rows("suppliers.csv")}
    names |= {r["supplier"] for r in csv_rows("parts.csv")}
    return sorted((n for n in names if n), key=len, reverse=True)


def is_late_penalty(value) -> bool:
    return str(value).strip().lower() in {"yes", "y", "true", "1"}


def read_email(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8")


def email_header(email: str, name: str) -> str:
    return str(Parser(policy=policy.default).parsestr(email).get(name, "")).strip()


# --------------------------------------------------------------------------
# Handoffs and token accounting
# --------------------------------------------------------------------------

TOKENS: dict[str, dict[str, int]] = {}


def handoff(sender: str, receiver: str, what: str) -> None:
    print(f"\n>>> HANDOFF  {sender} -> {receiver}: {what}", flush=True)


def record_tokens(specialist: str, usage) -> None:
    used_in = (usage.input_tokens + (usage.cache_creation_input_tokens or 0)
               + (usage.cache_read_input_tokens or 0))
    totals = TOKENS.setdefault(specialist, {"calls": 0, "input": 0, "output": 0})
    totals["calls"] += 1
    totals["input"] += used_in
    totals["output"] += usage.output_tokens
    print(f"    [tokens] {specialist}: {used_in} in, {usage.output_tokens} out "
          f"(running total {totals['input']} in, {totals['output']} out)", flush=True)


def print_token_report() -> None:
    print("\nTokens used per specialist")
    print(f"  {'specialist':<18}{'calls':>6}{'input':>10}{'output':>10}")
    all_in = all_out = 0
    for name, t in TOKENS.items():
        print(f"  {name:<18}{t['calls']:>6}{t['input']:>10}{t['output']:>10}")
        all_in += t["input"]
        all_out += t["output"]
    print(f"  {'total':<18}{'':>6}{all_in:>10}{all_out:>10}")


async def one_call(specialist: str, system: str, user_text: str) -> str:
    """One model call for a writer or the reviewer; returns its text."""
    response = await client().messages.create(
        model=MODEL, max_tokens=MAX_TOKENS, system=system,
        thinking={"type": "adaptive"},
        messages=[{"role": "user", "content": user_text}],
    )
    record_tokens(specialist, response.usage)
    if response.stop_reason == "refusal":
        raise RuntimeError(f"{specialist}: the model declined the request.")
    text = "\n".join(b.text for b in response.content if b.type == "text").strip()
    if response.stop_reason == "max_tokens":
        raise RuntimeError(f"{specialist}: the reply hit the {MAX_TOKENS}-token limit.")
    return text


# --------------------------------------------------------------------------
# Specialist 1: the supply analyst (agent with the MCP supply tools)
# --------------------------------------------------------------------------

BRIEF_SCHEMA = {
    "type": "object",
    "properties": {
        "part_id": {"type": "string"},
        "what_changed": {"type": "string"},
        "orders_at_risk": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "customer": {"type": "string"},
                "units_short": {"type": "integer"},
                "ship_day": {"type": "integer"},
                "ready_day": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                "late_penalty": {"type": "boolean"},
            },
            "required": ["order_id", "customer", "units_short", "ship_day",
                         "ready_day", "late_penalty"],
            "additionalProperties": False,
        }},
        "options": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "order_ids_at_risk": {"type": "array", "items": {"type": "string"}},
                # Each at-risk order's numbers under this option, from check_coverage,
                # so the supplier writer can compare options without seeing
                # decisions_for_a_person (which is kept from the supplier side).
                "order_impacts": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string"},
                        "units_short": {"type": "integer"},
                        "days_late": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                    },
                    "required": ["order_id", "units_short", "days_late"],
                    "additionalProperties": False,
                }},
            },
            "required": ["name", "order_ids_at_risk", "order_impacts"],
            "additionalProperties": False,
        }},
        "decisions_for_a_person": {"type": "array", "items": {"type": "string"}},
        "supplier_questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["part_id", "what_changed", "orders_at_risk", "options",
                 "decisions_for_a_person", "supplier_questions"],
    "additionalProperties": False,
}


def _tool_result_text(result) -> tuple[str, bool]:
    parts = [b.text if getattr(b, "type", None) == "text"
             else f"[{getattr(b, 'type', 'unknown')} content omitted]"
             for b in result.content or []]
    text = "\n".join(parts)
    if not text and getattr(result, "structured_content", None) is not None:
        text = json.dumps(result.structured_content)
    return text, bool(getattr(result, "is_error", False))


async def run_analyst_async(email: str) -> dict:
    """Run the supply analyst on one supplier email and return its brief."""
    handoff("coordinator", "analyst", f"supplier email {email_header(email, 'Subject')!r}")
    system = load_prompt("analyst")
    server = StdioServerParameters(command=sys.executable,
                                   args=[str(SERVER_SCRIPT), "--org", str(ORG.path)],
                                   cwd=str(REPO))
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            mcp_tools = (await session.list_tools()).tools
            tools = [{"name": t.name, "description": t.description or "",
                      "input_schema": t.input_schema} for t in mcp_tools]
            messages = [{"role": "user", "content": f"Supplier email:\n\n{email}"}]
            calls_used = 0

            while True:
                out_of_calls = calls_used >= MAX_TOOL_CALLS
                response = await client().messages.create(
                    model=MODEL, max_tokens=MAX_TOKENS, system=system,
                    thinking={"type": "adaptive"}, tools=tools,
                    tool_choice={"type": "none"} if out_of_calls else {"type": "auto"},
                    output_config={"format": {"type": "json_schema",
                                              "schema": BRIEF_SCHEMA}},
                    messages=messages,
                )
                record_tokens("analyst", response.usage)
                messages.append({"role": "assistant", "content": response.content})

                if response.stop_reason != "tool_use":
                    if response.stop_reason in {"refusal", "max_tokens"}:
                        raise RuntimeError(f"analyst stopped early ({response.stop_reason}).")
                    text = "".join(b.text for b in response.content if b.type == "text")
                    brief = json.loads(text)
                    break

                results = []
                for block in response.content:
                    if block.type != "tool_use":
                        continue
                    if calls_used >= MAX_TOOL_CALLS:
                        text, is_error = (f"Not run: the limit of {MAX_TOOL_CALLS} tool "
                                          "calls is reached."), True
                    else:
                        calls_used += 1
                        print(f"    [analyst tool {calls_used}/{MAX_TOOL_CALLS}] "
                              f"{block.name}({json.dumps(block.input)})", flush=True)
                        try:
                            text, is_error = _tool_result_text(
                                await session.call_tool(block.name, block.input))
                        except Exception as exc:          # server or transport failure
                            text, is_error = f"The tool failed: {exc}", True
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": text, "is_error": is_error})
                if calls_used >= MAX_TOOL_CALLS:
                    results.append({"type": "text", "text": (
                        f"You have used all {MAX_TOOL_CALLS} tool calls. Write your "
                        "brief now from the tool results you have.")})
                messages.append({"role": "user", "content": results})

    handoff("analyst", "coordinator",
            f"brief for {brief['part_id']}: {len(brief['orders_at_risk'])} order(s) at risk, "
            f"{len(brief['options'])} option(s), {calls_used} tool call(s)")
    print("\nANALYST'S BRIEF")
    print(json.dumps(brief, indent=2), flush=True)
    return brief


def run_analyst(email: str) -> dict:
    """Synchronous wrapper; async coordinators should await run_analyst_async."""
    return asyncio.run(run_analyst_async(email))


# --------------------------------------------------------------------------
# Specialists 2-4: supplier writer, customer writer, reviewer
# --------------------------------------------------------------------------

def remove_customer_names(text: str) -> str:
    for name in customer_names() + customer_emails():
        text = re.sub(re.escape(name), REDACTED, text, flags=re.IGNORECASE)
    return text


def supplier_safe_brief(brief: dict) -> dict:
    """The brief as the supplier side may see it, with any leftover names redacted.

    Each order's customer and late_penalty fields are removed, and so is
    decisions_for_a_person: it is internal and often names penalty orders.
    Telling a supplier which orders carry penalties weakens the company's hand.
    """
    safe = json.loads(json.dumps(brief))
    safe.pop("decisions_for_a_person", None)
    for order in safe.get("orders_at_risk", []):
        order.pop("customer", None)
        order.pop("late_penalty", None)
    return json.loads(remove_customer_names(json.dumps(safe)))


def _revision_note(previous: str | None, feedback: str | None) -> str:
    if not previous:
        return ""
    return ("\n\nYour previous draft:\n" + previous
            + "\n\nThe reviewer asked for these changes. Write a complete new draft:\n"
            + (feedback or ""))


async def write_supplier_reply_async(email: str, brief: dict, previous: str | None = None,
                                     feedback: str | None = None) -> str:
    safe_email = remove_customer_names(email)
    safe_brief = supplier_safe_brief(brief)
    user = (f"Supplier email:\n\n{safe_email}\n\nAnalyst brief:\n"
            f"{json.dumps(safe_brief, indent=2)}" + _revision_note(previous, feedback))
    return await one_call("supplier_writer", load_prompt("supplier-writer"), user)


def order_facts(order: dict) -> dict:
    """The facts one customer notice may use: that order only, no penalty or contact."""
    row = next((r for r in csv_rows("orders.csv") if r["order_id"] == order["order_id"]), {})
    ship_day = order.get("ship_day", row.get("ship_day"))
    ready_day = order.get("ready_day")
    facts = {
        "order_id": order["order_id"],
        "customer": order.get("customer") or row.get("customer"),
        "product": order.get("product") or row.get("product"),
        "quantity": int(order.get("quantity") or row.get("qty") or 0),
        "planned_ship_day": int(ship_day),
        "expected_ship_day": ready_day,
        "days_late": (None if ready_day is None else int(ready_day) - int(ship_day)),
    }
    return facts


async def write_customer_notice_async(order: dict, previous: str | None = None,
                                      feedback: str | None = None) -> str:
    facts = order_facts(order)
    user = (f"Order facts:\n{json.dumps(facts, indent=2)}\n\nDays are counted from "
            "today. If expected_ship_day is null, no ship date is known yet."
            + _revision_note(previous, feedback))
    return await one_call("customer_writer", load_prompt("customer-writer"), user)


async def review_async(draft: str, facts, recipient: str) -> dict:
    """Review one draft. Returns {"verdict": "APPROVE"|"REVISE", "reasons": str}."""
    facts_text = facts if isinstance(facts, str) else json.dumps(facts, indent=2)
    user = (f"Recipient: {recipient}\n\nFacts:\n{facts_text}\n\nDraft:\n{draft}")
    text = await one_call("reviewer", load_prompt("reviewer"), user)
    first, _, rest = text.partition("\n")
    verdict = "APPROVE" if first.strip().strip("*").upper().startswith("APPROVE") else "REVISE"
    return {"verdict": verdict, "reasons": rest.strip() if verdict == "APPROVE" else text}


def write_supplier_reply(email: str, brief: dict) -> str:
    return asyncio.run(write_supplier_reply_async(email, brief))


def write_customer_notice(order: dict) -> str:
    return asyncio.run(write_customer_notice_async(order))


def review(draft: str, facts, recipient: str) -> dict:
    return asyncio.run(review_async(draft, facts, recipient))


# --------------------------------------------------------------------------
# Review step: writer -> reviewer (revise at most twice) -> name check -> save
# --------------------------------------------------------------------------

def names_found(draft: str, names: list[str]) -> list[str]:
    return [n for n in names if re.search(rf"\b{re.escape(n)}\b", draft, re.IGNORECASE)]


async def _write_and_review(recipient: str, writer_name: str, write, facts) -> tuple[str, dict, int]:
    handoff("coordinator", writer_name, f"draft for the {recipient}")
    draft = await write(None, None)
    if draft.strip().upper() == "NO REPLY NEEDED":   # not a draft, so nothing to review
        return draft, {"verdict": "NOT REVIEWED", "reasons": ""}, 0
    revisions = 0
    while True:
        handoff(writer_name, "reviewer", f"draft for the {recipient} (revision {revisions})")
        verdict = await review_async(draft, facts, recipient)
        print(f"    reviewer: {verdict['verdict']}")
        if verdict["verdict"] == "APPROVE" or revisions >= MAX_REVISIONS:
            return draft, verdict, revisions
        revisions += 1
        handoff("reviewer", writer_name, f"REVISE (revision {revisions} of {MAX_REVISIONS})")
        draft = await write(draft, verdict["reasons"])


def save_draft(filename: str, to: str, subject: str, draft: str, verdict: dict,
               revisions: int, person_reasons: list[str]) -> Path:
    first, _, rest = draft.strip().partition("\n")
    if first.lower().startswith("subject:"):        # the writer wrote its own subject
        subject, draft = first.split(":", 1)[1].strip(), rest.strip()
    DRAFTS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = DRAFTS / f"{stamp}-{filename}.txt"
    lines = [
        f"NEEDS A PERSON: {'YES - ' + '; '.join(person_reasons) if person_reasons else 'no'}",
        f"Reviewer: {verdict['verdict']} after {revisions} revision(s)",
        f"To: {to}",
        f"Subject: {subject}",
        "",
        draft,
    ]
    if verdict["verdict"] != "APPROVE":
        lines += ["", "--- Reviewer's last notes ---", verdict["reasons"]]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


async def reviewed_supplier_reply_async(email: str, brief: dict) -> dict:
    facts = {"supplier_email": remove_customer_names(email),
             "analyst_brief": supplier_safe_brief(brief)}

    async def write(previous, feedback):
        return await write_supplier_reply_async(email, brief, previous, feedback)

    draft, verdict, revisions = await _write_and_review(
        "supplier", "supplier_writer", write, facts)
    if draft.strip().upper() == "NO REPLY NEEDED":
        handoff("supplier_writer", "coordinator", "NO REPLY NEEDED (nothing saved)")
        print_final_draft("FINAL DRAFT TO SUPPLIER", draft, False)
        return {"draft": draft, "path": None, "needs_person": False, "reasons": []}

    reasons = []
    if verdict["verdict"] != "APPROVE":
        reasons.append(f"reviewer did not approve after {MAX_REVISIONS} revisions")
    leaked = names_found(draft, customer_names())
    if leaked:
        reasons.append("customer name in supplier draft: " + ", ".join(leaked))
    subject = email_header(email, "Subject")
    path = save_draft(f"supplier-{brief.get('part_id', 'reply')}",
                      parseaddr(email_header(email, "From"))[1],
                      ("Re: " + subject) if subject else "Re: your email",
                      draft, verdict, revisions, reasons)
    handoff("review step", "coordinator", f"supplier draft saved to {path.relative_to(REPO)}"
            f"{' - NEEDS A PERSON' if reasons else ''}")
    print_final_draft("FINAL DRAFT TO SUPPLIER", draft, bool(reasons))
    return {"draft": draft, "path": path, "needs_person": bool(reasons), "reasons": reasons}


async def reviewed_customer_notice_async(order: dict, pending_choice: bool = False) -> dict:
    """pending_choice: the email offers options and none is chosen yet, so whether
    this order is late at all depends on that choice; the notice is marked for a person."""
    facts = order_facts(order)

    async def write(previous, feedback):
        return await write_customer_notice_async(order, previous, feedback)

    draft, verdict, revisions = await _write_and_review(
        "customer", "customer_writer", write, facts)

    reasons = []
    if verdict["verdict"] != "APPROVE":
        reasons.append(f"reviewer did not approve after {MAX_REVISIONS} revisions")
    leaked = names_found(draft, supplier_names())
    if leaked:
        reasons.append("supplier name in customer draft: " + ", ".join(leaked))
    row = next((r for r in csv_rows("orders.csv") if r["order_id"] == order["order_id"]), {})
    if is_late_penalty(order.get("late_penalty", row.get("late_penalty", ""))):
        reasons.append("order has a late penalty")
    if pending_choice:
        reasons.append("depends on which supplier option is chosen")
    path = save_draft(f"customer-{order['order_id']}", row.get("contact_email", ""),
                      f"Your order {order['order_id']} - updated ship date",
                      draft, verdict, revisions, reasons)
    handoff("review step", "coordinator", f"customer draft saved to {path.relative_to(REPO)}"
            f"{' - NEEDS A PERSON' if reasons else ''}")
    print_final_draft(f"FINAL DRAFT TO CUSTOMER {order['order_id']}", draft, bool(reasons))
    return {"draft": draft, "path": path, "needs_person": bool(reasons), "reasons": reasons}


def print_final_draft(heading: str, draft: str, needs_person: bool) -> None:
    print(f"\n{heading}")
    print(draft.strip())
    print(f"Marked for a person: {'yes' if needs_person else 'no'}", flush=True)


def reviewed_supplier_reply(email: str, brief: dict) -> dict:
    return asyncio.run(reviewed_supplier_reply_async(email, brief))


def reviewed_customer_notice(order: dict, pending_choice: bool = False) -> dict:
    return asyncio.run(reviewed_customer_notice_async(order, pending_choice))


# --------------------------------------------------------------------------
# Quick test: analyst -> supplier reply -> one notice per order at risk
# --------------------------------------------------------------------------

async def _demo(path: str) -> None:
    email = read_email(path)
    brief = await run_analyst_async(email)
    await reviewed_supplier_reply_async(email, brief)
    for order in brief["orders_at_risk"]:
        await reviewed_customer_notice_async(order, bool(brief["options"]))
    print_token_report()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Quick test of the specialists on one email.")
    parser.add_argument("email", metavar="SUPPLIER_EMAIL.eml")
    parser.add_argument("--org", metavar="PATH",
                        help="company folder, as a path or a folder name under week-05/ "
                             "(default: week-05/brookfield-bikes)")
    cli = parser.parse_args()
    try:
        set_org(cli.org)
    except DataError as exc:
        parser.error(str(exc))
    asyncio.run(_demo(cli.email))
