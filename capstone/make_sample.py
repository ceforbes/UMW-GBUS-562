"""Writes data/sample-schedule.json: a made-up 30-day schedule (Jan 4 - Feb 2, 2027) for a
14-year-old who wrestles in winter and plays baseball (pitcher and catcher).

  .venv/bin/python capstone/make_sample.py
"""

import json
from datetime import date, timedelta
from pathlib import Path

START = date(2027, 1, 4)        # a Monday
OUT = Path(__file__).resolve().parent / "data" / "sample-schedule.json"

days = {}
for i in range(30):
    d = START + timedelta(days=i)
    wd = d.weekday()            # 0 = Monday
    am = {"minutes": 0, "events": []}
    pm = {"minutes": 0, "events": []}
    available = "None"
    if wd in (0, 2, 3):                       # wrestling practice after school
        pm["events"].append("Wrestling Practice")
        available, pm["minutes"] = "PM", 30
    if wd == 1:                               # indoor baseball practice
        pm["events"].append("Baseball Practice")
        available, pm["minutes"] = "PM", 20
    if wd == 4:                               # free evening
        available, pm["minutes"] = "PM", 60
    if wd == 5:                               # wrestling meet most Saturdays
        if i // 7 != 2:
            am["events"].append("Wrestling Meet")
        else:
            available, am["minutes"], pm["minutes"] = "Both", 45, 45
    if wd == 6:                               # Sunday: clinic, then free afternoon
        am["events"].append("Fitness Clinic")
        available, pm["minutes"] = "PM", 60
    if wd == 2 and i // 7 in (1, 3):          # some Wednesday mornings free before school
        available, am["minutes"] = "Both", 20
    days[d.isoformat()] = {"available": available, "AM": am, "PM": pm}

# One baseball scrimmage (game) on Sunday Jan 24 in the afternoon.
days["2027-01-24"]["PM"]["events"].append("Baseball Game")

schedule = {"start": START.isoformat(), "position": "both",
            "event_minutes": {"Baseball Practice": 90, "Baseball Game": 120,
                              "Wrestling Practice": 90, "Wrestling Meet": 240,
                              "Fitness Clinic": 60},
            "days": days}
OUT.write_text(json.dumps(schedule, indent=1))
print(f"wrote {OUT}")
