"""Scheduling rules for the 30-day training planner. Everything here is code; no Claude.

A schedule is 30 days, each with an AM and a PM time slot. The user marks which slots
are free (and for how many minutes) and which events happen in each slot. AM counts as
9:00 and PM as 17:00 when the 24-hour and 36-hour rules are worked out.

  - Slot blocking: no training from 24 hours before a Baseball Game or Wrestling Meet
    through the end of that day, and none in the 3 slots (36-40 hours) after a session
    whose feedback says injured.
  - Session order: each program is done in order. If the next session is too long for
    the time left in a slot, the first later session that fits is used, the ones in
    between are skipped, and the program continues after it. After the last session the
    program starts over at session 1.
  - 20/80 split: baseball-specific minutes (pitching and catching sessions, plus half of
    each Baseball Practice) should be 20% of all training minutes (sessions plus
    practices and clinics). Wrestling Practice and Fitness Clinic are 100% fitness.
    Games and meets don't count.

Claude chooses which programs go in each open slot; fill_slot turns that choice into
session numbers, and check_choices / measure_split check the result.
"""

from __future__ import annotations

import csv
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"

PERIOD_DAYS = 30
WINDOWS = ("AM", "PM")
WINDOW_HOUR = {"AM": 9, "PM": 17}
AVAILABILITY = ("None", "AM", "PM", "Both")

EVENT_TYPES = ["Baseball Practice", "Baseball Game", "Wrestling Practice", "Wrestling Meet",
               "Fitness Clinic"]
COMPETITIONS = {"Baseball Game", "Wrestling Meet"}
# (baseball-specific share, fitness share) of an event's minutes. Games and meets don't count.
EVENT_SHARES = {"Baseball Practice": (0.5, 0.5), "Wrestling Practice": (0.0, 1.0),
                "Fitness Clinic": (0.0, 1.0)}
DEFAULT_EVENT_MINUTES = {"Baseball Practice": 90, "Baseball Game": 120,
                         "Wrestling Practice": 90, "Wrestling Meet": 240, "Fitness Clinic": 60}

BASEBALL_TARGET = 0.20
TOLERANCE = 0.05
PRE_COMPETITION = timedelta(hours=24)
INJURY_HOLD_SLOTS = 3          # 36 hours: with AM 9:00 and PM 17:00 that is 36-40 hours

PROGRAMS = ("pitching", "catching", "fitness")
BASEBALL_PROGRAMS = ("pitching", "catching")
POSITIONS = {"both": ["pitching", "catching", "fitness"],
             "pitching": ["pitching", "fitness"],
             "catching": ["catching", "fitness"]}
PROGRAM_FILES = {"pitching": "Synthetic_15_Session_Pitching_Program.csv",
                 "catching": "Synthetic_20_Session_Catching_Program.csv",
                 "fitness": "Synthetic_30_Session_Fitness_Program.csv"}
PROGRAM_LABEL = {"pitching": "Pitching", "catching": "Catching", "fitness": "Fitness"}
PROGRAM_PREFIX = {"pitching": "P", "catching": "C", "fitness": "F"}

INJURY_NOTE = ("Injury reported: no training for 36 hours. Check with a coach, trainer or "
               "doctor before training again.")


# ---------------------------------------------------------------- programs

def load_programs(data_dir: Path = DATA) -> dict[str, list[dict]]:
    """Read the three program CSVs. Columns are found by name, not position."""
    programs = {}
    for prog, fname in PROGRAM_FILES.items():
        rows = list(csv.DictReader((data_dir / fname).open(newline="", encoding="utf-8-sig")))
        seq = []
        for r in rows:
            r = {k.strip(): (v or "").strip() for k, v in r.items()}
            number = int(re.sub(r"\D", "", r["Session"]))
            seq.append({"id": f"{PROGRAM_PREFIX[prog]}{number}", "program": prog,
                        "number": number, "minutes": int(r["Estimated Duration (min)"]),
                        "focus": r.get("Fitness Focus", "")})
        programs[prog] = sorted(seq, key=lambda s: s["number"])
    return programs


