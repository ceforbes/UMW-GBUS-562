"""Compare Claude models on the capstone 30-Day Training Planner.

Runs every test case in test-cases-v2.csv (T1-T6) through the planner on each model
named with --models, one model at a time, and decides PASS or FAIL for each case in
code. Each case's `request` names a scenario in capstone/tests/scenarios.json
("Scenario <name>: ..."); the case is that scenario's made-up calendar (and, for T6,
the injury feedback), checked with the same code as capstone/evaluate.py:

  * every plan: no training in a blocked slot, sessions fit their slot, each program in
    order with only allowed skips, programs allowed for the position, the 20/80 split
    (or a warning saying why it can't be met), the injury hold and its note
  * plus the scenario's own checks (slots left empty, slots blocked for a game or meet,
    a strict 15-25% baseball share, programs that must not appear, a minimum number of
    sessions, a warning)

A case that errors (for example, an answer cut off) is a FAIL.

Each case on each model appends one line of JSON to runs/compare.jsonl: timestamp,
model, case_id, input, output, input_tokens, output_tokens, seconds, result. Tokens and
seconds are totals across every Claude call made for that case (a retry, and the
re-plan after the injury in T6, included). They are read from the planner's own run
log (capstone/runs/log.jsonl), which logs failed requests too.

It prints one line per case, then a table with one row per model: cases passed, total
and average cost per case (from prices.csv), and average seconds per case.
`--table` prints the table from runs/compare.jsonl (the latest result of each case on
each model) without calling Claude.

Prompt caching is off: the planner sets no cache_control.

Usage (from the top of the repository):
    .venv/bin/python week-07/compare_planner.py --models claude-sonnet-5-5
    .venv/bin/python week-07/compare_planner.py --models claude-haiku-5-5
    .venv/bin/python week-07/compare_planner.py --table --models claude-sonnet-5-5 claude-haiku-5-5
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CAPSTONE = HERE.parent / "capstone"
sys.path.insert(0, str(CAPSTONE))

import evaluate  # noqa: E402  capstone/evaluate.py: scenarios and the checks
import planner   # noqa: E402  capstone/planner.py: the tool itself

CASES_FILE = HERE / "test-cases-v2.csv"
PRICES_FILE = HERE / "prices.csv"
LOG_FILE = HERE / "runs" / "compare.jsonl"
OUT = CAPSTONE / "out" / "eval" / "compare"
DEFAULT_MODELS = ["claude-sonnet-5-5", "claude-haiku-5-5"]


def load_prices() -> dict[str, tuple[float, float]]:
    """model -> (dollars per million input tokens, dollars per million output tokens)."""
    with PRICES_FILE.open(newline="") as f:
        return {row["model"].strip(): (float(row["input_per_million"]),
                                       float(row["output_per_million"]))
                for row in csv.DictReader(f)}


def load_cases() -> list[dict]:
    """The CSV rows, each with the scenario its request names."""
    scenarios = {sc["name"]: sc for sc in evaluate.load_scenarios()}
    cases = []
    with CASES_FILE.open(newline="") as f:
        for row in csv.DictReader(f):
            m = re.match(r"Scenario ([\w-]+):", row["request"])
            if not m or m.group(1) not in scenarios:
                raise SystemExit(f"{row['id']}: request doesn't name a scenario in "
                                 "capstone/tests/scenarios.json")
            cases.append(row | {"scenario": scenarios[m.group(1)]})
    return cases


def cost(model: str, input_tokens: int, output_tokens: int, prices: dict) -> float:
    pin, pout = prices[model]
    return input_tokens / 1e6 * pin + output_tokens / 1e6 * pout


def planner_totals(source: str) -> dict:
    """Totals across every planner request logged with this source tag."""
    t = {"input_tokens": 0, "output_tokens": 0, "seconds": 0.0, "models": []}
    if planner.LOG_FILE.exists():
        for line in planner.LOG_FILE.read_text().splitlines():
            d = json.loads(line)
            if d.get("input", {}).get("source") == source:
                t["input_tokens"] += d["input_tokens"]
                t["output_tokens"] += d["output_tokens"]
                t["seconds"] += d["seconds"]
                t["models"].append(d["model"])
    t["seconds"] = round(t["seconds"], 2)
    return t


def rel(path: str) -> str:
    p = Path(path).resolve()
    return str(p.relative_to(HERE.parent)) if p.is_relative_to(HERE.parent) else str(p)


def run_case(case: dict, model: str, client, run_id: str) -> dict:
    sc = case["scenario"]
    source = f"compare:{model}:{case['id']}:{run_id}"
    case_input = {"type": case["type"], "request": case["request"],
                  "expected": case["expected"], "scenario": sc["name"],
                  "schedule": f"capstone/{sc['schedule']}"}
    if sc.get("injure_after"):
        case_input["injured_feedback"] = (f"first session on or after {sc['injure_after']}, "
                                          "notes 'hurt my shoulder'")
    try:
        r, fails = evaluate.run_scenario(sc, model, client, OUT / model / sc["name"], source)
        output = {"split": r["split"]["baseball_share"],
                  "sessions": sum(len(s["sessions"]) for s in r["slots"]),
                  "skipped": len(r["skipped"]), "warnings": r["warnings"],
                  "failures": fails,
                  "plan": rel(r["path"])}
    except Exception as e:
        fails = [f"ERROR: {e}"]
        output = {"error": str(e), "failures": fails}
    totals = planner_totals(source)
    # Sonnet requests can be answered by a fallback model if Sonnet declines; say so.
    other = sorted({m for m in totals["models"] if not m.startswith(model)})
    if other:
        output["served_by"] = totals["models"]
    return {"timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "model": model, "case_id": case["id"], "input": case_input, "output": output,
            "input_tokens": totals["input_tokens"], "output_tokens": totals["output_tokens"],
            "seconds": totals["seconds"], "result": "FAIL" if fails else "PASS"}


def print_table(rows: list[dict], models: list[str], prices: dict) -> None:
    print(f"\n{'model':<20} {'passed':>7} {'total cost':>11} {'cost/case':>10} {'sec/case':>9}")
    for model in models:
        mine = [r for r in rows if r["model"] == model]
        if not mine:
            continue
        n = len(mine)
        passed = sum(r["result"] == "PASS" for r in mine)
        total = sum(cost(model, r["input_tokens"], r["output_tokens"], prices) for r in mine)
        secs = sum(r["seconds"] for r in mine) / n
        print(f"{model:<20} {f'{passed}/{n}':>7} {f'${total:.4f}':>11} "
              f"{f'${total / n:.4f}':>10} {secs:>9.1f}")


def latest_rows(case_ids: set[str], models: list[str]) -> list[dict]:
    """The latest logged result of each planner case on each model."""
    latest = {}
    if LOG_FILE.exists():
        for line in LOG_FILE.read_text().splitlines():
            d = json.loads(line)
            if d["case_id"] in case_ids and d["model"] in models:
                latest[(d["model"], d["case_id"])] = d
    return list(latest.values())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", nargs="+", default=DEFAULT_MODELS)
    ap.add_argument("--table", action="store_true",
                    help="only print the table from runs/compare.jsonl (no Claude calls)")
    args = ap.parse_args(argv)

    prices = load_prices()
    missing = [m for m in args.models if m not in prices]
    if missing:
        raise SystemExit(f"no price in prices.csv for {missing}")
    cases = load_cases()
    if args.table:
        print_table(latest_rows({c["id"] for c in cases}, args.models), args.models, prices)
        return

    client = planner.make_client()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for model in args.models:                      # one model at a time
        print(f"\n{model}")
        for case in cases:
            row = run_case(case, model, client, run_id)
            with LOG_FILE.open("a") as f:
                f.write(json.dumps(row) + "\n")
            rows.append(row)
            fails = row["output"]["failures"]
            print(f"  {row['case_id']} {row['result']:<4} {case['type']:<13} "
                  f"{row['input_tokens']:>6} in {row['output_tokens']:>6} out "
                  f"{row['seconds']:>6.1f}s" + (f"  -- {'; '.join(fails)}" if fails else ""))
    print_table(rows, args.models, prices)


if __name__ == "__main__":
    main()
