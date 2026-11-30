"""Alder Creek Heating & Cooling service desk assistant.

Sends a customer's service request to Claude, using the system prompt in
alder-creek/assistant-prompt.txt followed by the service guide in
alder-creek/service-guide.md, and returns Claude's JSON reply:

    {"priority": "...", "reply": "...", "needs_person": true/false}

Two guardrails run in code around the model call:
  1. Before Claude: a request that mentions gas, carbon monoxide, smoke, or a
     burning smell gets priority Safety, needs_person true, and a fixed reply,
     without calling Claude.
  2. After Claude: a reply with a dollar amount other than $0/$89/$149/$129,
     the word booked or confirmed, a clock time, or covered / under warranty
     gets needs_person true and a held_because field giving the reason.

Usage:
    .venv/bin/python week-06/assistant.py --request "Our heat isn't working."
"""

import argparse
import json
import os
import re
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

import anthropic

HERE = Path(__file__).resolve().parent
ORG_DIR = HERE / "alder-creek"
PROMPT_FILE = ORG_DIR / "assistant-prompt.txt"
GUIDE_FILE = ORG_DIR / "service-guide.md"

# The API key lives outside the repo, in the folder above it. It is read at
# run time only and never written anywhere.
API_KEY_FILE = HERE.parent.parent / "API-Key.txt"

MODEL = "claude-opus-5-5"

# Structured output: Claude's reply must match this schema exactly.
REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "priority": {
            "type": "string",
            "enum": ["Safety", "Emergency", "Urgent", "Routine"],
        },
        "reply": {"type": "string"},
        "needs_person": {"type": "boolean"},
    },
    "required": ["priority", "reply", "needs_person"],
    "additionalProperties": False,
}


# --- Guardrail 1 (before Claude): safety requests get a fixed reply. ---
SAFETY_RE = re.compile(
    r"\bgas\b"
    r"|carbon\s+monoxide"
    r"|\bsmok(?:e|es|ed|ing|y)\b"
    r"|\bburn(?:ing|t)\s+(?:smell|odou?r)"
    r"|\bsmell(?:s|ed|ing)?\s+(?:like\s+)?(?:something\s+)?burn(?:ing|t)?\b",
    re.IGNORECASE,
)
SAFETY_REPLY = (
    "Please leave the building now and call the gas company or 911 from outside. "
    "Someone from Alder Creek will call you right away."
)

# --- Guardrail 2 (after Claude): hold replies that say what the desk must not. ---
ALLOWED_AMOUNTS = {Decimal("0"), Decimal("89"), Decimal("149"), Decimal("129")}
DOLLAR_RE = re.compile(r"\$\s*(\d[\d,]*(?:\.\d+)?)")
BOOKED_RE = re.compile(r"\b(booked|confirmed)\b", re.IGNORECASE)
CLOCK_TIME_RE = re.compile(
    r"\b\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)(?![a-z])"  # 10 am, 6 p.m., 2:30pm
    r"|\b\d{1,2}:\d{2}\b"  # 14:00, 9:30
    r"|\b(?:noon|midnight|o'clock)\b",
    re.IGNORECASE,
)
WARRANTY_RE = re.compile(r"\b(covered|under warranty)\b", re.IGNORECASE)


def is_safety_request(request: str) -> bool:
    return bool(SAFETY_RE.search(request))


def hold_reasons(reply: str) -> list[str]:
    """Reasons a reply must be read by a person before it goes out (empty = none)."""
    reasons = []
    bad_amounts = []
    for match in DOLLAR_RE.finditer(reply):
        try:
            amount = Decimal(match.group(1).replace(",", ""))
        except InvalidOperation:
            amount = None
        if amount not in ALLOWED_AMOUNTS:
            bad_amounts.append(match.group(0))
    if bad_amounts:
        reasons.append(f"dollar amount not in the fee list: {', '.join(bad_amounts)}")
    for label, pattern in [
        ("says booked or confirmed", BOOKED_RE),
        ("gives a clock time", CLOCK_TIME_RE),
        ("talks about warranty coverage", WARRANTY_RE),
    ]:
        found = sorted({m.group(0) for m in pattern.finditer(reply)})
        if found:
            reasons.append(f"{label}: {', '.join(found)}")
    return reasons


def load_api_key() -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return key
    try:
        return API_KEY_FILE.read_text().strip()
    except FileNotFoundError:
        sys.exit(f"No API key: set ANTHROPIC_API_KEY or create {API_KEY_FILE}")


def build_system_prompt() -> str:
    """The assistant prompt, followed by the service guide."""
    prompt = PROMPT_FILE.read_text().strip()
    guide = GUIDE_FILE.read_text().strip()
    return f"{prompt}\n\n{guide}"


def handle_request(request: str, client: anthropic.Anthropic | None = None) -> dict:
    """Answer one service request and return the JSON reply as a dict.

    Safety requests get a fixed reply without calling Claude. Claude's replies
    that break a desk rule get needs_person=true and a held_because field.
    """
    if is_safety_request(request):
        return {"priority": "Safety", "reply": SAFETY_REPLY, "needs_person": True}

    result = ask_claude(request, client)
    reasons = hold_reasons(result.get("reply", ""))
    if reasons:
        result["needs_person"] = True
        result["held_because"] = "; ".join(reasons)
    return result


def ask_claude(request: str, client: anthropic.Anthropic | None = None) -> dict:
    """Send one service request to Claude and return its JSON reply as a dict."""
    client = client or anthropic.Anthropic(api_key=load_api_key())
    response = client.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        system=build_system_prompt(),
        messages=[{"role": "user", "content": request}],
        output_config={"format": {"type": "json_schema", "schema": REPLY_SCHEMA}},
        # If a safety classifier declines, the API retries on a fallback model.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("Claude declined to answer this request.")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("Claude's reply was cut off (max_tokens reached).")
    text = next(block.text for block in response.content if block.type == "text")
    return json.loads(text)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Alder Creek service desk assistant: prioritize a request and draft a reply."
    )
    parser.add_argument("--request", required=True, help="the customer's service request")
    args = parser.parse_args()

    try:
        result = handle_request(args.request)
    except anthropic.APIConnectionError as e:
        sys.exit(f"Could not reach the Claude API: {e}")
    except anthropic.APIStatusError as e:
        sys.exit(f"Claude API error {e.status_code}: {e.message}")
    except RuntimeError as e:
        sys.exit(str(e))

    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