def session_label(s: dict) -> str:
    """Fitness 6 (Work Capacity, 60 min) / Pitching P3 (20 min)"""
    if s["program"] == "fitness":
        return f"Fitness {s['number']} ({s['focus']}, {s['minutes']} min)"
    return f"{PROGRAM_LABEL[s['program']]} {s['id']} ({s['minutes']} min)"


# ---------------------------------------------------------------- schedule

def blank_day() -> dict:
    return {"available": "None", "AM": {"minutes": 0, "events": []},
            "PM": {"minutes": 0, "events": []}}


def normalize(schedule: dict) -> dict:
    """Fill in defaults and check values. Raises ValueError on bad input."""
    start = date.fromisoformat(str(schedule["start"]))
    position = schedule.get("position", "both")
    if position not in POSITIONS:
        raise ValueError(f"position must be one of {list(POSITIONS)}")
    ev_min = dict(DEFAULT_EVENT_MINUTES) | {k: int(v) for k, v in
                                            schedule.get("event_minutes", {}).items()}
    days = {}
    for i in range(PERIOD_DAYS):
        d = (start + timedelta(days=i)).isoformat()
        raw = schedule.get("days", {}).get(d, {})
        day = blank_day()
        day["available"] = raw.get("available", "None")
        if day["available"] not in AVAILABILITY:
            raise ValueError(f"{d}: available must be one of {AVAILABILITY}")
        for w in WINDOWS:
            r = raw.get(w, {})
            day[w]["minutes"] = max(0, int(r.get("minutes", 0) or 0))
            events = list(dict.fromkeys(r.get("events", [])))
            bad = [e for e in events if e not in EVENT_TYPES]
            if bad:
                raise ValueError(f"{d} {w}: unknown event type(s) {bad}")
            day[w]["events"] = events
        days[d] = day
    return {"start": start.isoformat(), "position": position, "event_minutes": ev_min,
            "days": days}


def compact(schedule: dict) -> dict:
    """The schedule without empty days (for the run log)."""
    out = {k: v for k, v in schedule.items() if k != "days"}
    out["days"] = {d: day for d, day in schedule["days"].items()
                   if day["available"] != "None" or day["AM"]["events"] or day["PM"]["events"]}
    return out


def is_open_window(day: dict, w: str) -> bool:
    return day["available"] == "Both" or day["available"] == w


def build_slots(schedule: dict) -> list[dict]:
    """Every AM and PM slot of the period, in time order."""
    slots = []
    for d, day in schedule["days"].items():
        for w in WINDOWS:
            dt = datetime.combine(date.fromisoformat(d), datetime.min.time()) + \
                timedelta(hours=WINDOW_HOUR[w])
            avail = is_open_window(day, w)
            slots.append({"key": f"{d} {w}", "date": d, "window": w, "index": len(slots),
                          "time": dt, "available": avail,
                          "minutes": day[w]["minutes"] if avail else 0,
                          "events": day[w]["events"]})
    return slots


def pretty_slot(key: str) -> str:
    d, w = key.split()
    return f"{date.fromisoformat(d).strftime('%a %b %-d')} {w}"


# ---------------------------------------------------------------- blocking rules

def competition_blocks(slots: list[dict]) -> dict[str, str]:
    """Slots with no training because of a game or meet: from 24 hours before it through
    the end of that day (the competition slot itself included)."""
    blocks: dict[str, str] = {}
    for c in slots:
        for ev in c["events"]:
            if ev not in COMPETITIONS:
                continue
            for s in slots:
                if s["key"] in blocks:
                    continue
                if c["time"] - PRE_COMPETITION <= s["time"] <= c["time"]:
                    when = "during" if s is c else "within 24 hours before"
                    blocks[s["key"]] = f"No training {when} {ev} ({pretty_slot(c['key'])})"
                elif s["date"] == c["date"] and s["time"] > c["time"]:
                    blocks[s["key"]] = f"No training after {ev} the same day"
    return blocks


def injured_slots(plan: dict | None) -> list[str]:
    if not plan:
        return []
    return [s["key"] for s in plan["slots"]
            if any((x.get("feedback") or {}).get("injured") for x in s["sessions"])]


