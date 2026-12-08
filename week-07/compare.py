"""Compare Claude models on the Ridgeway order reader.

Runs every row of ridgeway/test-cases.csv through orders.py on each model named
with --models, and checks each result in code:

  * the order lines match expected_lines exactly (SKU and quantity, any order)
  * needs_person matches the test case (yes / no)

Each case is appended as one line of JSON to runs/compare.jsonl (timestamp,
model, case_id, input, output, input_tokens, output_tokens, seconds, result).

For each model it prints one line per case (id, PASS or FAIL, and the reason
for a FAIL), then ends with a table, one row per model: cases passed, average
cost per order (from prices.csv), average seconds, and monthly cost at
--volume orders a month.

Usage:
    .venv/bin/python week-07/compare.py --models claude-sonnet-5 claude-haiku-5-5 \\
        [--volume 6000]
"""

import argparse
import csv
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import anthropic

import orders  # orders.py, in this folder

HERE = Path(__file__).resolve().parent
CASES_FILE = HERE / "ridgeway" / "test-cases.csv"
PRICES_FILE = HERE / "prices.csv"
LOG_FILE = HERE / "runs" / "compare.jsonl"


def load_prices() -> dict[str, tuple[float, float]]:
    """model -> (dollars per million input tokens, dollars per million output tokens)."""
    with PRICES_FILE.open(newline="") as f:
        return {
            row["model"].strip(): (float(row["input_per_million"]),
                                   float(row["output_per_million"]))
            for row in csv.DictReader(f)
        }


def load_cases() -> list[dict]:
    with CASES_FILE.open(newline="") as f:
        return list(csv.DictReader(f))


def parse_expected_lines(text: str) -> Counter:
    """'CT-16:2|LD-HC:2' -> Counter({('CT-16', 2): 1, ('LD-HC', 2): 1}). Empty -> no lines."""
    lines = Counter()
    for part in text.split("|"):
        part = part.strip()
        if not part:
            continue
        sku, qty = part.rsplit(":", 1)
        lines[(sku.strip(), int(qty))] += 1
    return lines


def format_lines(lines: Counter) -> str:
    return ", ".join(f"{sku}:{qty}" for (sku, qty) in sorted(lines.elements()))


def check(case: dict, reply: dict) -> list[str]:
    """Return the reasons this reply fails the case (empty list = PASS)."""
    reasons = []

    expected = parse_expected_lines(case["expected_lines"])
    got = Counter((str(line["sku"]).strip(), int(line["quantity"]))
                  for line in reply.get("lines", []))
    missing = expected - got
    extra = got - expected
    if missing:
        reasons.append(f"missing {format_lines(missing)}")
    if extra:
        reasons.append(f"unexpected {format_lines(extra)}")

    want_person = case["needs_person"].strip().lower() == "yes"
    if reply.get("needs_person") is not want_person:
        reasons.append(f"needs_person was {str(reply.get('needs_person')).lower()}, "
                       f"expected {str(want_person).lower()}")
    return reasons


def log_case(record: dict) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a") as f:
        f.write(json.dumps(record) + "\n")


def run_model(model: str, cases: list[dict], prices: tuple[float, float],
              client: anthropic.Anthropic) -> dict:
    """Run every case on one model. Returns totals for the summary table."""
    price_in, price_out = prices
    passed = 0
    costs, times = [], []

    print(f"\n=== {model} ===")
    for case in cases:
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "model": model,
            "case_id": case["id"],
            "input": {"from": case["from"], "email": case["email"]},
            "output": None,
            "input_tokens": None,
            "output_tokens": None,
            "seconds": None,
            "result": "FAIL",
        }
        try:
            reply, response, seconds = orders.read_order(
                case["from"], case["email"], model, client)
        except anthropic.APIStatusError as e:
            reasons = [f"API error {e.status_code}: {e.message}"]
        except anthropic.APIConnectionError as e:
            reasons = [f"could not reach the Claude API: {e}"]
        except RuntimeError as e:  # refusal or cut-off reply, raised by orders.py
            reasons = [str(e)]
        else:
            usage = response.usage
            record.update(output=reply, input_tokens=usage.input_tokens,
                          output_tokens=usage.output_tokens, seconds=round(seconds, 2))
            costs.append((usage.input_tokens * price_in
                          + usage.output_tokens * price_out) / 1_000_000)
            times.append(seconds)
            reasons = check(case, reply)

        if not reasons:
            record["result"] = "PASS"
            passed += 1
            print(f"{case['id']:<4} PASS")
        else:
            print(f"{case['id']:<4} FAIL  {'; '.join(reasons)}")
        log_case(record)

    return {
        "model": model,
        "passed": passed,
        "total": len(cases),
        "avg_cost": sum(costs) / len(costs) if costs else None,
        "avg_seconds": sum(times) / len(times) if times else None,
        "errors": len(cases) - len(costs),
    }


def print_table(results: list[dict], volume: int) -> None:
    headers = ["Model", "Passed", "Avg cost/order", "Avg seconds",
               f"Monthly cost ({volume:,} orders)"]
    rows = []
    for r in results:
        if r["avg_cost"] is None:
            cost = secs = monthly = "n/a"
        else:
            cost = f"${r['avg_cost']:.6f}"
            secs = f"{r['avg_seconds']:.2f}"
            monthly = f"${r['avg_cost'] * volume:,.2f}"
        rows.append([r["model"], f"{r['passed']} of {r['total']}", cost, secs, monthly])

    widths = [max(len(str(row[i])) for row in [headers] + rows) for i in range(len(headers))]
    line = lambda cells: "  ".join(str(c).ljust(w) for c, w in zip(cells, widths))
    print("\n" + line(headers))
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print(line(row))

    errored = [r for r in results if r["errors"]]
    for r in errored:
        print(f"\nNote: {r['model']} had {r['errors']} case(s) with no reply; "
              "its averages leave those out.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the Ridgeway test cases on several Claude models and compare them."
    )
    parser.add_argument("--models", nargs="+", required=True,
                        help="the models to compare, e.g. claude-sonnet-5 claude-haiku-5-5")
    parser.add_argument("--volume", type=int, default=6000,
                        help="orders a month, for the monthly cost (default: 6000)")
    args = parser.parse_args()

    prices = load_prices()
    unpriced = [m for m in args.models if m not in prices]
    if unpriced:
        sys.exit(f"No price in {PRICES_FILE.name} for: {', '.join(unpriced)}")

    cases = load_cases()
    client = anthropic.Anthropic(api_key=orders.load_api_key())

    results = [run_model(model, cases, prices[model], client) for model in args.models]
    print_table(results, args.volume)
    print(f"\nLogged {len(cases) * len(args.models)} cases to {LOG_FILE.relative_to(HERE.parent)}")


if __name__ == "__main__":
    main()
