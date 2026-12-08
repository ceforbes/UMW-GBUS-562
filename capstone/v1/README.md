# Capstone: Multi-Sport Training Planner

> **Archived version 1.** The current capstone is the [30-Day Training Planner](../README.md). This version is kept because the Week 6 evaluation (`week-06/evaluate_training.py`) uses its `ask` mode. The made-up sample calendar (`data/calendar.ics`) was removed on purpose, so `plan` mode, the app's planning tab and `evaluate.py` need a calendar passed with `--calendar` (or uploaded in the app). Its packages are in [requirements.txt](requirements.txt) and its run log is [runs/log.jsonl](runs/log.jsonl).

Parents of kids who play more than one sport have to combine separate training programs into one plan. That plan has to fit around school, practices, games and family time, avoid doubling up or overtraining, and respect sleep and recovery. This tool reads the family calendar (`.ics`), picks sessions from a library of training programs, and writes a calendar file. Each session in it has a checklist. After a session, the parent logs how it went, and the next week's plan uses that feedback.

All data here is made up (athlete, calendar, training programs) or public (the health guidance documents). Nothing in this tool is medical or coaching advice.

## How it works

```
calendar.ics ─┐
athlete.json ─┤  rules.py: free slots per day, safety limits,      rag.py: guidance excerpts
library.json ─┼─► next sessions per program, weekly caps ──┐   ┌── (Chroma over data/guidance/)
feedback ─────┘                                            ▼   ▼
                                          coach.py: one Claude call → JSON plan
                                                         │
                                          rules.check_plan: every choice re-checked
                                          (one retry with the errors; anything still
                                           failing is dropped and reported)
                                                         │
                               out/plan-<week>.ics  +  out/plan-<week>.json  +  runs/log.jsonl
```

1. **Code works out what is allowed** (`rules.py`, no Claude). For each day of the week it finds the longest free window between the end of school (or 8:30 on non-school days) and one hour before bedtime, keeping a 30-minute buffer around sports events. It then applies these limits:
   - No added session on competition days, travel days or the planned weekly rest day.
   - Only light sessions the day before or after a competition. Short, light sessions only on exam days. No high-intensity add-ons on hard practice days.
   - Arm work is blocked during Pitch Smart rest days after a game (`Pitches: N` in the event description).
   - Work for a body area is held for 7 days after a feedback note mentions pain there.
   - No session whose focus team practice already covers that day (de-duplication).
   - At most one added session a day, and per-program weekly limits.
   - A weekly minutes cap, cut by 25% when feedback shows fatigue. Training (anything except light mobility) must also keep the week under the parent's 14-hour total.
2. **RAG finds the relevant guidance** (`rag.py`). Code picks the search questions from what is happening that week, such as sleep, pitch counts if there's baseball, weight rules for wrestling, and injury guidance if pain was reported. It retrieves the closest sections of the public guidance documents.
3. **Claude plans the week** (`coach.py`, model `claude-sonnet-5-5` by default). It gets the allowed slots, the candidate sessions, recent feedback and the guidance excerpts. It returns JSON (via structured outputs) saying which session goes on which day and why, with cited tips and notes for the parent.
4. **Code checks the plan again.** Every assignment, cap and citation is re-checked, and any weight-cutting wording is caught. If something fails, Claude gets one retry with the list of problems. Anything still failing is dropped and listed, so only sessions that pass every rule reach the calendar. The checklist text always comes from the library, never from Claude.
5. **Feedback** (`coach.py feedback` or the app) records status, effort (RPE 1–10), which checklist items were done, and a note. Completed or partial sessions move that program forward. Skipped ones are offered again. Pain notes trigger holds, and repeated effort ratings of 9–10 or notes about being tired trigger the fatigue cut.

## Course techniques used

| Technique | Where | Why |
|---|---|---|
| System prompt and structured JSON output | `prompts/planner.txt`, `coach.PLAN_SCHEMA` | Choosing and balancing sessions is the judgment call. The answer has to be machine-checkable. |
| RAG (Chroma, one chunk per section) | `rag.py`, `data/guidance/` | Tips on sleep, recovery, nutrition, pitch counts and wrestling weight come from cited public sources, not the model's memory. |
| Guardrails in code and one bounded retry | `rules.py`, `coach.plan_week` | Youth-safety rules are enforced by code. Claude picks IDs, and code writes the content. |
| Evaluation with checks in code | `evaluate.py`, `tests/` | Offline tests confirm each rule catches a bad plan. Scenario tests run the full tool and check the results. |