def injury_blocks(slots: list[dict], injured: list[str]) -> dict[str, str]:
    """The 3 slots after each slot whose feedback says injured (36 hours or more)."""
    index = {s["key"]: s["index"] for s in slots}
    blocks = {}
    for key in injured:
        i = index[key]
        for s in slots[i + 1:i + 1 + INJURY_HOLD_SLOTS]:
            blocks.setdefault(s["key"], INJURY_NOTE)
    return blocks


# ---------------------------------------------------------------- session order

def fill_slot(order: list[str], minutes: int, pointers: dict[str, int],
              programs: dict[str, list[dict]]) -> tuple[list[dict], list[str], list[str]]:
    """Put the next session of each program in `order` into a slot of `minutes`.

    Returns (sessions, skipped session ids, programs that had no session short enough).
    `pointers` (index of each program's next session) is updated in place.
    """
    sessions, skipped, unfilled = [], [], []
    left = minutes
    for prog in order:
        seq, start = programs[prog], pointers[prog]
        for k in range(len(seq)):
            i = (start + k) % len(seq)
            if seq[i]["minutes"] <= left:
                skipped += [seq[(start + j) % len(seq)]["id"] for j in range(k)]
                sessions.append(dict(seq[i], feedback=None))
                left -= seq[i]["minutes"]
                pointers[prog] = (i + 1) % len(seq)
                break
        else:
            unfilled.append(prog)
    return sessions, skipped, unfilled


def pointers_after(sessions: list[dict], programs: dict[str, list[dict]]) -> dict[str, int]:
    """Next-session index of each program after the given sessions (in time order)."""
    ptr = {p: 0 for p in programs}
    for s in sessions:
        ptr[s["program"]] = s["number"] % len(programs[s["program"]])
    return ptr


def next_sessions(pointers: dict[str, int], programs: dict[str, list[dict]]) -> dict[str, str]:
    """Each program's sequence from its pointer, e.g. 'F6:60, F7:45, ...' (for the prompt)."""
    out = {}
    for p, seq in programs.items():
        rot = seq[pointers[p]:] + seq[:pointers[p]]
        out[p] = ", ".join(f"{s['id']}:{s['minutes']}" for s in rot)
    return out


# ---------------------------------------------------------------- split

def event_minutes(slots: list[dict], ev_min: dict[str, int]) -> dict:
    baseball = fitness = 0.0
    counts: dict[str, int] = {}
    for s in slots:
        for ev in s["events"]:
            counts[ev] = counts.get(ev, 0) + 1
            if ev in EVENT_SHARES:
                b, f = EVENT_SHARES[ev]
                baseball += b * ev_min[ev]
                fitness += f * ev_min[ev]
    return {"baseball": baseball, "fitness": fitness, "counts": counts}


def measure_split(plan_slots: list[dict], events: dict) -> dict:
    sess_b = sum(x["minutes"] for s in plan_slots for x in s["sessions"]
                 if x["program"] in BASEBALL_PROGRAMS)
    sess_f = sum(x["minutes"] for s in plan_slots for x in s["sessions"]
                 if x["program"] == "fitness")
    b, f = events["baseball"] + sess_b, events["fitness"] + sess_f
    total = b + f
    return {"session_baseball_minutes": sess_b, "session_fitness_minutes": sess_f,
            "event_baseball_minutes": events["baseball"],
            "event_fitness_minutes": events["fitness"],
            "baseball_minutes": b, "fitness_minutes": f, "total_minutes": total,
            "baseball_share": round(b / total, 3) if total else 0.0}


def split_range(events: dict, locked_b: float, locked_f: float, open_minutes: int) -> tuple:
    """Lowest and highest baseball share possible if every open minute were used."""
    total = events["baseball"] + events["fitness"] + locked_b + locked_f + open_minutes
    if not total:
        return 0.0, 0.0
    fixed_b = events["baseball"] + locked_b
    return fixed_b / total, (fixed_b + open_minutes) / total


# ---------------------------------------------------------------- context for one plan

