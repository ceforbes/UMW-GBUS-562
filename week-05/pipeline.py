"""Fixed-order pipeline for one supplier email to any company (week 5).

Runs the specialists from specialists.py in this order:
  1. the supply analyst
  2. a customer notice for each order at risk (skipped if there are none);
     if the email offers options, each notice is marked for a person, since
     which orders are late depends on the option a person chooses
  3. a reply to the supplier
Every draft goes through the review step (writer -> reviewer, at most 2
revisions -> name checks) and is saved in week-05/drafts/<company folder>/.
The analyst's brief is printed in full, and each final draft once, between
"FINAL DRAFT TO ..." and "Marked for a person: yes/no" lines. The run ends with
a summary: drafts saved, drafts marked for a person, decisions for a person,
and total tokens.

Usage (from the top of the repository)
  .venv/bin/python week-05/pipeline.py --email week-05/brookfield-bikes/supplier-emails/01-northgate-controller-delay.eml
  .venv/bin/python week-05/pipeline.py --org week-05/copperline-coffee --email week-05/copperline-coffee/supplier-emails/01-danforth-pump-delay.eml
  .venv/bin/python week-05/pipeline.py --email EMAIL.eml --save run.txt

--org PATH names the company folder (a path, or a folder name under week-05/);
without it, week-05/brookfield-bikes is used. --save FILE also writes
everything printed to FILE (UTF-8).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import anthropic

import specialists as sp


class Tee:
    """Write to the terminal and to a file at the same time."""

    def __init__(self, stream, file):
        self.stream, self.file = stream, file

    def write(self, text):
        self.stream.write(text)
        self.file.write(text)
        return len(text)

    def flush(self):
        self.stream.flush()
        self.file.flush()


def shown(path: Path | None) -> str:
    if path is None:
        return "-"
    try:
        return str(path.relative_to(sp.REPO))
    except ValueError:
        return str(path)


def print_header(email_path: Path, email: str) -> None:
    """Company, the columns found in its CSV files, and the email's sender and subject."""
    print(f"Company: {shown(sp.ORG.path)}")
    print("Columns found from the header rows:")
    print(sp.ORG.column_report())
    print(f"Supplier email: {shown(email_path.resolve())}")
    print(f"From:    {sp.email_header(email, 'From')}")
    print(f"Subject: {sp.email_header(email, 'Subject')}")


async def run(email_path: Path) -> None:
    email = sp.read_email(email_path)
    print_header(email_path, email)

    print("\n=== Step 1: supply analyst ===")
    brief = await sp.run_analyst_async(email)

    results = []
    print("\n=== Step 2: customer notices ===")
    if not brief["orders_at_risk"]:
        print("No orders at risk: skipping customer notices.")
    pending_choice = bool(brief["options"])
    if pending_choice and brief["orders_at_risk"]:
        print("The email offers options: each notice is marked for a person until one "
              "is chosen.")
    for order in brief["orders_at_risk"]:
        results.append(("customer " + order["order_id"],
                        await sp.reviewed_customer_notice_async(order, pending_choice)))

    print("\n=== Step 3: supplier reply ===")
    results.append(("supplier " + brief["part_id"],
                    await sp.reviewed_supplier_reply_async(email, brief)))

    print_summary(results, brief["decisions_for_a_person"])


def print_summary(results: list[tuple[str, dict]], decisions: list[str]) -> None:
    """Drafts saved, drafts marked for a person, decisions for a person, tokens."""
    saved = [(name, r) for name, r in results if r["path"]]
    flagged = [(name, r) for name, r in saved if r["needs_person"]]
    print("\n" + "=" * 60 + "\nSUMMARY\n" + "=" * 60)
    print(f"Drafts saved: {len(saved)}")
    for name, r in saved:
        print(f"  - {name}: {shown(r['path'])}")
    for name, r in results:
        if not r["path"]:
            print(f"  - {name}: not saved ({r['draft'].strip()})")
    print(f"Drafts marked for a person: {len(flagged)}")
    for name, r in flagged:
        print(f"  - {name}: {'; '.join(r['reasons'])}")
    print(f"Decisions for a person: {len(decisions)}")
    for d in decisions:
        print(f"  - {d}")
    sp.print_token_report()


def main() -> None:
    run_cli("Run the specialists in a fixed order on one supplier email.", run)


def run_cli(description: str, run_email) -> None:
    """--org / --email / --save handling shared with orchestrator.py."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--org", metavar="PATH",
                        help="company folder with the CSV files, supplier-emails/ and "
                             "prompts/, as a path or a folder name under week-05/ "
                             "(default: week-05/brookfield-bikes)")
    parser.add_argument("--email", required=True, metavar="PATH",
                        help="path of one supplier email (.eml)")
    parser.add_argument("--save", metavar="FILE",
                        help="also write everything printed to FILE (UTF-8)")
    args = parser.parse_args()

    try:
        sp.set_org(args.org)
    except sp.DataError as exc:
        parser.error(str(exc))

    email_path = Path(args.email).expanduser()
    if not email_path.is_file():
        parser.error(f"email not found: {email_path}")

    save_file = None
    if args.save:
        save_path = Path(args.save).expanduser().resolve()
        protected = {email_path.resolve(), sp.KEY_FILE.resolve(),
                     (sp.REPO.parent / "Agent-Email.txt").resolve()}
        if save_path in protected or save_path.name.lower().startswith(("api-key", "api_key")):
            parser.error("--save must not overwrite the email, an API key file, or Agent-Email.txt")
        if save_path.suffix == ".py":
            parser.error("--save must not overwrite a Python file")
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_file = save_path.open("w", encoding="utf-8")
        sys.stdout = Tee(sys.__stdout__, save_file)

    try:
        asyncio.run(run_email(email_path))
    except anthropic.AuthenticationError:
        print("\nStopped: the API key was rejected.")
    except anthropic.RateLimitError:
        print("\nStopped: the API rate limit was hit; try again shortly.")
    except anthropic.APIStatusError as exc:
        print(f"\nStopped: the Claude API returned an error ({exc.status_code}).")
    except anthropic.APIConnectionError:
        print("\nStopped: could not connect to the Claude API.")
    except (RuntimeError, json.JSONDecodeError, sp.DataError) as exc:
        print(f"\nStopped: {exc}")
    finally:
        if save_file:
            sys.stdout = sys.__stdout__
            save_file.close()
            print(f"\nOutput saved to {shown(Path(save_file.name))}")


if __name__ == "__main__":
    main()