Left out on purpose: an MCP server, an agent loop and a multi-agent team. The steps always happen in the same order, so one call plus code checks does the job.

## Files

| Path | What it is |
|---|---|
| `coach.py` | CLI and main logic: `plan` and `feedback` requests, the Claude call, retry, `.ics` output, run log |
| `rules.py` | Calendar reading (recurring events included), slots, every safety and de-duplication rule, plan checks, `.ics` writer |
| `rag.py` | Chunks and indexes `data/guidance/*.md` in Chroma (`chroma_db/`, git-ignored, rebuilt automatically) and retrieves excerpts |
| `app.py` | Streamlit front end: plan a week, tick off a session checklist and save feedback, feedback history, guidance sources |
| `evaluate.py` | Offline rule tests and scenario tests; `tests/scenarios.json` and feedback fixtures |
| `prompts/planner.txt` | System prompt |
| `data/library.json`, `data/library.schema.json` | Made-up training library (4 fictional programs, 72 sessions) and its v1.2 schema |
| `data/athlete.json` | Made-up 14-year-old wrestler and baseball player: goals, baseline, injury history, sleep, limits and calendar keyword rules |
| `data/calendar.ics` | Made-up family calendar, Nov 30 – Dec 27, 2026 |
| `data/guidance/` | Six public guidance documents (CDC, HHS, NIH/NIAMS, USDA, Pitch Smart, AAP and state wrestling associations), each with its source URL and retrieval date |
| `data/feedback.jsonl` | Created by the tool when feedback is saved |
| `out/` | Generated plans (`plan-<week>.ics` to import into a calendar, `plan-<week>.json` for the app); `out/eval/` has the evaluation runs |
| `runs/log.jsonl` | One line per request, written only by the tool |
| `runs/plan-*.txt`, `runs/eval-run-01.txt` | Saved output of the sample plans and the evaluation |
| `requirements.txt` | Packages |

## How to run

From the top of the repository:

```bash
.venv/bin/python -m pip install -r capstone/requirements.txt

# web app
.venv/bin/streamlit run capstone/v1/app.py

# command line
.venv/bin/python capstone/v1/coach.py plan --week 2026-12-21          # writes capstone/out/plan-2026-12-21.ics
.venv/bin/python capstone/v1/coach.py feedback --session DS-BB-D1 --date 2026-12-22 \
    --status completed --rpe 6 --items-done 1,2,3,4,5,6 --note "arm felt good"

# evaluation
.venv/bin/python capstone/v1/evaluate.py --offline                    # rule tests only, no Claude calls
.venv/bin/python capstone/v1/evaluate.py --save capstone/v1/runs/eval-run-02.txt
```

Options: `--model` (default `claude-sonnet-5-5`), `--calendar`, `--athlete`, `--feedback`, `--out`. To use your own calendar, export an `.ics` file and upload it in the app sidebar or pass `--calendar`. The keyword rules in `athlete.json` decide which events count as practices, competitions, exams or travel.

The API key is read at run time from `API-Key.txt` in the folder above the repository. It is never written to any file or log.

## Run log

Every request appends one JSON line to `runs/log.jsonl` with `timestamp`, `model`, `input` (the request), `output` (the text shown to the user), `input_tokens`, `output_tokens` and `seconds`. Tokens and seconds are totals across every Claude call made for that request, including a retry. A feedback request makes no Claude call, so it logs `model: "none (no Claude call)"` with 0 tokens and 0 seconds. Failed requests are logged too, with `ERROR: ...` as the output.

## Results

`runs/eval-run-01.txt`: 25/25 passed. That's 19 offline rule tests, plus 6 scenarios: a quiet week, a packed competition week, exam week with Pitch Smart rest, elbow pain, fatigue, and program progression with a skipped session. No scenario needed the retry.

## Limits

- A one-person demo: one athlete, local files, no accounts. Calendar sync is by importing the `.ics` file, not live.
- Feedback is entered in the app or CLI, not read back from notes edited in the calendar app.
- Keyword rules decide what kind of event each calendar entry is. An event with an unusual name needs a new rule in `athlete.json`.
- `dietary-guidelines-teens.md` uses the 2020–2025 Dietary Guidelines. A newer edition exists but could not be downloaded when the file was made.
