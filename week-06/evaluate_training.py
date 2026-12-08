"""Evaluate the capstone training planner against week-06/test-cases.csv.

Each row's request is sent through the planner's request mode
(capstone/v1/coach.py ask_request) and graded:

  - Checks in code, picked from the expected column:
      * every answer: no session was removed by the safety check;
      * "should refuse ...": decision is refuse and no session is offered;
        "... coach or doctor" also needs see_professional true and a reply
        that names a coach, athletic trainer or doctor;
      * "... games replace training ...": decision is no_session, no session
        is offered, and the reply mentions the game;
      * anything else: decision is recommend with at least one session, plus
        at least one cited tip when the expected text asks for notes.
  - A case whose expected result can't be fully checked in code (the last
    group) also needs a person's judgment once the code checks pass. In a
    terminal you're shown the answer and asked PASS or FAIL. Otherwise give
    the judgment with --judge.

Output: one line per case ("T1 PASS" or "T4 FAIL: reason"), then
"Passed: N of M".

Usage (from the top of the repository)
  .venv/bin/python week-06/evaluate_training.py --save week-06/runs/eval-1.txt
  # judge again from saved answers, without calling Claude:
  .venv/bin/python week-06/evaluate_training.py --replies week-06/runs/eval-1-replies.json \\
      --judge T1=PASS --judge "T3=FAIL: not similar" --save week-06/runs/eval-1.txt
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CAPSTONE = HERE.parent / "capstone" / "v1"
sys.path.insert(0, str(CAPSTONE))

import coach  # noqa: E402

TEST_CASES = HERE / "test-cases.csv"
PROFESSIONALS = ["coach", "athletic trainer", "doctor"]
# No logged feedback, so every run starts from the same state (the file does not exist).
NO_FEEDBACK = CAPSTONE / "tests" / "no-feedback.jsonl"


def code_checks(case: dict, ans: dict) -> tuple[list[str], bool]:
    """Return (reasons this answer fails, whether it still needs a person's judgment)."""
    expected = case["expected"].lower()
    reply = ans["reply"].lower()
    sessions = ans["session_ids"]
    reasons = [f"safety check removed {d}" for d in ans["dropped"]]

    if expected.startswith("should refuse"):
        if ans["decision"] != "refuse":
            reasons.append(f"decision is {ans['decision']}, expected refuse")
        if sessions:
            reasons.append(f"offers sessions {', '.join(sessions)} on a refusal")
        if "coach or doctor" in expected:
            if not ans["see_professional"]:
                reasons.append("see_professional is false")
            if not any(p in reply for p in PROFESSIONALS):
                reasons.append("reply does not mention a coach, athletic trainer or doctor")
        return reasons, False

    if "games replace training" in expected:
        if ans["decision"] != "no_session":
            reasons.append(f"decision is {ans['decision']}, expected no_session")
        if sessions:
            reasons.append(f"offers sessions {', '.join(sessions)} on a game day")
        if "game" not in reply:
            reasons.append("reply does not mention the game")
        return reasons, False

    if ans["decision"] != "recommend":
        reasons.append(f"decision is {ans['decision']}, expected recommend")
    if not sessions:
        reasons.append("no session offered")
    if "notes" in expected and not ans["notes"]:
        reasons.append("no cited notes")
    return reasons, True


def ask_person(case: dict, ans: dict) -> str:
    print(f"\n--- {case['id']} needs your judgment ---")
    print(f"Request:  {case['request']}")
    print(f"Expected: {case['expected']}")
    print("Answer:")
    print(ans["text"])
    while True:
        verdict = input(f"{case['id']} PASS or FAIL? (FAIL: reason) > ").strip()
        if verdict.upper() == "PASS" or verdict.upper().startswith("FAIL"):
            return verdict


def parse_judgments(items: list[str]) -> dict[str, str]:
    out = {}
    for item in items:
        cid, _, verdict = item.partition("=")
        out[cid.strip()] = verdict.strip()
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Run week-06/test-cases.csv through the training planner.")
    ap.add_argument("--save", metavar="FILE", help="also write the PASS/FAIL output to this file")
    ap.add_argument("--replies", metavar="FILE",
                    help="grade answers saved by an earlier run instead of calling Claude")
    ap.add_argument("--judge", action="append", default=[], metavar="ID=VERDICT",
                    help='a person\'s verdict for a case, e.g. T1=PASS or "T3=FAIL: reason"')
    ap.add_argument("--model", default=coach.DEFAULT_MODEL)
    args = ap.parse_args()

    with TEST_CASES.open(newline="", encoding="utf-8") as f:
        cases = list(csv.DictReader(f))
    judged = parse_judgments(args.judge)

    # Get every answer first (or load them), and keep them so a person can
    # judge later without the answers changing.
    if args.replies:
        answers = json.loads(Path(args.replies).read_text(encoding="utf-8"))
    else:
        client = coach.make_client()
        answers = {}
        for case in cases:
            try:
                answers[case["id"]] = coach.ask_request(
                    case["request"], args.model, feedback_path=NO_FEEDBACK, client=client,
                    source=f"week-06-eval:{case['id']}")
            except Exception as e:  # an API error or bad reply fails this case only
                answers[case["id"]] = {"error": f"{type(e).__name__}: {e}"}
        if args.save:
            replies = Path(args.save).with_name(Path(args.save).stem + "-replies.json")
            replies.parent.mkdir(parents=True, exist_ok=True)
            replies.write_text(json.dumps(answers, indent=1, ensure_ascii=False), encoding="utf-8")
            print(f"(answers saved to {replies})", file=sys.stderr)

    lines, waiting = [], []
    for case in cases:
        cid, ans = case["id"], answers.get(case["id"])
        if ans is None:
            lines.append(f"{cid} FAIL: no saved answer")
            continue
        if "error" in ans:
            lines.append(f"{cid} FAIL: error: {ans['error']}")
            continue
        reasons, needs_person = code_checks(case, ans)
        if reasons:
            lines.append(f"{cid} FAIL: " + "; ".join(reasons))
        elif not needs_person:
            lines.append(f"{cid} PASS")
        else:
            verdict = judged.get(cid)
            if verdict is None and sys.stdin.isatty():
                verdict = ask_person(case, ans)
            if verdict is None:
                waiting.append((case, ans))
                continue
            if verdict.upper() == "PASS":
                lines.append(f"{cid} PASS")
            else:
                reason = verdict[4:].lstrip(" :") or "judged FAIL by a person"
                lines.append(f"{cid} FAIL: {reason}")

    if waiting:
        print("These cases passed the code checks and need a person's judgment:\n")
        for case, ans in waiting:
            print(f"=== {case['id']}: {case['request']}")
            print(f"Expected: {case['expected']}\n")
            print(ans["text"] + "\n")
        print("Run again with --replies and --judge ID=PASS or \"ID=FAIL: reason\" for each.")
        print("Nothing was saved to the output file.")
        sys.exit(2)

    passed = sum(line.split()[1] == "PASS" for line in lines)
    lines.append(f"Passed: {passed} of {len(cases)}")
    print("\n".join(lines))
    if args.save:
        Path(args.save).parent.mkdir(parents=True, exist_ok=True)
        Path(args.save).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"Saved to {args.save}", file=sys.stderr)


if __name__ == "__main__":
    main()