def prepare(schedule: dict, programs: dict, previous: dict | None = None) -> dict:
    """Work out everything Claude needs and the code checks use.

    With `previous` (a plan that has feedback), every slot up to the last one with
    feedback is kept as it was, injuries block the slots after them, and each program
    continues from where the kept sessions left off.
    """
    schedule = normalize(schedule)
    slots = build_slots(schedule)
    blocks = competition_blocks(slots)

    locked: dict[str, dict] = {}
    injured = injured_slots(previous)
    if previous:
        prev = {s["key"]: s for s in previous["slots"]}
        has_fb = [s["index"] for s in slots
                  if any(x.get("feedback") for x in prev.get(s["key"], {}).get("sessions", []))]
        last = max(has_fb, default=-1)
        for s in slots[:last + 1]:
            p = prev.get(s["key"])
            if not p:
                continue
            kept = dict(p)
            if s["key"] in injured:     # stop the slot at the injury: drop sessions not yet done
                kept["sessions"] = [x for x in p["sessions"] if x.get("feedback")]
            locked[s["key"]] = kept
    for k, v in injury_blocks(slots, injured).items():
        if k not in locked:
            blocks[k] = v      # the injury note replaces any other reason

    locked_sessions = [x for s in slots if s["key"] in locked for x in locked[s["key"]]["sessions"]]
    pointers = pointers_after(locked_sessions, programs)
    open_slots = [s for s in slots if s["available"] and s["minutes"] > 0
                  and s["key"] not in blocks and s["key"] not in locked]
    events = event_minutes(slots, schedule["event_minutes"])
    locked_b = sum(x["minutes"] for x in locked_sessions if x["program"] in BASEBALL_PROGRAMS)
    locked_f = sum(x["minutes"] for x in locked_sessions if x["program"] == "fitness")
    open_minutes = sum(s["minutes"] for s in open_slots)
    lo, hi = split_range(events, locked_b, locked_f, open_minutes)
    full = events["baseball"] + events["fitness"] + locked_b + locked_f + open_minutes
    target_b = max(0.0, BASEBALL_TARGET * full - events["baseball"] - locked_b)
    return {"schedule": schedule, "slots": slots, "blocks": blocks, "locked": locked,
            "injured": injured, "open": open_slots, "pointers": pointers, "events": events,
            "allowed": POSITIONS[schedule["position"]], "open_minutes": open_minutes,
            "share_range": (lo, hi), "target_baseball_session_minutes": round(target_b)}


def check_choices(choices: list[dict], ctx: dict) -> tuple[dict[str, dict], list[str]]:
    """Keep only valid choices. Returns ({slot key: choice}, errors)."""
    open_keys = {s["key"] for s in ctx["open"]}
    valid, errors = {}, []
    for c in choices:
        key, progs = c.get("slot", ""), c.get("programs", [])
        if key in valid:
            errors.append(f"{key}: slot listed twice")
            continue
        if key not in open_keys:
            why = ctx["blocks"].get(key) or ("already done (kept)" if key in ctx["locked"]
                                             else "not an open slot")
            if progs:
                errors.append(f"{key}: training not allowed ({why})")
            continue
        bad = [p for p in progs if p not in ctx["allowed"]]
        if bad:
            errors.append(f"{key}: program(s) {bad} not allowed for position "
                          f"'{ctx['schedule']['position']}'")
        if len(set(progs)) != len(progs):
            errors.append(f"{key}: a program is listed twice")
        if bad or len(set(progs)) != len(progs):
            continue
        valid[key] = c
    return valid, errors


