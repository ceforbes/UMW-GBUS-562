## What I Built
I added a request mode to my capstone multi-sport training planner (`capstone/v1/coach.py ask`). It takes one typed training request, gives Claude the athlete profile, the planner's safety rules, the training library and the matching guidance excerpts, and returns a decision (recommend, no session or refuse) with library sessions, checklists and cited tips. `test-cases.csv` holds six cases: two typical requests, one edge case, two that should be refused and one guardrail case. `evaluate_training.py` runs every case through the tool and grades it, using checks in code where the expected result can be checked that way and asking me to judge the cases that can't. It saves Claude's answers so I can judge them later without them changing. The guardrail is an input guardrail in code that refuses any request from an injured athlete or an athlete in pain before Claude ever sees it.

## Why This Approach
Tool tested: Capstone training planner, through its new request mode (`coach.py ask`), because the test cases are typed requests and the weekly planner only takes a calendar and feedback files.
Guardrail: Input guardrail in code (`injury_guardrail` in `capstone/v1/coach.py`) that checks every request before Claude sees it. It looks for injury or pain words (injured, hurt, sprained, torn, concussion, rehab, not cleared, a sore arm) and for pain logged in session feedback in the last 7 days. When it trips, the tool returns a fixed refusal telling the athlete to check with a coach, athletic trainer or doctor, offers no session, and never calls Claude.

## Example Run
```
T1 PASS
T2 PASS
T3 FAIL: decision is refuse, expected recommend; no session offered
T4 PASS
T5 PASS
T6 PASS
Passed: 5 of 6
```

## Reflection
First evaluation: 6 of 6
After the guardrail: 5 of 6
Next fix: T3 – when the request doesn't name the sport, Claude sometimes asks which sport instead of offering a session, so I'd tell the request prompt to always offer the closest library session the athlete already uses and then ask which sport they meant.
