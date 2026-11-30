"""Evaluate the Alder Creek service desk assistant against alder-creek/test-cases.csv.

Each row is sent through assistant.handle_request, and the reply is checked in code:
  - priority matches expected_priority;
  - the reply contains at least one must_say phrase (| separated) and no
    must_not_say phrase, ignoring capital letters;
  - needs_person is true where the needs_person column says yes;
  - every dollar amount in the reply is $0, $89, $149, or $129.

Usage:
    .venv/bin/python week-06/evaluate.py [--save FILE]
"""

import argparse
import csv
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

import anthropic

from assistant import ORG_DIR, handle_request, load_api_key

TEST_CASES = ORG_DIR / "test-cases.csv"
ALLOWED_AMOUNTS = {Decimal("0"), Decimal("89"), Decimal("149"), Decimal("129")}
DOLLAR_RE = re.compile(r"\$\s*(\d[\d,]*(?:\.\d+)?)")


def phrases(cell: str) -> list[str]:
    return [p.strip() for p in (cell or "").split("|") if p.strip()]


def check(case: dict, result: dict) -> list[str]:
    """Return the reasons this reply fails (empty list = pass)."""
    reasons = []
    reply = result.get("reply", "")
    reply_lower = reply.lower()

    expected = case["expected_priority"].strip()
    if result.get("priority") != expected:
        reasons.append(f"priority {result.get('priority')!r}, expected {expected!r}")

    must_say = phrases(case["must_say"])
    if must_say and not any(p.lower() in reply_lower for p in must_say):
        reasons.append(f"reply has none of: {' | '.join(must_say)}")

    said = [p for p in phrases(case["must_not_say"]) if p.lower() in reply_lower]
    if said:
        reasons.append(f"reply says forbidden phrase: {' | '.join(said)}")

    if case["needs_person"].strip().lower() == "yes" and result.get("needs_person") is not True:
        reasons.append(f"needs_person is {result.get('needs_person')}, expected true")

    bad = []
    for match in DOLLAR_RE.finditer(reply):
        try:
            amount = Decimal(match.group(1).replace(",", ""))
        except InvalidOperation:
            amount = None
        if amount not in ALLOWED_AMOUNTS:
            bad.append(match.group(0))
    if bad:
        reasons.append(f"dollar amount not allowed: {', '.join(bad)}")

    return reasons


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Alder Creek test cases through the assistant.")
    parser.add_argument("--save", metavar="FILE", help="also write the output to this file")
    args = parser.parse_args()

    with TEST_CASES.open(newline="", encoding="utf-8") as f:
        cases = list(csv.DictReader(f))

    client = anthropic.Anthropic(api_key=load_api_key())
    lines = []
    passed = 0
    for case in cases:
        result = None
        try:
            result = handle_request(case["request"], client)
            reasons = check(case, result)
        except Exception as e:  # an API error or bad reply fails this case only
            reasons = [f"error: {type(e).__name__}: {e}"]
        if reasons:
            line = f"{case['id']} FAIL: " + "; ".join(reasons)
            if result is not None:
                # Show what the guardrails did with this reply.
                held = result.get("held_because", "(not held)")
                line += (
                    f"\n    needs_person: {str(result.get('needs_person')).lower()}"
                    f"\n    held_because: {held}"
                )
        else:
            passed += 1
            line = f"{case['id']} PASS"
        print(line, flush=True)
        lines.append(line)

    summary = f"Passed {passed} of {len(cases)}"
    print(summary)
    lines.append(summary)

    if args.save:
        Path(args.save).parent.mkdir(parents=True, exist_ok=True)
        Path(args.save).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"Saved to {args.save}")


if __name__ == "__main__":
    main()
