# Capstone: 30-Day Training Planner

Parents of kids who play more than one sport, and coordinators who schedule skills training for an organization, have to choose from several training programs and fit them into the free time on a busy schedule. This tool takes 30 days of availability and events, decides which sessions go into each free time slot, and lists them so each one can be opened, reviewed and given feedback.

All data here is made up: the three training programs (`data/*.csv`) and the sample schedules. Nothing in this tool is medical or coaching advice.

## How it works

```
Streamlit calendar (30 days)                     data/Synthetic_*_Program.csv
  AM / PM / Both free, minutes per slot,           Pitching P1-P15, Catching C1-C20,
  events per slot                                  Fitness 1-30 (with focus)
            │                                                │
            ▼                                                ▼
  scheduler.prepare: open slots, 24-hour competition blocks, 36-hour injury holds,
  where each program is in its sequence, event minutes, the baseball-specific target
            │
            ▼
  planner: one Claude call → JSON: which programs go in each open slot, in order, and why
            │
            ▼
  scheduler: check every choice, put in session numbers in order (skip too-long ones,
  start over after the last), measure the 20/80 split. Problems → one retry with the list;
  choices still breaking a rule are dropped and listed.
            │
            ▼
  out/plan-<start>.json  →  "Plan" tab: sessions by day and slot, each opens with a
                             feedback form (Injured checkbox + notes)
```

**The rules, and where they are enforced**

| Rule | How |
|---|---|
| 20% baseball-specific (pitching or catching), 80% fitness | Measured in code over the whole 30 days: sessions plus practices and clinics. Baseball Practice counts 50/50; Wrestling Practice and Fitness Clinic count 100% fitness; games and meets don't count. Claude is given the target in minutes; if the result is outside 20% ± 5, Claude retries once. If the schedule makes the target impossible (for example, baseball practices alone are over 25%), the plan says so. |
| Sessions in order; skip a session too long for the slot, continue from there; start over after the last | Code (`scheduler.fill_slot`) puts in the session numbers. Claude only chooses the programs for each slot, so it can't break the order. |
| No training 24 hours before a Baseball Game or Wrestling Meet | Code blocks those slots before Claude sees the schedule. It also blocks the rest of the game day. AM counts as 9:00 and PM as 17:00. |
| No training for 36 hours after feedback marked Injured, with a note to check with a coach, trainer or doctor | Saving that feedback keeps every slot up to it as it was, blocks the next 3 slots (36–40 hours), shows the note there and on the plan, and re-plans the rest. Each program continues where it left off. |
| Each session has feedback fields | An "Injured" checkbox and a notes box, saved into the plan file. |

Other choices (all from the plan discussion): minutes are entered per time slot; a slot can have a practice or clinic and added training, but a game or meet slot cannot; one slot can hold several sessions if they fit; and the sidebar sets the length of each event type and whether the athlete does pitching, catching or both.

## Course techniques used

| Technique | Where | Why |
|---|---|---|
| System prompt and structured JSON output | `prompts/planner.txt`, `planner.PLAN_SCHEMA` | Choosing the mix of programs for each slot (hitting the split, spreading baseball work, avoiding skipped sessions, keeping slots next to practices light) is the judgment call. The answer has to be checkable by code. |
| Rules in code, with a check and one bounded retry | `scheduler.py`, `planner.plan_once` | The 24-hour, 36-hour, in-order and 20/80 rules are hard limits. Code enforces them, and the checks' findings go back to Claude once. |
| Evaluation with checks in code | `evaluate.py`, `tests/` | Offline tests check each rule (and the whole request with a stand-in for Claude). Live scenarios run the real tool and check every plan with the same code. |

Left out on purpose: RAG (these rules need no outside documents), an MCP server, an agent loop and a multi-agent team. The steps always run in the same order, so one call plus code checks does the job.

## Files

| Path | What it is |
|---|---|
| `app.py` | Streamlit app: tab 1 is the month calendar (click a day to set availability, minutes and events), tab 2 is the plan (sessions by day and slot, each with a feedback form) |
| `planner.py` | Plan and feedback requests, the Claude call, the retry, the run log; also a command line |
| `scheduler.py` | Program loading, slot blocking, session order, split math, choice checks, plan text |
| `prompts/planner.txt` | System prompt |
| `evaluate.py` | Offline rule tests and live scenario tests; `tests/scenarios.json` and test schedules |
| `make_sample.py` | Writes `data/sample-schedule.json` |
| `make_tests.py` | Writes the test schedules `tests/too-short.json`, `tests/competitions.json` and `tests/pitcher-open.json` (test cases T2, T4 and T5 in [week-07/test-cases-v2.csv](../week-07/test-cases-v2.csv)) |
| `data/Synthetic_*_Program.csv` | The made-up training programs |
| `data/sample-schedule.json` | Made-up 30 days (Jan 4 – Feb 2, 2027) for a 14-year-old who wrestles and plays baseball |
| `out/plan-<start>.json` | Saved plans, with feedback (created by the tool; `out/eval/` has the evaluation plans) |
| `runs/log.jsonl` | One line per request, written only by the tool |
| `runs/eval-run-01.txt` | Saved evaluation output |
| `requirements.txt` | Packages |
| `proposal.md` | The original capstone proposal |
| `v1/` | Version 1 (weekly `.ics` planner with RAG), kept for the Week 6 evaluation |

## How to run

From the top of the repository:

```bash
.venv/bin/python -m pip install -r capstone/requirements.txt

# web app
.venv/bin/streamlit run capstone/app.py

# command line
.venv/bin/python capstone/planner.py plan --schedule capstone/data/sample-schedule.json
.venv/bin/python capstone/planner.py feedback --plan capstone/out/plan-2027-01-04.json \
    --slot "2027-01-05 PM" --session F2 --injured --notes "sore shoulder"

# evaluation
.venv/bin/python capstone/evaluate.py --offline      # rule tests only, no Claude calls
.venv/bin/python capstone/evaluate.py --save capstone/runs/eval-run-02.txt
```

In the app, click **Load the made-up sample schedule** in the sidebar (or pick a start date and fill in the calendar), then **Make plan**, then open the **2 · Plan** tab. Schedules can be downloaded and loaded again as JSON. The model is `claude-sonnet-5-5` by default and can be changed in the sidebar or with `--model`.

The API key is read at run time from `API-Key.txt` in the folder above the repository. It is never written to any file or log.

## Run log

Every request appends one JSON line to `runs/log.jsonl` with `timestamp`, `model`, `input` (the request: the schedule for a plan, or the session, slot, injured and notes for feedback), `output` (the text of the plan or the confirmation), `input_tokens`, `output_tokens` and `seconds`. Tokens and seconds are totals across every Claude call made for the request, including a retry and an injury re-plan. Feedback without an injury makes no Claude call, so it logs `model: "none (no Claude call)"` with 0 tokens and 0 seconds. Failed requests are logged too, with `ERROR: ...` as the output.

## Results

RESULTS_PLACEHOLDER

## Limits

- AM and PM are treated as 9:00 and 17:00, so the 24-hour and 36-hour rules are worked out by time slot, not exact clock times. Rounded to whole slots, the injury hold is 36–40 hours.
- One schedule and plan per start date, in local files; no accounts. Making a new plan for the same start date replaces the old one, including its feedback.
- Unchecking "Injured" later doesn't lift a hold that was already planned; make a new plan instead.
- The programs list only session number, length and (for fitness) focus, so that is all a session shows.