def apply_choices(ctx: dict, programs: dict, choices: dict[str, dict]) -> dict:
    """Turn checked choices into a full list of slots with session numbers, in time order."""
    pointers = dict(ctx["pointers"])
    plan_slots, skipped, unfilled = [], [], []
    for s in ctx["slots"]:
        if s["key"] in ctx["locked"]:
            plan_slots.append(ctx["locked"][s["key"]])
            continue
        row = {"key": s["key"], "date": s["date"], "window": s["window"],
               "events": s["events"], "available": s["available"],
               "minutes": s["minutes"], "blocked": ctx["blocks"].get(s["key"]),
               "reason": "", "sessions": [], "skipped": []}
        c = choices.get(s["key"])
        if c and not row["blocked"]:
            got, skip, unf = fill_slot(c["programs"], s["minutes"], pointers, programs)
            row.update(sessions=got, skipped=skip, reason=c.get("reason", ""))
            skipped += skip
            unfilled += [f"{s['key']}: no {p} session fits in {s['minutes']} min" for p in unf]
        plan_slots.append(row)
    split = measure_split(plan_slots, ctx["events"])
    return {"slots": plan_slots, "split": split, "skipped": skipped, "unfilled": unfilled,
            "pointers_end": pointers}


def split_problem(split: dict, ctx: dict) -> str | None:
    """Explain the split if it is outside 20% +/- 5 points and could have been inside."""
    share = split["baseball_share"]
    lo, hi = ctx["share_range"]
    if not split["total_minutes"] or abs(share - BASEBALL_TARGET) <= TOLERANCE + 1e-9:
        return None
    if share > BASEBALL_TARGET and split["session_baseball_minutes"] == 0:
        return None     # baseball practices alone are over the target; nothing to remove
    if share < BASEBALL_TARGET and hi < BASEBALL_TARGET - TOLERANCE:
        return None     # not enough open time to reach the target
    return (f"baseball-specific share is {share:.0%} (target {BASEBALL_TARGET:.0%} ± "
            f"{TOLERANCE:.0%}); pitching/catching sessions total "
            f"{split['session_baseball_minutes']} min, the target is about "
            f"{ctx['target_baseball_session_minutes']} min")


def split_warnings(split: dict, ctx: dict) -> list[str]:
    out = []
    lo, hi = ctx["share_range"]
    if split["total_minutes"] and lo > BASEBALL_TARGET + TOLERANCE:
        out.append(f"Baseball practices alone make up {lo:.0%} of training time, over the "
                   f"{BASEBALL_TARGET:.0%} baseball-specific target, so no pitching or "
                   "catching sessions were needed.")
    elif split["total_minutes"] and hi < BASEBALL_TARGET - TOLERANCE:
        out.append("There isn't enough open time to reach 20% baseball-specific training.")
    else:
        p = split_problem(split, ctx)
        if p:
            out.append("Split is off target: " + p + ".")
    return out


# ---------------------------------------------------------------- text

def format_plan(plan: dict) -> str:
    sp = plan["split"]
    start = date.fromisoformat(plan["schedule"]["start"])
    end = start + timedelta(days=PERIOD_DAYS - 1)
    lines = [f"30-day training plan: {start:%a %b %-d, %Y} - {end:%a %b %-d, %Y}",
             f"Split: baseball-specific {sp['baseball_share']:.0%} "
             f"({sp['baseball_minutes']:g} of {sp['total_minutes']:g} min), fitness "
             f"{1 - sp['baseball_share']:.0%}" if sp["total_minutes"] else "Split: no training minutes",
             ""]
    if plan.get("summary"):
        lines += [plan["summary"], ""]
    by_date: dict[str, list[dict]] = {}
    for s in plan["slots"]:
        by_date.setdefault(s["date"], []).append(s)
    for d, rows in by_date.items():
        out = []
        for s in rows:
            ev = f"  [{', '.join(s['events'])}]" if s["events"] else ""
            if s["sessions"]:
                out.append(f"  {s['window']}  " + "; ".join(session_label(x) for x in s["sessions"]) + ev)
            elif s.get("blocked") and (s["available"] or s["blocked"] == INJURY_NOTE):
                out.append(f"  {s['window']}  {s['blocked']}{ev}")
        if out:
            lines.append(date.fromisoformat(d).strftime("%a %b %-d"))
            lines += out
    if plan.get("skipped"):
        lines += ["", "Skipped (too long for the time available): " + ", ".join(plan["skipped"])]
    for w in plan.get("warnings", []):
        lines.append("Warning: " + w)
    for n in plan.get("notes", []):
        lines.append("Note: " + n)
    return "\n".join(lines)


def load_json(path: Path) -> dict:
    return json.loads(Path(path).read_text())
