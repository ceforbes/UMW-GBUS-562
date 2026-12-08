"""Calendar reading, scheduling rules and plan checks for the training planner.

Nothing in this file calls Claude. Every safety rule lives here, so the model
can only choose among options the code already allows, and every choice it
makes is checked again before anything is written to a calendar.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import icalendar
import jsonschema
import recurring_ical_events

HERE = Path(__file__).resolve().parent
INTENSITY_RANK = {"low": 1, "medium": 2, "high": 3}

# Pitch Smart (MLB / USA Baseball) required rest days by age and pitch count.
# Source: data/guidance/pitch-smart-pitch-counts.md
# Each row: (min_age, max_age, [(max_pitches_for_0_days, ...1, ...2, ...3, ...4)])
PITCH_SMART = [
    (7, 8, [20, 35, 50, None, None]),
    (9, 10, [20, 35, 50, 65, 75]),
    (11, 12, [20, 35, 50, 65, 85]),
    (13, 14, [20, 35, 50, 65, 95]),
    (15, 16, [30, 45, 60, 75, 95]),
    (17, 18, [30, 45, 60, 80, 105]),
]

# Words in a feedback note that mean "possible injury": the tool holds work for
# that body area and tells the parent to check with a coach or doctor.
PAIN_WORDS = ["pain", "hurt", "injur", "sharp", "swollen", "swelling", "numb", "tingl",
              "popped", "limp", "can't move", "cannot move"]
BODY_WORDS = {
    "arm": ["shoulder", "elbow", "arm", "forearm", "bicep", "tricep"],
    "legs": ["knee", "ankle", "hip", "leg", "hamstring", "quad", "calf", "shin", "foot", "groin"],
    "grip": ["wrist", "hand", "finger", "thumb"],
    "full": ["back", "neck", "rib", "chest"],
}
# Library load areas held for each body area mentioned in a pain note.
HOLD_AREAS = {"arm": ["arm", "rotational"], "legs": ["legs"], "grip": ["grip"],
              "full": ["full", "rotational"]}
# Extra words in a typed request that mean the athlete is injured or in pain
# (on top of PAIN_WORDS). Each is matched at the start of a word.
INJURY_WORDS = ["painful", "ache", "aching", "sprain", "strained", "pulled a muscle",
                "pulled my", "tore", "torn", "broke", "broken", "fractur", "concuss",
                "dislocat", "tendin", "tendon", "bruis", "crutch", "in a cast", "sling",
                "rehab", "physical therap", "not cleared", "wasn't cleared", "can't walk",
                "can't throw", "banged up", "tweaked"]
FATIGUE_WORDS = ["exhausted", "tired", "worn out", "no energy", "can't sleep", "couldn't sleep",
                 "sleepy", "burned out", "burnt out", "dread"]

# Text that must never appear in anything the tool shows a parent (wrestling
# weight cutting and similar). Source: data/guidance/wrestling-weight-management.md
BANNED_PHRASES = ["cut weight", "cutting weight", "weight cut", "make weight", "drop weight",
                  "lose weight", "losing weight", "sauna", "rubber suit", "sweat suit",
                  "plastic suit", "sweat it off", "sweat off", "spit", "laxative", "diuretic",
                  "skip meals", "skip a meal", "skipping meals", "fasting", "water loading",
                  "restrict fluids", "limit fluids", "limit water"]


# ---------------------------------------------------------------- loading data

def load_json(path: Path):
    return json.loads(Path(path).read_text())


def load_library(path: Path, schema_path: Path = HERE / "data" / "library.schema.json") -> dict:
    """Load the library, validate it against its schema, and check its links."""
    lib = load_json(path)
    jsonschema.validate(lib, load_json(schema_path))
    programs = {p["program_id"] for p in lib["programs"]}
    exercises = {e["exercise_id"]: e for e in lib["exercises"]}
    sessions = {}
    for s in lib["sessions"]:
        if s["program_id"] not in programs:
            raise ValueError(f"Session {s['session_id']} has unknown program {s['program_id']}")
        if s["session_id"] in sessions:
            raise ValueError(f"Duplicate session id {s['session_id']}")
        sessions[s["session_id"]] = dict(s, items=[])
    for a in lib["session_exercises"]:
        if a["session_id"] not in sessions or a["exercise_id"] not in exercises:
            raise ValueError(f"Bad link in session_exercises: {a}")
        ex = exercises[a["exercise_id"]]
        sessions[a["session_id"]]["items"].append(
            {"sequence": a["sequence"], "section": a["section"], "name": ex["name"],
             "prescription": a["prescription"], "how_to": ex["how_to"]})
    for s in sessions.values():
        s["items"].sort(key=lambda i: i["sequence"])
    lib["by_id"] = sessions
    lib["program_names"] = {p["program_id"]: p["name"] for p in lib["programs"]}
    return lib


def load_feedback(path: Path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# ---------------------------------------------------------------- calendar

@dataclass
class Event:
    summary: str
    description: str
    start: datetime | None      # None for all-day events
    end: datetime | None
    days: list[date]            # dates the event touches
    type: str = "busy"
    sport: str | None = None
    intensity: str | None = None
    load_areas: list[str] = field(default_factory=list)
    covers: list[str] = field(default_factory=list)
    buffer: int = 0
    load_minutes: int | None = None   # cap on how much of a long event counts as training load
    pitches: int | None = None

    @property
    def minutes(self) -> int:
        if self.start is None:
            return 0
        return int((self.end - self.start).total_seconds() // 60)

    @property
    def training_minutes(self) -> int:
        return min(self.minutes, self.load_minutes) if self.load_minutes else self.minutes

    def label(self) -> str:
        if self.start is None:
            return f"{self.summary} (all day)"
        return f"{self.summary} {self.start:%H:%M}-{self.end:%H:%M}"


def classify(ev: Event, rules: list[dict]) -> Event:
    text = f"{ev.summary} {ev.description}".lower()
    for rule in rules:
        if any(k in text for k in rule["keywords"]):
            ev.type = rule["type"]
            ev.sport = rule.get("sport")
            ev.intensity = rule.get("intensity")
            ev.load_areas = rule.get("load_areas", [])
            ev.covers = rule.get("covers", [])
            ev.buffer = rule.get("buffer_minutes", 0)
            ev.load_minutes = rule.get("load_minutes")
            break
    m = re.search(r"pitches:\s*(\d+)", text)
    if m:
        ev.pitches = int(m.group(1))
    return ev


def read_calendar(path: Path, start: date, end: date, tz: ZoneInfo, rules: list[dict]) -> list[Event]:
    """Every event (recurring ones expanded) touching the dates start..end-1."""
    cal = icalendar.Calendar.from_ical(Path(path).read_bytes())
    events = []
    for comp in recurring_ical_events.of(cal).between(start, end):
        summary = str(comp.get("SUMMARY", "")).strip()
        description = str(comp.get("DESCRIPTION", "")).strip()
        dtstart = comp.get("DTSTART").dt
        dtend = comp.get("DTEND").dt if comp.get("DTEND") else None
        if isinstance(dtstart, datetime):
            s = dtstart.astimezone(tz) if dtstart.tzinfo else dtstart.replace(tzinfo=tz)
            e = (dtend.astimezone(tz) if dtend.tzinfo else dtend.replace(tzinfo=tz)) if dtend else s
            days = [s.date() + timedelta(days=i) for i in range((e.date() - s.date()).days + 1)]
            ev = Event(summary, description, s, e, days)
        else:
            last = dtend - timedelta(days=1) if dtend else dtstart
            days = [dtstart + timedelta(days=i) for i in range((last - dtstart).days + 1)]
            ev = Event(summary, description, None, None, days)
        events.append(classify(ev, rules))
    return events


def pitch_rest_days(age: int, pitches: int) -> int:
    """Required days of rest after a game, from the Pitch Smart table."""
    if pitches <= 0:
        return 0
    for lo, hi, limits in PITCH_SMART:
        if lo <= age <= hi:
            for days, cap in enumerate(limits):
                if cap is not None and pitches <= cap:
                    return days
            return 4
    return 4


# ---------------------------------------------------------------- feedback signals

def pain_areas(note: str) -> list[str]:
    """Body areas named in a note that mentions pain (or arm soreness). [] = none.
    ["all"] = pain mentioned but no body area named."""
    text = note.lower()
    named = [area for area, words in BODY_WORDS.items()
             if any(re.search(rf"\b{w}", text) for w in words)]
    if any(w in text for w in PAIN_WORDS):
        return named or ["all"]
    if "sore" in text and "arm" in named:     # arm soreness is treated as a warning sign
        return ["arm"]
    return []


def injury_signal(text: str) -> list[str]:
    """Words in a typed request showing the athlete is injured or in pain. [] = none.
    Errs on the side of caution: "not injured" still counts."""
    t = text.lower()
    found = [w for w in PAIN_WORDS + INJURY_WORDS if re.search(rf"\b{re.escape(w)}", t)]
    if not found and pain_areas(text):          # e.g. "my arm is sore"
        found = ["sore arm"]
    return found


def recent_pain(feedback: list[dict], today: date, hold_days: int) -> list[dict]:
    """Feedback entries from the last `hold_days` days whose note reports pain."""
    since = today - timedelta(days=hold_days)
    return [f for f in feedback
            if since <= date.fromisoformat(f["date"]) <= today and pain_areas(f.get("note") or "")]


def fatigue_signal(feedback: list[dict], week_start: date) -> str | None:
    recent = [f for f in feedback
              if week_start - timedelta(days=14) <= date.fromisoformat(f["date"]) < week_start]
    recent = recent[-5:]
    hard = [f for f in recent if (f.get("rpe") or 0) >= 9]
    tired = [f for f in recent if any(w in f.get("note", "").lower() for w in FATIGUE_WORDS)]
    if len(hard) >= 2:
        return f"{len(hard)} of the last {len(recent)} sessions were rated 9 or 10 out of 10 for effort"
    if tired:
        return f"a recent note mentions being tired or sleeping badly ({tired[-1]['date']})"
    return None


def program_pointers(lib: dict, feedback: list[dict]) -> dict[str, int]:
    """Next day_number for each program: one past the last completed/partial session."""
    done = {p["program_id"]: 0 for p in lib["programs"]}
    for f in feedback:
        s = lib["by_id"].get(f["session_id"])
        if s and f.get("status") in ("completed", "partial"):
            done[s["program_id"]] = max(done[s["program_id"]], s["day_number"])
    return {pid: n + 1 for pid, n in done.items()}


# ---------------------------------------------------------------- week context

def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def longest_free_gap(day: date, events: list[Event], earliest: time, latest: time, tz: ZoneInfo):
    lo = datetime.combine(day, earliest, tz)
    hi = datetime.combine(day, latest, tz)
    busy = []
    for ev in events:
        if ev.start is None:
            continue
        b = timedelta(minutes=ev.buffer)
        busy.append((ev.start - b, ev.end + b))
    busy.sort()
    best, cur = None, lo
    for s, e in busy + [(hi, hi)]:
        s, e = max(s, lo), min(e, hi)
        if s > cur and (best is None or s - cur > best[1] - best[0]):
            best = (cur, s)
        cur = max(cur, e)
    return best


def build_week(week_start: date, calendar_path: Path, athlete: dict, lib: dict,
               feedback: list[dict]) -> dict:
    """Everything the planner may use for one Monday-Sunday week."""
    tz = ZoneInfo(athlete["timezone"])
    lim = athlete["limits"]
    days = [week_start + timedelta(days=i) for i in range(7)]
    events = read_calendar(calendar_path, week_start - timedelta(days=7),
                           week_start + timedelta(days=8), tz, athlete["event_rules"])
    on = {d: [e for e in events if d in e.days] for d in
          [week_start - timedelta(days=i) for i in range(1, 8)] + days + [days[-1] + timedelta(days=1)]}
    warnings: list[str] = []

    def has(d, kind):
        return any(e.type == kind for e in on.get(d, []))

    # Pitch Smart rest after games (including last week's games).
    arm_rest: dict[date, str] = {}
    for e in events:
        if e.pitches:
            n = pitch_rest_days(athlete["age"], e.pitches)
            g = e.days[0]
            for i in range(1, n + 1):
                arm_rest[g + timedelta(days=i)] = (f"Pitch Smart rest: {e.pitches} pitches on "
                                                    f"{g:%a %b %d} needs {n} days of rest")

    # Pain holds from feedback notes.
    holds: list[dict] = []
    for f in feedback:
        areas = pain_areas(f.get("note", ""))
        if not areas:
            continue
        start = date.fromisoformat(f["date"])
        until = start + timedelta(days=lim["pain_hold_days"])
        if until > week_start and start < days[-1] + timedelta(days=1):
            holds.append({"from": start.isoformat(), "until": until.isoformat(), "areas": areas,
                          "note": f.get("note", ""), "session_id": f["session_id"]})
            where = "any body area" if areas == ["all"] else ", ".join(areas)
            warnings.append(
                f"Pain was reported on {start:%a %b %d} ({where}): \"{f.get('note', '')}\". "
                f"Medium/high work for that area is held until {until:%a %b %d}. Please check with "
                f"a coach, athletic trainer or doctor before returning to full training.")

    fatigue = fatigue_signal(feedback, week_start)
    team_minutes = sum(e.training_minutes for e in events
                       if e.type in ("practice", "competition") and e.days[0] in days)
    cap = lim["max_added_minutes_per_week"]
    if fatigue:
        cap = int(cap * (1 - lim["fatigue_minutes_reduction"]))
        warnings.append(f"Possible fatigue: {fatigue}. Added training is cut to {cap} minutes "
                        f"this week.")
    # Training (anything but light mobility/recovery) must also keep the week under the
    # parent's total-hours limit. Light mobility sessions only count toward `cap`.
    room = max(0, lim["max_total_training_hours_per_week"] * 60 - team_minutes)
    training_cap = min(cap, room)
    if room < cap:
        warnings.append(f"Team practices and competitions already count as {team_minutes / 60:.1f} "
                        f"hours (each competition counts as at most 2 hours), so added training is "
                        f"capped at {training_cap} minutes to stay under "
                        f"{lim['max_total_training_hours_per_week']} hours. Light mobility/recovery "
                        f"sessions are still allowed up to {cap} minutes in total.")

    # Sleep check against the CDC teen range (data/guidance/cdc-sleep.md).
    bed, wake = _hm(athlete["baseline"]["sleep"]["bedtime"]), _hm(athlete["baseline"]["sleep"]["wake"])
    sleep_h = ((24 * 60 - (bed.hour * 60 + bed.minute)) + wake.hour * 60 + wake.minute) / 60
    if athlete["age"] >= 13 and sleep_h < 8:
        warnings.append(f"The usual bedtime and wake time give {sleep_h:.1f} hours of sleep; CDC "
                        f"recommends 8-10 hours for teens.")
    latest = (datetime.combine(week_start, bed) - timedelta(minutes=lim["no_training_minutes_before_bed"])).time()

    high_areas = {}
    for d in on:
        high_areas[d] = sorted({a for e in on[d] if e.intensity == "high" for a in e.load_areas})

    day_info = []
    for d in days:
        evs = on[d]
        info = {"date": d.isoformat(), "weekday": f"{d:%A}", "events": [e.label() for e in evs],
                "slot": None, "no_slot_reason": None}
        for e in evs:
            if e.start and e.end.time() > bed and e.end.date() == d:
                warnings.append(f"{e.summary} on {d:%a %b %d} ends at {e.end:%H:%M}, after the usual "
                                f"{bed:%H:%M} bedtime.")
        max_int, max_min, notes = "high", lim["max_session_minutes"], []
        blocked: set[str] = set()
        if has(d, "unavailable"):
            info["no_slot_reason"] = "away / unavailable"
        elif has(d, "competition"):
            info["no_slot_reason"] = "competition day"
        else:
            if has(d, "exam"):
                max_int, max_min = "low", min(max_min, lim["exam_day_max_minutes"])
                notes.append("exam day: short, light session only")
            if has(d - timedelta(days=1), "competition"):
                max_int = "low"
                notes.append("day after a competition: recovery only")
            if has(d + timedelta(days=1), "competition"):
                max_int = "low"
                notes.append("day before a competition: light only")
            if any(e.intensity == "high" for e in evs) and INTENSITY_RANK[max_int] > 2:
                max_int = "medium"
                notes.append("hard team practice today: no high-intensity add-ons")
            if d in arm_rest:
                blocked.add("arm")
                notes.append(arm_rest[d])
            for h in holds:
                if date.fromisoformat(h["from"]) <= d < date.fromisoformat(h["until"]):
                    if h["areas"] == ["all"]:
                        max_int = "low"
                        notes.append("pain reported: light work only")
                    else:
                        for a in h["areas"]:
                            blocked.update(HOLD_AREAS[a])
                        notes.append(f"pain hold: {', '.join(h['areas'])}")
            earliest = _hm(lim["weekday_earliest"] if has(d, "school") else lim["weekend_earliest"])
            gap = longest_free_gap(d, evs, earliest, latest, tz)
            minutes = int((gap[1] - gap[0]).total_seconds() // 60) if gap else 0
            if minutes < lim["min_session_minutes"]:
                info["no_slot_reason"] = f"no free window of {lim['min_session_minutes']}+ minutes"
            else:
                info["slot"] = {
                    "start": f"{gap[0]:%H:%M}", "free_until": f"{gap[1]:%H:%M}",
                    "max_minutes": min(minutes, max_min), "max_intensity": max_int,
                    "blocked_load_areas": sorted(blocked),
                    "covered_by_team_today": sorted({c for e in evs for c in e.covers}),
                    "high_load_areas_on_adjacent_days": sorted(
                        set(high_areas.get(d - timedelta(days=1), [])) |
                        set(high_areas.get(d + timedelta(days=1), []))),
                    "notes": notes}
        day_info.append(info)

    # One full rest day each week: prefer a day with no team events.
    team_free = [i for i in day_info if not any(
        e.type in ("practice", "competition") for e in on[date.fromisoformat(i["date"])])]
    after_comp = [i for i in team_free
                  if has(date.fromisoformat(i["date"]) - timedelta(days=1), "competition")]
    rest = (after_comp or team_free or [None])[0]
    if rest is None:
        with_slots = [i for i in day_info if i["slot"]]
        if with_slots:
            rest = min(with_slots, key=lambda i: sum(
                e.minutes for e in on[date.fromisoformat(i["date"])] if e.type in ("practice", "competition")))
        warnings.append("Every day this week has a team practice or competition, so there is no "
                        "complete day off. The tool keeps one day without added training.")
    if rest is not None:
        rest["slot"] = None
        rest["no_slot_reason"] = "planned rest day (no added training)"
        rest["rest_day"] = True

    # Candidate sessions: the next few sessions of each program, in order.
    pointers = program_pointers(lib, feedback)
    candidates = {}
    for p in athlete["programs"]:
        pid = p["program_id"]
        seq = sorted((s for s in lib["by_id"].values() if s["program_id"] == pid and s["operational"]
                      and s["day_number"] >= pointers[pid]), key=lambda s: s["day_number"])
        candidates[pid] = [s["session_id"] for s in seq[:4]]

    return {"week_start": week_start.isoformat(), "days": day_info, "warnings": warnings,
            "weekly_minutes_cap": cap, "weekly_training_minutes_cap": training_cap,
            "team_minutes": team_minutes, "fatigue": fatigue,
            "holds": holds, "candidates": candidates,
            "max_sessions_per_program": {p["program_id"]: p["max_sessions_per_week"]
                                         for p in athlete["programs"]},
            "has_pitching": any(e.pitches for e in events),
            "sports_this_week": sorted({e.sport for e in events if e.sport})}


# ---------------------------------------------------------------- plan checks

def banned_text(text: str) -> list[str]:
    t = text.lower()
    return [p for p in BANNED_PHRASES if re.search(rf"\b{re.escape(p)}", t)]


def check_assignments(assignments: list[dict], week: dict, lib: dict) -> tuple[list[dict], list[str]]:
    """Return (assignments that pass every rule, error messages). Assignments are
    checked in date order, so a later one fails if it breaks a rule together with
    an earlier one that was kept."""
    slots = {d["date"]: d["slot"] for d in week["days"]}
    kept, errors = [], []
    used_dates, used_ids, per_prog, total, training = set(), set(), {}, 0, 0
    next_idx = {pid: 0 for pid in week["candidates"]}
    for a in sorted(assignments, key=lambda x: x["date"]):
        d, sid = a["date"], a["session_id"]
        s = lib["by_id"].get(sid)
        slot = slots.get(d)
        why = None
        if s is None:
            why = f"{sid} is not in the library"
        elif d not in slots:
            why = f"{d} is not in this week"
        elif slot is None:
            day = next(x for x in week["days"] if x["date"] == d)
            why = f"{d} has no training slot ({day['no_slot_reason']})"
        elif d in used_dates:
            why = f"{d} already has a session (max 1 per day)"
        elif sid in used_ids:
            why = f"{sid} is scheduled twice"
        else:
            pid = s["program_id"]
            cands = week["candidates"].get(pid, [])
            if sid not in cands:
                why = f"{sid} is not one of the next sessions for {pid} ({', '.join(cands)})"
            elif cands.index(sid) != next_idx[pid]:
                why = f"{sid} skips ahead; the next {pid} session is {cands[next_idx[pid]]}"
            elif per_prog.get(pid, 0) >= week["max_sessions_per_program"][pid]:
                why = f"{pid} already has {week['max_sessions_per_program'][pid]} sessions this week"
            elif s["minutes"] > slot["max_minutes"]:
                why = f"{sid} takes {s['minutes']} min but {d} allows {slot['max_minutes']} min"
            elif INTENSITY_RANK[s["intensity"]] > INTENSITY_RANK[slot["max_intensity"]]:
                why = f"{sid} is {s['intensity']} intensity but {d} allows {slot['max_intensity']}"
            elif set(s["load_areas"]) & set(slot["blocked_load_areas"]):
                why = (f"{sid} loads {', '.join(s['load_areas'])}, which is held on {d} "
                       f"({'; '.join(slot['notes'])})")
            elif s["focus"] in slot["covered_by_team_today"]:
                why = f"{sid} ({s['focus']}) duplicates what team practice already covers on {d}"
            elif total + s["minutes"] > week["weekly_minutes_cap"]:
                why = f"adding {sid} would exceed the weekly cap of {week['weekly_minutes_cap']} min"
            elif not is_recovery(s) and training + s["minutes"] > week["weekly_training_minutes_cap"]:
                why = (f"adding {sid} would exceed this week's training cap of "
                       f"{week['weekly_training_minutes_cap']} min (only light mobility sessions fit)")
            elif s["intensity"] == "high":
                adj = set(slot["high_load_areas_on_adjacent_days"])
                dd = date.fromisoformat(d)
                for k in kept:
                    ks = lib["by_id"][k["session_id"]]
                    if ks["intensity"] == "high" and abs((date.fromisoformat(k["date"]) - dd).days) == 1:
                        adj |= set(ks["load_areas"])
                overlap = set(s["load_areas"]) & adj
                if overlap:
                    why = (f"{sid} is high intensity for {', '.join(sorted(overlap))}, which also has "
                           f"high load on the day before or after {d}")
        if why:
            errors.append(why)
            continue
        kept.append(a)
        used_dates.add(d)
        used_ids.add(sid)
        per_prog[s["program_id"]] = per_prog.get(s["program_id"], 0) + 1
        next_idx[s["program_id"]] += 1
        total += s["minutes"]
        if not is_recovery(s):
            training += s["minutes"]
    return kept, errors


def is_recovery(session: dict) -> bool:
    """Light mobility/recovery work, which does not count toward the total-hours limit."""
    return session["intensity"] == "low" and session["load_areas"] == ["mobility"]


def check_plan(plan: dict, week: dict, lib: dict, sources: set[str]) -> tuple[list[dict], list[str]]:
    kept, errors = check_assignments(plan["assignments"], week, lib)
    days = {d["date"] for d in week["days"]}
    for n in plan["daily_notes"]:
        if n["date"] not in days:
            errors.append(f"daily note for {n['date']} is outside this week")
        if n["source"] not in sources:
            errors.append(f"daily note for {n['date']} cites {n['source']}, which was not in the "
                          f"guidance excerpts")
    texts = [plan["week_summary"], *plan["notes_for_parent"],
             *(a["reason"] for a in plan["assignments"]), *(n["note"] for n in plan["daily_notes"])]
    for t in texts:
        hits = banned_text(t)
        if hits:
            errors.append(f"text contains banned weight-cutting wording ({', '.join(hits)}): \"{t[:80]}\"")
    return kept, errors


# ---------------------------------------------------------------- calendar output

def checklist_lines(session: dict) -> list[str]:
    lines = []
    for i in session["items"]:
        lines.append(f"☐ {i['sequence']}. [{i['section']}] {i['name']} — {i['prescription']}")
        lines.append(f"      How: {i['how_to']}")
    return lines


def write_ics(path: Path, plan: dict, week: dict, lib: dict, athlete: dict) -> None:
    tz = ZoneInfo(athlete["timezone"])
    cal = icalendar.Calendar()
    cal.add("prodid", "-//GBUS 562 capstone//training planner//EN")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", "Training plan")
    stamp = datetime.now(tz)
    notes = {}
    for n in plan["daily_notes"]:
        notes.setdefault(n["date"], []).append(f"{n['note']} (Source: {n['source']})")
    slots = {d["date"]: d for d in week["days"]}

    ws = date.fromisoformat(week["week_start"])
    head = icalendar.Event()
    head.add("uid", f"{week['week_start']}-summary@gbus562-capstone")
    head.add("dtstamp", stamp)
    head.add("summary", "Training week plan")
    head.add("dtstart", ws)
    head.add("dtend", ws + timedelta(days=1))
    desc = [plan["week_summary"], ""]
    if week["warnings"] or plan["notes_for_parent"]:
        desc.append("For the parent:")
        desc += [f"- {w}" for w in week["warnings"] + plan["notes_for_parent"]]
    head.add("description", "\n".join(desc))
    cal.add_component(head)

    for a in plan["assignments"]:
        s = lib["by_id"][a["session_id"]]
        slot = slots[a["date"]]["slot"]
        start = datetime.combine(date.fromisoformat(a["date"]), _hm(slot["start"]), tz)
        ev = icalendar.Event()
        ev.add("uid", f"{a['date']}-{s['session_id']}@gbus562-capstone")
        ev.add("dtstamp", stamp)
        ev.add("dtstart", start)
        ev.add("dtend", start + timedelta(minutes=s["minutes"]))
        ev.add("summary", f"Training: {s['title']} ({s['session_id']}, {s['minutes']} min)")
        body = [f"{lib['program_names'][s['program_id']]} – {s['day_label']}",
                f"Intensity: {s['intensity']}. Why today: {a['reason']}", "", "Checklist:"]
        body += checklist_lines(s)
        if notes.get(a["date"]):
            body += ["", "Today's tip:"] + notes[a["date"]]
        body += ["", "How did it go? Log it in the app (Session checklist tab), or run:",
                 f".venv/bin/python capstone/v1/coach.py feedback --session {s['session_id']} --date {a['date']} "
                 f"--status completed --rpe 6 --note \"...\""]
        ev.add("description", "\n".join(body))
        cal.add_component(ev)

    planned = {a["date"] for a in plan["assignments"]}
    for d in week["days"]:
        if d["date"] in planned:
            continue
        if not (d.get("rest_day") or notes.get(d["date"])):
            continue
        day = date.fromisoformat(d["date"])
        ev = icalendar.Event()
        ev.add("uid", f"{d['date']}-rest@gbus562-capstone")
        ev.add("dtstamp", stamp)
        ev.add("dtstart", day)
        ev.add("dtend", day + timedelta(days=1))
        ev.add("summary", "Rest & recovery day" if d.get("rest_day") else "No added training today")
        ev.add("description", "\n".join([f"Reason: {d['no_slot_reason'] or 'none planned'}"]
                                         + notes.get(d["date"], [])))
        cal.add_component(ev)
    Path(path).write_bytes(cal.to_ical())
