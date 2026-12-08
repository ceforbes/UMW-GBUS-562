"""Writes three made-up test schedules for the scenarios in tests/scenarios.json
(test cases T2, T4 and T5 in week-07/test-cases-v2.csv).

  tests/too-short.json     T2: the sample month, with every Tuesday and Thursday PM cut to
                           5 minutes (shorter than any session, which is 10 minutes or more)
  tests/competitions.json  T4: the sample month, plus a Baseball Game on Friday Jan 15 PM and
                           a Wrestling Meet on Saturday Jan 23 AM, both on otherwise free slots
  tests/pitcher-open.json  T5: a pitcher-only month with no events and 60 free minutes every
                           evening (and both slots on weekends), so nothing but the 20/80 rule
                           keeps pitching sessions in check

  .venv/bin/python capstone/make_sample.py      # first, if data/sample-schedule.json is missing
  .venv/bin/python capstone/make_tests.py
"""

import json
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
SAMPLE = HERE / "data" / "sample-schedule.json"
TESTS = HERE / "tests"


def write(name: str, schedule: dict) -> None:
    path = TESTS / name
    path.write_text(json.dumps(schedule, indent=1))
    print(f"wrote {path}")


# T2: slots too short for any session
too_short = json.loads(SAMPLE.read_text())
for d, day in too_short["days"].items():
    if date.fromisoformat(d).weekday() in (1, 3) and day["available"] in ("PM", "Both"):
        day["PM"]["minutes"] = 5
write("too-short.json", too_short)

# T4: a game and a meet on slots that would otherwise be free
competitions = json.loads(SAMPLE.read_text())
competitions["days"]["2027-01-15"]["PM"]["events"].append("Baseball Game")    # free 60-min Friday
competitions["days"]["2027-01-23"]["AM"]["events"].append("Wrestling Meet")   # the free Saturday
write("competitions.json", competitions)

# T5: pitcher only, lots of long open time, no practices
start = date(2027, 7, 5)        # a Monday
days = {}
for i in range(30):
    d = start + timedelta(days=i)
    weekend = d.weekday() >= 5
    days[d.isoformat()] = {"available": "Both" if weekend else "PM",
                           "AM": {"minutes": 60 if weekend else 0, "events": []},
                           "PM": {"minutes": 60, "events": []}}
write("pitcher-open.json", {"start": start.isoformat(), "position": "pitching",
                            "event_minutes": too_short["event_minutes"], "days": days})
