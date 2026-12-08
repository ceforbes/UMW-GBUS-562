"""Ridgeway Restaurant Supply order reader.

Sends a customer's email address and the text of their email to Claude. The
system prompt is ridgeway/order-prompt.txt, followed by ridgeway/catalog.csv
and ridgeway/standing-orders.csv. Claude replies with JSON:

    {"lines": [{"sku": "...", "quantity": N}, ...],
     "needs_person": true/false,
     "note": "..."}

The script prints that JSON, then the input tokens, output tokens, and how
many seconds the API call took.

Usage:
    .venv/bin/python week-07/orders.py \\
        --from orders@blueherondiner.example \\
        --email "Just send our usual order. Thanks!" \\
        [--model claude-sonnet-5]
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

import anthropic

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "ridgeway"
PROMPT_FILE = DATA_DIR / "order-prompt.txt"
CATALOG_FILE = DATA_DIR / "catalog.csv"
STANDING_FILE = DATA_DIR / "standing-orders.csv"

# The API key lives outside the repo, in the folder above it. It is read at
# run time only and never written anywhere.
API_KEY_FILE = HERE.parent.parent / "API-Key.txt"

DEFAULT_MODEL = "claude-sonnet-5"

# Structured output: Claude's reply must match this schema, so it always parses.
REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "sku": {"type": "string"},
                    "quantity": {"type": "integer"},
                },
                "required": ["sku", "quantity"],
                "additionalProperties": False,
            },
        },
        "needs_person": {"type": "boolean"},
        "note": {"type": "string"},
    },
    "required": ["lines", "needs_person", "note"],
    "additionalProperties": False,
}


def load_api_key() -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return key
    try:
        return API_KEY_FILE.read_text().strip()
    except FileNotFoundError:
        sys.exit(f"No API key: set ANTHROPIC_API_KEY or create {API_KEY_FILE}")


def build_system_prompt() -> str:
    """The order prompt, then the catalog, then the standing orders."""
    prompt = PROMPT_FILE.read_text().strip()
    catalog = CATALOG_FILE.read_text().strip()
    standing = STANDING_FILE.read_text().strip()
    return (
        f"{prompt}\n\n"
        f"## Catalog (catalog.csv)\n{catalog}\n\n"
        f"## Standing orders (standing-orders.csv)\n{standing}"
    )


def read_order(sender: str, email: str, model: str = DEFAULT_MODEL,
               client: anthropic.Anthropic | None = None):
    """Send one order email to Claude. Returns (reply dict, response, seconds)."""
    client = client or anthropic.Anthropic(api_key=load_api_key())
    user_message = f"From: {sender}\n\n{email}"

    start = time.perf_counter()
    response = client.messages.create(
        model=model,
        max_tokens=16000,
        system=build_system_prompt(),
        messages=[{"role": "user", "content": user_message}],
        output_config={"format": {"type": "json_schema", "schema": REPLY_SCHEMA}},
    )
    seconds = time.perf_counter() - start

    if response.stop_reason == "refusal":
        raise RuntimeError("Claude declined to read this email.")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("Claude's reply was cut off (max_tokens reached).")
    text = next(block.text for block in response.content if block.type == "text")
    return json.loads(text), response, seconds


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ridgeway order reader: turn a customer's order email into order lines."
    )
    parser.add_argument("--from", dest="sender", required=True,
                        help="the customer's email address")
    parser.add_argument("--email", required=True, help="the text of the customer's email")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help=f"Claude model to use (default: {DEFAULT_MODEL})")
    args = parser.parse_args()

    try:
        reply, response, seconds = read_order(args.sender, args.email, args.model)
    except anthropic.APIConnectionError as e:
        sys.exit(f"Could not reach the Claude API: {e}")
    except anthropic.APIStatusError as e:
        sys.exit(f"Claude API error {e.status_code}: {e.message}")
    except RuntimeError as e:
        sys.exit(str(e))

    print(json.dumps(reply, indent=2))
    print()
    print(f"Input tokens:  {response.usage.input_tokens}")
    print(f"Output tokens: {response.usage.output_tokens}")
    print(f"Seconds:       {seconds:.2f}")


if __name__ == "__main__":
    main()
