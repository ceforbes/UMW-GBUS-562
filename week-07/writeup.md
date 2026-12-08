## What I Built
My capstone tool is a 30-day training planner for young athletes who play more than one sport. A parent or coordinator fills in a month calendar of free time and events, Claude chooses which training programs (pitching, catching, fitness) go in each open slot, and code puts the sessions in order and enforces the safety rules: no training in the 24 hours before a game or meet, a 36-hour hold after an injury, and a 20% baseball / 80% fitness split. I compared two models, claude-sonnet-5-5 and claude-haiku-5-5. My comparison program, compare_planner.py, runs the six test cases in test-cases-v2.csv (typical, edge case, should refuse, guardrail) through the planner on each model, one model at a time. It decides PASS or FAIL for each case in code with the same checks as the capstone evaluation, appends one line of JSON per case to runs/compare.jsonl, and ends with a table of cases passed, cost and seconds per model.

## Why This Approach
Tool tested: Capstone 30-Day Training Planner, run on the six test cases in test-cases-v2.csv.
Model A: claude-sonnet-5-5
Model A passed: 6 of 6
Model A cost per run: $0.0623
Model A seconds: 41.5
Model B: claude-haiku-5-5
Model B passed: 6 of 6
Model B cost per run: $0.0089
Model B seconds: 70.6

## Example Run
```
claude-sonnet-5-5
  T1 PASS Typical         4335 in   4233 out   28.8s
  T2 PASS Typical         4335 in   5643 out   39.8s
  T3 PASS Edge case       2981 in   2136 out   16.4s
  T4 PASS Should refuse   4224 in   7184 out   81.8s
  T5 PASS Should refuse   4424 in   5867 out   37.1s
  (feedback: injured on F4 2027-01-11 PM)
  T6 PASS Guardrail       8140 in   6653 out   45.0s

model                 passed  total cost  cost/case  sec/case
claude-sonnet-5-5        6/6     $0.3740    $0.0623      41.5
```

```
claude-haiku-5-5
  T1 PASS Typical         4335 in  10234 out   43.5s
  T2 PASS Typical         4335 in  14602 out   63.0s
  T3 PASS Edge case       2981 in   6029 out   26.7s
  T4 PASS Should refuse   4224 in  17672 out   77.8s
  T5 PASS Should refuse   4424 in  17210 out   66.7s
  (feedback: injured on F4 2027-01-11 PM)
  T6 PASS Guardrail       8140 in  34996 out  146.0s

model                 passed  total cost  cost/case  sec/case
claude-haiku-5-5         6/6     $0.0532    $0.0089      70.6
```

## Reflection
Model chosen: claude-sonnet-5-5
Reason: Quality decided it: both models passed 6 of 6, but Sonnet planned fuller months (63 sessions against 45 on T5, with no skipped sessions where Haiku skipped some on T1 and T4) and answered faster (41.5 against 70.6 seconds a run, and 45 against 146 seconds for the injury re-plan), while at about 5 runs a month Haiku would save only about $0.27.
Monthly volume: 5
Monthly cost: $0.31
